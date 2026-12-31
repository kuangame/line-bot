import os
import re
import hmac
import hashlib
import base64
import json
import math
import shutil
import asyncio
import tempfile
import time
import threading
import requests
from pathlib import Path
from fastapi import FastAPI, Request, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse
from collections import deque

app = FastAPI()

# ── 環境設定 ────────────────────────────────────────────────────
LINE_SECRET    = os.environ.get("LINE_SECRET", "")
LINE_TOKEN     = os.environ.get("LINE_TOKEN", "")
LINE_CHANNEL_ID = os.environ.get("LINE_CHANNEL_ID", "").strip()   # 有設定就用 ID + secret 自動取得 token
LINE_TOKEN_URL  = "https://api.line.me/oauth2/v3/token"           # stateless channel access token
LINE_TOKEN_REFRESH_MARGIN = 60   # 秒；到期前多久提前刷新
MINIMAX_KEY    = os.environ.get("MINIMAX_KEY", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
ANTHROPIC_MODEL   = os.environ.get("ANTHROPIC_MODEL", "").strip() or "claude-sonnet-5-6"
ANTHROPIC_TIMEOUT    = 18.0   # 秒；單次請求上限，留時間給 MiniMax 備援
ANTHROPIC_TOTAL_BUDGET = 20.0 # 秒；Claude 含一次重試的總時間上限
ANTHROPIC_RETRY_DELAY  = 0.5  # 秒；暫時性錯誤重試前等待
ANTHROPIC_MAX_TOKENS = 4096   # 含思考空間
ADMIN_USER_IDS = [i.strip() for i in os.environ.get("ADMIN_USER_ID", "").split(",") if i.strip()]
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
GITHUB_TOKEN   = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPO    = "kuangame/line-bot"
GITHUB_BRANCH  = "main"

BUFFER_SECONDS    = 5
DONE_KEYWORD      = "/done"
RATE_LIMIT_COUNT  = 10
RATE_LIMIT_WINDOW = 60

# ── 狀態儲存（in-memory） ────────────────────────────────────────
_pending_messages: dict[str, list[str]] = {}
_pending_tokens:   dict[str, str]       = {}
_pending_tasks:    dict[str, asyncio.Task] = {}
_human_mode:       dict[str, float]     = {}   # {user_id: 接管開始時間}；不會自動過期，只能後台解除或顧客 /done
_rate_timestamps:  dict[str, deque]     = {}
_rate_warned:      set[str]             = set()
_recent_users:     dict[str, dict]      = {}   # {user_id: {last_msg, timestamp}}
_takeover_users:   dict[str, dict]      = {}   # 被接管過的用戶（需手動刪除）
_user_profiles:    dict[str, str]       = {}   # {user_id: display_name} 快取

# ── Config ───────────────────────────────────────────────────────
LOCAL_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"   # 隨部署一起的備援
CONFIG_RETRY_INTERVAL = 60   # 秒；用本機備援時，收到訊息最快多久重試一次 GitHub

_config: dict = {"restaurant_info": "", "keyword_replies": []}
_config_sha: str = ""
_config_source: str = "none"   # github / github-public / local / admin / none
_config_last_remote_try: float = 0.0
_config_retry_lock = threading.Lock()

def _gh_headers() -> dict:
    return {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
    }

def _valid_config(data) -> bool:
    return isinstance(data, dict) and isinstance(data.get("restaurant_info", ""), str)

def _fetch_remote_config() -> tuple[dict, str, str] | None:
    """從 GitHub 讀 config.json，回傳 (config, sha, source)；失敗回 None，不寫入任何東西。"""
    attempts = []
    if GITHUB_TOKEN:
        attempts.append(("github", _gh_headers()))
    # repo 是公開的：沒有 token 或 token 失效時，改用不帶 Authorization 的請求
    attempts.append(("github-public", {"Accept": "application/vnd.github.v3+json"}))
    for source, headers in attempts:
        try:
            r = requests.get(
                f"https://api.github.com/repos/{GITHUB_REPO}/contents/config.json",
                headers=headers, timeout=10,
            )
            if r.status_code != 200:
                print(f"[config] GitHub 讀取失敗 source={source} status={r.status_code}")
                continue
            data = r.json()
            cfg = json.loads(base64.b64decode(data["content"]).decode())
            if not _valid_config(cfg):
                print(f"[config] GitHub 內容格式不正確 source={source}")
                continue
            return cfg, data["sha"], source
        except Exception as e:
            print(f"[config] GitHub 讀取失敗 source={source} error={type(e).__name__}")
    return None

def _load_local_config() -> dict | None:
    try:
        cfg = json.loads(LOCAL_CONFIG_PATH.read_text(encoding="utf-8"))
        if _valid_config(cfg):
            return cfg
        print("[config] 本機 config.json 格式不正確")
    except Exception as e:
        print(f"[config] 本機 config.json 讀取失敗 error={type(e).__name__}")
    return None

def _log_config_state(prefix: str = "[config]"):
    print(f"{prefix} source={_config_source} restaurant_info_chars={len(_config.get('restaurant_info') or '')} "
          f"keyword_rules={len(_config.get('keyword_replies') or [])}")

def load_config() -> bool:
    """GitHub 優先；失敗時保留已載入／後台編輯的設定，若還沒有任何客服資料才用本機 config.json。
    回傳是否成功從 GitHub 載入。"""
    global _config, _config_sha, _config_source, _config_last_remote_try
    _config_last_remote_try = time.time()
    remote = _fetch_remote_config()
    if remote:
        _config, _config_sha, _config_source = remote
        _log_config_state("[config] GitHub 載入成功")
        return True
    if (_config.get("restaurant_info") or "").strip():
        _log_config_state("[config] GitHub 載入失敗，保留現有設定")
        return False
    local = _load_local_config()
    if local is not None:
        _config, _config_source = local, "local"
        _log_config_state("[config] GitHub 載入失敗，改用本機 config.json")
    else:
        _log_config_state("[config] 警告：沒有任何客服設定")
    return False

def maybe_retry_remote_config():
    """啟動時遠端失敗而用本機備援時，收到訊息後有間隔地重試 GitHub。"""
    if _config_source not in ("local", "none"):
        return
    if time.time() - _config_last_remote_try < CONFIG_RETRY_INTERVAL:
        return
    if not _config_retry_lock.acquire(blocking=False):
        return
    try:
        if _config_source in ("local", "none") and time.time() - _config_last_remote_try >= CONFIG_RETRY_INTERVAL:
            load_config()
    finally:
        _config_retry_lock.release()

def _fetch_remote_sha() -> str:
    try:
        r = requests.get(
            f"https://api.github.com/repos/{GITHUB_REPO}/contents/config.json",
            headers=_gh_headers(), timeout=10,
        )
        if r.status_code == 200:
            return r.json().get("sha", "")
        print(f"[config] 取得 sha 失敗 status={r.status_code}")
    except Exception as e:
        print(f"[config] 取得 sha 失敗 error={type(e).__name__}")
    return ""

def _push_config(message: str) -> bool:
    global _config_sha
    if not GITHUB_TOKEN:
        print("[config] 未設定 GITHUB_TOKEN，設定只存在記憶體，未推送")
        return False
    if not _config_sha:
        # 啟動時用了本機備援，還沒有遠端 sha；更新既有檔案必須帶 sha
        _config_sha = _fetch_remote_sha()
    try:
        content = base64.b64encode(
            json.dumps(_config, ensure_ascii=False, indent=2).encode()
        ).decode()
        body: dict = {
            "message": message,
            "content": content,
            "branch": GITHUB_BRANCH,
        }
        if _config_sha:
            body["sha"] = _config_sha
        r = requests.put(
            f"https://api.github.com/repos/{GITHUB_REPO}/contents/config.json",
            headers=_gh_headers(), json=body, timeout=15,
        )
        if r.status_code in (200, 201):
            _config_sha = r.json()["content"]["sha"]
            print("[config] 已推送到 GitHub")
            return True
        print(f"[config] 推送失敗 status={r.status_code}")
    except Exception as e:
        print(f"[config] 推送失敗 error={type(e).__name__}")
    return False

def upload_image_to_github(filename: str, content: bytes) -> str:
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", filename)
    path = f"images/{safe}"
    sha = None
    try:
        r = requests.get(
            f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}",
            headers=_gh_headers(), timeout=10,
        )
        if r.status_code == 200:
            sha = r.json()["sha"]
    except Exception:
        pass
    body: dict = {
        "message": f"upload image: {safe}",
        "content": base64.b64encode(content).decode(),
        "branch": GITHUB_BRANCH,
    }
    if sha:
        body["sha"] = sha
    r = requests.put(
        f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}",
        headers=_gh_headers(), json=body, timeout=30,
    )
    if r.status_code in (200, 201):
        return f"https://raw.githubusercontent.com/{GITHUB_REPO}/{GITHUB_BRANCH}/{path}"
    raise Exception(f"圖片上傳失敗：{r.status_code}")

