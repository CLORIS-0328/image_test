import os
import uuid
import base64
import json
import re
import hashlib
import time
import datetime
import secrets
from io import BytesIO
from functools import wraps
import threading
import sqlite3

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from flask import Flask, request, jsonify, render_template, send_from_directory, session, redirect, url_for
import requests
import bcrypt
from PIL import Image

from config import (
    API_KEY, IMAGE_GPT_URL, NANO_IMAGE_URL, QUERY_URL, TMPFILES_UPLOAD_URL,
    UPLOAD_FOLDER, RESULTS_FOLDER, CONVERT_FOLDER, PANORAMA_FOLDER,
    MAX_CONTENT_LENGTH, VALID_SIZES, NANO_RESOLUTIONS, NANO_ASPECT_RATIOS,
    PANORAMA_IMAGES_DIR, COORDINATES_CSV,
    LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, JPEG_QUALITY
)

# New modules for concurrent safety
from database import (
    init_db, migrate_from_json, get_posts, verify_user_password,
    get_user, user_survey_completed, create_survey, create_post,
    create_project, get_project, update_post, delete_post,
    create_user, set_user_survey_completed,
    get_post, like_post, unlike_post, user_liked_post,
    get_user_posts, get_posts_by_panorama, get_user_liked_posts,
    get_user_projects, update_project_status, delete_project,
    get_researcher_posts, get_all_users, set_user_researcher,
)
from rate_limit import check_rate_limit
from async_tasks import submit_llm_task, get_task_result, cleanup_old_tasks
from carbon_eval import build_comparison_messages, parse_carbon_response
from database import DB_PATH

app = Flask(__name__)

# ── Data Directory & Database Initialization ────────────────────
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)

# Initialize SQLite database on startup
init_db()
# Optionally migrate existing JSON data to SQLite (comment out after first run)
# migrate_from_json()

_secret = os.environ.get("FLASK_SECRET_KEY")
if not _secret:
    _secret_file = os.path.join(DATA_DIR, ".secret_key")
    if os.path.exists(_secret_file):
        with open(_secret_file) as f:
            _secret = f.read().strip()
    else:
        # Use cryptographically secure random bytes for session secret
        _secret = secrets.token_hex(32)  # 64 hex characters, 256 bits
        with open(_secret_file, "w") as f:
            f.write(_secret)
        # Restrict permissions on Unix (ignored on Windows)
        try:
            os.chmod(_secret_file, 0o600)
        except Exception:
            pass
app.secret_key = _secret
app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH


@app.after_request
def add_cache_headers(response):
    ct = response.content_type or ""
    if ct.startswith("image/"):
        response.cache_control.max_age = 604800
        response.cache_control.public = True
    elif ct == "application/json":
        response.cache_control.no_cache = True
    return response


def _hash_pw(password):
    """Hash password using bcrypt (CPU intensive, call outside critical sections)."""
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


# Image magic bytes for validation
IMAGE_MAGIC_BYTES = {
    b'\x89PNG\r\n\x1a\n': 'png',
    b'\xff\xd8\xff\xe0': 'jpg',  # JPEG with JFIF
    b'\xff\xd8\xff\xe1': 'jpg',  # JPEG with Exif
    b'\x47\x49\x46\x38\x37\x61': 'gif',  # GIF87a
    b'\x47\x49\x46\x38\x39\x61': 'gif',  # GIF89a
    b'\x52\x49\x46\x46': 'webp',  # WebP starts with RIFF....WEBP
    b'\x42\x4d': 'bmp',  # BMP
}


def validate_image_file(file_storage):
    """
    Validate uploaded file is actually an image by checking magic bytes.
    Returns (is_valid, detected_format) tuple.
    """
    try:
        # Save current position
        current_pos = file_storage.tell()
        file_storage.seek(0)

        # Read first 16 bytes for magic byte detection
        header = file_storage.read(16)
        if not header or len(header) < 4:
            file_storage.seek(current_pos)
            return False, None

        # Check against known magic bytes
        for magic, fmt in IMAGE_MAGIC_BYTES.items():
            if header[:len(magic)] == magic:
                # Special check for WebP which needs verification
                if fmt == 'webp':
                    if len(header) >= 12 and b'WEBP' in header[8:12]:
                        file_storage.seek(current_pos)
                        return True, 'webp'
                    file_storage.seek(current_pos)
                    return False, None
                else:
                    file_storage.seek(current_pos)
                    return True, fmt

        file_storage.seek(current_pos)
        return False, None
    except Exception:
        return False, None


def _require_auth(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("username"):
            return jsonify({"error": "请先登录"}), 401
        return f(*args, **kwargs)
    return wrapper


PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

# Define allowed base directories for user-provided paths
ALLOWED_DIRS = {
    'uploads': UPLOAD_FOLDER,
    'converted': CONVERT_FOLDER,
    'panorama': PANORAMA_FOLDER,
    'static': os.path.join(PROJECT_ROOT, 'static'),
    'panorama_images': PANORAMA_IMAGES_DIR,
}

def _safe_path(user_path, allowed_dir_key=None):
    """
    Resolve user-provided path and ensure it stays within allowed directories.

    Args:
        user_path: User-provided path (can be absolute or relative)
        allowed_dir_key: Optional key from ALLOWED_DIRS to restrict to specific directory

    Returns:
        Safe absolute path or None if validation fails
    """
    if not user_path:
        return None

    # Reject obvious path traversal attempts
    if ".." in user_path or user_path.startswith("~"):
        return None

    # Normalize the path
    user_path = user_path.lstrip("/")
    resolved = os.path.realpath(os.path.join(PROJECT_ROOT, user_path))

    # If specific directory requested, restrict to that directory
    if allowed_dir_key:
        if allowed_dir_key not in ALLOWED_DIRS:
            return None
        allowed_base = os.path.realpath(ALLOWED_DIRS[allowed_dir_key])
        if not resolved.startswith(allowed_base):
            return None
    else:
        # Check against all allowed directories
        allowed_real = {os.path.realpath(d) for d in ALLOWED_DIRS.values()}
        if not any(resolved.startswith(base) for base in allowed_real):
            return None

    # Additional check: ensure we're not escaping PROJECT_ROOT
    if not resolved.startswith(os.path.realpath(PROJECT_ROOT)):
        return None

    return resolved

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(RESULTS_FOLDER, exist_ok=True)
os.makedirs(CONVERT_FOLDER, exist_ok=True)
os.makedirs(PANORAMA_FOLDER, exist_ok=True)
os.makedirs(os.path.join(os.path.dirname(__file__), "templates"), exist_ok=True)

MIME_MAP = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}


def _upload_to_hosting(image_data, filename):
    """Upload image to public hosting, return download URL.
    Uses litterbox.catbox.moe (1h TTL) as primary; tmpfiles.org as fallback.
    """
    ext = os.path.splitext(filename)[1].lower() if filename else ".jpg"
    content_type = MIME_MAP.get(ext, "image/jpeg")
    fname = filename or f"image{ext}"

    # Primary: litterbox.catbox.moe (reliable, 1h TTL, accessible from China)
    try:
        resp = requests.post(
            "https://litterbox.catbox.moe/resources/internals/api.php",
            data={"reqtype": "fileupload", "time": "1h"},
            files={"fileToUpload": (fname, image_data, content_type)},
            timeout=30
        )
        resp.raise_for_status()
        url = resp.text.strip()
        if url.startswith("https://"):
            print(f"[INFO] Image uploaded to catbox: {url}")
            return url
    except Exception as e:
        print(f"[WARN] catbox upload failed: {e}, falling back to tmpfiles.org")

    # Fallback: tmpfiles.org
    resp = requests.post(TMPFILES_UPLOAD_URL,
                         files={"file": (fname, image_data, content_type)},
                         timeout=30)
    resp.raise_for_status()
    result = resp.json()
    if result.get("status") != "success":
        raise Exception("图床上传失败: " + str(result))
    raw_url = result["data"]["url"]
    dl_url = raw_url.replace("http://tmpfiles.org/", "https://tmpfiles.org/dl/")
    print(f"[INFO] Image uploaded to tmpfiles: {dl_url}")
    return dl_url


