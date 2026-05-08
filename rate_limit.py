"""
File-based rate limiting that works across multiple Gunicorn workers.
Uses fcntl for cross-process file locking.
"""
import os
import time
import json
import fcntl
from contextlib import contextmanager

RATE_LIMIT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "rate_limits")
os.makedirs(RATE_LIMIT_DIR, exist_ok=True)


@contextmanager
def _open_locked_file(filepath, mode):
    """Open file with exclusive lock (cross-process safe)."""
    # Ensure directory exists
    os.makedirs(os.path.dirname(filepath), exist_ok=True)
    # Determine open flags - always use O_RDWR for r+ mode to allow reading and writing
    if 'r' in mode:
        open_flags = os.O_CREAT | os.O_RDWR
    else:
        open_flags = os.O_CREAT | os.O_WRONLY
    fd = os.open(filepath, open_flags, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with os.fdopen(fd, mode) as f:
            yield f
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except:
            pass
        try:
            os.close(fd)
        except:
            pass


def _get_rate_limit_key(key: str) -> str:
    """Get safe filename for rate limit key."""
    # Replace non-alphanumeric chars with underscore
    safe_key = ''.join(c if c.isalnum() else '_' for c in key)
    return os.path.join(RATE_LIMIT_DIR, f"{safe_key}.json")


def check_rate_limit(key: str, max_hits: int = 10, window: int = 60) -> tuple:
    """
    Check if rate limit is exceeded.

    Args:
        key: Unique identifier for rate limit (e.g., "login:127.0.0.1")
        max_hits: Maximum number of hits allowed
        window: Time window in seconds

    Returns:
        (is_limited, remaining_hits, reset_time)
        is_limited: True if rate limit exceeded
        remaining_hits: Number of hits remaining
        reset_time: Unix timestamp when oldest hit expires
    """
    filepath = _get_rate_limit_key(key)
    now = time.time()

    with _open_locked_file(filepath, 'r+') as f:
        try:
            data = json.load(f)
        except (json.JSONDecodeError, ValueError):
            data = {"hits": [], "version": 1}

        # Clean old hits
        hits = [t for t in data.get("hits", []) if now - t < window]

        if len(hits) >= max_hits:
            # Rate limit exceeded
            oldest_hit = min(hits) if hits else now
            reset_time = oldest_hit + window
            return True, 0, int(reset_time)

        # Add new hit
        hits.append(now)
        # Keep only last 1000 hits to prevent file bloat
        hits = hits[-1000:]

        # Write back
        f.seek(0)
        f.truncate()
        json.dump({"hits": hits, "version": 1}, f)
        f.flush()
        os.fsync(f.fileno())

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
    """
    Clean up rate limit files older than max_age seconds (default 24h).
    Should be called periodically (e.g., by cron or background thread).
    """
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
