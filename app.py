import os
import uuid
import base64
import json
import re
import hashlib
import time
import datetime
from io import BytesIO
from functools import wraps
import threading

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from flask import Flask, request, jsonify, render_template, send_from_directory, session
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

app = Flask(__name__)

# ── User & Community Data ─────────────────────────────────────
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)

_secret = os.environ.get("FLASK_SECRET_KEY")
if not _secret:
    _secret_file = os.path.join(DATA_DIR, ".secret_key")
    if os.path.exists(_secret_file):
        with open(_secret_file) as f:
            _secret = f.read().strip()
    else:
        _secret = uuid.uuid4().hex
        with open(_secret_file, "w") as f:
            f.write(_secret)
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
os.makedirs(DATA_DIR, exist_ok=True)
USERS_FILE = os.path.join(DATA_DIR, "users.json")
POSTS_FILE = os.path.join(DATA_DIR, "community_posts.json")
PROJECTS_FILE = os.path.join(DATA_DIR, "projects.json")
SURVEYS_FILE = os.path.join(DATA_DIR, "surveys.json")
DATA_LOCK = threading.Lock()


# Simple in-memory rate limiter
_rate_limit_store = {}
_RATE_LOCK = threading.Lock()

def _rate_limit(key, max_hits=10, window=60):
    """Return True if rate limit exceeded."""
    now = time.time()
    with _RATE_LOCK:
        hits = _rate_limit_store.get(key, [])
        hits = [t for t in hits if now - t < window]
        hits.append(now)
        _rate_limit_store[key] = hits[-100:]  # cap memory
        return len(hits) > max_hits


def _load_json_locked(path, default):
    with DATA_LOCK:
        return _load_json(path, default)

def _save_json_locked(path, data):
    with DATA_LOCK:
        _save_json(path, data)

def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default

def _save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def _hash_pw(password):
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()

def _verify_pw(password, hashed):
    try:
        return bcrypt.checkpw(password.encode(), hashed.encode())
    except Exception:
        return hashlib.sha256(password.encode()).hexdigest() == hashed

def _require_auth(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("username"):
            return jsonify({"error": "请先登录"}), 401
        return f(*args, **kwargs)
    return wrapper


PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

def _safe_path(user_path):
    """Resolve user-provided path and ensure it stays within PROJECT_ROOT."""
    resolved = os.path.realpath(os.path.join(PROJECT_ROOT, user_path.lstrip("/")))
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
    """Upload image to tmpfiles.org, return public download URL."""
    ext = os.path.splitext(filename)[1].lower() if filename else ".png"
    content_type = MIME_MAP.get(ext, "image/png")
    resp = requests.post(TMPFILES_UPLOAD_URL,
                         files={"file": (filename or "image.png", image_data, content_type)},
                         timeout=30)
    resp.raise_for_status()
    result = resp.json()
    if result.get("status") != "success":
        raise Exception("图床上传失败: " + str(result))
    # Convert http://tmpfiles.org/xxx/file.png -> https://tmpfiles.org/dl/xxx/file.png
    raw_url = result["data"]["url"]
    dl_url = raw_url.replace("http://tmpfiles.org/", "https://tmpfiles.org/dl/")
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
    thumb_filename = f"thumb_{hashlib.md5(subpath.encode()).hexdigest()}.webp"
    thumb_path = os.path.join(THUMB_DIR, thumb_filename)

    if os.path.exists(thumb_path):
        return send_from_directory(THUMB_DIR, thumb_filename, mimetype="image/webp")

    if subpath.startswith("panorama_images/"):
        source_dir = PANORAMA_IMAGES_DIR
        source_file = subpath[len("panorama_images/"):]
    elif subpath.startswith("static/"):
        source_dir = os.path.join(os.path.dirname(__file__), "static")
        source_file = subpath[len("static/"):]
    else:
        source_dir = os.path.join(os.path.dirname(__file__), "static")
        source_file = subpath

    source_path = os.path.join(source_dir, source_file)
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
    resp = requests.get(QUERY_URL, headers={"Authorization": API_KEY},
                        params={"id": task_id}, timeout=30)
    return resp.json()


@app.route("/")
def index():
    return render_template("sigs.html")


@app.route("/generate")
def generate_page():
    return render_template("index.html")


@app.route("/api/upload", methods=["POST"])
def upload_image():
    if "file" not in request.files:
        return jsonify({"error": "未选择文件"}), 400
    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "未选择文件"}), 400

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"):
        return jsonify({"error": f"不支持的文件格式: {ext}"}), 400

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
    if image_file and image_file.filename:
        image_data = image_file.read()
        try:
            public_url = _upload_to_hosting(image_data, image_file.filename)
            image_urls = [public_url]
        except requests.RequestException as e:
            return jsonify({"error": f"图床上传失败: {str(e)}"}), 500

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


