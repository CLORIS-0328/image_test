# AGENTS.md

This file provides guidance to Codex (Codex.ai/code) when working with code in this repository.

## Project Overview

"你的清华SIGS" — AI-powered campus design platform for Tsinghua SIGS. Flask full-stack app integrating AI image generation (速创 API), 360° panorama viewer (Three.js), interactive campus map (Leaflet), LLM-guided AI design agent (OpenAI-compatible), user auth, community sharing, researcher workflow, and background project generation.

## Commands

```bash
# Install (uv, recommended)
uv sync

# Install (pip, legacy)
pip install -r requirements.txt

# Configure
cp .env.example .env   # then edit: SUCHUANG_API_KEY, LLM_API_KEY, LLM_BASE_URL, LLM_MODEL

# Run (development)
python app.py           # http://127.0.0.1:5000

# Run (production, multi-worker)
gunicorn -c gunicorn_config.py app:app

# Initialize/reset database
python -c "from database import init_db; init_db()"

# Migrate legacy JSON data to SQLite
python migrate_data.py
```

## Architecture

### Single-file SPA with multi-module backend

```
app.py              # Flask main (1626 lines, 28 routes) — all business logic
config.py           # API keys, URLs, constants from env vars
database.py         # SQLite layer — thread-local connections, all CRUD
async_tasks.py      # ThreadPoolExecutor for non-blocking LLM calls
carbon_eval.py      # LLM vision: before/after campus carbon-impact comparison
rate_limit.py       # File-based rate limiting (cross-worker via fcntl/locks)
templates/
  sigs.html         # Main SPA (2944 lines) — inline CSS/JS, no build tools
  map.html          # Standalone map page
  index.html        # Legacy image generation tool
  nano.html         # 4K upscaling tool
  panorama.html     # Standalone panorama viewer
  convert.html      # PNG→JPG format converter
```

### Database (SQLite at `data/app.db`)

Thread-local connections with WAL mode for Gunicorn concurrency. Tables:
- `users` — username, password_hash (bcrypt), admin, survey_completed, researcher
- `community_posts` — id, author, prompt, image_url, original_pano, point_id, source ('game'/'researcher'/'researcher_agent')
- `post_likes` — post_id + username composite PK
- `projects` — id, username, prompt, panorama_url, design_summary, task_id, status, result_url
- `surveys` — survey responses with username + timestamp

All data files (`data/`), `static/`, and `panorama_images/` are gitignored.

### SPA Routing (sigs.html)

Hash-based routing: `#auth` → `#welcome` → `#map` → `#community` → `#researcher` → `#admin`

`state` object on `window.state` holds all application state. Navigation via `navigate(route)` → `renderPage()`. Module scripts are used for Three.js rendering; variables shared via `window.*` (module scope is isolated from inline scripts).

### Key Flows

**Game design flow**: Map point click → `openPano()` → panorama viewer → "设计编辑模式" button → `setMode('design')` → agent sidebar opens → 3-round LLM-guided conversation → confirm → `_compile_final_prompt()` → `/api/projects` → polls every 8s → result loads into panorama viewer

**Researcher flow**: Welcome "研究员入口" (only if `researcher: true`) → map selection → panorama with 2-entry panel (voice/text OR agent-guided) → all results auto-shared to researcher collection with `source='researcher'`

**Agent chat protocol**: Backend sends async LLM task → returns `async_task_id` immediately → frontend polls `action:"poll"` every 2s (up to 120 times). LLM must return JSON: `{"text":"...", "options":[...], "goal":{...}}`. System prompts in CN and EN (`SYSTEM_PROMPT` / `SYSTEM_PROMPT_EN`) selected by `lang` parameter.

**Image generation**: FormData POST to `/api/projects` → 速创 API `/api/async/image_gpt` → returns `task_id` → polling `/api/projects/<id>/status` → downloads result → converts PNG to JPG

### Campus Panorama Data

166 equirectangular 360° photos from 4 collection batches. `coordinates.csv` maps `SETID_NUM,lat,lon,alt` → file at `panorama_images/panorama_images_{SETID}/{NUM}.jpg`. Served via `/panorama_images/<path>` and indexed at `/api/map/points`.

### Agent Sessions

Persisted to `data/agent_sessions/{uuid}.json` with expiration cleanup (1 hour default). `AgentSession` class has save/load methods. Each session tracks messages (OpenAI format), goal_fields, round, phase, language.

## Key Gotchas

- **Module script isolation**: `<script type="module">` variables are invisible to inline `<script>` tags. Functions like `clearNavSprites()` must be explicitly exposed via `window.clearNavSprites = clearNavSprites`.
- **Lang parameter must be in all agent requests**: `startAgent()` does its own fetch (not through `callAgent()`), so `lang` must be added there too — it's easy to miss when adding new agent call sites.
- **`data/` is gitignored**: The SQLite database and user data are not committed. New environments need `init_db()` run first.
- **Image hosting for 速创 API**: The API only accepts HTTP URLs. Local images must be uploaded to a public host (tmpfiles.org, catbox.moe) first. China firewall blocks tmpfiles.org.
- **Panorama viewer**: Three.js `SphereGeometry` with texture on `BackSide`. Requires `texture.repeat.x = -1` to fix mirroring. All panorama UI elements must be `<body>` direct children (not inside positioned parents) or `position:fixed` breaks.
- **Rate limiting**: Agent endpoints limited to 10 req/min per IP for start/reply/revise, 60/min for poll.