# ── Startup ───────────────────────────────────────────────────────
@app.on_event("startup")
async def on_startup():
    load_config()
    _log_config_state("[startup] 客服設定")
    init_human_state()
    if LINE_CHANNEL_ID:
        print("[line-auth] mode=channel-id 使用 LINE_CHANNEL_ID + LINE_SECRET 自動取得 stateless channel access token")
        if not LINE_SECRET:
            print("[line-auth] 警告：未設定 LINE_SECRET，無法取得 token")
    else:
        print("[line-auth] mode=static-token 使用 LINE_TOKEN")
    if ANTHROPIC_API_KEY:
        print(f"[llm] provider=anthropic model={ANTHROPIC_MODEL} fallback=minimax")
    else:
        print("[llm] provider=minimax")

# ── Admin auth ────────────────────────────────────────────────────
def require_auth(request: Request):
    pw = request.headers.get("X-Admin-Password", "")
    if not ADMIN_PASSWORD or pw != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Unauthorized")

# ── 人工接管狀態持久化（Railway Volume） ─────────────────────────
# 只寫到 volume 上的 JSON 檔，絕不寫進 repo 的 config.json 或 GitHub（repo 是公開的）。
# 日誌只印路徑與筆數，不印檔案內容。
HUMAN_STATE_FILENAME = "human_state.json"
_human_state_path: str | None = None          # None = 不持久化，只存在記憶體
_human_state_lock = threading.RLock()          # 保護 _human_mode / _takeover_users 的修改與寫檔順序

def _resolve_human_state_path() -> tuple[str | None, str]:
    """回傳 (路徑, 來源)；空字串視為未設定。"""
    explicit = os.environ.get("HUMAN_STATE_PATH", "").strip()
    if explicit:
        return explicit, "HUMAN_STATE_PATH"
    volume = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    if volume:
        return os.path.join(volume, HUMAN_STATE_FILENAME), "RAILWAY_VOLUME_MOUNT_PATH"
    return None, ""

def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

def _parse_human_state(data) -> tuple[dict, dict, int]:
    """驗證檔案內容，回傳 (human_mode, takeover_users, 略過筆數)；整體結構錯誤時丟 ValueError。"""
    if not isinstance(data, dict):
        raise ValueError("top-level is not an object")
    hm_raw = data.get("human_mode", {})
    tu_raw = data.get("takeover_users", {})
    if not isinstance(hm_raw, dict) or not isinstance(tu_raw, dict):
        raise ValueError("human_mode / takeover_users is not an object")

    skipped = 0
    human_mode: dict[str, float] = {}
    for uid, started in hm_raw.items():
        if uid and _is_number(started):
            human_mode[uid] = float(started)
        else:
            skipped += 1

    takeover: dict[str, dict] = {}
    for uid, info in tu_raw.items():
        if not uid or not isinstance(info, dict):
            skipped += 1
            continue
        ts = info.get("timestamp")
        takeover[uid] = {
            "last_msg":     info["last_msg"] if isinstance(info.get("last_msg"), str) else "",
            "timestamp":    float(ts) if _is_number(ts) else human_mode.get(uid, 0.0),
            "display_name": info["display_name"] if isinstance(info.get("display_name"), str) else "",
        }
    # 接管中的用戶一定要有記錄，後台列表才看得到、才能解除
    for uid, started in human_mode.items():
        takeover.setdefault(uid, {"last_msg": "", "timestamp": started, "display_name": ""})
    return human_mode, takeover, skipped

def _backup_corrupt_file(path: str) -> str | None:
    """損壞的檔案先複製一份備份（不刪除），回傳備份路徑。"""
    base = f"{path}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}"
    backup, n = base, 1
    while os.path.exists(backup):
        backup = f"{base}-{n}"
        n += 1
    try:
        shutil.copy2(path, backup)
        return backup
    except Exception as e:
        print(f"[human-state] 警告：無法備份損壞的檔案 ({type(e).__name__}: {e})")
        return None

def _atomic_write_json(path: str, data: dict):
    """同目錄寫暫存檔 → fsync → os.replace；失敗時原檔不動。"""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=f".{os.path.basename(path)}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)   # 只清掉自己寫到一半的暫存檔
        except OSError:
            pass
        raise

def _save_human_state() -> bool:
    """把目前的接管狀態寫進檔案；失敗只記警告，記憶體狀態不變。"""
    path = _human_state_path
    if not path:
        return False
    with _human_state_lock:
        data = {
            "version":        1,
            "human_mode":     dict(_human_mode),
            "takeover_users": {uid: dict(info) for uid, info in _takeover_users.items()},
        }
        try:
            _atomic_write_json(path, data)
            return True
        except Exception as e:
            print(f"[human-state] 警告：寫入失敗，狀態仍保留在記憶體 ({type(e).__name__}: {e})")
            return False

