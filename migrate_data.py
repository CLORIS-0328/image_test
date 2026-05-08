#!/usr/bin/env python3
"""
Data migration script: JSON -> SQLite

This script migrates existing JSON data files to SQLite database.
Run once after upgrading to the new concurrent-safe architecture.
"""
import os
import sys

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

def main():
    print("=" * 50)
    print("Data Migration: JSON -> SQLite")
    print("=" * 50)

    # Check if JSON files exist
    data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    json_files = {
        "users.json": os.path.join(data_dir, "users.json"),
        "community_posts.json": os.path.join(data_dir, "community_posts.json"),
        "projects.json": os.path.join(data_dir, "projects.json"),
        "surveys.json": os.path.join(data_dir, "surveys.json"),
    }

    existing_files = {k: v for k, v in json_files.items() if os.path.exists(v)}

    if not existing_files:
        print("No JSON files found to migrate.")
        print("Database is already initialized with empty tables.")
        return

    print(f"Found {len(existing_files)} JSON file(s) to migrate:")
    for name in existing_files:
        print(f"  - {name}")

    print("\nStarting migration...")

    try:
        from database import init_db, migrate_from_json

        # Initialize database
        init_db()
        print("Database initialized.")

        # Run migration
        migrate_from_json()
        print("Migration completed successfully!")

        # Optionally backup JSON files
        print("\nRecommendation: Backup JSON files before deleting them.")
        print("Run the following to backup:")
        print("  mkdir -p data/json_backup")
        for name in existing_files:
            print(f"  cp data/{name} data/json_backup/{name}")

        print("\nTo verify migration, check the database:")
        print("  sqlite3 data/app.db 'SELECT * FROM users LIMIT 5;'")
        print("  sqlite3 data/app.db 'SELECT COUNT(*) FROM community_posts;'")

    except Exception as e:
        print(f"\nError during migration: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

    print("=" * 50)
    print("Migration complete!")
    print("=" * 50)


if __name__ == "__main__":
    main()
