"""
File-based rate limiting that works across multiple Gunicorn workers.
Uses fcntl on Linux/macOS for cross-process locking; falls back to
threading.Lock on Windows (suitable for single-process dev server).
"""
import os
import sys
import time
import json
import threading
from contextlib import contextmanager

RATE_LIMIT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "rate_limits")
os.makedirs(RATE_LIMIT_DIR, exist_ok=True)

# Per-file in-process locks (used on Windows and as a secondary guard on Linux)
_file_locks: dict = {}
_file_locks_lock = threading.Lock()


def _get_file_lock(filepath: str) -> threading.Lock:
    with _file_locks_lock:
        if filepath not in _file_locks:
            _file_locks[filepath] = threading.Lock()
        return _file_locks[filepath]


if sys.platform == "win32":
    @contextmanager
    def _open_locked_file(filepath, mode):
        """Windows: use threading.Lock for in-process safety."""
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        lock = _get_file_lock(filepath)
        with lock:
            # Open (or create) the file
            open_mode = "r+" if os.path.exists(filepath) else "w+"
            with open(filepath, open_mode, encoding="utf-8") as f:
                yield f
else:
    import fcntl

    @contextmanager
    def _open_locked_file(filepath, mode):
        """Linux/macOS: use fcntl for cross-process file locking."""
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        open_flags = os.O_CREAT | os.O_RDWR
        fd = os.open(filepath, open_flags, 0o644)
        lock = _get_file_lock(filepath)
        with lock:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                with os.fdopen(fd, mode) as f:
                    yield f
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    os.close(fd)
                except Exception:
                    pass


def _get_rate_limit_key(key: str) -> str:
    """Get safe filename for rate limit key."""
    safe_key = ''.join(c if c.isalnum() else '_' for c in key)
    return os.path.join(RATE_LIMIT_DIR, f"{safe_key}.json")


def check_rate_limit(key: str, max_hits: int = 10, window: int = 60) -> tuple:
    """
    Check if rate limit is exceeded.

    Returns:
        (is_limited, remaining_hits, reset_time)
    """
    filepath = _get_rate_limit_key(key)
    now = time.time()

    with _open_locked_file(filepath, 'r+') as f:
        try:
            content = f.read()
            data = json.loads(content) if content.strip() else {"hits": [], "version": 1}
        except (json.JSONDecodeError, ValueError):
            data = {"hits": [], "version": 1}

        hits = [t for t in data.get("hits", []) if now - t < window]

        if len(hits) >= max_hits:
            oldest_hit = min(hits) if hits else now
            reset_time = oldest_hit + window
            return True, 0, int(reset_time)

        hits.append(now)
        hits = hits[-1000:]

        f.seek(0)
        f.truncate()
        json.dump({"hits": hits, "version": 1}, f)
        f.flush()
        try:
            os.fsync(f.fileno())
        except Exception:
            pass

        remaining = max_hits - len(hits)
        reset_time = min(hits) + window if hits else now + window
        return False, remaining, int(reset_time)


def reset_rate_limit(key: str):
    """Reset rate limit for a key."""
    filepath = _get_rate_limit_key(key)
    try:
        os.remove(filepath)
    except FileNotFoundError:
        pass


def cleanup_old_rate_limits(max_age: int = 86400):
    """Clean up rate limit files older than max_age seconds (default 24h)."""
    now = time.time()
    cleaned = 0
    for filename in os.listdir(RATE_LIMIT_DIR):
        if not filename.endswith('.json'):
            continue
        filepath = os.path.join(RATE_LIMIT_DIR, filename)
        try:
            if now - os.path.getmtime(filepath) > max_age:
                os.remove(filepath)
                cleaned += 1
        except OSError:
            pass
    return cleaned
