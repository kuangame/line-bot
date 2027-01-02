"""LLM 與客服設定載入測試。

全部 mock：Anthropic 走官方 SDK 但連到本機假伺服器；GitHub / MiniMax / LINE 透過假的
requests 處理，任何未預期的對外請求都會直接讓測試失敗。不會改動 repo 的 config.json。

執行：python -m unittest（在 repo 根目錄）
"""
import asyncio
import base64
import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LOCAL_CONFIG = REPO / "config.json"

# ── 匯入 main 前先清掉真實憑證，避免任何真實呼叫 ────────────────────
for _k in list(os.environ):
    if _k.startswith("ANTHROPIC_") or _k in ("MINIMAX_KEY", "GITHUB_TOKEN", "LINE_TOKEN", "LINE_SECRET", "LINE_CHANNEL_ID",
                                             "ADMIN_PASSWORD", "ADMIN_USER_ID",
                                             "HUMAN_STATE_PATH", "RAILWAY_VOLUME_MOUNT_PATH",
                                             "HISTORY_DIR", "HISTORY_CONTEXT_MESSAGES",
                                             "AI_MUTED_PATH", "USER_INDEX_PATH", "CUSTOMER_NOTES_PATH",
                                             "CONFIG_PATH", "IMAGES_DIR", "PUBLIC_BASE_URL"):
        del os.environ[_k]
os.environ["ANTHROPIC_API_KEY"] = "test-fake-anthropic-key"
os.environ["MINIMAX_KEY"] = "test-fake-minimax-key"
os.environ["ADMIN_PASSWORD"] = "test-admin-pw"

# ── 假 Anthropic 伺服器 ───────────────────────────────────────────
ANTH = {"script": [], "requests": []}

