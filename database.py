"""
SQLite database layer for safe concurrent access across Gunicorn workers.
"""
import os
import sqlite3
import time
import threading
from contextlib import contextmanager
from datetime import datetime
from functools import wraps
import json
import uuid
import bcrypt

# Thread-local storage for connections
_local = threading.local()

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "app.db")

# Whitelist of allowed fields for updates (prevents SQL injection)
ALLOWED_POST_UPDATE_FIELDS = {'image_url', 'prompt', 'plan_a_url', 'plan_b_url', 'plan_choice'}
ALLOWED_PROJECT_UPDATE_FIELDS = {'status', 'result_url'}


def get_db():
    """Get thread-local database connection."""
    if not hasattr(_local, 'conn') or _local.conn is None:
        _local.conn = sqlite3.connect(DB_PATH, timeout=30.0)
        _local.conn.row_factory = sqlite3.Row
        _local.conn.execute("PRAGMA journal_mode=WAL")
        _local.conn.execute("PRAGMA busy_timeout=30000")
    return _local.conn


@contextmanager
def get_db_cursor():
    """Context manager for database cursor with auto commit/rollback."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        yield cursor
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_db():
    """Initialize database schema."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

    with get_db_cursor() as cur:
        # Users table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                password_hash TEXT NOT NULL,
                created_at REAL NOT NULL,
                admin INTEGER DEFAULT 0,
                survey_completed INTEGER DEFAULT 0,
                researcher INTEGER DEFAULT 0
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_users_created ON users(created_at)")
        try:
            cur.execute("ALTER TABLE users ADD COLUMN researcher INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass

        # Community posts table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS community_posts (
                id TEXT PRIMARY KEY,
                author TEXT NOT NULL REFERENCES users(username),
                prompt TEXT NOT NULL,
                image_url TEXT,
                original_pano TEXT,
                point_id TEXT,
                selections TEXT,
                timestamp REAL NOT NULL,
                likes INTEGER DEFAULT 0,
                source TEXT DEFAULT 'game',
                plan_a_url TEXT,
                plan_b_url TEXT,
                plan_choice TEXT,
                FOREIGN KEY (author) REFERENCES users(username)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_posts_timestamp ON community_posts(timestamp DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_posts_author ON community_posts(author)")
        try:
            cur.execute("ALTER TABLE community_posts ADD COLUMN source TEXT DEFAULT 'game'")
        except sqlite3.OperationalError:
            pass
        for col in ("plan_a_url", "plan_b_url", "plan_choice"):
            try:
                cur.execute(f"ALTER TABLE community_posts ADD COLUMN {col} TEXT")
            except sqlite3.OperationalError:
                pass

        # Post likes table (many-to-many)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS post_likes (
                post_id TEXT NOT NULL REFERENCES community_posts(id) ON DELETE CASCADE,
                username TEXT NOT NULL REFERENCES users(username),
                PRIMARY KEY (post_id, username),
                FOREIGN KEY (post_id) REFERENCES community_posts(id) ON DELETE CASCADE,
                FOREIGN KEY (username) REFERENCES users(username)
            )
        """)

        # Projects table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL REFERENCES users(username),
                point_id TEXT,
                point_lat TEXT,
                point_lon TEXT,
                panorama_url TEXT,
                prompt TEXT NOT NULL,
                design_summary TEXT,
                task_id TEXT NOT NULL,
                status TEXT NOT NULL,
                result_url TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (username) REFERENCES users(username)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_projects_username ON projects(username, created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_projects_status ON projects(status)")

        # Surveys table
        cur.execute("""
            CREATE TABLE IF NOT EXISTS surveys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL REFERENCES users(username),
                age TEXT,
                is_alumni TEXT,
                is_student TEXT,
                school_name TEXT,
                rating INTEGER,
                suggestion_game TEXT,
                suggestion_campus TEXT,
                submitted_at TEXT NOT NULL,
                FOREIGN KEY (username) REFERENCES users(username)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_surveys_username ON surveys(username)")


def migrate_from_json():
    """Migrate existing JSON data to SQLite."""
    import json

    data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")

    # Migrate users
    users_file = os.path.join(data_dir, "users.json")
    if os.path.exists(users_file):
        with open(users_file, 'r', encoding='utf-8') as f:
            users = json.load(f)
        with get_db_cursor() as cur:
            for username, data in users.items():
                try:
                    raw_pw = data.get('password', '')
                    # Detect password format
                    if raw_pw.startswith(('$2b$', '$2a$', '$2y$')):
                        # Already bcrypt
                        password_hash = raw_pw
                    elif len(raw_pw) == 64 and all(c in '0123456789abcdef' for c in raw_pw):
                        # Legacy SHA-256 hex hash — keep as-is, verify_user_password handles it
                        password_hash = raw_pw
                    elif raw_pw:
                        # Plaintext password — hash with bcrypt now
                        password_hash = bcrypt.hashpw(raw_pw.encode(), bcrypt.gensalt()).decode()
                        print(f"[INFO] Re-hashed plaintext password for user: {username}")
                    else:
                        # Empty password — locked account
                        password_hash = bcrypt.hashpw(os.urandom(32).hex().encode(), bcrypt.gensalt()).decode()
                        print(f"[WARN] Empty password for user {username}, account locked")
                    cur.execute("""
                        INSERT OR IGNORE INTO users (username, password_hash, created_at, admin, survey_completed)
                        VALUES (?, ?, ?, ?, ?)
                    """, (username, password_hash, data.get('created_at', time.time()),
                          int(data.get('admin', False)), int(data.get('survey_completed', False))))
                except Exception as e:
                    print(f"[WARN] Failed to migrate user {username}: {e}")
        print(f"[INFO] Migrated {len(users)} users")

    # Migrate posts
    posts_file = os.path.join(data_dir, "community_posts.json")
    if os.path.exists(posts_file):
        with open(posts_file, 'r', encoding='utf-8') as f:
            posts = json.load(f)
        with get_db_cursor() as cur:
            for post in posts:
                try:
                    cur.execute("""
                        INSERT OR REPLACE INTO community_posts
                        (id, author, prompt, image_url, original_pano, point_id, selections, timestamp, likes)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (post.get('id'), post.get('author'), post.get('prompt'),
                          post.get('image_url'), post.get('original_pano'), post.get('point_id'),
                          json.dumps(post.get('selections', {})), post.get('timestamp', time.time()),
                          post.get('likes', 0)))
                    # Migrate likes
                    for liker in post.get('liked_by', []):
                        cur.execute("""
                            INSERT OR IGNORE INTO post_likes (post_id, username)
                            VALUES (?, ?)
                        """, (post.get('id'), liker))
                except Exception as e:
                    print(f"[WARN] Failed to migrate post {post.get('id')}: {e}")
        print(f"[INFO] Migrated {len(posts)} posts")

    # Migrate projects
    projects_file = os.path.join(data_dir, "projects.json")
    if os.path.exists(projects_file):
        with open(projects_file, 'r', encoding='utf-8') as f:
            projects = json.load(f)
        with get_db_cursor() as cur:
            for proj in projects:
                try:
                    cur.execute("""
                        INSERT OR REPLACE INTO projects
                        (id, username, point_id, point_lat, point_lon, panorama_url, prompt,
                         design_summary, task_id, status, result_url, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (proj.get('id'), proj.get('username'), proj.get('point_id'),
                          proj.get('point_lat'), proj.get('point_lon'), proj.get('panorama_url'),
                          proj.get('prompt'), proj.get('design_summary'), proj.get('task_id'),
                          proj.get('status'), proj.get('result_url'), proj.get('created_at')))
                except Exception as e:
                    print(f"[WARN] Failed to migrate project {proj.get('id')}: {e}")
        print(f"[INFO] Migrated {len(projects)} projects")

    # Migrate surveys
    surveys_file = os.path.join(data_dir, "surveys.json")
    if os.path.exists(surveys_file):
        with open(surveys_file, 'r', encoding='utf-8') as f:
            surveys = json.load(f)
        with get_db_cursor() as cur:
            for survey in surveys:
                try:
                    cur.execute("""
                        INSERT INTO surveys
                        (username, age, is_alumni, is_student, school_name, rating,
                         suggestion_game, suggestion_campus, submitted_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (survey.get('username'), survey.get('age'), survey.get('is_alumni'),
                          survey.get('is_student'), survey.get('school_name'), survey.get('rating'),
                          survey.get('suggestion_game'), survey.get('suggestion_campus'),
                          survey.get('submitted_at')))
                except Exception as e:
                    print(f"[WARN] Failed to migrate survey: {e}")
        print(f"[INFO] Migrated {len(surveys)} surveys")


# User operations
def create_user(username: str, password_hash: str) -> bool:
    with get_db_cursor() as cur:
        try:
            cur.execute("""
                INSERT INTO users (username, password_hash, created_at)
                VALUES (?, ?, ?)
            """, (username, password_hash, time.time()))
            return True
        except sqlite3.IntegrityError:
            return False


def get_user(username: str):
    with get_db_cursor() as cur:
        cur.execute("SELECT * FROM users WHERE username = ?", (username,))
        row = cur.fetchone()
        return dict(row) if row else None


def verify_user_password(username: str, password: str) -> bool:
    user = get_user(username)
    if not user:
        return False
    stored = user['password_hash']
    try:
        # Modern bcrypt hash
        if stored.startswith(('$2b$', '$2a$', '$2y$')):
            return bcrypt.checkpw(password.encode(), stored.encode())
        # Legacy SHA-256 hex hash (64 hex chars) — used by old system
        if len(stored) == 64 and all(c in '0123456789abcdef' for c in stored):
            import hashlib
            if hashlib.sha256(password.encode()).hexdigest() == stored:
                # Upgrade to bcrypt transparently on successful login
                new_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
                with get_db_cursor() as cur:
                    cur.execute(
                        "UPDATE users SET password_hash = ? WHERE username = ?",
                        (new_hash, username)
                    )
                return True
        return False
    except Exception:
        return False


def set_user_survey_completed(username: str):
    with get_db_cursor() as cur:
        cur.execute("UPDATE users SET survey_completed = 1 WHERE username = ?", (username,))


# Post operations
def create_post(post_data: dict) -> dict:
    post_id = post_data.get('id', str(uuid.uuid4()))
    source = post_data.get('source', 'game')
    with get_db_cursor() as cur:
        cur.execute("""
            INSERT INTO community_posts
            (id, author, prompt, image_url, original_pano, point_id, selections, timestamp, likes, source, plan_a_url, plan_b_url, plan_choice)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (post_id, post_data['author'], post_data['prompt'], post_data.get('image_url'),
              post_data.get('original_pano'), post_data.get('point_id'),
              json.dumps(post_data.get('selections', {})), post_data.get('timestamp', time.time()),
              0, source, post_data.get('plan_a_url'), post_data.get('plan_b_url'), post_data.get('plan_choice')))
    post_data['id'] = post_id
    post_data['likes'] = 0
    post_data['source'] = source
    return post_data


RESEARCHER_SOURCES = ('researcher', 'researcher_agent')


def get_posts(page: int = 1, per_page: int = 12, source: str = None,
              community_only: bool = False) -> dict:
    offset = (page - 1) * per_page
    with get_db_cursor() as cur:
        if source:
            cur.execute("SELECT COUNT(*) as total FROM community_posts WHERE source = ?", (source,))
            total = cur.fetchone()['total']
            cur.execute("""
                SELECT id, author, prompt, image_url, original_pano, point_id,
                       selections, timestamp, likes, source
                FROM community_posts
                WHERE source = ?
                ORDER BY timestamp DESC
                LIMIT ? OFFSET ?
            """, (source, per_page, offset))
        elif community_only:
            placeholders = ','.join('?' * len(RESEARCHER_SOURCES))
            where = f"source NOT IN ({placeholders}) OR source IS NULL"
            cur.execute(
                f"SELECT COUNT(*) as total FROM community_posts WHERE {where}",
                RESEARCHER_SOURCES,
            )
            total = cur.fetchone()['total']
            cur.execute(f"""
                SELECT id, author, prompt, image_url, original_pano, point_id,
                       selections, timestamp, likes, source
                FROM community_posts
                WHERE {where}
                ORDER BY timestamp DESC
                LIMIT ? OFFSET ?
            """, (*RESEARCHER_SOURCES, per_page, offset))
        else:
            cur.execute("SELECT COUNT(*) as total FROM community_posts")
            total = cur.fetchone()['total']
            cur.execute("""
                SELECT id, author, prompt, image_url, original_pano, point_id,
                       selections, timestamp, likes, source
                FROM community_posts
                ORDER BY timestamp DESC
                LIMIT ? OFFSET ?
            """, (per_page, offset))
        rows = cur.fetchall()

        items = []
        for row in rows:
            item = dict(row)
            item['selections'] = json.loads(item['selections']) if item['selections'] else {}
            items.append(item)

        return {
            'items': items,
            'total': total,
            'page': page,
            'per_page': per_page,
            'total_pages': max(1, -(-total // per_page))
        }


def get_researcher_posts(page: int = 1, per_page: int = 12) -> dict:
    """Get researcher-collection posts (direct + agent entry)."""
    offset = (page - 1) * per_page
    placeholders = ','.join('?' * len(RESEARCHER_SOURCES))
    where = f"source IN ({placeholders})"
    with get_db_cursor() as cur:
        cur.execute(
            f"SELECT COUNT(*) as total FROM community_posts WHERE {where}",
            RESEARCHER_SOURCES,
        )
        total = cur.fetchone()['total']
        cur.execute(f"""
            SELECT id, author, prompt, image_url, original_pano, point_id,
                   selections, timestamp, likes, source, plan_a_url, plan_b_url, plan_choice
            FROM community_posts
            WHERE {where}
            ORDER BY timestamp DESC
            LIMIT ? OFFSET ?
        """, (*RESEARCHER_SOURCES, per_page, offset))
        rows = cur.fetchall()

        items = []
        for row in rows:
            item = dict(row)
            item['selections'] = json.loads(item['selections']) if item['selections'] else {}
            items.append(item)

        return {
            'items': items,
            'total': total,
            'page': page,
            'per_page': per_page,
            'total_pages': max(1, -(-total // per_page))
        }


def get_post(post_id: str):
    with get_db_cursor() as cur:
        cur.execute("SELECT * FROM community_posts WHERE id = ?", (post_id,))
        row = cur.fetchone()
        if row:
            post = dict(row)
            post['selections'] = json.loads(post['selections']) if post['selections'] else {}
            return post
        return None


def update_post(post_id: str, author: str, updates: dict):
    """Update post fields. Only allows whitelisted fields for security."""
    with get_db_cursor() as cur:
        fields = []
        values = []
        # Use whitelist to prevent SQL injection via field names
        for key, value in updates.items():
            if key in ALLOWED_POST_UPDATE_FIELDS:
                fields.append(f"{key} = ?")
                values.append(value)
        if fields:
            values.extend([post_id, author])
            cur.execute(f"""
                UPDATE community_posts
                SET {', '.join(fields)}
                WHERE id = ? AND author = ?
            """, values)


def like_post(post_id: str, username: str) -> int:
    """Like a post atomically. Returns new like count."""
    with get_db_cursor() as cur:
        # Use INSERT OR IGNORE to prevent duplicate likes atomically
        cur.execute("INSERT OR IGNORE INTO post_likes (post_id, username) VALUES (?, ?)", (post_id, username))
        if cur.rowcount > 0:
            # Only increment if this was a new like
            cur.execute("UPDATE community_posts SET likes = likes + 1 WHERE id = ?", (post_id,))
        # Get current like count (whether new or existing)
        cur.execute("SELECT likes FROM community_posts WHERE id = ?", (post_id,))
        return cur.fetchone()['likes']


def unlike_post(post_id: str, username: str) -> int:
    """Unlike a post atomically. Returns new like count."""
    with get_db_cursor() as cur:
        # Delete the like if exists
        cur.execute("DELETE FROM post_likes WHERE post_id = ? AND username = ?", (post_id, username))
        # Recalculate like count from post_likes table (more accurate than decrement)
        cur.execute("""
            UPDATE community_posts
            SET likes = (SELECT COALESCE(COUNT(*), 0) FROM post_likes WHERE post_id = ?)
            WHERE id = ?
        """, (post_id, post_id))
        cur.execute("SELECT likes FROM community_posts WHERE id = ?", (post_id,))
        return cur.fetchone()['likes']


def user_liked_post(post_id: str, username: str) -> bool:
    with get_db_cursor() as cur:
        cur.execute("SELECT 1 FROM post_likes WHERE post_id = ? AND username = ?", (post_id, username))
        return cur.fetchone() is not None


def get_user_liked_posts(username: str) -> set:
    """Return set of post IDs liked by the given user."""
    with get_db_cursor() as cur:
        cur.execute("SELECT post_id FROM post_likes WHERE username = ?", (username,))
        return {row['post_id'] for row in cur.fetchall()}


def delete_post(post_id: str):
    with get_db_cursor() as cur:
        cur.execute("DELETE FROM community_posts WHERE id = ?", (post_id,))


def get_user_posts(username: str) -> list:
    with get_db_cursor() as cur:
        cur.execute("""
            SELECT id, author, prompt, image_url, original_pano, point_id,
                   selections, timestamp, likes
            FROM community_posts
            WHERE author = ?
            ORDER BY timestamp DESC
        """, (username,))
        rows = cur.fetchall()
        posts = []
        for row in rows:
            post = dict(row)
            post['selections'] = json.loads(post['selections']) if post['selections'] else {}
            posts.append(post)
        return posts


def get_posts_by_panorama(panorama_url: str) -> list:
    with get_db_cursor() as cur:
        cur.execute("""
            SELECT id, author, prompt, image_url, original_pano, point_id,
                   selections, timestamp, likes
            FROM community_posts
            WHERE original_pano = ?
            ORDER BY timestamp DESC
        """, (panorama_url,))
        rows = cur.fetchall()
        posts = []
        for row in rows:
            post = dict(row)
            post['selections'] = json.loads(post['selections']) if post['selections'] else {}
            posts.append(post)
        return posts


# Project operations
def create_project(project_data: dict) -> dict:
    project_id = project_data.get('id', uuid.uuid4().hex[:12])
    with get_db_cursor() as cur:
        cur.execute("""
            INSERT INTO projects
            (id, username, point_id, point_lat, point_lon, panorama_url, prompt,
             design_summary, task_id, status, result_url, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (project_id, project_data['username'], project_data.get('point_id'),
              project_data.get('point_lat'), project_data.get('point_lon'),
              project_data.get('panorama_url'), project_data['prompt'],
              project_data.get('design_summary'), project_data['task_id'],
              project_data['status'], project_data.get('result_url'),
              project_data.get('created_at', datetime.now().isoformat())))
    project_data['id'] = project_id
    return project_data


def get_user_projects(username: str, page: int = 1, per_page: int = 8) -> dict:
    offset = (page - 1) * per_page
    with get_db_cursor() as cur:
        cur.execute("SELECT COUNT(*) as total FROM projects WHERE username = ?", (username,))
        total = cur.fetchone()['total']

        cur.execute("""
            SELECT * FROM projects
            WHERE username = ?
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
        """, (username, per_page, offset))
        rows = cur.fetchall()

        return {
            'items': [dict(row) for row in rows],
            'total': total,
            'page': page,
            'per_page': per_page,
            'total_pages': max(1, -(-total // per_page))
        }


def get_project(project_id: str, username: str):
    with get_db_cursor() as cur:
        cur.execute("SELECT * FROM projects WHERE id = ? AND username = ?", (project_id, username))
        row = cur.fetchone()
        return dict(row) if row else None


def update_project_status(project_id: str, username: str, status: str, result_url: str = None):
    with get_db_cursor() as cur:
        if result_url:
            cur.execute("""
                UPDATE projects
                SET status = ?, result_url = ?
                WHERE id = ? AND username = ?
            """, (status, result_url, project_id, username))
        else:
            cur.execute("""
                UPDATE projects
                SET status = ?
                WHERE id = ? AND username = ?
            """, (status, project_id, username))


def delete_project(project_id: str, username: str):
    with get_db_cursor() as cur:
        cur.execute("DELETE FROM projects WHERE id = ? AND username = ?", (project_id, username))


# Survey operations
def create_survey(survey_data: dict):
    with get_db_cursor() as cur:
        cur.execute("""
            INSERT INTO surveys
            (username, age, is_alumni, is_student, school_name, rating,
             suggestion_game, suggestion_campus, submitted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (survey_data['username'], survey_data.get('age'), survey_data.get('is_alumni'),
              survey_data.get('is_student'), survey_data.get('school_name'), survey_data.get('rating'),
              survey_data.get('suggestion_game'), survey_data.get('suggestion_campus'),
              survey_data.get('submitted_at', datetime.now().isoformat())))


def user_survey_completed(username: str) -> bool:
    with get_db_cursor() as cur:
        cur.execute("SELECT survey_completed FROM users WHERE username = ?", (username,))
        row = cur.fetchone()
        return row['survey_completed'] == 1 if row else False


# Admin operations
def get_all_users() -> list:
    with get_db_cursor() as cur:
        cur.execute("SELECT username, created_at, admin, survey_completed, researcher FROM users ORDER BY created_at DESC")
        return [dict(row) for row in cur.fetchall()]


def set_user_researcher(username: str, researcher: bool):
    with get_db_cursor() as cur:
        cur.execute("UPDATE users SET researcher = ? WHERE username = ?", (1 if researcher else 0, username))


# Close connection (for cleanup)
def close_db():
    if hasattr(_local, 'conn') and _local.conn:
        _local.conn.close()
        _local.conn = None
