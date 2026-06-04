"""
Async task execution using a thread pool for long-running operations.
Tasks are submitted and executed asynchronously, with results stored for later retrieval.
"""
import os
import sys
import time
import json
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
import queue

TASKS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "async_tasks")
os.makedirs(TASKS_DIR, exist_ok=True)

# Thread pool for background tasks
_executor = None
_task_queue = queue.Queue()

# Per-task write locks to prevent concurrent file corruption
_task_locks: dict = {}
_task_locks_lock = threading.Lock()


def _get_task_lock(task_id: str) -> threading.Lock:
    with _task_locks_lock:
        if task_id not in _task_locks:
            _task_locks[task_id] = threading.Lock()
        return _task_locks[task_id]


def get_executor(max_workers: int = 4):
    """Get or create thread pool executor."""
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="async_task")
    return _executor


def task_path(task_id: str) -> str:
    """Get file path for task data."""
    return os.path.join(TASKS_DIR, f"{task_id}.json")


def save_task_state(task_id: str, status: str, result=None, error=None):
    """Save task state to file (thread-safe, cross-platform)."""
    data = {
        "task_id": task_id,
        "status": status,
        "result": result,
        "error": error,
        "updated_at": time.time()
    }
    filepath = task_path(task_id)
    lock = _get_task_lock(task_id)
    try:
        with lock:
            with open(filepath, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False)
    except Exception as e:
        print(f"[ERROR] save_task_state failed for {task_id}: {e}", file=sys.stderr)


def load_task_state(task_id: str):
    """Load task state from file."""
    filepath = task_path(task_id)
    if not os.path.exists(filepath):
        return None
    try:
        lock = _get_task_lock(task_id)
        with lock:
            with open(filepath, 'r', encoding='utf-8') as f:
                return json.load(f)
    except (json.JSONDecodeError, ValueError, OSError):
        return None


def submit_task(func, *args, **kwargs):
    """
    Submit a function to be executed asynchronously.

    Args:
        func: The function to execute
        *args, **kwargs: Arguments to pass to the function

    Returns:
        task_id: Unique identifier for tracking the task
    """
    task_id = str(uuid.uuid4())
    executor = get_executor()

    # Initialize task state
    save_task_state(task_id, "pending")

    def task_wrapper():
        try:
            save_task_state(task_id, "running")
            result = func(*args, **kwargs)
            save_task_state(task_id, "completed", result=result)
            return result
        except Exception as e:
            import traceback
            err_msg = str(e)
            print(f"[ERROR] Task {task_id} failed: {err_msg}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            save_task_state(task_id, "failed", error=err_msg)

    executor.submit(task_wrapper)
    return task_id


def get_task_result(task_id: str, timeout: float = None):
    """
    Get task result. If task is still running, returns current status.

    Args:
        task_id: Task identifier
        timeout: Optional timeout in seconds to wait for completion

    Returns:
        dict with keys: status, result, error
    """
    state = load_task_state(task_id)
    if not state:
        return {"status": "not_found"}

    return {
        "status": state["status"],
        "result": state.get("result"),
        "error": state.get("error"),
        "updated_at": state.get("updated_at")
    }


def cleanup_old_tasks(max_age: int = 86400):
    """Clean up task files older than max_age seconds (default 24h)."""
    now = time.time()
    cleaned = 0
    for filename in os.listdir(TASKS_DIR):
        if not filename.endswith('.json'):
            continue
        filepath = os.path.join(TASKS_DIR, filename)
        try:
            if now - os.path.getmtime(filepath) > max_age:
                os.remove(filepath)
                cleaned += 1
        except OSError:
            pass
    return cleaned


# Decorator for making functions async
def async_task(func):
    """Decorator to make a function return a task_id instead of executing directly."""
    @wraps(func)
    def wrapper(*args, **kwargs):
        task_id = submit_task(func, *args, **kwargs)
        return {"task_id": task_id, "message": "Task submitted"}
    return wrapper


# LLM-specific async functions
def call_llm_async(messages, model, base_url, api_key, max_tokens=800, temperature=0.8):
    """Execute LLM call (to be used in async context)."""
    import requests
    url = f"{base_url.rstrip('/')}/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    resp = requests.post(url, headers={
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }, json=payload, timeout=120)
    if resp.status_code != 200:
        raise Exception(f"LLM API error {resp.status_code}: {resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise Exception(
            f"LLM API returned non-JSON response from {url}: "
            f"{resp.text[:200]!r}"
        ) from exc
    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise Exception(
            "LLM API returned an unexpected response shape: "
            f"{json.dumps(data, ensure_ascii=False)[:500]}"
        ) from exc


def submit_llm_task(messages, model, base_url, api_key, max_tokens=800, temperature=0.8):
    """Submit LLM call as async task, returns task_id immediately."""
    return submit_task(
        call_llm_async, messages, model, base_url, api_key, max_tokens, temperature
    )


# Image generation async wrapper
def submit_image_generation_task(prompt, size, image_urls=None):
    """Submit image generation task to external API."""
    import requests
    from config import IMAGE_GPT_URL, API_KEY

    payload = {"prompt": prompt}
    if size and size != "auto":
        payload["size"] = size
    if image_urls:
        payload["urls"] = image_urls

    resp = requests.post(IMAGE_GPT_URL,
                         headers={"Authorization": API_KEY, "Content-Type": "application/json"},
                         json=payload, timeout=30)
    return resp.json()


def cleanup_thread():
    """Background thread for periodic cleanup."""
    while True:
        try:
            time.sleep(3600)  # Every hour
            cleanup_old_tasks()
        except Exception as e:
            print(f"[ERROR] Task cleanup failed: {e}")


# Start cleanup thread
_cleanup_thread = threading.Thread(target=cleanup_thread, daemon=True)
_cleanup_thread.start()