def _submit_task(prompt, size, image_urls=None):
    payload = {"prompt": prompt}
    if size and size != "auto":
        payload["size"] = size
    if image_urls:
        payload["urls"] = image_urls

    resp = requests.post(IMAGE_GPT_URL,
                         headers={"Authorization": API_KEY, "Content-Type": "application/json"},
                         json=payload, timeout=30)
    return resp.json()


def _convert_to_jpg(image_url):
    """Download image from URL and convert to JPG. Returns local JPG URL."""
    try:
        resp = requests.get(image_url, timeout=30)
        resp.raise_for_status()
        img = Image.open(BytesIO(resp.content))
        fmt = img.format or ""

        filename = f"{uuid.uuid4().hex}.jpg"
        filepath = os.path.join(CONVERT_FOLDER, filename)

        if fmt == "JPEG":
            with open(filepath, "wb") as f:
                f.write(resp.content)
            return f"/static/converted/{filename}"

        if img.mode in ("RGBA", "P"):
            background = Image.new("RGB", img.size, (255, 255, 255))
            if img.mode == "P":
                img = img.convert("RGBA")
            background.paste(img, mask=img.split()[-1] if img.mode == "RGBA" else None)
            img = background
        elif img.mode != "RGB":
            img = img.convert("RGB")

        img.save(filepath, "JPEG", quality=JPEG_QUALITY)
        return f"/static/converted/{filename}"
    except Exception as e:
        print(f"[WARN] _convert_to_jpg failed for {image_url}: {e}")
        return None


def _query_result(task_id):
    resp = requests.get(QUERY_URL, headers={"Authorization": API_KEY},
                        params={"id": task_id}, timeout=30)
    return resp.json()


# WebP cache dirs
WEBP_CACHE_DIR = os.path.join(os.path.dirname(__file__), "static", "webp_cache")
THUMB_DIR = os.path.join(os.path.dirname(__file__), "static", "thumbs")
os.makedirs(WEBP_CACHE_DIR, exist_ok=True)
os.makedirs(THUMB_DIR, exist_ok=True)


def _serve_with_webp(original_dir, filename):
    """Serve image, auto-converting to WebP if browser supports it."""
    accept = request.headers.get("Accept", "")
    if "image/webp" in accept:
        original_full = os.path.join(original_dir, filename)
        h = hashlib.md5(original_full.encode()).hexdigest()
        webp_path = os.path.join(WEBP_CACHE_DIR, f"{h}.webp")

        if os.path.exists(webp_path):
            return send_from_directory(WEBP_CACHE_DIR, f"{h}.webp", mimetype="image/webp")

        if os.path.exists(original_full):
            try:
                img = Image.open(original_full)
                if img.mode in ("RGBA", "P"):
                    img = img.convert("RGBA")
                elif img.mode != "RGB":
                    img = img.convert("RGB")
                img.save(webp_path, "WebP", quality=85, method=4)
                return send_from_directory(WEBP_CACHE_DIR, f"{h}.webp", mimetype="image/webp")
            except Exception:
                pass

    return send_from_directory(original_dir, filename)


@app.route("/thumb/<path:subpath>")
def serve_thumbnail(subpath):
    """Serve a small WebP thumbnail for gallery views."""
    # Validate subpath doesn't contain path traversal attempts
    if ".." in subpath or subpath.startswith("~"):
        return jsonify({"error": "invalid path"}), 400

    thumb_filename = f"thumb_{hashlib.md5(subpath.encode()).hexdigest()}.webp"
    thumb_path = os.path.join(THUMB_DIR, thumb_filename)

    if os.path.exists(thumb_path):
        return send_from_directory(THUMB_DIR, thumb_filename, mimetype="image/webp")

    # Determine source directory based on path prefix
    if subpath.startswith("panorama_images/"):
        source_dir = PANORAMA_IMAGES_DIR
        source_file = subpath[len("panorama_images/"):]
    elif subpath.startswith("static/"):
        source_dir = os.path.join(os.path.dirname(__file__), "static")
        source_file = subpath[len("static/"):]
    else:
        # Default to static directory with validation
        source_dir = os.path.join(os.path.dirname(__file__), "static")
        # Ensure subpath doesn't escape static directory
        source_file = subpath.replace("..", "").replace("~", "")
        if "/" in source_file:
            # Only allow one level of subdirectories
            parts = source_file.split("/")
            if len(parts) > 2:
                return jsonify({"error": "invalid path"}), 400

    # Validate final path is within allowed directory
    source_path = os.path.realpath(os.path.join(source_dir, source_file))
    allowed_dir = os.path.realpath(source_dir)
    if not source_path.startswith(allowed_dir):
        return jsonify({"error": "access denied"}), 403

    if not os.path.exists(source_path):
        return jsonify({"error": "not found"}), 404

    try:
        img = Image.open(source_path)
        w, h = img.size
        target_w = 520
        if w > target_w:
            ratio = target_w / w
            img = img.resize((target_w, int(h * ratio)), Image.LANCZOS)
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.save(thumb_path, "WebP", quality=75, method=4)
        return send_from_directory(THUMB_DIR, thumb_filename, mimetype="image/webp")
    except Exception:
        return send_from_directory(source_dir, source_file)


@app.route("/")
def index():
    return render_template("sigs.html")


@app.route("/generate")
def generate_page():
    return render_template("index.html")


@app.route("/api/upload", methods=["POST"])
def upload_image():
    # Rate limit file uploads (prevent abuse)
    ip = request.headers.get("X-Real-IP", request.remote_addr)
    is_limited, remaining, reset_time = check_rate_limit(f"upload:{ip}", max_hits=20, window=60)
    if is_limited:
        return jsonify({"error": "上传过于频繁，请稍后再试", "retry_after": reset_time}), 429

    if "file" not in request.files:
        return jsonify({"error": "未选择文件"}), 400
    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "未选择文件"}), 400

    # Validate file extension
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
        return jsonify({"error": f"不支持的文件格式: {ext}"}), 400

    # Validate actual file content (magic bytes)
    is_valid, detected_format = validate_image_file(file)
    if not is_valid:
        return jsonify({"error": "文件内容不是有效的图片格式"}), 400
    if detected_format and detected_format != ext.replace(".", "").replace("jpeg", "jpg"):
        # File extension doesn't match actual content
        return jsonify({"error": f"文件扩展名 {ext} 与实际内容 {detected_format} 不匹配"}), 400

    filename = f"{uuid.uuid4().hex}{ext}"
    filepath = os.path.join(UPLOAD_FOLDER, filename)
    file.save(filepath)

    # Auto-convert large PNGs to JPEG
    if ext == ".png" and os.path.getsize(filepath) > 5 * 1024 * 1024:
        try:
            img = Image.open(filepath)
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")
            new_filename = f"{uuid.uuid4().hex}.jpg"
            new_filepath = os.path.join(UPLOAD_FOLDER, new_filename)
            img.save(new_filepath, "JPEG", quality=JPEG_QUALITY)
            os.remove(filepath)
            filename = new_filename
            filepath = new_filepath
            ext = ".jpg"
        except Exception:
            pass

    # convert to base64 data URL
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()
    mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}
    data_url = f"data:{mime_map.get(ext, 'image/jpeg')};base64,{b64}"

    return jsonify({"filename": filename, "data_url": data_url})


@app.route("/api/generate", methods=["POST"])
def generate_image():
    # Rate limit image generation (expensive API call)
    ip = request.headers.get("X-Real-IP", request.remote_addr)
    is_limited, remaining, reset_time = check_rate_limit(f"generate:{ip}", max_hits=10, window=60)
    if is_limited:
        return jsonify({"error": "生成请求过于频繁，请稍后再试", "retry_after": reset_time}), 429

    if not API_KEY:
        return jsonify({"error": "未配置 API KEY，请设置 SUCHUANG_API_KEY 环境变量"}), 500

    prompt = request.form.get("prompt", "").strip()
    size = request.form.get("size", "auto")

    if not prompt:
        return jsonify({"error": "请输入提示词"}), 400
    if size not in VALID_SIZES:
        return jsonify({"error": f"不支持的尺寸: {size}"}), 400

    image_urls = None
    image_file = request.files.get("file")
    if plan_role in ("plan_a", "plan_b"):
        image_urls = None
    elif image_file and image_file.filename:
        image_data = image_file.read()
        try:
            public_url = _upload_to_hosting(image_data, image_file.filename)
            image_urls = [public_url]
        except requests.RequestException as e:
            return jsonify({"error": f"图床上传失败: {str(e)}"}), 500

    if panorama_url and not image_urls:
        return jsonify({"error": "当前全景图未能作为参考图上传，请重新选择地图点后再生成"}), 400

    try:
        result = _submit_task(prompt, size, image_urls)
    except requests.RequestException as e:
        return jsonify({"error": f"API请求失败: {str(e)}"}), 500

    if result.get("code") != 200:
        return jsonify({"error": result.get("msg", "提交任务失败")}), 500

    task_id = result["data"]["id"]

    return jsonify({"task_id": task_id, "message": "任务已提交"})