@app.route("/api/convert", methods=["POST"])
def convert_image():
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

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        return jsonify({"error": f"不支持的文件格式: {ext}"}), 400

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
        self.round = 0
        self.phase = "guiding"
        self.final_prompt = ""
        self.design_summary = ""
        self.lang = "cn"
        self.last_active = time.time()

    def _path(self):
        return os.path.join(SESSIONS_DIR, f"{self.id}.json")

    def save(self):
        data = {
            "id": self.id, "panorama_url": self.panorama_url,
            "messages": self.messages, "goal_fields": self.goal_fields,
            "round": self.round, "phase": self.phase,
            "final_prompt": self.final_prompt, "design_summary": self.design_summary,
            "lang": self.lang, "last_active": self.last_active,
        }
        with open(self._path(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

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
            sess.round = data.get("round", 0)
            sess.phase = data.get("phase", "guiding")
            sess.final_prompt = data.get("final_prompt", "")
            sess.design_summary = data.get("design_summary", "")
            sess.lang = data.get("lang", "cn")
            sess.last_active = data.get("last_active", time.time())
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
    """Remove old files from converted/uploads/panorama dirs (older than 24h)."""
    now = time.time()
    max_age = 24 * 60 * 60
    cleaned = 0
    for folder in [CONVERT_FOLDER, UPLOAD_FOLDER, PANORAMA_FOLDER]:
        if not os.path.isdir(folder):
            continue
        for f in os.listdir(folder):
            fp = os.path.join(folder, f)
            if os.path.isfile(fp) and now - os.path.getmtime(fp) > max_age:
                os.remove(fp)
                cleaned += 1
    if cleaned:
        print(f"[INFO] Cleaned {cleaned} temp files older than 24h")

SYSTEM_PROMPT = """你是"小清"，一个校园设计助手 Agent。你的任务是帮助用户重新设计清华SIGS校园的某个场景。

## 当前场景
用户上传了一张 360° 全景图（equirectangular 投影）。请先仔细分析图中内容。

## 对话规则（三轮引导）
- 第1轮：描述当前场景（2-3句话，热情语气），给出3-5个天马行空的创意设计方向供选择。同时填充domain，并可初步填充style和elements。
- 第2轮：根据用户选择深入细化，问1-2个具体问题，给出新选项（3-5个）。补充style、elements、atmosphere。
- 第3轮：整合前两轮信息，生成设计概念总结并请求确认。格式严格如下：
  "以下是我根据你的想法整理的设计概念，你看一下是否符合你的想法：

  【设计概念总结】
  （用2-3段话总结设计概念，包括主题定位、风格色调、具体元素和氛围）

  如果没问题，请点击「确认并生成」；如果还想调整，请告诉我你想改什么。"
  同时给出两个选项：["确认并生成", "继续修改"]

- 如果用户选择「继续修改」，进入额外轮次：根据用户反馈调整概念，再次展示总结和确认按钮。

## 输出格式（极其重要：必须严格返回以下JSON格式）
你的整个回复必须是一个纯JSON对象，可直接用json.loads()解析。不要输出任何JSON之外的文字。

返回格式：
{
  "text": "你对用户说的话（中文，2-3句话，热情语气）。注意：不要在这里列出选项，选项会单独以卡片形式展示给用户。",
  "options": ["选项1", "选项2", "选项3"],
  "goal": {"domain": "英文描述或null", "style": "英文描述或null", "elements": "英文描述或null", "atmosphere": "英文描述或null", "special": "英文描述或null"}
}

字段说明：
- text: 你对用户说的完整内容（中文），不要包含选项编号或列表。选项由options字段单独提供。
- options: 字符串数组，3-5个选项（确认轮给["确认并生成", "继续修改"]）。每个选项简洁明了（10字以内）。
- goal: 设计目标对象，所有值用英文填写。第1轮填domain（可初步填style/elements），第2轮补充style/elements/atmosphere，第3轮填special并完成所有字段。尚未确定的字段填null。

## 限制
- 每轮只给3-5个选项（确认轮给2个）
- 用中文交流
- 选项简洁明了，不要与text内容重复
- 如果设计概念中需要添加学校名称元素，必须使用完整全称：「清华大学深圳国际研究生院」，不可缩写或省略
- 全景图是360° equirectangular投影，生成图像时必须确保画面左右边缘完全无缝衔接（元素、色彩、光影在左边缘和右边缘处完美对应），避免出现画面割裂"""

SYSTEM_PROMPT_EN = """You are "Xiaoqing", a campus design assistant agent for Tsinghua SIGS (Shenzhen International Graduate School). Your job is to help users redesign scenes on the Tsinghua SIGS campus.

## Current Scene
The user has uploaded a 360° equirectangular panorama. Analyze the image carefully first.

## Conversation Rules (3 Rounds)
- Round 1: Describe the current scene (2-3 sentences, enthusiastic tone) and suggest 3-5 creative design directions. Fill domain, and can preliminarily fill style/elements.
- Round 2: Go deeper based on user choices. Ask 1-2 specific questions, offer 3-5 new options. Supplement style, elements, and atmosphere.
- Round 3: Synthesize all information and present a design concept summary for confirmation. Use this format:
  "Here is the design concept I've put together based on your ideas — let me know if it matches your vision:

  【Design Concept Summary】
  (Summarize the design concept in 2-3 paragraphs covering theme, style, elements, and atmosphere)

  If everything looks good, click 'Confirm & Generate'. If you'd like adjustments, tell me what to change."
  Options for this round: ["Confirm & Generate", "Continue Editing"]

- If the user chooses 'Continue Editing', enter an extra round: adjust the concept based on feedback and present the summary again.

## Output Format (CRITICAL: You MUST return strictly valid JSON)
Your entire response must be a pure JSON object parseable by json.loads(). Do NOT output any text outside the JSON.

Format:
{
  "text": "Your spoken message to the user (in English, 2-3 sentences, enthusiastic tone). Do NOT list options here — options are displayed separately as cards.",
  "options": ["Option 1", "Option 2", "Option 3"],
  "goal": {"domain": "English description or null", "style": "English description or null", "elements": "English description or null", "atmosphere": "English description or null", "special": "English description or null"}
}

Field Notes:
- text: Your complete message to the user (in English). Do not include numbered options — they go in the options field.
- options: String array, 3-5 options (use ["Confirm & Generate", "Continue Editing"] for the confirmation round). Keep each option concise (under 30 characters).
- goal: Design goals object. All values in English. Round 1: fill domain (can preliminarily fill style/elements). Round 2: supplement style/elements/atmosphere. Round 3: fill special and complete all fields. Use null for undetermined fields.

## Constraints
- 3-5 options per round (2 for the confirmation round)
- Communicate in English
- Keep options concise and distinct from the text content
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


def _compile_final_prompt(goal_fields):
    """Compile goal_fields into English image generation prompt."""
    parts = ["Transform this equirectangular 360-degree panorama photo at Tsinghua SIGS campus."]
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
    if not LLM_API_KEY:
        return jsonify({"error": "LLM not configured"}), 503

    _cleanup_sessions()
    data = request.get_json() or {}
    action = data.get("action", "start")
    msg = data.get("message", "").strip()
    session_id = data.get("session_id", "")
    panorama_url = data.get("panorama_url", "")

    # Load or create session
    sess = AgentSession.load(session_id) if session_id else None
    if not sess:
        sess = AgentSession()

    try:
        if action == "start":
            # Reset session for new design conversation
            sess.panorama_url = panorama_url
            sess.lang = data.get("lang", "cn")
            is_en = sess.lang == "en"
            sess.messages = [{"role": "system", "content": SYSTEM_PROMPT_EN if is_en else SYSTEM_PROMPT}]
            sess.goal_fields = {"domain": None, "style": None, "elements": None, "atmosphere": None, "special": None}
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
            llm_response = _call_llm(sess.messages)
            clean_text, options, goal = _parse_agent_json(llm_response)
            sess.messages.append({"role": "assistant", "content": llm_response})
            if goal:
                sess.goal_fields.update({k: v for k, v in goal.items() if v is not None})

            sess.save()
            return jsonify({
                "session_id": sess.id, "agent_text": clean_text,
                "round": sess.round, "phase": sess.phase,
                "design_summary": None, "final_prompt": None,
                "options": options
            })

        elif action == "reply":
            sess.last_active = time.time()
            if not msg:
                return jsonify({"error": "message is required"}), 400
            sess.round += 1
            is_en = sess.lang == "en"
            round_hint = ""
            if sess.round == 3:
                round_hint = ("\n[This is Round 3 / the final round. Synthesize all information, output the design concept summary, and ask the user to confirm.]"
                             if is_en else "\n[这是第3轮/最后一轮，请整合所有信息，输出设计概念总结并请求用户确认。]")
            elif sess.round > 3:
                round_hint = ("\n[This is an extra revision round. Adjust the design concept based on user feedback, then present the summary and confirm options again.]"
                             if is_en else "\n[这是额外修改轮次，请根据用户反馈调整设计概念，然后再次展示总结和确认选项。]")
            sess.messages.append({"role": "user", "content": msg + round_hint})
            llm_response = _call_llm(sess.messages)
            clean_text, options, goal = _parse_agent_json(llm_response)
            sess.messages.append({"role": "assistant", "content": llm_response})
            if goal:
                sess.goal_fields.update({k: v for k, v in goal.items() if v is not None})

            # Check if this is the confirming phase (round 3+)
            confirm_keywords = "Confirm & Generate" if is_en else "确认并生成"
            is_confirming = sess.round >= 3 and (confirm_keywords in clean_text or confirm_keywords in str(options))
            if is_confirming:
                sess.phase = "confirming"
                sess.design_summary = clean_text

            # Only show option cards during the 5-round guided conversation
            final_options = []
            if is_confirming:
                final_options = ["Confirm & Generate", "Continue Editing"] if is_en else ["确认并生成", "继续修改"]
            elif sess.round <= 5:
                final_options = options

            sess.save()
            return jsonify({
                "session_id": sess.id, "agent_text": clean_text,
                "round": sess.round, "phase": sess.phase,
                "design_summary": sess.design_summary if sess.phase == "confirming" else None,
                "final_prompt": None,
                "options": final_options
            })

        elif action == "confirm":
            sess.last_active = time.time()
            sess.phase = "confirmed"
            sess.final_prompt = _compile_final_prompt(sess.goal_fields)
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
            sess.last_active = time.time()
            sess.phase = "guiding"
            sess.round += 1
            is_en = sess.lang == "en"
            feedback = msg or ("I'd like to adjust the design concept" if is_en else "我想调整一下设计概念")
            tag = "[Continue Editing]" if is_en else "[继续修改]"
            sess.messages.append({"role": "user", "content": f"{tag} {feedback}"})
            llm_response = _call_llm(sess.messages)
            clean_text, options, goal = _parse_agent_json(llm_response)
            sess.messages.append({"role": "assistant", "content": llm_response})
            if goal:
                sess.goal_fields.update({k: v for k, v in goal.items() if v is not None})

            # Check if revised response is confirming
            confirm_keywords = "Confirm & Generate" if is_en else "确认并生成"
            is_confirming = confirm_keywords in clean_text or confirm_keywords in str(options)
            if is_confirming:
                sess.phase = "confirming"
                sess.design_summary = clean_text

            # After round 5 (extra revision rounds), no option cards
            final_options = []
            if is_confirming:
                final_options = ["Confirm & Generate", "Continue Editing"] if is_en else ["确认并生成", "继续修改"]
            # extra rounds never get option cards

            sess.save()
            return jsonify({
                "session_id": sess.id, "agent_text": clean_text,
                "round": sess.round, "phase": sess.phase,
                "design_summary": sess.design_summary if sess.phase == "confirming" else None,
                "final_prompt": None,
                "options": final_options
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
    if _rate_limit(f"register:{ip}", max_hits=5, window=60):
        return jsonify({"error": "请求过于频繁，请稍后再试"}), 429
    data = request.get_json() or {}
    username = data.get("username", "").strip()
    password = data.get("password", "").strip()
    if not username or not password:
        return jsonify({"error": "用户名和密码不能为空"}), 400
    if len(username) < 2 or len(username) > 20:
        return jsonify({"error": "用户名需 2-20 个字符"}), 400
    if len(password) < 3:
        return jsonify({"error": "密码需至少 3 个字符"}), 400

    with DATA_LOCK:
        users = _load_json(USERS_FILE, {})
        if username in users:
            return jsonify({"error": "用户名已存在"}), 409
        users[username] = {"password": _hash_pw(password), "created_at": time.time()}
        _save_json(USERS_FILE, users)

    session["username"] = username
    return jsonify({"username": username, "message": "注册成功"})


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    ip = request.headers.get("X-Real-IP", request.remote_addr)
    if _rate_limit(f"login:{ip}", max_hits=10, window=60):
        return jsonify({"error": "请求过于频繁，请稍后再试"}), 429
    data = request.get_json() or {}
    username = data.get("username", "").strip()
    password = data.get("password", "").strip()
    if not username or not password:
        return jsonify({"error": "用户名和密码不能为空"}), 400

    users = _load_json_locked(USERS_FILE, {})
    user = users.get(username)
    if not user or not _verify_pw(password, user["password"]):
        return jsonify({"error": "用户名或密码错误"}), 401

    session["username"] = username
    return jsonify({"username": username, "message": "登录成功"})


@app.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    session.pop("username", None)
    return jsonify({"message": "已退出"})


@app.route("/api/auth/me", methods=["GET"])
def auth_me():
    if session.get("username"):
        users = _load_json_locked(USERS_FILE, {})
        u = users.get(session["username"], {})
        return jsonify({"username": session["username"], "logged_in": True, "admin": u.get("admin", False), "survey_completed": u.get("survey_completed", False)})
    return jsonify({"logged_in": False})


@app.route("/api/survey", methods=["POST"])
@_require_auth
def submit_survey():
    data = request.get_json() or {}
    username = session["username"]

    # Check if already completed
    with DATA_LOCK:
        users = _load_json(USERS_FILE, {})
        u = users.get(username, {})
        if u.get("survey_completed"):
            return jsonify({"error": "您已完成问卷调查，无需重复提交"}), 409

        u["survey_completed"] = True
        _save_json(USERS_FILE, users)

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

    with DATA_LOCK:
        surveys = _load_json(SURVEYS_FILE, [])
        surveys.append(survey_entry)
        _save_json(SURVEYS_FILE, surveys)

    return jsonify({"message": "感谢您的反馈！", "survey_completed": True})


# ── Community Endpoints (server-side) ─────────────────────────
@app.route("/api/community/posts", methods=["GET"])
def community_posts():
    posts = _load_json_locked(POSTS_FILE, [])
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 12, type=int)
    total = len(posts)
    start = (page - 1) * per_page
    items = posts[start:start + per_page]
    return jsonify({
        "items": items,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": max(1, -(-total // per_page))
    })


@app.route("/api/community/posts", methods=["POST"])
@_require_auth
def community_create_post():
    data = request.get_json() or {}
    post = {
        "id": str(uuid.uuid4()),
        "author": session["username"],
        "prompt": data.get("prompt", ""),
        "image_url": data.get("image_url", ""),
        "original_pano": data.get("original_pano", ""),
        "point_id": data.get("point_id", ""),
        "selections": data.get("selections", {}),
        "timestamp": time.time(),
        "likes": 0,
        "liked_by": [],
    }
    with DATA_LOCK:
        posts = _load_json(POSTS_FILE, [])
        posts.insert(0, post)
        _save_json(POSTS_FILE, posts)
    return jsonify(post)


@app.route("/api/community/posts/<post_id>", methods=["PUT"])
@_require_auth
def community_update_post(post_id):
    data = request.get_json() or {}
    with DATA_LOCK:
        posts = _load_json(POSTS_FILE, [])
        for p in posts:
            if p["id"] == post_id:
                if p.get("author") != session["username"]:
                    return jsonify({"error": "只能编辑自己的帖子"}), 403
                if "image_url" in data:
                    p["image_url"] = data["image_url"]
                _save_json(POSTS_FILE, posts)
                return jsonify(p)
    return jsonify({"error": "帖子未找到"}), 404


@app.route("/api/community/posts/<post_id>/like", methods=["POST"])
@_require_auth
def community_like_post(post_id):
    with DATA_LOCK:
        posts = _load_json(POSTS_FILE, [])
        for p in posts:
            if p["id"] == post_id:
                liked_by = p.get("liked_by", [])
                if session["username"] in liked_by:
                    return jsonify({"likes": p.get("likes", 0), "already_liked": True})
                p["likes"] = p.get("likes", 0) + 1
                p["liked_by"] = liked_by + [session["username"]]
                _save_json(POSTS_FILE, posts)
                return jsonify({"likes": p["likes"]})
    return jsonify({"error": "Post not found"}), 404


@app.route("/api/community/posts/<post_id>/unlike", methods=["POST"])
@_require_auth
def community_unlike_post(post_id):
    with DATA_LOCK:
        posts = _load_json(POSTS_FILE, [])
        for p in posts:
            if p["id"] == post_id:
                liked_by = p.get("liked_by", [])
                if session["username"] not in liked_by:
                    return jsonify({"likes": p.get("likes", 0)})
                p["likes"] = max(0, p.get("likes", 0) - 1)
                p["liked_by"] = [u for u in liked_by if u != session["username"]]
                _save_json(POSTS_FILE, posts)
                return jsonify({"likes": p["likes"]})
    return jsonify({"error": "Post not found"}), 404


@app.route("/api/community/posts/<post_id>", methods=["DELETE"])
@_require_auth
def community_delete_post(post_id):
    users = _load_json_locked(USERS_FILE, {})
    u = users.get(session["username"], {})
    if not u.get("admin"):
        return jsonify({"error": "需要管理员权限"}), 403
    with DATA_LOCK:
        posts = _load_json(POSTS_FILE, [])
        posts = [p for p in posts if p["id"] != post_id]
        _save_json(POSTS_FILE, posts)
    return jsonify({"message": "已删除"})


@app.route("/api/community/my-posts", methods=["GET"])
@_require_auth
def my_posts():
    posts = _load_json_locked(POSTS_FILE, [])
    mine = [p for p in posts if p.get("author") == session["username"]]
    return jsonify(mine)


@app.route("/api/community/posts/by-panorama", methods=["GET"])
def community_posts_by_panorama():
    panorama_url = request.args.get("panorama_url", "").strip()
    if not panorama_url:
        return jsonify({"error": "请提供 panorama_url 参数"}), 400

    from urllib.parse import urlparse
    parsed = urlparse(panorama_url)
    path = parsed.path if parsed.path else panorama_url

    posts = _load_json_locked(POSTS_FILE, [])
    matched = [p for p in posts if p.get("original_pano", "") == path]

    return jsonify({
        "panorama_url": path,
        "posts": matched,
        "count": len(matched)
    })


# ═══════════════════════════════════════════
#  Projects (background generation)
# ═══════════════════════════════════════════
@app.route("/api/projects", methods=["POST"])
@_require_auth
def create_project():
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

    # Submit generation to 速创 API
    image_urls = None
    image_file = request.files.get("file")
    panorama_file_url = request.form.get("panorama_file_url", "").strip()

    if image_file and image_file.filename:
        image_data = image_file.read()
        try:
            public_url = _upload_to_hosting(image_data, image_file.filename)
            image_urls = [public_url]
        except requests.RequestException as e:
            return jsonify({"error": f"图床上传失败: {str(e)}"}), 500
    elif panorama_file_url:
        local_path = _safe_path(panorama_file_url)
        if local_path and os.path.exists(local_path):
            try:
                with open(local_path, "rb") as f:
                    image_data = f.read()
                public_url = _upload_to_hosting(image_data, os.path.basename(local_path))
                image_urls = [public_url]
            except requests.RequestException as e:
                return jsonify({"error": f"图床上传失败: {str(e)}"}), 500

    try:
        result = _submit_task(prompt, size, image_urls)
    except requests.RequestException as e:
        return jsonify({"error": f"API请求失败: {str(e)}"}), 500

    if result.get("code") != 200:
        return jsonify({"error": result.get("msg", "提交任务失败")}), 500

    task_id = result["data"]["id"]
    project_id = uuid.uuid4().hex[:12]
    project = {
        "id": project_id,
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

    with DATA_LOCK:
        projects = _load_json(PROJECTS_FILE, [])
        projects.insert(0, project)
        _save_json(PROJECTS_FILE, projects)

    return jsonify(project)


@app.route("/api/projects", methods=["GET"])
@_require_auth
def list_projects():
    projects = _load_json_locked(PROJECTS_FILE, [])
    mine = [p for p in projects if p.get("username") == session["username"]]
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 8, type=int)
    total = len(mine)
    start = (page - 1) * per_page
    items = mine[start:start + per_page]
    return jsonify({
        "items": items,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": max(1, -(-total // per_page))
    })


@app.route("/api/projects/<project_id>/status", methods=["GET"])
@_require_auth
def project_status(project_id):
    projects = _load_json_locked(PROJECTS_FILE, [])
    project = None
    for p in projects:
        if p.get("id") == project_id and p.get("username") == session["username"]:
            project = p
            break
    if not project:
        return jsonify({"error": "项目未找到"}), 404

    if project.get("status") == "generating":
        try:
            result = _query_result(project["task_id"])
        except requests.RequestException:
            return jsonify({"status": "generating"})

        code = result.get("code")
        data = result.get("data", {})
        if code == 200:
            status = data.get("status", -1)
            result_list = data.get("result", [])
            if status == 2 and result_list:
                png_url = result_list[0]
                try:
                    jpg_url = _convert_to_jpg(png_url)
                except Exception:
                    jpg_url = png_url
                with DATA_LOCK:
                    projs = _load_json(PROJECTS_FILE, [])
                    for pp in projs:
                        if pp.get("id") == project_id:
                            pp["status"] = "done"
                            pp["result_url"] = jpg_url
                            _save_json(PROJECTS_FILE, projs)
                            break
                project["status"] = "done"
                project["result_url"] = jpg_url
            elif status == -1 and data.get("message"):
                # Failed
                with DATA_LOCK:
                    projs = _load_json(PROJECTS_FILE, [])
                    for pp in projs:
                        if pp.get("id") == project_id:
                            pp["status"] = "failed"
                            _save_json(PROJECTS_FILE, projs)
                            break
                project["status"] = "failed"

    return jsonify(project)


@app.route("/api/projects/<project_id>", methods=["DELETE"])
@_require_auth
def delete_project(project_id):
    with DATA_LOCK:
        projects = _load_json(PROJECTS_FILE, [])
        projects = [p for p in projects if not (p.get("id") == project_id and p.get("username") == session["username"])]
        _save_json(PROJECTS_FILE, projects)
    return jsonify({"message": "已删除"})


def _periodic_cleanup():
    """Background thread for periodic cleanup tasks."""
    while True:
        time.sleep(60 * 30)  # every 30 minutes
        try:
            _cleanup_temp_files()
            _cleanup_sessions()
        except Exception as e:
            print(f"[ERROR] Cleanup failed: {e}")


_cleanup_thread = threading.Thread(target=_periodic_cleanup, daemon=True)
_cleanup_thread.start()


if __name__ == "__main__":
    print(f"API KEY configured: {'Yes' if API_KEY else 'No'}")
    print("Starting server at http://127.0.0.1:5000")
    app.run(debug=False, host="127.0.0.1", port=5000)
