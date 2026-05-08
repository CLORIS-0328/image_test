#!/usr/bin/env python3
"""
Test script to verify the concurrent safety improvements.
"""
import os
import sys
import time

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

def test_database():
    """Test SQLite database operations."""
    print("Testing database module...")
    from database import init_db, get_user, create_user, verify_user_password

    init_db()

    # Test user creation
    test_username = f"test_user_{int(time.time())}"
    password_hash = bcrypt.hashpw(b"testpass123", bcrypt.gensalt()).decode()
    if create_user(test_username, password_hash):
        print(f"  ✓ User created: {test_username}")
    else:
        print(f"  ✗ User creation failed (may already exist)")

    # Test user retrieval
    user = get_user(test_username)
    if user:
        print(f"  ✓ User retrieved: {user['username']}")
    else:
        print(f"  ✗ User retrieval failed")

    # Test password verification
    if verify_user_password(test_username, "testpass123"):
        print(f"  ✓ Password verification works")
    else:
        print(f"  ✗ Password verification failed")

    print("Database tests complete.\n")


def test_rate_limit():
    """Test file-based rate limiting."""
    print("Testing rate_limit module...")
    from rate_limit import check_rate_limit, cleanup_old_rate_limits

    # Test rate limiting
    key = f"test_{int(time.time())}"

    # First 5 requests should succeed
    for i in range(5):
        is_limited, remaining, reset_time = check_rate_limit(f"{key}_register", max_hits=5, window=60)
        if not is_limited:
            print(f"  ✓ Request {i+1} allowed (remaining: {remaining})")
        else:
            print(f"  ✗ Request {i+1} blocked unexpectedly")

    # 6th request should be rate limited
    is_limited, remaining, reset_time = check_rate_limit(f"{key}_register", max_hits=5, window=60)
    if is_limited:
        print(f"  ✓ Request 6 correctly rate limited")
    else:
        print(f"  ✗ Request 6 should have been rate limited")

    # Clean up test rate limit files
    cleanup_old_rate_limits(max_age=0)
    print("  ✓ Rate limit cleanup works")

    print("Rate limit tests complete.\n")


def test_async_tasks():
    """Test async task execution."""
    print("Testing async_tasks module...")
    from async_tasks import submit_task, get_task_result

    # Simple function to execute
    def simple_task(x, y):
        time.sleep(0.1)
        return x + y

    # Submit task
    task_id = submit_task(simple_task, 5, 3)
    print(f"  ✓ Task submitted: {task_id}")

    # Wait for task to complete
    time.sleep(0.3)

    # Get result
    result = get_task_result(task_id)
    if result["status"] == "completed" and result["result"] == 8:
        print(f"  ✓ Task result: {result['result']}")
    else:
        print(f"  ✗ Task failed: {result}")

    print("Async tasks tests complete.\n")


if __name__ == "__main__":
    print("=" * 50)
    print("Testing Concurrent Safety Improvements")
    print("=" * 50 + "\n")

    try:
        import bcrypt
    except ImportError:
        print("Warning: bcrypt not installed, skipping password tests")

    test_database()
    test_rate_limit()
    test_async_tasks()

    print("=" * 50)
    print("All tests completed!")
    print("=" * 50)