@app.route("/api/result/<task_id>", methods=["GET"])
def get_result(task_id):
    if not API_KEY:
        return jsonify({"error": "未配置 API KEY"}), 500

    try:
        result = _query_result(task_id)
    except requests.RequestException as e:
        return jsonify({"error": f"查询请求失败: {str(e)}"}), 500

    code = result.get("code")
    data = result.get("data", {})

    if code != 200:
        return jsonify({"status": "error", "error": result.get("msg", "查询失败")}), 500

    status = data.get("status", -1)
    result_list = data.get("result", [])
    message = data.get("message", "")

    if status == 2 and result_list:
        png_url = result_list[0]
        jpg_url = _convert_to_jpg(png_url)
        return jsonify({
            "status": "success",
            "image_url": jpg_url or png_url,
            "original_url": png_url,
            "all_results": result_list,
            "raw_data": data
        })

    if status == 3:
        return jsonify({"status": "failed", "message": message or "生成失败"})

    return jsonify({"status": "processing", "message": message or "任务处理中..."})


@app.route("/static/<path:subpath>")
def serve_static(subpath):
    static_dir = os.path.join(os.path.dirname(__file__), "static")
    ext = os.path.splitext(subpath)[1].lower()
    if ext in ('.jpg', '.jpeg', '.png'):
        return _serve_with_webp(static_dir, subpath)
    return send_from_directory(static_dir, subpath)


@app.route("/assets/<path:subpath>")
def serve_assets(subpath):
    assets_dir = os.path.join(os.path.dirname(__file__), "assets")
    return send_from_directory(assets_dir, subpath)


@app.route("/convert")
def convert_page():
    return render_template("convert.html")


@app.route("/carbon-test")
def carbon_test_page():
    return render_template("carbon_test.html")


@app.route("/api/convert", methods=["POST"])
def convert_image():
    # Rate limit image conversion (CPU intensive)
    ip = request.headers.get("X-Real-IP", request.remote_addr)
    is_limited, remaining, reset_time = check_rate_limit(f"convert:{ip}", max_hits=15, window=60)
    if is_limited:
        return jsonify({"error": "转换请求过于频繁，请稍后再试", "retry_after": reset_time}), 429

    data = request.get_json() or {}
    image_url = data.get("url", "").strip()
    if not image_url:
        return jsonify({"error": "请提供图片URL"}), 400

    try:
        resp = requests.get(image_url, timeout=30)
        resp.raise_for_status()
    except requests.RequestException as e:
        return jsonify({"error": f"下载图片失败: {str(e)}"}), 500

    img_bytes = resp.content
    img = Image.open(BytesIO(img_bytes))
    original_format = img.format or ""

    if original_format == "JPEG":
        filename = f"{uuid.uuid4().hex}.jpg"
        filepath = os.path.join(CONVERT_FOLDER, filename)
        with open(filepath, "wb") as f:
            f.write(img_bytes)
        return jsonify({
            "converted": False,
            "original_format": "JPEG",
            "image_url": f"/static/converted/{filename}",
            "message": "原图已是JPG格式，无需转换"
        })

    if img.mode in ("RGBA", "P"):
        background = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "P":
            img = img.convert("RGBA")
        background.paste(img, mask=img.split()[-1] if img.mode == "RGBA" else None)
        img = background
    elif img.mode != "RGB":
        img = img.convert("RGB")

    filename = f"{uuid.uuid4().hex}.jpg"
    filepath = os.path.join(CONVERT_FOLDER, filename)
    img.save(filepath, "JPEG", quality=JPEG_QUALITY)
    file_size = os.path.getsize(filepath)

    return jsonify({
        "converted": True,
        "original_format": original_format,
        "image_url": f"/static/converted/{filename}",
        "file_size_kb": round(file_size / 1024, 1),
        "message": f"已从{original_format}转换为JPG"
    })


@app.route("/panorama")
def panorama_page():
    return render_template("panorama.html")


@app.route("/api/panorama/upload", methods=["POST"])
def upload_panorama():
    if "file" not in request.files:
        return jsonify({"error": "未选择文件"}), 400
    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "未选择文件"}), 400

    # Validate file extension
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        return jsonify({"error": f"不支持的文件格式: {ext}"}), 400

    # Validate actual file content (magic bytes)
    is_valid, detected_format = validate_image_file(file)
    if not is_valid:
        return jsonify({"error": "文件内容不是有效的图片格式"}), 400
    if detected_format and detected_format != ext.replace(".", "").replace("jpeg", "jpg"):
        return jsonify({"error": f"文件扩展名 {ext} 与实际内容 {detected_format} 不匹配"}), 400

    filename = f"{uuid.uuid4().hex}{ext}"
    filepath = os.path.join(PANORAMA_FOLDER, filename)
    file.save(filepath)

    return jsonify({"image_url": f"/static/panorama/{filename}", "filename": filename})


# ── NanoBanana2 4K module ─────────────────────────────────────
@app.route("/nano")
def nano_page():
    return render_template("nano.html")


@app.route("/api/nano/generate", methods=["POST"])
def nano_generate():
    # Rate limit 4K image generation (very expensive)
    ip = request.headers.get("X-Real-IP", request.remote_addr)
    is_limited, remaining, reset_time = check_rate_limit(f"nano:{ip}", max_hits=5, window=60)
    if is_limited:
        return jsonify({"error": "4K生成请求过于频繁，请稍后再试", "retry_after": reset_time}), 429

    if not API_KEY:
        return jsonify({"error": "未配置 API KEY"}), 500

    prompt = request.form.get("prompt", "").strip()
    resolution = request.form.get("resolution", "4K")
    aspect_ratio = request.form.get("aspect_ratio", "auto")

    if not prompt:
        return jsonify({"error": "请输入提示词"}), 400
    if resolution not in NANO_RESOLUTIONS:
        return jsonify({"error": f"不支持的分辨率: {resolution}"}), 400
    if aspect_ratio not in NANO_ASPECT_RATIOS:
        return jsonify({"error": f"不支持的比例: {aspect_ratio}"}), 400

    image_urls = None
    image_file = request.files.get("file")
    nano_file_url = request.form.get("nano_file_url", "").strip()
    if image_file and image_file.filename:
        image_data = image_file.read()
        try:
            public_url = _upload_to_hosting(image_data, image_file.filename)
            image_urls = [public_url]
        except requests.RequestException as e:
            return jsonify({"error": f"图床上传失败: {str(e)}"}), 500
    elif nano_file_url:
        local_path = _safe_path(nano_file_url)
        if local_path and os.path.exists(local_path):
            try:
                with open(local_path, "rb") as f:
                    image_data = f.read()
                public_url = _upload_to_hosting(image_data, os.path.basename(local_path))
                image_urls = [public_url]
            except requests.RequestException as e:
                return jsonify({"error": f"图床上传失败: {str(e)}"}), 500

    payload = {"prompt": prompt, "size": resolution, "aspectRatio": aspect_ratio}
    if image_urls:
        payload["urls"] = image_urls

    try:
        resp = requests.post(NANO_IMAGE_URL,
                             headers={"Authorization": API_KEY, "Content-Type": "application/json"},
                             json=payload, timeout=30)
        result = resp.json()
    except requests.RequestException as e:
        return jsonify({"error": f"API请求失败: {str(e)}"}), 500

    if result.get("code") != 200:
        return jsonify({"error": result.get("msg", "提交任务失败")}), 500

    return jsonify({"task_id": result["data"]["id"], "message": "任务已提交"})