class _AnthropicHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        ANTH["requests"].append({"path": self.path, "body": json.loads(body)})
        mode = ANTH["script"].pop(0) if ANTH["script"] else "ok"
        if mode == "timeout":
            time.sleep(2)
        errors = {
            "credit": (400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API."),
            "401": (401, "authentication_error", "invalid x-api-key"),
            "429": (429, "rate_limit_error", "rate limited"),
            "500": (500, "api_error", "internal"),
            "529": (529, "overloaded_error", "overloaded"),
        }
        if mode in errors:
            code, etype, msg = errors[mode]
            out = {"type": "error", "error": {"type": etype, "message": msg}}
        else:
            code = 200
            content = {
                "ok": [{"type": "thinking", "thinking": "SECRET_THOUGHT", "signature": "sig"},
                       {"type": "text", "text": "**您好**！我是象象～"}],
                "empty": [{"type": "text", "text": "  "}],
            }.get(mode, [])
            if mode.startswith("text:"):   # 自訂文字（前面一樣帶 thinking block）
                content = [{"type": "thinking", "thinking": "", "signature": "sig"},
                           {"type": "text", "text": mode[len("text:"):]}]
            out = {"id": "msg_1", "type": "message", "role": "assistant", "model": "test-model",
                   "content": content, "stop_reason": "end_turn", "stop_sequence": None,
                   "usage": {"input_tokens": 1, "output_tokens": 1}}
        data = json.dumps(out).encode()
        try:
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            pass

_srv = ThreadingHTTPServer(("127.0.0.1", 0), _AnthropicHandler)
threading.Thread(target=_srv.serve_forever, daemon=True).start()
ANTHROPIC_URL = f"http://127.0.0.1:{_srv.server_address[1]}"
os.environ["ANTHROPIC_BASE_URL"] = ANTHROPIC_URL   # 雙重保險：SDK 預設也指向假伺服器

sys.path.insert(0, str(REPO))
import anthropic  # noqa: E402
import main  # noqa: E402


# ── 假 requests（GitHub / MiniMax / LINE） ─────────────────────────
class FakeResp:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.ok = 200 <= status_code < 300
        self.text = json.dumps(self._data)

    def json(self):
        return self._data


def gh_file(cfg: dict, sha: str = "remote-sha-1") -> FakeResp:
    raw = json.dumps(cfg, ensure_ascii=False).encode()
    return FakeResp(200, {"sha": sha, "content": base64.b64encode(raw).decode()})


class FakeNet:
    def __init__(self):
        self.github_auth = FakeResp(404)     # 帶 token 的 GET 回應（或 Exception）
        self.github_public = FakeResp(404)   # 不帶 token 的 GET 回應（或 Exception）
        self.minimax = FakeResp(200, {"choices": [{"message": {"content": "<think>x</think>**MiniMax 回覆**"}}]})
        self.gets, self.posts, self.puts = [], [], []

    def get(self, url, headers=None, **kw):
        self.gets.append({"url": url, "headers": dict(headers or {}), **kw})
        if "api.github.com" not in url:
            raise AssertionError(f"unexpected GET {url}")
        resp = self.github_auth if "Authorization" in (headers or {}) else self.github_public
        if isinstance(resp, Exception):
            raise resp
        return resp

    def post(self, url, headers=None, json=None, **kw):
        self.posts.append({"url": url, "json": json})
        if "api.minimax.io" in url:
            if isinstance(self.minimax, Exception):
                raise self.minimax
            return self.minimax
        if "api.line.me" in url:
            return FakeResp(200, {})
        raise AssertionError(f"unexpected POST {url}")

    def put(self, url, headers=None, json=None, **kw):
        # 設定與圖片都不再推送 GitHub：任何 PUT 都記錄下來並直接失敗
        self.puts.append({"url": url, "json": json})
        raise AssertionError(f"unexpected PUT {url}")

    def minimax_system(self):
        calls = [p for p in self.posts if "minimax" in p["url"]]
        return [c["json"]["messages"][0] for c in calls]


REMOTE_CFG = {"restaurant_info": "你是象象（GitHub 版本）。營業時間 11:00~14:00", "keyword_replies": []}
USER_MSG = "請問你們幾點營業？"


REAL_SCHEDULE_SUMMARY = main.schedule_summary   # 有測試會重複呼叫 setUp，原函式另外保存


def reset_history_state():
    """對話記憶回到「只存在記憶體」的乾淨狀態，不受執行環境的 HISTORY_DIR / volume 影響。"""
    main._history_dir = None
    for d in (main._history_mem, main._history_unsaved, main._history_locks, main._user_process_locks,
              main._summary_mem, main._summary_running, main._summary_rerun, main._summary_threads,
              main._memory_epoch, main._archive_mem):
        d.clear()
    main._history_backed_up.clear()
    # 不由 AI 回覆名單與使用者索引：預設只存在記憶體，不沿用其他測試的暫存路徑
    main._ai_muted_path = None
    main._user_index_path = None
    main._ai_muted_load_warning = ""
    for d in (main._ai_muted, main._user_index, main._ai_send_locks):
        d.clear()
    # 客人備註：預設只存在記憶體、空資料
    main._customer_notes_path = None
    main._customer_notes_load_warning = ""
    main._customer_notes = main._empty_customer_notes()


class LLMTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.local_hash = hashlib.sha256(LOCAL_CONFIG.read_bytes()).hexdigest()
        cls.local_cfg = json.loads(LOCAL_CONFIG.read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        assert hashlib.sha256(LOCAL_CONFIG.read_bytes()).hexdigest() == cls.local_hash, "config.json 被改動了"

    def setUp(self):
        self.net = FakeNet()
        self._saved = {n: getattr(main, n) for n in (
            "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_TIMEOUT", "ANTHROPIC_TOTAL_BUDGET",
            "ANTHROPIC_RETRY_DELAY", "BUFFER_SECONDS", "ADMIN_PASSWORD", "reply_messages", "LINE_CHANNEL_ID",
            "_config_path", "_images_dir")}
        self._saved_requests = (main.requests.get, main.requests.post, main.requests.put)
        main.requests.get, main.requests.post, main.requests.put = self.net.get, self.net.post, self.net.put
        main.GITHUB_TOKEN = "test-fake-gh-token"
        main.ANTHROPIC_API_KEY = "test-fake-anthropic-key"
        main.ANTHROPIC_RETRY_DELAY = 0
        main.LINE_CHANNEL_ID = ""   # 既有測試走 LINE_TOKEN 模式，不打 token 端點
        main.schedule_summary = lambda uid: None   # 背景摘要只在 test_summary 開啟，不干擾既有測試
        main._config = {"restaurant_info": "", "keyword_replies": []}
        main._config_sha = ""
        main._config_source = "none"
        main._config_last_remote_try = 0.0
        main._config_path = None    # 預設沒有 volume；需要的測試自己指定暫存目錄
        main._images_dir = None
        main._anthropic_client = anthropic.Anthropic(
            api_key="test-fake-anthropic-key", base_url=ANTHROPIC_URL, max_retries=0, timeout=main.ANTHROPIC_TIMEOUT)
        reset_history_state()
        ANTH["script"].clear()
        ANTH["requests"].clear()

    def tearDown(self):
        main.requests.get, main.requests.post, main.requests.put = self._saved_requests
        for n, v in self._saved.items():
            setattr(main, n, v)
        main._anthropic_client = None
        main.schedule_summary = REAL_SCHEDULE_SUMMARY
        reset_history_state()

    def startup(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            asyncio.run(main.on_startup())
        return out.getvalue()

    def ask(self, msg=USER_MSG):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            reply = main.ask_llm(msg)
        return reply, out.getvalue()

    def claude_body(self, i=-1):
        return ANTH["requests"][i]["body"]

    def assert_same_system_both_models(self, expected: str):
        # Claude：頂層 system，messages 裡只有 user
        reply, _ = self.ask()
        self.assertEqual(reply, "您好！我是象象～")
        body = self.claude_body()
        self.assertEqual(ANTH["requests"][-1]["path"], "/v1/messages")
        self.assertEqual(main.system_text(body["system"]), expected)
        self.assertEqual(body["messages"], [{"role": "user", "content": USER_MSG}])
        # MiniMax（Claude 失敗時）：system 訊息內容相同
        ANTH["script"].append("401")
        reply, _ = self.ask()
        self.assertEqual(reply, "MiniMax 回覆")
        self.assertEqual(self.net.minimax_system()[-1], {"role": "system", "content": expected})


class StartupConfigTests(LLMTestBase):
    def test_startup_github_ok(self):
        self.net.github_auth = gh_file(REMOTE_CFG, "sha-abc")
        self.startup()
        self.assertEqual(main._config_source, "github")
        self.assertEqual(main._config_sha, "sha-abc")
        self.assertEqual(self.net.gets[0]["headers"].get("Authorization"), "token test-fake-gh-token")
        self.assert_same_system_both_models(REMOTE_CFG["restaurant_info"])
        self.assertEqual(self.net.puts, [])

    def test_no_token_reads_public_github_without_auth(self):
        main.GITHUB_TOKEN = ""
        self.net.github_public = gh_file(REMOTE_CFG)
        self.startup()
        self.assertEqual(main._config_source, "github-public")
        self.assertTrue(all("Authorization" not in g["headers"] for g in self.net.gets))
        self.assert_same_system_both_models(REMOTE_CFG["restaurant_info"])

    def test_no_token_and_github_down_uses_real_local_config(self):
        main.GITHUB_TOKEN = ""
        self.net.github_public = ConnectionError("down")
        out = self.startup()
        self.assertEqual(main._config_source, "local")
        self.assertEqual(main._config, self.local_cfg)
        self.assertIn(f"restaurant_info_chars={len(self.local_cfg['restaurant_info'])}", out)
        self.assert_same_system_both_models(self.local_cfg["restaurant_info"])
        self.assertEqual(self.net.puts, [])

    def test_github_errors_fall_back_to_local_and_never_push(self):
        for auth, public in ((FakeResp(404), FakeResp(404)),
                             (FakeResp(401), FakeResp(500)),
                             (TimeoutError("t"), FakeResp(403)),
                             (FakeResp(200, {"sha": "x", "content": "bm90IGpzb24="}), FakeResp(404))):
            with self.subTest(auth=auth, public=public):
                self.setUp()
                self.net.github_auth, self.net.github_public = auth, public
                self.startup()
                self.assertEqual(main._config_source, "local")
                self.assertEqual(main._config["restaurant_info"], self.local_cfg["restaurant_info"])
                self.assertEqual(self.net.puts, [], "讀取失敗時不可把設定寫回 GitHub")

    def test_bad_token_falls_back_to_public(self):
        self.net.github_auth = FakeResp(401)
        self.net.github_public = gh_file(REMOTE_CFG, "pub-sha")
        self.startup()
        self.assertEqual(main._config_source, "github-public")
        self.assertEqual(main._config["restaurant_info"], REMOTE_CFG["restaurant_info"])

    def test_local_path_is_next_to_main_py(self):
        self.assertEqual(main.LOCAL_CONFIG_PATH, Path(main.__file__).resolve().parent / "config.json")


class ReloadAndAdminTests(LLMTestBase):
    def client(self):
        from fastapi.testclient import TestClient
        return TestClient(main.app)

    def test_admin_update_used_by_next_call(self):
        main.ADMIN_PASSWORD = "test-admin-pw"
        self.net.github_auth = gh_file(REMOTE_CFG, "sha-1")
        tmp = tempfile.mkdtemp(prefix="linebot-config-")
        self.addCleanup(shutil.rmtree, tmp, True)   # 只清測試自己建立的暫存目錄
        os.environ["CONFIG_PATH"] = os.path.join(tmp, "config.json")
        self.addCleanup(os.environ.pop, "CONFIG_PATH", None)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.client() as c:   # 進入時會跑 startup
                new_cfg = {"restaurant_info": "後台新版：營業到 22:00", "keyword_replies": []}
                r = c.post("/admin/config", json=new_cfg, headers={"X-Admin-Password": "test-admin-pw"})
        self.assertEqual(r.json(), {"ok": True})
        self.assertEqual(self.net.puts, [], "儲存不可推送 GitHub")
        self.assertEqual(main._config_source, "volume")
        self.ask()
        self.assertEqual(main.system_text(self.claude_body()["system"]), "後台新版：營業到 22:00")

    def test_admin_save_without_volume_reports_not_connected(self):
        main.ADMIN_PASSWORD = "test-admin-pw"
        new_cfg = {"restaurant_info": "後台編輯", "keyword_replies": []}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = self.client().post("/admin/config", json=new_cfg, headers={"X-Admin-Password": "test-admin-pw"})
        self.assertFalse(r.json()["ok"])
        self.assertIn("尚未接上儲存空間", r.json()["error"])
        self.assertIn("尚未接上儲存空間", out.getvalue())
        self.assertEqual(self.net.puts, [])

    def test_github_push_code_removed(self):
        for name in ("_push_config", "_fetch_remote_sha", "upload_image_to_github"):
            self.assertFalse(hasattr(main, name), name)

    def test_reload_success_and_failure_keeps_existing(self):
        main.ADMIN_PASSWORD = "test-admin-pw"
        main._config = {"restaurant_info": "後台編輯中的版本", "keyword_replies": []}
        main._config_source = "admin"
        self.net.github_auth = FakeResp(500)
        self.net.github_public = FakeResp(500)
        with contextlib.redirect_stdout(io.StringIO()):
            ok = main.load_config()
        self.assertFalse(ok)
        self.assertEqual(main._config["restaurant_info"], "後台編輯中的版本")
        self.assertEqual(main._config_source, "admin")

        self.net.github_auth = gh_file(REMOTE_CFG, "sha-r")
        from fastapi.testclient import TestClient
        with contextlib.redirect_stdout(io.StringIO()):
            r = TestClient(main.app).post("/admin/reload", headers={"X-Admin-Password": "test-admin-pw"})
        self.assertEqual(r.json(), {"ok": True, "source": "github"})
        self.ask()
        self.assertEqual(main.system_text(self.claude_body()["system"]), REMOTE_CFG["restaurant_info"])

    def test_limited_remote_retry_after_local_fallback(self):
        self.net.github_auth = ConnectionError("down")
        self.net.github_public = ConnectionError("down")
        self.startup()
        n = len(self.net.gets)
        self.net.github_auth = gh_file(REMOTE_CFG)
        with contextlib.redirect_stdout(io.StringIO()):
            main.maybe_retry_remote_config()           # 未滿 60 秒：不重試
        self.assertEqual(len(self.net.gets), n)
        self.assertEqual(main._config_source, "local")
        main._config_last_remote_try -= main.CONFIG_RETRY_INTERVAL + 1
        with contextlib.redirect_stdout(io.StringIO()):
            main.maybe_retry_remote_config()
        self.assertEqual(main._config_source, "github")
        self.ask()
        self.assertEqual(main.system_text(self.claude_body()["system"]), REMOTE_CFG["restaurant_info"])

    def test_no_retry_after_admin_edit(self):
        main._config = {"restaurant_info": "後台", "keyword_replies": []}
        main._config_source = "admin"
        main.maybe_retry_remote_config()
        self.assertEqual(self.net.gets, [])


class FallbackTests(LLMTestBase):
    def setUp(self):
        super().setUp()
        main._config = {"restaurant_info": "你是象象", "keyword_replies": []}
        main._config_source = "github"

    def test_claude_success_strips_thinking_and_markdown(self):
        reply, log = self.ask()
        self.assertEqual(reply, "您好！我是象象～")
        self.assertNotIn("SECRET", reply)
        body = self.claude_body()
        self.assertNotIn("system", [m["role"] for m in body["messages"]])
        self.assertIn("config source=github restaurant_info_chars=4", log)
        self.assertEqual(self.net.minimax_system(), [])

    def test_credit_error_falls_back_with_safe_log(self):
        ANTH["script"].append("credit")
        reply, log = self.ask()
        self.assertEqual(reply, "MiniMax 回覆")
        self.assertEqual(len(ANTH["requests"]), 1, "400 不重試")
        self.assertIn("status=400", log)
        self.assertIn("category=credit_balance_too_low", log)
        for secret in ("test-fake", USER_MSG, "Your credit balance"):
            self.assertNotIn(secret, log)

    def test_transient_errors_retry_once(self):
        for mode in ("529", "500", "429"):
            with self.subTest(mode=mode):
                ANTH["requests"].clear()
                ANTH["script"][:] = [mode]
                reply, _ = self.ask()
                self.assertEqual(reply, "您好！我是象象～")
                self.assertEqual(len(ANTH["requests"]), 2)

    def test_transient_twice_falls_back(self):
        ANTH["script"][:] = ["529", "529"]
        reply, _ = self.ask()
        self.assertEqual(reply, "MiniMax 回覆")
        self.assertEqual(len(ANTH["requests"]), 2)

    def test_connection_error_retries_then_falls_back(self):
        main._anthropic_client = anthropic.Anthropic(
            api_key="x", base_url="http://127.0.0.1:1", max_retries=0, timeout=2)
        reply, log = self.ask()
        self.assertEqual(reply, "MiniMax 回覆")
        self.assertIn("retry once", log)

    def test_timeout_falls_back_without_retry(self):
        main.ANTHROPIC_TIMEOUT = 0.5
        ANTH["script"].append("timeout")
        t = time.time()
        reply, _ = self.ask()
        self.assertEqual(reply, "MiniMax 回覆")
        self.assertEqual(len(ANTH["requests"]), 1)
        self.assertLess(time.time() - t, 1.8)

    def test_empty_claude_reply_falls_back(self):
        ANTH["script"].append("empty")
        self.assertEqual(self.ask()[0], "MiniMax 回覆")

    def test_both_fail_returns_fallback_message(self):
        ANTH["script"].append("401")
        self.net.minimax = FakeResp(200, {"base_resp": {"status_code": 1008, "status_msg": "insufficient balance"}})
        reply, log = self.ask()
        self.assertEqual(reply, main.FALLBACK_REPLY)
        self.assertIn("base_resp=1008 hint=insufficient_balance", log)
        self.assertNotIn("status_msg", log)

    def test_minimax_non_json_logs_http_status(self):
        main.ANTHROPIC_API_KEY = ""
        resp = FakeResp(502)
        resp.json = lambda: (_ for _ in ()).throw(ValueError("not json"))
        self.net.minimax = resp
        reply, log = self.ask()
        self.assertEqual(reply, main.FALLBACK_REPLY)
        self.assertIn("http=502", log)

    def test_no_anthropic_key_uses_minimax_only(self):
        main.ANTHROPIC_API_KEY = ""
        self.assertEqual(self.ask()[0], "MiniMax 回覆")
        self.assertEqual(ANTH["requests"], [])

    def test_no_restaurant_info_never_calls_models(self):
        main._config = {"restaurant_info": "", "keyword_replies": []}
        reply, _ = self.ask()
        self.assertEqual(reply, main.FALLBACK_REPLY)
        self.assertEqual(ANTH["requests"], [])
        self.assertEqual(self.net.minimax_system(), [])

    def test_process_buffered_end_to_end_with_local_config(self):
        main.GITHUB_TOKEN = ""
        main._config = {"restaurant_info": "", "keyword_replies": []}   # 模擬剛啟動
        main._config_source = "none"
        self.net.github_public = ConnectionError("down")
        self.startup()
        sent = []
        main.reply_messages = lambda tok, msgs: sent.append(msgs)
        main.BUFFER_SECONDS = 0
        main._pending_messages["U1"] = [USER_MSG]
        main._pending_tokens["U1"] = "tok"
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(main.process_buffered("U1"))
        self.assertEqual(sent[0][0]["text"], "您好！我是象象～")
        self.assertEqual(main.system_text(self.claude_body()["system"]), self.local_cfg["restaurant_info"])


if __name__ == "__main__":
    unittest.main()