def _load_human_state(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        print("[human-state] 檔案尚不存在，以空狀態啟動")
        return
    except Exception as e:
        print(f"[human-state] 警告：無法讀取檔案，以空狀態啟動 ({type(e).__name__}: {e})")
        return

    try:
        human_mode, takeover, skipped = _parse_human_state(json.loads(raw))
    except Exception as e:
        backup = _backup_corrupt_file(path)
        where = f"，原檔已備份到 {backup}" if backup else ""
        print(f"[human-state] 警告：檔案損壞，以空狀態啟動{where} ({type(e).__name__})")
        return

    with _human_state_lock:
        _human_mode.clear()
        _human_mode.update(human_mode)
        _takeover_users.clear()
        _takeover_users.update(takeover)
    note = f" skipped={skipped}" if skipped else ""
    print(f"[human-state] loaded active={len(human_mode)} records={len(takeover)}{note}")

def init_human_state():
    """startup 時呼叫：決定路徑並載入；任何錯誤都不讓程式崩潰。"""
    global _human_state_path
    path, source = _resolve_human_state_path()
    if path and os.path.realpath(path) == os.path.realpath(LOCAL_CONFIG_PATH):
        print("[human-state] 警告：路徑指向 repo 的 config.json，拒絕使用；persistence disabled")
        path = None
    _human_state_path = path
    if not path:
        print("[human-state] persistence disabled (HUMAN_STATE_PATH / RAILWAY_VOLUME_MOUNT_PATH 未設定)，接管狀態只存在記憶體")
        return
    print(f"[human-state] persistence enabled path={path} (from {source})")
    try:
        _load_human_state(path)
    except Exception as e:
        print(f"[human-state] 警告：載入失敗，以空狀態啟動 ({type(e).__name__})")

# ── 人工模式 ──────────────────────────────────────────────────────
def is_human_mode(user_id: str) -> bool:
    # 接管不會自動過期：只有後台「解除」或顧客傳送 /done 才會結束
    return user_id in _human_mode

def enable_human_mode(user_id: str):
    with _human_state_lock:
        _human_mode[user_id] = time.time()
    display_name = fetch_display_name(user_id)   # 可能打 LINE API，不放在 lock 裡
    with _human_state_lock:
        info = _recent_users.get(user_id, {"last_msg": "", "timestamp": time.time()}).copy()
        info["display_name"] = display_name
        _takeover_users[user_id] = info
        _save_human_state()
    print(f"[human] {user_id} 進入人工模式")

def disable_human_mode(user_id: str):
    with _human_state_lock:
        _human_mode.pop(user_id, None)
        _save_human_state()
    print(f"[human] {user_id} 解除人工模式")

def remove_takeover_record(user_id: str):
    with _human_state_lock:
        _human_mode.pop(user_id, None)
        _takeover_users.pop(user_id, None)
        _recent_users.pop(user_id, None)
        _save_human_state()

# ── Rate limit ────────────────────────────────────────────────────
def is_rate_limited(user_id: str) -> bool:
    now = time.time()
    q = _rate_timestamps.setdefault(user_id, deque())
    while q and now - q[0] > RATE_LIMIT_WINDOW:
        q.popleft()
    if len(q) >= RATE_LIMIT_COUNT:
        return True
    q.append(now)
    _rate_warned.discard(user_id)
    return False

# ── LINE 工具 ─────────────────────────────────────────────────────
def verify_signature(body: bytes, signature: str) -> bool:
    mac = hmac.new(LINE_SECRET.encode(), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(mac).decode(), signature)

_line_token_lock = threading.Lock()
_line_token: str = ""
_line_token_expires_at: float = 0.0   # time.monotonic() 基準

def _fetch_line_token() -> tuple[str, float] | None:
    """向 LINE 取得 stateless channel access token。失敗回 None，只記錄狀態碼 / 例外類型。"""
    if not LINE_SECRET:
        print("[line-auth] 無法取得 token：未設定 LINE_SECRET")
        return None
    try:
        r = requests.post(
            LINE_TOKEN_URL,
            data={"grant_type": "client_credentials", "client_id": LINE_CHANNEL_ID, "client_secret": LINE_SECRET},
            timeout=10,
        )
    except Exception as e:
        print(f"[line-auth] 取得 token 失敗 error={type(e).__name__}")
        return None
    if r.status_code != 200:
        print(f"[line-auth] 取得 token 失敗 status={r.status_code}")
        return None
    try:
        data = r.json()
        token = data["access_token"]
        expires_in = float(data["expires_in"])
        if not isinstance(token, str) or not token or expires_in <= 0:
            raise ValueError("invalid token response")
    except Exception as e:
        print(f"[line-auth] token 回應格式不正確 error={type(e).__name__}")
        return None
    print(f"[line-auth] 已取得 channel access token expires_in={int(expires_in)}")
    return token, expires_in

def get_line_token(rejected: str | None = None) -> str:
    """回傳 LINE channel access token；取不到回空字串。

    未設定 LINE_CHANNEL_ID 時直接用 LINE_TOKEN。rejected 是剛被 LINE 回 401 的 token，
    要求換新；若其他執行緒已經換過，直接回傳新的。
    """
    global _line_token, _line_token_expires_at
    if not LINE_CHANNEL_ID:
        return LINE_TOKEN
    with _line_token_lock:
        now = time.monotonic()
        valid = bool(_line_token) and now < _line_token_expires_at
        if rejected is None:
            if valid and now < _line_token_expires_at - LINE_TOKEN_REFRESH_MARGIN:
                return _line_token
        elif valid and _line_token != rejected:
            return _line_token
        fetched = _fetch_line_token()
        if fetched:
            _line_token, expires_in = fetched
            _line_token_expires_at = time.monotonic() + expires_in
            return _line_token
        if rejected is None and valid:
            return _line_token   # 提前刷新失敗，舊 token 尚未過期，先繼續用
        if rejected is not None and _line_token == rejected:
            _line_token, _line_token_expires_at = "", 0.0
        return ""

def _line_request(method: str, url: str, headers: dict | None = None, **kwargs):
    """呼叫 LINE API。channel 模式下遇到 401 會刷新 token 並重試一次；取不到 token 回 None。"""
    send = requests.get if method == "GET" else requests.post
    token = get_line_token()
    if LINE_CHANNEL_ID and not token:
        return None
    resp = send(url, headers={**(headers or {}), "Authorization": f"Bearer {token}"}, **kwargs)
    if resp.status_code == 401 and LINE_CHANNEL_ID:
        new_token = get_line_token(rejected=token)
        if new_token and new_token != token:
            print("[line-auth] LINE API 回 401，已換新 token 重試一次")
            resp = send(url, headers={**(headers or {}), "Authorization": f"Bearer {new_token}"}, **kwargs)
    return resp

def fetch_display_name(user_id: str) -> str:
    if user_id in _user_profiles:
        return _user_profiles[user_id]
    try:
        r = _line_request("GET", f"https://api.line.me/v2/bot/profile/{user_id}", timeout=5)
        if r is not None and r.status_code == 200:
            name = r.json().get("displayName", "")
            _user_profiles[user_id] = name
            return name
    except Exception as e:
        print(f"[profile] {e}")
    return ""

def reply_messages(reply_token: str, messages: list):
    resp = _line_request(
        "POST",
        "https://api.line.me/v2/bot/message/reply",
        headers={"Content-Type": "application/json"},
        json={"replyToken": reply_token, "messages": messages[:5]},
        timeout=10,
    )
    if resp is None:
        print("[reply ERROR] 沒有可用的 LINE access token，未送出回覆")

def reply_text(reply_token: str, text: str):
    reply_messages(reply_token, [{"type": "text", "text": text}])

def push_text(user_id: str, text: str):
    resp = _line_request(
        "POST",
        "https://api.line.me/v2/bot/message/push",
        headers={"Content-Type": "application/json"},
        json={"to": user_id, "messages": [{"type": "text", "text": text}]},
        timeout=10,
    )
    if resp is None:
        print(f"[push_text ERROR] user={user_id} 沒有可用的 LINE access token")
    elif not resp.ok:
        print(f"[push_text ERROR] user={user_id} status={resp.status_code} body={resp.text}")

# ── 關鍵字比對 ────────────────────────────────────────────────────
def find_text_rule(user_msg: str) -> dict | None:
    """找第一個有文字回覆的關鍵字規則。"""
    msg_lower = user_msg.lower()
    for rule in _config.get("keyword_replies", []):
        if rule.get("message_type") not in ("text", "both"):
            continue
        if not rule.get("text"):
            continue
        for kw in rule.get("keywords", []):
            if kw.lower() in msg_lower:
                return rule
    return None

def find_images_in_text(text: str) -> list[str]:
    """掃描任意文字，找出所有命中關鍵字的圖片 URL（去重、最多 4 張）。"""
    text_lower = text.lower()
    found: list[str] = []
    seen: set[str] = set()
    for rule in _config.get("keyword_replies", []):
        url = rule.get("image_url")
        if not url or url in seen:
            continue
        for kw in rule.get("keywords", []):
            if kw.lower() in text_lower:
                found.append(url)
                seen.add(url)
                break
    return found[:4]

# ── 清理 Markdown 符號 ───────────────────────────────────────────
def strip_markdown(text: str) -> str:
    text = re.sub(r'^#{1,6}\s*', '', text, flags=re.MULTILINE)   # ## 標題
    text = re.sub(r'\*{1,3}([^*]+?)\*{1,3}', r'\1', text)        # **粗體** *斜體*
    text = re.sub(r'^\s*[*\-]\s+', '', text, flags=re.MULTILINE) # * - 列表
    return text.strip()

# ── 客服設定（兩個模型共用） ─────────────────────────────────────
FALLBACK_REPLY = "抱歉，系統暫時無法回應，請稍後再試，或直接來電 05-2398979。"

def get_system_prompt() -> str:
    """每次呼叫都讀最新的 _config（後台編輯／重新載入後立即生效）。"""
    return _config.get("restaurant_info") or ""

# ── MiniMax ───────────────────────────────────────────────────────
MINIMAX_ERROR_HINTS = {1002: "rate_limited", 1004: "auth_failed", 1008: "insufficient_balance",
                       2013: "invalid_params", 2049: "invalid_api_key"}

def ask_minimax(user_message: str) -> str:
    r = None
    try:
        r = requests.post(
            "https://api.minimax.io/v1/chat/completions",
            headers={"Authorization": f"Bearer {MINIMAX_KEY}", "Content-Type": "application/json"},
            json={
                "model": "MiniMax-M2.7",
                "messages": [
                    {"role": "system", "content": get_system_prompt()},
                    {"role": "user", "content": user_message},
                ],
            },
            timeout=30,
        )
        data = r.json()
        if data.get("choices"):
            content = data["choices"][0]["message"]["content"].strip()
            content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
            return strip_markdown(content)
        if data.get("reply"):
            return strip_markdown(data["reply"].strip())
        base = data.get("base_resp") if isinstance(data.get("base_resp"), dict) else {}
        code = base.get("status_code")
        print(f"[minimax] error http={r.status_code} base_resp={code} hint={MINIMAX_ERROR_HINTS.get(code, '-')}")
    except Exception as e:
        print(f"[minimax] exception type={type(e).__name__} http={getattr(r, 'status_code', None)}")
    return FALLBACK_REPLY

# ── Anthropic Claude ──────────────────────────────────────────────
_anthropic_client = None

def _get_anthropic_client():
    global _anthropic_client
    if _anthropic_client is None:
        import anthropic  # 延遲匯入：沒有金鑰時不需要 SDK
        _anthropic_client = anthropic.Anthropic(
            api_key=ANTHROPIC_API_KEY,
            timeout=ANTHROPIC_TIMEOUT,
            max_retries=0,   # 重試由 ask_claude 控制，才能限制總等待時間
        )
    return _anthropic_client

def _anthropic_error_info(e: Exception) -> str:
    """只取安全的錯誤分類，不記錄訊息內容或回應全文。"""
    status = getattr(e, "status_code", None)
    body = getattr(e, "body", None)
    err = body.get("error") if isinstance(body, dict) else None
    err_type = err.get("type") if isinstance(err, dict) else None
    msg = (err.get("message") or "") if isinstance(err, dict) else ""
    info = f"type={type(e).__name__} status={status} error_type={err_type}"
    if "credit balance" in msg.lower():
        info += " category=credit_balance_too_low"
    return info

def _is_transient_anthropic_error(e: Exception) -> bool:
    import anthropic
    if isinstance(e, anthropic.APITimeoutError):
        return False   # 已等滿一次逾時，直接退回 MiniMax
    if isinstance(e, anthropic.APIConnectionError):
        return True
    status = getattr(e, "status_code", None)
    return isinstance(status, int) and (status == 429 or status >= 500)

def ask_claude(user_message: str, system_prompt: str) -> str:
    """呼叫 Claude；任何失敗都 raise，由 ask_llm 改走 MiniMax。
    暫時性錯誤（連線、429、5xx）在總時間 ANTHROPIC_TOTAL_BUDGET 內快速重試一次。"""
    deadline = time.monotonic() + ANTHROPIC_TOTAL_BUDGET
    attempt = 0
    while True:
        attempt += 1
        timeout = min(ANTHROPIC_TIMEOUT, max(deadline - time.monotonic(), 1.0))
        try:
            response = _get_anthropic_client().messages.create(
                model=ANTHROPIC_MODEL,
                max_tokens=ANTHROPIC_MAX_TOKENS,
                system=system_prompt,
                messages=[{"role": "user", "content": user_message}],
                timeout=timeout,
            )
            break
        except Exception as e:
            remaining = deadline - time.monotonic()
            if attempt == 1 and _is_transient_anthropic_error(e) and remaining > ANTHROPIC_RETRY_DELAY + 3:
                print(f"[anthropic] transient error {_anthropic_error_info(e)} → retry once")
                time.sleep(ANTHROPIC_RETRY_DELAY)
                continue
            raise
    # 只取 text blocks，thinking 不回給客人
    text = "".join(b.text for b in response.content if b.type == "text")
    text = strip_markdown(text)
    if not text:
        raise ValueError(f"empty reply (stop_reason={response.stop_reason})")
    return text

def ask_llm(user_message: str) -> str:
    system_prompt = get_system_prompt()
    if not system_prompt.strip():
        # 沒有客服資料時不讓模型以一般助理身分回答
        print(f"[llm] 沒有客服設定 source={_config_source}，回覆預設訊息")
        return FALLBACK_REPLY
    print(f"[llm] config source={_config_source} restaurant_info_chars={len(system_prompt)}")
    if ANTHROPIC_API_KEY:
        try:
            reply = ask_claude(user_message, system_prompt)
            print(f"[anthropic] reply ok model={ANTHROPIC_MODEL}")
            return reply
        except Exception as e:
            print(f"[anthropic] failed {_anthropic_error_info(e)} → fallback minimax")
    return ask_minimax(user_message)

# ── Buffer ────────────────────────────────────────────────────────
async def process_buffered(user_id: str):
    try:
        await asyncio.sleep(BUFFER_SECONDS)
    except asyncio.CancelledError:
        return

    messages    = _pending_messages.pop(user_id, [])
    reply_token = _pending_tokens.pop(user_id, None)
    _pending_tasks.pop(user_id, None)

    if not messages or not reply_token:
        return
    if is_human_mode(user_id):
        return

    combined = "\n".join(messages)
    await asyncio.to_thread(maybe_retry_remote_config)

    # 文字：關鍵字優先，否則走 AI
    text_rule = find_text_rule(combined)
    if text_rule:
        reply_text_content = text_rule["text"]
    else:
        try:
            reply_text_content = await asyncio.to_thread(ask_llm, combined)
        except Exception as e:
            print(f"[error] {e}")
            await asyncio.to_thread(
                reply_text, reply_token,
                "抱歉，系統暫時無法回應，請稍後再試，或直接來電 05-2398979。"
            )
            return

        HANDOFF_PHRASES = ["幫您轉交給專人", "轉交給專人處理"]
        if any(p in reply_text_content for p in HANDOFF_PHRASES):
            enable_human_mode(user_id)
            if ADMIN_USER_IDS:
                name = fetch_display_name(user_id) or "顧客"
                msg = f"⚠️ {name} 需要真人服務\n\n最後訊息：{combined[:80]}\n\n請至後台處理：\nhttps://web-production-5c2ea.up.railway.app/admin"
                for admin_id in ADMIN_USER_IDS:
                    asyncio.create_task(asyncio.to_thread(push_text, admin_id, msg))

    # 圖片：掃描 AI/關鍵字的回覆文字，自動附上提到的包廂/圖片
    image_urls = find_images_in_text(reply_text_content)

    # 組合並發送（1 則文字 + 最多 4 張圖）
    line_msgs: list = [{"type": "text", "text": reply_text_content}]
    for url in image_urls:
        line_msgs.append({"type": "image", "originalContentUrl": url, "previewImageUrl": url})

    await asyncio.to_thread(reply_messages, reply_token, line_msgs[:5])

# ── Webhook ───────────────────────────────────────────────────────
@app.post("/webhook")
async def webhook(request: Request):
    signature = request.headers.get("X-Line-Signature", "")
    body = await request.body()

    if not verify_signature(body, signature):
        raise HTTPException(status_code=400, detail="Invalid signature")

    events = json.loads(body).get("events", [])
    for event in events:
        if event["type"] != "message" or event["message"]["type"] != "text":
            continue

        user_id     = event["source"]["userId"]
        user_msg    = event["message"]["text"].strip()
        reply_token = event["replyToken"]

        _recent_users[user_id] = {"last_msg": user_msg[:60], "timestamp": time.time()}

        if is_rate_limited(user_id):
            if user_id not in _rate_warned:
                _rate_warned.add(user_id)
                await asyncio.to_thread(reply_text, reply_token, "您傳送訊息的速度太快，請稍後再試。")
            continue

        if user_msg == "/myid":
            await asyncio.to_thread(reply_text, reply_token, f"你的 LINE User ID：\n{user_id}")
            continue

        if user_msg == DONE_KEYWORD:
            disable_human_mode(user_id)
            await asyncio.to_thread(reply_text, reply_token, "已恢復 AI 自動回覆。")
            continue

        if is_human_mode(user_id):
            continue

        _pending_messages.setdefault(user_id, []).append(user_msg)
        _pending_tokens[user_id] = reply_token

        if user_id in _pending_tasks:
            _pending_tasks[user_id].cancel()
        _pending_tasks[user_id] = asyncio.create_task(process_buffered(user_id))

    return {"status": "ok"}

# ── Admin API ─────────────────────────────────────────────────────
@app.get("/admin/config")
def api_get_config(request: Request):
    require_auth(request)
    return _config

@app.post("/admin/config")
async def api_update_config(request: Request):
    require_auth(request)
    global _config, _config_source
    _config = await request.json()
    _config_source = "admin"
    ok = _push_config("update config via admin panel")
    return {"ok": ok}

@app.post("/admin/upload")
async def api_upload(request: Request, file: UploadFile = File(...)):
    require_auth(request)
    content = await file.read()
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(400, "圖片不能超過 5MB")
    url = await asyncio.to_thread(upload_image_to_github, file.filename, content)
    return {"url": url}

@app.post("/admin/reload")
def api_reload(request: Request):
    require_auth(request)
    ok = load_config()
    return {"ok": ok, "source": _config_source}

@app.post("/admin/test-notify")
def api_test_notify(request: Request):
    require_auth(request)
    if not ADMIN_USER_IDS:
        return {"ok": False, "error": "ADMIN_USER_ID 環境變數未設定"}
    for admin_id in ADMIN_USER_IDS:
        push_text(admin_id, "✅ 通知測試成功！LINE Bot 管理員通知正常運作。")
    return {"ok": True, "sent_to": ADMIN_USER_IDS}

@app.get("/admin/humans")
def api_list_humans(request: Request):
    require_auth(request)
    return [
        {
            "user_id":      uid,
            "display_name": info.get("display_name", ""),
            "last_msg":     info["last_msg"],
            "timestamp":    info["timestamp"],
            "human_mode":   is_human_mode(uid),
        }
        for uid, info in sorted(_takeover_users.items(), key=lambda x: -x[1]["timestamp"])
    ]

@app.post("/admin/humans/{user_id}")
def api_enable_human(user_id: str, request: Request):
    require_auth(request)
    enable_human_mode(user_id)
    return {"ok": True}

@app.delete("/admin/humans/{user_id}")
def api_disable_human(user_id: str, request: Request):
    require_auth(request)
    disable_human_mode(user_id)
    return {"ok": True}

@app.delete("/admin/humans/{user_id}/remove")
def api_remove_human(user_id: str, request: Request):
    require_auth(request)
    disable_human_mode(user_id)
    remove_takeover_record(user_id)
    return {"ok": True}

@app.get("/admin/versions")
def api_list_versions(request: Request):
    require_auth(request)
    if not GITHUB_TOKEN:
        return []
    try:
        r = requests.get(
            f"https://api.github.com/repos/{GITHUB_REPO}/commits",
            headers=_gh_headers(),
            params={"path": "config.json", "per_page": 20},
            timeout=10,
        )
        if r.status_code == 200:
            return [{
                "sha":     c["sha"],
                "message": c["commit"]["message"],
                "date":    c["commit"]["committer"]["date"],
            } for c in r.json()]
    except Exception as e:
        print(f"[versions] {e}")
    return []

@app.post("/admin/versions/{commit_sha}/restore")
def api_restore_version(commit_sha: str, request: Request):
    require_auth(request)
    global _config, _config_source
    try:
        r = requests.get(
            f"https://api.github.com/repos/{GITHUB_REPO}/contents/config.json",
            headers=_gh_headers(),
            params={"ref": commit_sha},
            timeout=10,
        )
        if r.status_code == 200:
            _config = json.loads(base64.b64decode(r.json()["content"]).decode())
            _config_source = "admin"
            ok = _push_config(f"restore: revert to {commit_sha[:7]}")
            return {"ok": ok, "config": _config}
    except Exception as e:
        print(f"[restore] {e}")
    return {"ok": False}

# ── Admin 頁面 ────────────────────────────────────────────────────
@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return ADMIN_HTML

@app.get("/")
def root():
    return {"status": "LINE Bot is running"}


ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="zh-TW">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>新象園後台</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #111; color: #e0e0e0; min-height: 100vh; }
.login-wrap { display: flex; justify-content: center; align-items: center; min-height: 100vh; }
.login-box { background: #1e1e1e; border-radius: 16px; padding: 36px; width: 320px; border: 1px solid #2a2a2a; }
.login-box h1 { font-size: 20px; margin-bottom: 24px; color: #fff; text-align: center; }
input, textarea, select { width: 100%; padding: 10px 14px; border: 1px solid #333; border-radius: 8px; background: #2a2a2a; color: #e0e0e0; font-size: 14px; margin-bottom: 12px; outline: none; }
input:focus, textarea:focus, select:focus { border-color: #4ade80; }
textarea { resize: vertical; font-family: 'Courier New', monospace; line-height: 1.5; }
.acc-body textarea { min-height: 200px; }
button { padding: 10px 20px; border: none; border-radius: 8px; cursor: pointer; font-size: 14px; font-weight: 600; transition: opacity .15s; }
button:hover { opacity: .85; }
.btn-green { background: #4ade80; color: #000; }
.btn-red { background: #ef4444; color: #fff; }
.btn-sm { padding: 5px 12px; font-size: 12px; }
.btn-outline { background: transparent; border: 1px solid #444; color: #ccc; }
.btn-full { width: 100%; }
header { background: #1a1a1a; padding: 14px 20px; display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #222; position: sticky; top: 0; z-index: 10; }
header h1 { font-size: 16px; color: #fff; }
.tabs { display: flex; background: #161616; border-bottom: 1px solid #222; }
.tab { padding: 13px 20px; cursor: pointer; font-size: 14px; color: #777; border-bottom: 2px solid transparent; }
.tab.active { color: #4ade80; border-bottom-color: #4ade80; }
.container { max-width: 720px; margin: 0 auto; padding: 20px; }
.section-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; }
.section-title { font-size: 15px; font-weight: 600; color: #fff; }
.card { background: #1e1e1e; border-radius: 10px; padding: 14px 16px; margin-bottom: 10px; border: 1px solid #2a2a2a; }
.card-header { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; }
.tags { display: flex; flex-wrap: wrap; gap: 6px; flex: 1; }
.tag { background: #2a2a2a; border-radius: 20px; padding: 2px 10px; font-size: 12px; color: #aaa; border: 1px solid #333; }
.card-preview { font-size: 12px; color: #666; margin-top: 8px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.type-badge { font-size: 11px; color: #4ade80; background: #1a3a22; border-radius: 4px; padding: 1px 6px; margin-right: 6px; }
.row { display: flex; gap: 8px; }
.empty { text-align: center; padding: 60px 0; color: #444; }
.overlay { display: none; position: fixed; inset: 0; background: rgba(0,0,0,.75); z-index: 50; justify-content: center; align-items: flex-start; padding: 20px; overflow-y: auto; }
.overlay.open { display: flex; }
.modal { background: #1e1e1e; border-radius: 14px; padding: 24px; width: 100%; max-width: 480px; margin: auto; border: 1px solid #2a2a2a; }
.modal h2 { font-size: 16px; color: #fff; margin-bottom: 18px; }
label { display: block; font-size: 12px; color: #888; margin-bottom: 4px; }
.img-preview { max-width: 100%; border-radius: 8px; margin-top: 8px; display: none; border: 1px solid #333; }
.upload-status { font-size: 12px; color: #888; margin-top: 4px; height: 16px; }
.toast { position: fixed; bottom: 24px; right: 20px; padding: 10px 18px; border-radius: 8px; font-size: 13px; font-weight: 600; z-index: 200; opacity: 0; transition: opacity .2s; pointer-events: none; }
.toast.show { opacity: 1; }
.hidden { display: none !important; }
.acc-card { background: #1e1e1e; border: 1px solid #2a2a2a; border-radius: 10px; margin-bottom: 8px; overflow: hidden; }
.acc-header { display: flex; justify-content: space-between; align-items: center; padding: 12px 16px; cursor: pointer; user-select: none; }
.acc-title-text { color: #fff; font-size: 14px; font-weight: 600; flex: 1; }
.acc-title-input { background: #2a2a2a; border: 1px solid #4ade80; border-radius: 4px; color: #4ade80; font-size: 14px; font-weight: 600; flex: 1; outline: none; padding: 2px 6px; display: none; }
.acc-edit-btn { background: none; border: none; color: #666; cursor: pointer; font-size: 12px; padding: 2px 4px; margin-left: 6px; border-radius: 4px; }
.acc-edit-btn:hover { color: #4ade80; background: #2a2a2a; }
.acc-arrow { color: #666; font-size: 11px; margin-left: 8px; }
.acc-body { display: none; padding: 0 16px 14px; }
.acc-body.open { display: block; }
@media (max-width: 600px) {
  .login-box { width: calc(100% - 32px); }
  header { padding: 12px 14px; }
  header h1 { font-size: 13px; }
  .tabs { overflow-x: auto; -webkit-overflow-scrolling: touch; scrollbar-width: none; }
  .tabs::-webkit-scrollbar { display: none; }
  .tab { padding: 12px 14px; font-size: 13px; white-space: nowrap; flex-shrink: 0; }
  .container { padding: 12px; }
  .section-header { flex-wrap: wrap; gap: 8px; }
  .section-header .row { flex-wrap: wrap; }
  .card-header { flex-wrap: wrap; }
  .btn-sm { padding: 8px 14px; font-size: 13px; }
  .overlay { padding: 0; align-items: flex-end; }
  .modal { border-radius: 16px 16px 0 0; max-height: 88vh; overflow-y: auto; margin: 0; }
  input, textarea, select { font-size: 16px; }
}
</style>
</head>
<body>

<div class="login-wrap" id="loginWrap">
  <div class="login-box">
    <h1>🏮 新象園後台</h1>
    <input type="password" id="pwInput" placeholder="管理密碼" />
    <p id="loginErr" style="color:#ef4444;font-size:12px;margin-bottom:10px;min-height:16px;"></p>
    <button class="btn-green btn-full" onclick="doLogin()">登入</button>
  </div>
</div>

<div id="appWrap" class="hidden">
  <header>
    <h1>🏮 新象園 LINE Bot 後台</h1>
    <button class="btn-outline btn-sm" onclick="doLogout()">登出</button>
  </header>
  <div class="tabs">
    <div class="tab active" onclick="switchTab('keywords')">關鍵字回覆</div>
    <div class="tab" onclick="switchTab('info')">餐廳資料</div>
    <div class="tab" onclick="switchTab('humans')">接管管理</div>
    <div class="tab" onclick="switchTab('versions')">版本記錄</div>
  </div>

  <div id="tab-keywords" class="container">
    <div class="section-header">
      <span class="section-title">關鍵字回覆規則</span>
      <div class="row" style="gap:8px">
        <button class="btn-outline btn-sm" onclick="reloadKeywords()">重新整理</button>
        <button class="btn-green btn-sm" onclick="openModal()">+ 新增規則</button>
      </div>
    </div>
    <div id="ruleList"></div>
    <div id="emptyMsg" class="empty hidden">尚無規則，點「新增規則」開始設定</div>
  </div>

  <div id="tab-info" class="container hidden">
    <div class="section-header">
      <span class="section-title">餐廳資料（AI 回覆依據）</span>
      <div class="row" style="gap:8px">
        <button class="btn-outline btn-sm" onclick="reloadInfo()">重新整理</button>
        <button class="btn-outline btn-sm" onclick="addInfoSection()">+ 新增段落</button>
      </div>
    </div>
    <p style="font-size:12px;color:#666;margin-bottom:12px">點段落標題展開編輯，每次儲存保留版本記錄</p>
    <div id="infoSections"></div>
    <button class="btn-green btn-full" style="margin-top:8px" onclick="saveInfo()">儲存餐廳資料</button>
  </div>

  <div id="tab-humans" class="container hidden">
    <div class="section-header">
      <span class="section-title">接管管理</span>
      <button class="btn-outline btn-sm" onclick="loadHumans()">重新整理</button>
    </div>
    <p style="font-size:12px;color:#666;margin-bottom:16px">點「接管」後 AI 停止回覆，由你透過 LINE OA Manager 直接服務顧客。接管不會自動解除，直到點擊「解除」或顧客傳送 /done，AI 才會繼續回覆。接管狀態保存在 Railway Volume，重新部署後仍會保留（未設定 Volume 時重啟會清空）。</p>
    <div id="humanList"></div>
  </div>

  <div id="tab-versions" class="container hidden">
    <div class="section-header">
      <span class="section-title">版本記錄</span>
      <button class="btn-outline btn-sm" onclick="loadVersions()">重新整理</button>
    </div>
    <p style="font-size:12px;color:#666;margin-bottom:16px">每次儲存都會產生一筆記錄，點「還原」可以回復到該版本。</p>
    <div id="versionList"></div>
  </div>
</div>

<div class="overlay" id="modalOverlay" onclick="closeOverlay(event)">
  <div class="modal">
    <h2 id="modalTitle">新增關鍵字規則</h2>
    <input type="hidden" id="editIdx" value="" />

    <label>觸發關鍵字（逗號分隔）</label>
    <input type="text" id="fKeywords" placeholder="菜單,menu,想看菜單" />

    <label>回覆類型</label>
    <select id="fType" onchange="updateTypeUI()">
      <option value="text">純文字</option>
      <option value="image">純圖片</option>
      <option value="both">文字＋圖片</option>
    </select>

    <div id="textSection">
      <label>回覆文字</label>
      <textarea id="fText" rows="3" placeholder="輸入回覆內容..."></textarea>
    </div>

    <div id="imageSection" class="hidden">
      <label>圖片（上傳或貼入 URL）</label>
      <input type="text" id="fImageUrl" placeholder="https://..." oninput="previewUrl()" />
      <input type="file" id="fImageFile" accept="image/*" onchange="handleUpload(event)" />
      <div class="upload-status" id="uploadStatus"></div>
      <img id="imgPreview" class="img-preview" />
    </div>

    <div class="row" style="margin-top:16px">
      <button class="btn-green" style="flex:1" onclick="saveRule()">儲存規則</button>
      <button class="btn-outline" onclick="closeModal()">取消</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
let pw = '';
let config = { restaurant_info: '', keyword_replies: [] };

// ── Auth ──────────────────────────────────────────────────────
function doLogin() {
  const input = document.getElementById('pwInput').value;
  fetch('/admin/config', { headers: { 'X-Admin-Password': input } })
    .then(r => { if (!r.ok) throw new Error('密碼錯誤'); return r.json(); })
    .then(data => {
      pw = input;
      config = data;
      document.getElementById('loginWrap').classList.add('hidden');
      document.getElementById('appWrap').classList.remove('hidden');
      renderInfoSections(config.restaurant_info || '');
      renderRules();
    })
    .catch(e => document.getElementById('loginErr').textContent = e.message);
}
document.getElementById('pwInput').addEventListener('keydown', e => { if (e.key === 'Enter') doLogin(); });

function doLogout() {
  pw = '';
  document.getElementById('appWrap').classList.add('hidden');
  document.getElementById('loginWrap').classList.remove('hidden');
  document.getElementById('pwInput').value = '';
}

// ── Tabs ──────────────────────────────────────────────────────
function switchTab(name) {
  const names = ['keywords','info','humans','versions'];
  document.querySelectorAll('.tab').forEach((el, i) => el.classList.toggle('active', names[i] === name));
  ['keywords','info','humans','versions'].forEach(n =>
    document.getElementById('tab-' + n).classList.toggle('hidden', n !== name)
  );
  if (name === 'humans') loadHumans();
  if (name === 'versions') loadVersions();
}

// ── Humans ────────────────────────────────────────────────────
function loadHumans() {
  fetch('/admin/humans', { headers: { 'X-Admin-Password': pw } })
    .then(r => r.json()).then(renderHumans);
}

function renderHumans(list) {
  const el = document.getElementById('humanList');
  if (!list.length) { el.innerHTML = '<div class="empty">目前沒有接管記錄</div>'; return; }
  el.innerHTML = list.map(u => `
    <div class="card">
      <div class="card-header">
        <div style="flex:1">
          <div style="font-size:12px;color:#888;margin-bottom:2px">${fmtAgo(u.timestamp)}</div>
          ${u.display_name ? `<div style="font-size:14px;color:#fff;font-weight:600;margin-bottom:2px">${u.display_name}</div>` : ''}
          <div style="font-size:12px;color:#777;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:180px">${u.last_msg}</div>
        </div>
        <div class="row" style="align-items:center;gap:6px">
          ${u.human_mode
            ? `<span style="color:#f59e0b;font-size:12px">人工中</span>
               <button class="btn-green btn-sm" onclick="setHuman('${u.user_id}',false)">解除</button>`
            : `<span style="color:#4ade80;font-size:12px">已解除</span>
               <button class="btn-outline btn-sm" onclick="setHuman('${u.user_id}',true)">接管</button>`
          }
          <button class="btn-red btn-sm" onclick="removeHuman('${u.user_id}')">刪除</button>
        </div>
      </div>
    </div>
  `).join('');
}

function setHuman(userId, enable) {
  fetch('/admin/humans/' + userId, {
    method: enable ? 'POST' : 'DELETE',
    headers: { 'X-Admin-Password': pw }
  }).then(r => r.json()).then(() => {
    showToast(enable ? '已接管，AI 暫停回覆' : '已解除，AI 恢復回覆');
    loadHumans();
  });
}

function removeHuman(userId) {
  if (!confirm('確定刪除這筆接管記錄？')) return;
  fetch('/admin/humans/' + userId + '/remove', {
    method: 'DELETE',
    headers: { 'X-Admin-Password': pw }
  }).then(r => r.json()).then(() => {
    showToast('已刪除');
    loadHumans();
  });
}

function fmtAgo(ts) {
  const s = Math.floor(Date.now() / 1000 - ts);
  if (s < 60) return s + ' 秒前';
  if (s < 3600) return Math.floor(s / 60) + ' 分鐘前';
  return Math.floor(s / 3600) + ' 小時前';
}

// ── API ───────────────────────────────────────────────────────
function api(path, method = 'GET', body = null) {
  return fetch('/admin' + path, {
    method,
    headers: { 'X-Admin-Password': pw, 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : null,
  }).then(r => r.json());
}

// ── Rules render ──────────────────────────────────────────────
function renderRules() {
  const rules = config.keyword_replies || [];
  document.getElementById('emptyMsg').classList.toggle('hidden', rules.length > 0);
  document.getElementById('ruleList').innerHTML = rules.map((r, i) => `
    <div class="card">
      <div class="card-header">
        <div class="tags">${r.keywords.map(k => `<span class="tag">${k}</span>`).join('')}</div>
        <div class="row">
          <button class="btn-outline btn-sm" onclick="editRule(${i})">編輯</button>
          <button class="btn-red btn-sm" onclick="deleteRule(${i})">刪除</button>
        </div>
      </div>
      <div class="card-preview">
        <span class="type-badge">${{text:'文字',image:'圖片',both:'文字+圖片'}[r.message_type]}</span>
        ${r.text || (r.image_url ? '📷 ' + r.image_url.split('/').pop() : '')}
      </div>
    </div>
  `).join('');
}

// ── Modal ─────────────────────────────────────────────────────
function openModal(rule = null, idx = null) {
  document.getElementById('modalTitle').textContent = rule ? '編輯規則' : '新增規則';
  document.getElementById('editIdx').value = idx !== null ? idx : '';
  document.getElementById('fKeywords').value = rule ? rule.keywords.join(',') : '';
  document.getElementById('fType').value = rule ? rule.message_type : 'text';
  document.getElementById('fText').value = rule?.text || '';
  document.getElementById('fImageUrl').value = rule?.image_url || '';
  const preview = document.getElementById('imgPreview');
  preview.style.display = rule?.image_url ? 'block' : 'none';
  if (rule?.image_url) preview.src = rule.image_url;
  document.getElementById('uploadStatus').textContent = '';
  document.getElementById('fImageFile').value = '';
  updateTypeUI();
  document.getElementById('modalOverlay').classList.add('open');
}

function editRule(i) { openModal(config.keyword_replies[i], i); }

function closeModal() { document.getElementById('modalOverlay').classList.remove('open'); }

function closeOverlay(e) { if (e.target === document.getElementById('modalOverlay')) closeModal(); }

function updateTypeUI() {
  const t = document.getElementById('fType').value;
  document.getElementById('textSection').classList.toggle('hidden', t === 'image');
  document.getElementById('imageSection').classList.toggle('hidden', t === 'text');
}

function previewUrl() {
  const url = document.getElementById('fImageUrl').value.trim();
  const preview = document.getElementById('imgPreview');
  preview.src = url;
  preview.style.display = url ? 'block' : 'none';
}

function handleUpload(e) {
  const file = e.target.files[0];
  if (!file) return;
  const status = document.getElementById('uploadStatus');
  status.textContent = '上傳中...';
  const form = new FormData();
  form.append('file', file);
  fetch('/admin/upload', { method: 'POST', headers: { 'X-Admin-Password': pw }, body: form })
    .then(r => r.json())
    .then(data => {
      if (data.url) {
        document.getElementById('fImageUrl').value = data.url;
        const preview = document.getElementById('imgPreview');
        preview.src = data.url;
        preview.style.display = 'block';
        status.textContent = '✅ 上傳成功';
      } else {
        status.textContent = '❌ 上傳失敗';
      }
    })
    .catch(() => { status.textContent = '❌ 上傳失敗'; });
}

function saveRule() {
  const keywords = document.getElementById('fKeywords').value.split(',').map(k => k.trim()).filter(Boolean);
  if (!keywords.length) { alert('請輸入至少一個關鍵字'); return; }
  const rule = {
    id: Date.now().toString(),
    keywords,
    message_type: document.getElementById('fType').value,
    text: document.getElementById('fText').value.trim(),
    image_url: document.getElementById('fImageUrl').value.trim(),
  };
  const idx = document.getElementById('editIdx').value;
  if (idx !== '') {
    config.keyword_replies[parseInt(idx)] = rule;
  } else {
    config.keyword_replies.push(rule);
  }
  api('/config', 'POST', config).then(r => {
    if (r.ok) { showToast('已儲存'); renderRules(); closeModal(); }
    else showToast('儲存失敗', true);
  });
}

function deleteRule(i) {
  if (!confirm('確定刪除這個規則？')) return;
  config.keyword_replies.splice(i, 1);
  api('/config', 'POST', config).then(r => {
    if (r.ok) { showToast('已刪除'); renderRules(); }
    else showToast('刪除失敗', true);
  });
}

function saveInfo() {
  config.restaurant_info = collectInfoText();
  api('/config', 'POST', config).then(r => showToast(r.ok ? '已儲存' : '儲存失敗', !r.ok));
}

// ── Reload helpers ────────────────────────────────────────────
function reloadKeywords() {
  api('/config').then(data => { config = data; renderRules(); showToast('已重新整理'); });
}
function reloadInfo() {
  api('/config').then(data => { config = data; renderInfoSections(config.restaurant_info || ''); showToast('已重新整理'); });
}

// ── Restaurant Info Accordion ─────────────────────────────────
function renderInfoSections(text) {
  const container = document.getElementById('infoSections');
  const sections = [];
  let preLines = [], current = null;
  for (const line of text.split('\n')) {
    if (line.startsWith('## ')) {
      if (current === null && preLines.length)
        sections.push({ title: '人設與指示', content: preLines.join('\n').trimEnd(), persona: true });
      if (current !== null) sections.push(current);
      current = { title: line.substring(3).trim(), content: '', persona: false };
      preLines = [];
    } else if (current === null) {
      preLines.push(line);
    } else {
      current.content += line + '\n';
    }
  }
  if (current !== null) sections.push(current);
  else if (preLines.length) sections.push({ title: '人設與指示', content: preLines.join('\n').trimEnd(), persona: true });
  sections.forEach(s => { s.content = (s.content || '').trimEnd(); });

  container.innerHTML = sections.map(s => `
    <div class="acc-card" ${s.persona ? 'data-persona="true"' : ''}>
      <div class="acc-header" onclick="toggleSectionCard(this.parentElement)">
        <span class="acc-title-text" ${s.persona ? 'style="color:#888"' : ''}>${escHtml(s.title)}</span>
        <input class="acc-title-input" value="${escHtml(s.title)}" />
        ${s.persona ? '' : '<button class="acc-edit-btn" onclick="startEditTitle(this,event)" title="編輯標題">✏</button>'}
        <div style="display:flex;gap:8px;align-items:center">
          <span class="acc-arrow">▶</span>
        </div>
      </div>
      <div class="acc-body">
        <textarea rows="12" style="margin-bottom:0">${escHtml(s.content)}</textarea>
      </div>
    </div>
  `).join('');
}

function startEditTitle(btn, event) {
  event.stopPropagation();
  const header = btn.closest('.acc-header');
  const span   = header.querySelector('.acc-title-text');
  const input  = header.querySelector('.acc-title-input');
  span.style.display  = 'none';
  btn.style.display   = 'none';
  input.style.display = 'block';
  input.focus();
  input.select();
  function finish() {
    const val = input.value.trim() || span.textContent;
    input.value         = val;
    span.textContent    = val;
    span.style.display  = '';
    btn.style.display   = '';
    input.style.display = 'none';
    input.removeEventListener('blur',   finish);
    input.removeEventListener('keydown', onKey);
  }
  function onKey(e) { if (e.key === 'Enter' || e.key === 'Escape') finish(); }
  input.addEventListener('blur',    finish);
  input.addEventListener('keydown', onKey);
}

function toggleSectionCard(card) {
  const body = card.querySelector('.acc-body');
  const arr  = card.querySelector('.acc-arrow');
  const open = body.classList.toggle('open');
  arr.textContent = open ? '▼' : '▶';
}

function addInfoSection() {
  const card = document.createElement('div');
  card.className = 'acc-card';
  card.innerHTML = `
    <div class="acc-header" onclick="toggleSectionCard(this.parentElement)">
      <span class="acc-title-text">新段落</span>
      <input class="acc-title-input" value="新段落" />
      <button class="acc-edit-btn" onclick="startEditTitle(this,event)" title="編輯標題">✏</button>
      <div style="display:flex;gap:8px;align-items:center">
        <span class="acc-arrow">▼</span>
      </div>
    </div>
    <div class="acc-body open">
      <textarea rows="12" style="margin-bottom:0" placeholder="輸入內容..."></textarea>
    </div>
  `;
  document.getElementById('infoSections').appendChild(card);
  card.querySelector('textarea').focus();
}

function collectInfoText() {
  return Array.from(document.querySelectorAll('#infoSections .acc-card')).map(card => {
    const titleEl = card.querySelector('.acc-title-input');
    const title   = titleEl ? titleEl.value.trim() : '';
    const content = card.querySelector('textarea').value.trim();
    return card.dataset.persona === 'true' ? content : `## ${title}\n${content}`;
  }).join('\n\n');
}

function escHtml(str) {
  return String(str).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

// ── Versions ──────────────────────────────────────────────────
function loadVersions() {
  document.getElementById('versionList').innerHTML = '<div class="empty">載入中...</div>';
  fetch('/admin/versions', { headers: { 'X-Admin-Password': pw } })
    .then(r => r.json()).then(renderVersions);
}

function renderVersions(list) {
  const el = document.getElementById('versionList');
  if (!list.length) { el.innerHTML = '<div class="empty">沒有版本記錄</div>'; return; }
  el.innerHTML = list.map((v, i) => `
    <div class="card">
      <div class="card-header">
        <div style="flex:1">
          <div style="font-size:13px;color:#ccc">${escHtml(v.message)}</div>
          <div style="font-size:11px;color:#555;margin-top:4px">${fmtDate(v.date)} &nbsp;·&nbsp; ${v.sha.substring(0,7)}</div>
        </div>
        ${i === 0
          ? '<span style="font-size:11px;color:#4ade80;padding:0 8px">目前版本</span>'
          : `<button class="btn-outline btn-sm" onclick="restoreVersion('${v.sha}','${escHtml(v.message)}')">還原</button>`
        }
      </div>
    </div>
  `).join('');
}

function restoreVersion(sha, msg) {
  if (!confirm('確定還原到「' + msg + '」？目前的設定會被覆蓋。')) return;
  fetch('/admin/versions/' + sha + '/restore', {
    method: 'POST', headers: { 'X-Admin-Password': pw }
  }).then(r => r.json()).then(r => {
    if (r.ok) {
      config = r.config;
      renderInfoSections(config.restaurant_info || '');
      renderRules();
      showToast('已還原');
      loadVersions();
    } else {
      showToast('還原失敗', true);
    }
  });
}

function fmtDate(iso) {
  const d = new Date(iso);
  return d.toLocaleString('zh-TW', { timeZone: 'Asia/Taipei', month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit' });
}

// ── Toast ─────────────────────────────────────────────────────
function showToast(msg, err = false) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.style.background = err ? '#ef4444' : '#4ade80';
  t.style.color = err ? '#fff' : '#000';
  t.classList.add('show');
  setTimeout(() => t.classList.remove('show'), 2500);
}
</script>
</body>
</html>"""