@app.route("/api/nano/result/<task_id>", methods=["GET"])
def nano_result(task_id):
    if not API_KEY:
        return jsonify({"error": "未配置 API KEY"}), 500

    try:
        result = _query_result(task_id)
    except requests.RequestException as e:
        return jsonify({"error": f"查询失败: {str(e)}"}), 500

    code = result.get("code")
    data = result.get("data", {})

    if code != 200:
        return jsonify({"status": "error", "error": result.get("msg", "查询失败")}), 500

    status = data.get("status", -1)
    result_list = data.get("result", [])
    message = data.get("message", "")

    if status == 2 and result_list:
        raw_url = result_list[0]
        jpg_url = _convert_to_jpg(raw_url)
        return jsonify({
            "status": "success",
            "image_url": jpg_url or raw_url,
            "original_url": raw_url,
            "resolution": data.get("request", {}).get("size", "4K")
        })

    if status == 3:
        return jsonify({"status": "failed", "message": message or "生成失败"})

    return jsonify({"status": "processing", "message": message or "任务处理中..."})


# ── Campus Map module ─────────────────────────────────────────
@app.route("/map")
def map_page():
    return render_template("map.html")


@app.route("/api/map/points")
def map_points():
    points = []
    if not os.path.exists(COORDINATES_CSV):
        return jsonify({"error": "CSV file not found"}), 500
    try:
        with open(COORDINATES_CSV, "r", encoding="utf-8") as f:
            header = f.readline()
            for line in f:
                line = line.strip()
                if not line:
                    continue
                parts = line.split(",")
                if len(parts) < 4:
                    continue
                uuid_raw = parts[0].strip()
                lat = parts[1].strip()
                lon = parts[2].strip()
                if not lat or not lon:
                    continue
                # uuid format: SET_NUM → folder=panorama_images_SET, file=NUM.jpg
                if "_" not in uuid_raw:
                    continue
                set_id, num = uuid_raw.rsplit("_", 1)
                folder = f"panorama_images_{set_id}"
                filename = f"{num}.jpg"
                filepath = os.path.join(PANORAMA_IMAGES_DIR, folder, filename)
                if not os.path.exists(filepath):
                    continue
                points.append({
                    "id": uuid_raw,
                    "lat": float(lat),
                    "lon": float(lon),
                    "image_url": f"/panorama_images/{folder}/{filename}"
                })
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify(points)


PANORAMA_OPT_DIR = os.path.join(os.path.dirname(__file__), "panorama_optimized")


@app.route("/panorama_images/<path:subpath>")
def serve_panorama_images(subpath):
    # Serve optimized WebP for browser viewing, original only as fallback
    opt_path = os.path.splitext(subpath)[0] + ".webp"
    opt_full = os.path.join(PANORAMA_OPT_DIR, opt_path)
    if os.path.exists(opt_full):
        return send_from_directory(PANORAMA_OPT_DIR, opt_path, mimetype="image/webp")
    return send_from_directory(PANORAMA_IMAGES_DIR, subpath)


# ── LLM Agent Session Management (file-backed for multi-worker) ──
SESSIONS_DIR = os.path.join(DATA_DIR, "agent_sessions")
os.makedirs(SESSIONS_DIR, exist_ok=True)
SESSION_MAX_AGE = 2 * 60 * 60  # 2 hours

class AgentSession:
    def __init__(self):
        self.id = str(uuid.uuid4())
        self.panorama_url = ""
        self.messages = []
        self.goal_fields = {"domain": None, "style": None, "elements": None, "atmosphere": None, "special": None}
        self.selections = []
        self.round = 0
        self.phase = "guiding"
        self.final_prompt = ""
        self.design_summary = ""
        self.lang = "cn"
        self.last_active = time.time()
        self.llm_task_id = None  # For async LLM task tracking

    def _path(self):
        return os.path.join(SESSIONS_DIR, f"{self.id}.json")

    def save(self):
        data = {
            "id": self.id, "panorama_url": self.panorama_url,
            "messages": self.messages, "goal_fields": self.goal_fields,
            "selections": self.selections,
            "round": self.round, "phase": self.phase,
            "final_prompt": self.final_prompt, "design_summary": self.design_summary,
            "lang": self.lang, "last_active": self.last_active,
            "llm_task_id": self.llm_task_id,
        }
        path = self._path()
        tmp_path = path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp_path, path)

    @classmethod
    def load(cls, session_id):
        path = os.path.join(SESSIONS_DIR, f"{session_id}.json")
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            sess = cls()
            sess.id = data["id"]
            sess.panorama_url = data.get("panorama_url", "")
            sess.messages = data.get("messages", [])
            sess.goal_fields = data.get("goal_fields", {})
            sess.selections = data.get("selections", [])
            sess.round = data.get("round", 0)
            sess.phase = data.get("phase", "guiding")
            sess.final_prompt = data.get("final_prompt", "")
            sess.design_summary = data.get("design_summary", "")
            sess.lang = data.get("lang", "cn")
            sess.last_active = data.get("last_active", time.time())
            sess.llm_task_id = data.get("llm_task_id")
            return sess
        except Exception:
            return None


def _cleanup_sessions():
    """Remove expired agent sessions from disk."""
    now = time.time()
    cleaned = 0
    if not os.path.isdir(SESSIONS_DIR):
        return
    for fname in os.listdir(SESSIONS_DIR):
        if not fname.endswith(".json"):
            continue
        fp = os.path.join(SESSIONS_DIR, fname)
        try:
            if now - os.path.getmtime(fp) > SESSION_MAX_AGE:
                os.remove(fp)
                cleaned += 1
        except OSError:
            pass
    if cleaned:
        print(f"[INFO] Cleaned {cleaned} expired agent sessions")


def _cleanup_temp_files():
    """Image files are never automatically deleted."""
    pass

SYSTEM_PROMPT = """你是"小清"，一个校园设计助手 Agent。你的任务是帮助用户重新设计清华SIGS校园的某个场景。

## 当前场景
用户上传了一张 360° 全景图（equirectangular 投影）。请先仔细分析图中内容。

## 对话规则（四轮动态研究员卡片引导）
- 必须严格进行 4 轮选择，每轮都要先结合当前全景图场景特征提出建议，并且 options 必须正好给出 5 个动态卡片选项。
- 每个选项必须根据当前全景图和前面选择动态生成，不同全景图不能给完全固定模板。
- 每个 option 字符串必须包含「一个表情符号 + 一个英文关键词 + 简短中文说明」，例如："🌿 GROVE：增加林荫绿岛"。
- 第1轮：基于当前全景图空间问题，提出 5 个整体设计方向/主题。填充 domain。
- 第2轮：根据第1轮选择，提出 5 个空间功能/元素植入选项。补充 style 和 elements。
- 第3轮：根据前两轮选择，提出 5 个材料/色彩/生态策略。补充 atmosphere。
- 第4轮：根据前三轮选择，提出 5 个最终氛围/表达策略。填充 special 并完成所有字段。
- 研究者完成第4轮选择后，系统会自动汇总四轮卡片内容并调用生图接口；你无需再要求确认。

## 输出格式（极其重要：必须严格返回以下JSON格式）
你的整个回复必须是一个纯JSON对象，可直接用json.loads()解析。不要输出任何JSON之外的文字。

返回格式：
{
  "text": "你对研究者说的话（中文，2-3句话，热情语气）。注意：不要在这里列出选项，选项会单独以卡片形式展示给用户。",
  "options": ["选项1", "选项2", "选项3", "选项4", "选项5"],
  "goal": {"domain": "英文描述或null", "style": "英文描述或null", "elements": "英文描述或null", "atmosphere": "英文描述或null", "special": "英文描述或null"}
}

字段说明：
- text: 你对研究者说的完整内容（中文），不要包含选项编号或列表。选项由options字段单独提供。
- options: 字符串数组，必须正好 5 个选项。每个选项必须是「表情 + 英文关键词 + 中文说明」格式，适合作为研究员卡片标题。
- goal: 设计目标对象，所有值用英文填写。第1轮填domain，第2轮补充style/elements，第3轮补充atmosphere，第4轮填special并完成所有字段。尚未确定的字段填null。

## 限制
- 每轮必须正好给 5 个选项
- 用中文交流
- 选项必须包含表情符号和英文关键词，不要返回普通句子按钮
- 不要输出「确认并生成」或「继续修改」作为选项
- 如果设计概念中需要添加学校名称元素，必须使用完整全称：「清华大学深圳国际研究生院」，不可缩写或省略
- 全景图是360° equirectangular投影，生成图像时必须确保画面左右边缘完全无缝衔接（元素、色彩、光影在左边缘和右边缘处完美对应），避免出现画面割裂"""

SYSTEM_PROMPT_EN = """You are "Xiaoqing", a campus design assistant agent for Tsinghua SIGS (Shenzhen International Graduate School). Your job is to help users redesign scenes on the Tsinghua SIGS campus.

## Current Scene
The user has uploaded a 360° equirectangular panorama. Analyze the image carefully first.

## Conversation Rules (4 Dynamic Researcher Card Selection Rounds)
- You must strictly run 4 rounds of selection. Each round must respond to the current panorama scene and return exactly 5 dynamic card options.
- Each option must be generated based on the current panorama and previous selections. Do not reuse a fixed template for every panorama.
- Each option string must contain "one emoji + one English keyword + a short Chinese explanation", for example: "🌿 GROVE：增加林荫绿岛".
- Round 1: Based on the current panorama's spatial issues, suggest 5 overall design directions/themes. Fill domain.
- Round 2: Based on Round 1 selection, suggest 5 spatial function/element insertion options. Supplement style and elements.
- Round 3: Based on previous selections, suggest 5 material/color/ecological strategies. Supplement atmosphere.
- Round 4: Based on the first three choices, suggest 5 final atmosphere/expression strategies. Fill special and complete all fields.
- After the researcher completes Round 4, the system will automatically summarize the four card choices and call image generation; you do not need to ask for confirmation.

## Output Format (CRITICAL: You MUST return strictly valid JSON)
Your entire response must be a pure JSON object parseable by json.loads(). Do NOT output any text outside the JSON.

Format:
{
  "text": "Your spoken message to the researcher (in English, 2-3 sentences, enthusiastic tone). Do NOT list options here — options are displayed separately as cards.",
  "options": ["Option 1", "Option 2", "Option 3", "Option 4", "Option 5"],
  "goal": {"domain": "English description or null", "style": "English description or null", "elements": "English description or null", "atmosphere": "English description or null", "special": "English description or null"}
}

Field Notes:
- text: Your complete message to the researcher (in English). Do not include numbered options — they go in the options field.
- options: String array with exactly 5 options. Each option must follow the format "emoji + English keyword + short Chinese explanation", suitable as a researcher card title.
- goal: Design goals object. All values in English. Round 1: fill domain. Round 2: supplement style/elements. Round 3: supplement atmosphere. Round 4: fill special and complete all fields. Use null for undetermined fields.

## Constraints
- Exactly 5 options per round
- Communicate in Chinese for text, while card keywords must be English
- Every option must include an emoji and an English keyword; do not return plain sentence buttons
- Do not output "Confirm & Generate" or "Continue Editing" as options
- If the design requires a school name, use the full name: 'Tsinghua Shenzhen International Graduate School'
- The panorama is a 360° equirectangular projection: the generated image must have seamless continuity at left/right edges (elements, colors, lighting, shadows must match perfectly across the seam)"""


def _call_llm(messages, max_tokens=800):
    """Call OpenAI-compatible LLM API."""
    if not LLM_API_KEY:
        raise Exception("LLM not configured")
    url = f"{LLM_BASE_URL.rstrip('/')}/chat/completions"
    payload = {
        "model": LLM_MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.8,
    }
    resp = requests.post(url, headers={
        "Authorization": f"Bearer {LLM_API_KEY}",
        "Content-Type": "application/json"
    }, json=payload, timeout=120)
    if resp.status_code != 200:
        raise Exception(f"LLM API error {resp.status_code}: {resp.text[:200]}")
    return resp.json()["choices"][0]["message"]["content"]


def _parse_agent_json(text):
    """Parse LLM JSON response. Returns (agent_text, options_list, goal_dict).
    Tries multiple parsing strategies; falls back to old GOAL marker + text extraction."""
    # Method 1: Pure JSON response
    try:
        data = json.loads(text.strip())
        return data.get("text", text), data.get("options", []), data.get("goal", {})
    except (json.JSONDecodeError, ValueError):
        pass

    # Method 2: JSON in markdown code block
    m = re.search(r'```(?:json)?\s*(\{[\s\S]*?\})\s*```', text)
    if m:
        try:
            data = json.loads(m.group(1))
            return data.get("text", text), data.get("options", []), data.get("goal", {})
        except (json.JSONDecodeError, ValueError):
            pass

    # Method 3: Any JSON object containing "text" key
    for m in re.finditer(r'\{[^{}]*"text"\s*:\s*"[^"]*"[^{}]*\}', text):
        try:
            data = json.loads(m.group(0))
            return data.get("text", text), data.get("options", []), data.get("goal", {})
        except (json.JSONDecodeError, ValueError):
            continue

    # Fall back to old GOAL marker + text extraction
    pattern = r'\[GOAL:\s*(\{[^]]+\})\s*\]'
    match = re.search(pattern, text)
    goal = {}
    if match:
        try:
            goal = json.loads(match.group(1))
        except json.JSONDecodeError:
            pass
        clean = text[:match.start()] + text[match.end():]
        return clean.strip(), _extract_options(clean), goal

    return text.strip(), _extract_options(text), {}


def _compile_final_prompt(goal_fields, selections=None):
    """Compile goal_fields and card selections into English image generation prompt."""
    parts = ["Transform this equirectangular 360-degree panorama photo at Tsinghua SIGS campus."]
    if selections:
        parts.append("Researcher card choices: " + "; ".join(selections) + ".")
    mapping = [
        ("domain", "Domain focus: {}."),
        ("style", "Apply {} style."),
        ("elements", "Feature {}."),
        ("atmosphere", "Create {} atmosphere."),
        ("special", "Special requirements: {}."),
    ]
    for key, tmpl in mapping:
        val = goal_fields.get(key)
        if val:
            parts.append(tmpl.format(val))
    parts.append("Preserve the 360-degree equirectangular projection format. Maintain the original scene layout and perspective.")
    parts.append("IMPORTANT: Do NOT generate any text, words, logos, or lettering in the image (except the full school name '清华大学深圳国际研究生院' if required by the design). Do NOT modify or alter any existing text or signage present in the original scene.")
    parts.append("CRITICAL: The left and right edges of this equirectangular image must connect seamlessly — ensure perfect edge-to-edge continuity in elements, colors, lighting, and shadows to avoid visible seams in the 360-degree panorama.")
    return " ".join(parts)


def _panorama_to_data_url(panorama_url):
    """Convert local panorama path to base64 data URL for LLM vision API."""
    local_path = os.path.join(os.path.dirname(__file__), panorama_url.lstrip("/"))
    if not os.path.exists(local_path):
        return None
    try:
        img = Image.open(local_path)
        # Compress if image is very large (> 5MB as base64)
        w, h = img.size
        max_dim = 2048
        if max(w, h) > max_dim:
            ratio = max_dim / max(w, h)
            img = img.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, "JPEG", quality=80)
        b64 = base64.b64encode(buf.getvalue()).decode()
        return f"data:image/jpeg;base64,{b64}"
    except Exception:
        return None


@app.route("/api/agent/chat", methods=["POST"])
def agent_chat():
    """Agent chat with async LLM processing to avoid blocking workers."""
    if not LLM_API_KEY:
        return jsonify({"error": "LLM not configured"}), 503

    _cleanup_sessions()
    data = request.get_json() or {}
    action = data.get("action", "start")
    msg = data.get("message", "").strip()
    session_id = data.get("session_id", "")
    panorama_url = data.get("panorama_url", "")

    # Rate limit agent chat (expensive LLM calls)
    ip = request.headers.get("X-Real-IP", request.remote_addr)
    if action in ("start", "reply", "revise"):
        is_limited, remaining, reset_time = check_rate_limit(f"agent:{ip}", max_hits=10, window=60)
        if is_limited:
            return jsonify({"error": "AI助手请求过于频繁，请稍后再试", "retry_after": reset_time}), 429
    elif action == "poll":
        # Polling can be more frequent
        is_limited, remaining, reset_time = check_rate_limit(f"agent_poll:{ip}", max_hits=60, window=60)
        if is_limited:
            return jsonify({"error": "轮询过于频繁", "retry_after": reset_time}), 429

    async_task_id = data.get("async_task_id", "").strip()
    sess = AgentSession.load(session_id) if session_id else None

    try:
        if action == "start":
            # Always start a fresh session for a new design conversation
            sess = AgentSession()
            sess.panorama_url = panorama_url
            sess.lang = data.get("lang", "cn")
            is_en = sess.lang == "en"
            sess.messages = [{"role": "system", "content": SYSTEM_PROMPT_EN if is_en else SYSTEM_PROMPT}]
            sess.goal_fields = {"domain": None, "style": None, "elements": None, "atmosphere": None, "special": None}
            sess.selections = []
            sess.round = 1
            sess.phase = "guiding"
            sess.final_prompt = ""
            sess.design_summary = ""
            sess.last_active = time.time()

            # Build multimodal user message
            data_url = _panorama_to_data_url(panorama_url)
            if not data_url:
                return jsonify({"error": "Panorama image not found or too large"}), 400

            user_text = "Please analyze this panorama and begin Round 1 guidance." if is_en else "请分析这张全景图，然后开始第1轮引导。"
            user_content = [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": data_url}}
            ]
            sess.messages.append({"role": "user", "content": user_content})

            # Submit async LLM task (non-blocking)
            llm_task_id = submit_llm_task(sess.messages, LLM_MODEL, LLM_BASE_URL, LLM_API_KEY)

            # Store task ID in session
            sess.llm_task_id = llm_task_id
            sess.save()

            return jsonify({
                "async_task_id": llm_task_id,
                "session_id": sess.id,
                "status": "processing",
                "message": "LLM processing, please poll for results"
            })

        elif action == "reply":
            if not sess:
                return jsonify({"error": "Session not found"}), 404
            sess.last_active = time.time()
            if not msg:
                return jsonify({"error": "message is required"}), 400
            sess.selections.append(msg)
            is_en = sess.lang == "en"

            # After the fourth card selection, compile the final prompt immediately.
            if sess.round >= 4:
                sess.phase = "confirmed"
                sess.design_summary = (
                    "Researcher selected cards: " + " / ".join(sess.selections)
                    if is_en else "研究者选择卡片：" + " / ".join(sess.selections)
                )
                sess.final_prompt = _compile_final_prompt(sess.goal_fields, sess.selections)
                sess.save()
                return jsonify({
                    "session_id": sess.id,
                    "agent_text": "Four rounds are complete. I will generate the design based on your card choices."
                                  if is_en else "四轮卡片选择已完成，我将根据你的选择生成设计图。",
                    "round": sess.round,
                    "phase": "confirmed",
                    "design_summary": sess.design_summary,
                    "final_prompt": sess.final_prompt,
                    "options": [],
                    "status": "completed",
                    "auto_generate": True
                })

            sess.round += 1
            round_hint = (
                f"\n[The researcher selected: {msg}. This is Round {sess.round} of 4. Return exactly 5 new card options based on this choice and the panorama. Do not ask for final confirmation.]"
                if is_en else
                f"\n[研究者选择了：{msg}。这是第{sess.round}轮/共4轮。请基于该选择和全景图继续提出正好5个新的卡片选项，不要要求最终确认。]"
            )
            sess.messages.append({"role": "user", "content": msg + round_hint})

            # Submit async LLM task
            llm_task_id = submit_llm_task(sess.messages, LLM_MODEL, LLM_BASE_URL, LLM_API_KEY)
            sess.llm_task_id = llm_task_id
            sess.save()

            return jsonify({
                "async_task_id": llm_task_id,
                "session_id": sess.id,
                "status": "processing",
                "message": "LLM processing, please poll for results"
            })

        elif action == "confirm":
            if not sess:
                return jsonify({"error": "Session not found"}), 404
            sess.last_active = time.time()
            sess.phase = "confirmed"
            sess.final_prompt = _compile_final_prompt(sess.goal_fields, sess.selections)
            confirm_msg = "Great, let's generate your design!" if sess.lang == "en" else "好的，开始生成你的设计！"
            sess.save()
            return jsonify({
                "session_id": sess.id, "agent_text": confirm_msg,
                "round": sess.round, "phase": "confirmed",
                "design_summary": sess.design_summary,
                "final_prompt": sess.final_prompt,
                "options": []
            })

        elif action == "revise":
            if not sess:
                return jsonify({"error": "Session not found"}), 404
            sess.last_active = time.time()
            sess.phase = "guiding"
            sess.round += 1
            is_en = sess.lang == "en"
            feedback = msg or ("I'd like to adjust the design concept" if is_en else "我想调整一下设计概念")
            tag = "[Continue Editing]" if is_en else "[继续修改]"
            sess.messages.append({"role": "user", "content": f"{tag} {feedback}"})

            # Submit async LLM task
            llm_task_id = submit_llm_task(sess.messages, LLM_MODEL, LLM_BASE_URL, LLM_API_KEY)
            sess.llm_task_id = llm_task_id
            sess.save()

            return jsonify({
                "async_task_id": llm_task_id,
                "session_id": sess.id,
                "status": "processing",
                "message": "LLM processing, please poll for results"
            })

        elif action == "poll":
            if session_id and not sess:
                return jsonify({"error": "Session not found"}), 404

            task_id = async_task_id or (sess.llm_task_id if sess else "")
            if not task_id:
                return jsonify({"error": "No pending LLM task"}), 400

            task_result = get_task_result(task_id)
            if task_result["status"] == "completed":
                if not sess:
                    return jsonify({"error": "Session not found"}), 404
                llm_response = task_result["result"]
                clean_text, options, goal = _parse_agent_json(llm_response)
                sess.messages.append({"role": "assistant", "content": llm_response})
                if goal:
                    sess.goal_fields.update({k: v for k, v in goal.items() if v is not None})

                # Keep this flow as three rounds of five selectable cards.
                sess.phase = "guiding"
                final_options = [str(opt) for opt in (options or []) if str(opt).strip()][:5]

                sess.llm_task_id = None  # Clear task ID
                sess.save()

                return jsonify({
                    "session_id": sess.id, "agent_text": clean_text,
                    "round": sess.round, "phase": sess.phase,
                    "design_summary": sess.design_summary if sess.phase == "confirming" else None,
                    "final_prompt": None,
                    "options": final_options,
                    "status": "completed"
                })
            elif task_result["status"] == "failed":
                if sess:
                    sess.llm_task_id = None
                    sess.save()
                return jsonify({
                    "error": f"LLM processing failed: {task_result.get('error', 'Unknown error')}",
                    "status": "failed"
                }), 500
            elif task_result["status"] == "not_found":
                return jsonify({
                    "status": "processing",
                    "message": "LLM task initializing..."
                })
            else:
                return jsonify({
                    "status": "processing",
                    "message": "LLM is still processing..."
                })

        else:
            return jsonify({"error": f"Unknown action: {action}"}), 400

    except Exception as e:
        return jsonify({"error": f"Agent error: {str(e)}"}), 502


def _extract_options(text):
    """Simple option extraction from agent text - lines starting with numbers or bullet chars."""
    options = []
    for line in text.split("\n"):
        stripped = line.strip()
        # Match lines like "1. xxx", "2. xxx", "- xxx", "• xxx"
        if stripped and (stripped[0].isdigit() and "." in stripped[:4] or stripped[0] in "-•→►◎"):
            opt = stripped.split(".", 1)[-1].strip() if "." in stripped[:4] else stripped[1:].strip()
            if opt and len(opt) > 1:
                options.append(opt)
    # If no structured options found, use common sense splitting
    if not options:
        options = [o.strip() for o in text.replace("、", ",").replace("；", ";").split(",") if len(o.strip()) > 2]
    return options[:6]


@app.route("/sigs")
def sigs_page():
    return render_template("sigs.html")


# ── Auth Endpoints ────────────────────────────────────────────
@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    ip = request.headers.get("X-Real-IP", request.remote_addr)
    is_limited, remaining, reset_time = check_rate_limit(f"register:{ip}", max_hits=5, window=60)
    if is_limited:
        return jsonify({"error": "请求过于频繁，请稍后再试", "retry_after": reset_time}), 429
    data = request.get_json() or {}
    username = data.get("username", "").strip()
    password = data.get("password", "").strip()
    if not username or not password:
        return jsonify({"error": "用户名和密码不能为空"}), 400
    if len(username) < 2 or len(username) > 20:
        return jsonify({"error": "用户名需 2-20 个字符"}), 400
    if len(password) < 3:
        return jsonify({"error": "密码需至少 3 个字符"}), 400

    # Hash password BEFORE any database operation (move bcrypt out of critical section)
    password_hash = _hash_pw(password)

    # Create user in database
    if not create_user(username, password_hash):
        return jsonify({"error": "用户名已存在"}), 409

    session["username"] = username
    return jsonify({"username": username, "message": "注册成功", "rate_limit_remaining": remaining})


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    ip = request.headers.get("X-Real-IP", request.remote_addr)
    is_limited, remaining, reset_time = check_rate_limit(f"login:{ip}", max_hits=10, window=60)
    if is_limited:
        return jsonify({"error": "请求过于频繁，请稍后再试", "retry_after": reset_time}), 429
    data = request.get_json() or {}
    username = data.get("username", "").strip()
    password = data.get("password", "").strip()
    if not username or not password:
        return jsonify({"error": "用户名和密码不能为空"}), 400

    if not verify_user_password(username, password):
        return jsonify({"error": "用户名或密码错误"}), 401

    session["username"] = username
    return jsonify({"username": username, "message": "登录成功", "rate_limit_remaining": remaining})


@app.route("/api/auth/logout", methods=["POST", "GET"])
def auth_logout():
    session.pop("username", None)
    # 兼容误触发 GET 的情况：浏览器直接访问时跳回登录页
    if request.method == "GET":
        return redirect(url_for("index", _anchor="auth"))
    return jsonify({"message": "已退出"})


@app.route("/api/auth/me", methods=["GET"])
def auth_me():
    if session.get("username"):
        # get_user imported at top level
        u = get_user(session["username"])
        if u:
            return jsonify({"username": session["username"], "logged_in": True, "admin": bool(u.get("admin", False)), "survey_completed": bool(u.get("survey_completed", False)), "researcher": bool(u.get("researcher", False))})
    return jsonify({"logged_in": False})


@app.route("/api/survey", methods=["POST"])
@_require_auth
def submit_survey():
    # user_survey_completed, create_survey imported at top level
    data = request.get_json() or {}
    username = session["username"]

    # Check if already completed
    if user_survey_completed(username):
        return jsonify({"error": "您已完成问卷调查，无需重复提交"}), 409

    # Save survey first, then mark as completed (only if save succeeds)
    survey_entry = {
        "username": username,
        "age": data.get("age", "").strip(),
        "is_alumni": data.get("is_alumni", "").strip(),
        "is_student": data.get("is_student", "").strip(),
        "school_name": data.get("school_name", "").strip(),
        "rating": data.get("rating", 0),
        "suggestion_game": data.get("suggestion_game", "").strip(),
        "suggestion_campus": data.get("suggestion_campus", "").strip(),
        "submitted_at": datetime.datetime.now().isoformat()
    }

    create_survey(survey_entry)
    set_user_survey_completed(username)
    return jsonify({"message": "感谢您的反馈！", "survey_completed": True})


# ── Community Endpoints (server-side) ─────────────────────────
@app.route("/api/community/posts", methods=["GET"])
def community_posts():
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 12, type=int)
    result = get_posts(page=page, per_page=per_page, community_only=True)
    username = session.get("username")
    if username:
        liked_set = get_user_liked_posts(username)
        for post in result.get("items", []):
            post["liked_by_me"] = post["id"] in liked_set
    return jsonify(result)


@app.route("/api/community/posts", methods=["POST"])
@_require_auth
def community_create_post():
    data = request.get_json() or {}
    source = data.get("source", "game")
    if source in ("researcher", "researcher_agent"):
        user = get_user(session["username"])
        if not user or not user.get("researcher"):
            return jsonify({"error": "需要研究员权限才能发布研究员作品"}), 403
    elif source != "game":
        source = "game"
    post = {
        "author": session["username"],
        "prompt": data.get("prompt", ""),
        "image_url": data.get("image_url", ""),
        "original_pano": data.get("original_pano", ""),
        "point_id": data.get("point_id", ""),
        "selections": data.get("selections", {}),
        "timestamp": time.time(),
        "source": source,
        "plan_a_url": data.get("plan_a_url", ""),
        "plan_b_url": data.get("plan_b_url", ""),
        "plan_choice": data.get("plan_choice", ""),
    }
    post = create_post(post)
    return jsonify(post)


@app.route("/api/community/posts/<post_id>", methods=["PUT"])
@_require_auth
def community_update_post(post_id):
    data = request.get_json() or {}
    post = get_post(post_id)
    if not post:
        return jsonify({"error": "帖子未找到"}), 404
    if post.get("author") != session["username"]:
        return jsonify({"error": "只能编辑自己的帖子"}), 403

    updates = {}
    if "image_url" in data:
        updates["image_url"] = data["image_url"]
    for field in ("plan_a_url", "plan_b_url", "plan_choice"):
        if field in data:
            updates[field] = data[field]
    if updates:
        update_post(post_id, session["username"], updates)
        return jsonify(get_post(post_id))
    return jsonify(post)


@app.route("/api/community/posts/<post_id>/like", methods=["POST"])
@_require_auth
def community_like_post(post_id):
    post = get_post(post_id)
    if not post:
        return jsonify({"error": "Post not found"}), 404

    if user_liked_post(post_id, session["username"]):
        return jsonify({"likes": post.get("likes", 0), "already_liked": True})

    likes = like_post(post_id, session["username"])
    return jsonify({"likes": likes})


@app.route("/api/community/posts/<post_id>/unlike", methods=["POST"])
@_require_auth
def community_unlike_post(post_id):
    post = get_post(post_id)
    if not post:
        return jsonify({"error": "Post not found"}), 404

    likes = unlike_post(post_id, session["username"])
    return jsonify({"likes": likes})


@app.route("/api/community/posts/<post_id>", methods=["DELETE"])
@_require_auth
def community_delete_post(post_id):
    # get_user imported at top level
    u = get_user(session["username"])
    post = get_post(post_id)
    if not post:
        return jsonify({"error": "作品不存在"}), 404
    is_researcher_post = post.get("source") in ("researcher", "researcher_agent")
    if not u or (not u.get("admin") and not (u.get("researcher") and is_researcher_post)):
        return jsonify({"error": "需要管理员权限或研究员权限"}), 403
    delete_post(post_id)
    return jsonify({"message": "已删除"})


@app.route("/api/community/my-posts", methods=["GET"])
@_require_auth
def my_posts():
    return jsonify(get_user_posts(session["username"]))


@app.route("/api/community/posts/by-panorama", methods=["GET"])
def community_posts_by_panorama():
    panorama_url = request.args.get("panorama_url", "").strip()
    if not panorama_url:
        return jsonify({"error": "请提供 panorama_url 参数"}), 400

    from urllib.parse import urlparse
    parsed = urlparse(panorama_url)
    path = parsed.path if parsed.path else panorama_url

    matched = get_posts_by_panorama(path)
    return jsonify({
        "panorama_url": path,
        "posts": matched,
        "count": len(matched)
    })


# ═══════════════════════════════════════════
@app.route("/api/researcher/posts", methods=["GET"])
def researcher_posts():
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 12, type=int)
    result = get_researcher_posts(page=page, per_page=per_page)
    username = session.get("username")
    if username:
        liked_set = get_user_liked_posts(username)
        for post in result.get("items", []):
            post["liked_by_me"] = post["id"] in liked_set
    return jsonify(result)


@app.route("/api/admin/users", methods=["GET"])
@_require_auth
def admin_list_users():
    users_db = get_user(session["username"])
    if not users_db or not users_db.get("admin"):
        return jsonify({"error": "需要管理员权限"}), 403
    users = get_all_users()
    return jsonify(users)


@app.route("/api/admin/users/<username>/researcher", methods=["PUT"])
@_require_auth
def admin_set_researcher(username):
    users_db = get_user(session["username"])
    if not users_db or not users_db.get("admin"):
        return jsonify({"error": "需要管理员权限"}), 403
    data = request.get_json() or {}
    val = bool(data.get("researcher", False))
    set_user_researcher(username, val)
    return jsonify({"username": username, "researcher": val, "message": "已更新"})


# ═══════════════════════════════════════════
#  Projects (background generation)
# ═══════════════════════════════════════════
@app.route("/api/projects", methods=["POST"])
@_require_auth
def create_project_route():
    try:
        prompt = request.form.get("prompt", "").strip()
        point_id = request.form.get("point_id", "")
        point_lat = request.form.get("point_lat", "")
        point_lon = request.form.get("point_lon", "")
        panorama_url = request.form.get("panorama_url", "")
        design_summary = request.form.get("design_summary", "")
        size = request.form.get("size", "auto")

        if not prompt:
            return jsonify({"error": "请输入提示词"}), 400
        if not API_KEY:
            return jsonify({"error": "未配置 API KEY"}), 500
        if size not in VALID_SIZES:
            return jsonify({"error": f"不支持的尺寸: {size}"}), 400

        image_urls = None
        image_file = request.files.get("file")
        panorama_file_url = request.form.get("panorama_file_url", "").strip()

        if image_file and image_file.filename:
            image_data = image_file.read()
            public_url = _upload_to_hosting(image_data, image_file.filename)
            image_urls = [public_url]
        elif panorama_file_url:
            local_path = _safe_path(panorama_file_url)
            if not local_path or not os.path.exists(local_path):
                return jsonify({"error": f"当前全景图文件不存在，无法作为参考图生成: {panorama_file_url}"}), 400
            with open(local_path, "rb") as f:
                image_data = f.read()
            public_url = _upload_to_hosting(image_data, os.path.basename(local_path))
            image_urls = [public_url]

        result = _submit_task(prompt, size, image_urls)
        if result.get("code") != 200:
            return jsonify({"error": result.get("msg", "提交任务失败"), "raw": result}), 500

        task_id = result["data"]["id"]
        project = {
            "username": session["username"],
            "point_id": point_id,
            "point_lat": point_lat,
            "point_lon": point_lon,
            "panorama_url": panorama_url,
            "prompt": prompt,
            "design_summary": design_summary,
            "task_id": task_id,
            "status": "generating",
            "result_url": None,
            "created_at": datetime.datetime.now().isoformat()
        }
        project = create_project(project)
        return jsonify(project)
    except requests.RequestException as e:
        return jsonify({"error": f"外部API请求失败: {str(e)}"}), 500
    except Exception as e:
        app.logger.exception("create_project_route failed")
        return jsonify({"error": f"创建生图任务失败: {type(e).__name__}: {str(e)}"}), 500


@app.route("/api/projects", methods=["GET"])
@_require_auth
def list_projects():
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 8, type=int)
    return jsonify(get_user_projects(session["username"], page=page, per_page=per_page))


@app.route("/api/projects/<project_id>/status", methods=["GET"])
@_require_auth
def project_status(project_id):
    project = get_project(project_id, session["username"])
    if not project:
        return jsonify({"error": "项目未找到"}), 404

    if project.get("status") == "generating":
        try:
            result = _query_result(project["task_id"])
        except requests.RequestException:
            return jsonify(project)

        code = result.get("code")
        if code == 403 and project.get("panorama_url"):
            try:
                fallback = _submit_task(project["prompt"], "auto", None)
                if fallback.get("code") == 200 and fallback.get("data", {}).get("id"):
                    new_task_id = fallback["data"]["id"]
                    with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
                        conn.execute(
                            "UPDATE projects SET task_id = ?, status = ? WHERE id = ? AND username = ?",
                            (new_task_id, "generating", project_id, session["username"]),
                        )
                    project["task_id"] = new_task_id
                    project["status"] = "generating"
                    project["error"] = "图生图失败，已自动切换为文本生图重试"
                    return jsonify(project)
            except Exception as retry_err:
                return jsonify({"status": "failed", "error": f"图生图失败，文本生图重试也失败: {retry_err}"})

        if code != 200:
            err_msg = result.get("msg", "查询失败")
            update_project_status(project_id, session["username"], "failed")
            project["status"] = "failed"
            project["error"] = err_msg
            return jsonify(project)

        data = result.get("data", {})
        status = data.get("status", -1)
        result_list = data.get("result", [])
        fail_msg = data.get("message", "") or result.get("msg", "生成失败")
        if status == 2 and result_list:
            png_url = result_list[0]
            try:
                jpg_url = _convert_to_jpg(png_url)
            except Exception:
                jpg_url = png_url
            update_project_status(project_id, session["username"], "done", jpg_url)
            project["status"] = "done"
            project["result_url"] = jpg_url
        elif status in (3, -1):
            update_project_status(project_id, session["username"], "failed")
            project["status"] = "failed"
            project["error"] = fail_msg

    return jsonify(project)


@app.route("/api/projects/<project_id>", methods=["DELETE"])
@_require_auth
def delete_project_route(project_id):
    delete_project(project_id, session["username"])
    return jsonify({"message": "已删除"})


# ═══════════════════════════════════════════
#  Carbon impact evaluation (LLM vision)
# ═══════════════════════════════════════════
@app.route("/api/carbon/compare", methods=["POST"])
@_require_auth
def carbon_compare_start():
    """Submit before/after campus images for LLM carbon-impact comparison."""
    if not LLM_API_KEY:
        return jsonify({"error": "LLM 未配置，请设置 LLM_API_KEY"}), 503

    ip = request.headers.get("X-Real-IP", request.remote_addr)
    is_limited, remaining, reset_time = check_rate_limit(
        f"carbon:{ip}", max_hits=10, window=60
    )
    if is_limited:
        return jsonify({"error": "碳评估请求过于频繁，请稍后再试", "retry_after": reset_time}), 429

    data = request.get_json() or {}
    before_url = (data.get("before_image_url") or "").strip()
    after_url = (data.get("after_image_url") or "").strip()
    if not before_url or not after_url:
        return jsonify({"error": "请提供 before_image_url 与 after_image_url"}), 400

    try:
        messages = build_comparison_messages(
            before_url,
            after_url,
            _safe_path,
            design_prompt=(data.get("design_prompt") or "").strip(),
            lang=data.get("lang", "cn"),
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    task_id = submit_llm_task(
        messages, LLM_MODEL, LLM_BASE_URL, LLM_API_KEY,
        max_tokens=2000, temperature=0.3,
    )
    return jsonify({
        "async_task_id": task_id,
        "status": "processing",
        "message": "碳评估分析中，请轮询结果",
    })


@app.route("/api/carbon/compare/<task_id>", methods=["GET"])
@_require_auth
def carbon_compare_poll(task_id):
    """Poll async carbon comparison task."""
    ip = request.headers.get("X-Real-IP", request.remote_addr)
    is_limited, remaining, reset_time = check_rate_limit(
        f"carbon_poll:{ip}", max_hits=60, window=60
    )
    if is_limited:
        return jsonify({"error": "轮询过于频繁", "retry_after": reset_time}), 429

    task_result = get_task_result(task_id)
    status = task_result.get("status")

    if status == "not_found":
        return jsonify({"error": "任务不存在"}), 404
    if status == "completed":
        parsed = parse_carbon_response(task_result.get("result") or "")
        return jsonify({"status": "completed", "result": parsed})
    if status == "failed":
        return jsonify({
            "status": "failed",
            "error": task_result.get("error", "LLM 处理失败"),
        }), 500

    return jsonify({"status": "processing", "message": "分析进行中..."})


def _periodic_cleanup():
    """Background thread for periodic cleanup tasks."""
    while True:
        time.sleep(60 * 30)  # every 30 minutes
        try:
            _cleanup_temp_files()
            _cleanup_sessions()
            cleanup_old_tasks()  # Clean up async task files
        except Exception as e:
            print(f"[ERROR] Cleanup failed: {e}")


# Only start cleanup thread if not running under Gunicorn (to avoid duplicate threads)
if os.environ.get("WERKZEUG_RUN_MAIN") or __name__ == "__main__":
    _cleanup_thread = threading.Thread(target=_periodic_cleanup, daemon=True)
    _cleanup_thread.start()


if __name__ == "__main__":
    print(f"API KEY configured: {'Yes' if API_KEY else 'No'}")
    print("Starting server at http://127.0.0.1:5000")
    app.run(debug=False, host="127.0.0.1", port=5000)
