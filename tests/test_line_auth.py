"""LINE channel access token 測試：LINE_CHANNEL_ID + LINE_SECRET 自動取得 stateless token。

全部 mock：requests.get / post 換成假物件，時間用假時鐘，不會打到 LINE 或任何外部服務。
"""
import asyncio
import contextlib
import inspect
import io
import threading
import time
import unittest
from unittest import mock

try:
    import test_llm as base          # python -m unittest discover -s tests（先清掉真實憑證）
except ImportError:
    from tests import test_llm as base

main = base.main
FakeResp = base.FakeResp

CHANNEL_ID = "1234567890"
SECRET = "test-fake-line-secret-XYZ"
OLD_TOKEN = "test-old-static-token-OLD"
TOKEN_URL = "https://api.line.me/oauth2/v3/token"


def token_resp(token, expires_in=899):
    return FakeResp(200, {"access_token": token, "expires_in": expires_in, "token_type": "Bearer"})


class FakeLine:
    """假的 requests.get / post：token 端點與 LINE Messaging API。"""

    def __init__(self):
        self.token_script = []   # 每次取 token 的回應（FakeResp 或 Exception）；用完後回 token-N
        self.api_script = []     # 每次 LINE API 的回應（FakeResp 或 Exception）；用完後回 200
        self.token_calls, self.api_calls = [], []
        self.token_delay = 0.0
        self._n = 0
        self._lock = threading.Lock()

    def _token(self, **kw):
        with self._lock:
            self.token_calls.append(kw)
            self._n += 1
            resp = self.token_script.pop(0) if self.token_script else token_resp(f"tok-{self._n}")
        if self.token_delay:
            time.sleep(self.token_delay)
        if isinstance(resp, Exception):
            raise resp
        return resp

    def _api(self, method, url, headers=None, **kw):
        with self._lock:
            self.api_calls.append({"method": method, "url": url, "headers": dict(headers or {}), **kw})
            resp = self.api_script.pop(0) if self.api_script else FakeResp(200, {"displayName": "小明"})
        if isinstance(resp, Exception):
            raise resp
        return resp

    def get(self, url, headers=None, **kw):
        if not url.startswith("https://api.line.me/v2/bot/"):
            raise AssertionError(f"unexpected GET {url}")
        return self._api("GET", url, headers, **kw)

    def post(self, url, headers=None, **kw):
        if url == TOKEN_URL:
            return self._token(headers=headers, **kw)
        if not url.startswith("https://api.line.me/v2/bot/"):
            raise AssertionError(f"unexpected POST {url}")
        return self._api("POST", url, headers, **kw)

    def bearers(self):
        return [c["headers"].get("Authorization") for c in self.api_calls]


class LineAuthTests(unittest.TestCase):
    def setUp(self):
        self.net = FakeLine()
        self._saved = {n: getattr(main, n) for n in (
            "LINE_CHANNEL_ID", "LINE_SECRET", "LINE_TOKEN", "_line_token", "_line_token_expires_at")}
        self._saved_requests = (main.requests.get, main.requests.post)
        main.requests.get, main.requests.post = self.net.get, self.net.post
        main.LINE_CHANNEL_ID = CHANNEL_ID
        main.LINE_SECRET = SECRET
        main.LINE_TOKEN = OLD_TOKEN
        main._line_token, main._line_token_expires_at = "", 0.0
        main._user_profiles.clear()
        self.now = 1000.0
        clock = mock.patch.object(main.time, "monotonic", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.out = io.StringIO()
        redirect = contextlib.redirect_stdout(self.out)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def tearDown(self):
        main.requests.get, main.requests.post = self._saved_requests
        for n, v in self._saved.items():
            setattr(main, n, v)
        main._user_profiles.clear()

    def assert_no_secrets_logged(self, *extra):
        log = self.out.getvalue()
        for s in (SECRET, OLD_TOKEN, *extra):
            self.assertNotIn(s, log)
        self.assertNotRegex(log, r"tok-\d")

    # ── 取得 token ───────────────────────────────────────────────
    def test_fetch_token_with_form_data(self):
        main.push_text("Uadmin", "hi")
        self.assertEqual(len(self.net.token_calls), 1)
        call = self.net.token_calls[0]
        self.assertEqual(call["data"], {"grant_type": "client_credentials",
                                        "client_id": CHANNEL_ID, "client_secret": SECRET})
        self.assertNotIn("json", call)
        self.assertIn("timeout", call)
        self.assertEqual(self.net.bearers(), ["Bearer tok-1"])
        self.assert_no_secrets_logged()

    def test_token_cached(self):
        main.push_text("U1", "a")
        main.reply_text("rt", "b")
        main.fetch_display_name("U2")
        self.assertEqual(len(self.net.token_calls), 1)
        self.assertEqual(self.net.bearers(), ["Bearer tok-1"] * 3)

    def test_refresh_before_expiry(self):
        main.push_text("U1", "a")
        self.now += 899 - 61          # 還沒進入提前刷新區間
        main.push_text("U1", "b")
        self.assertEqual(len(self.net.token_calls), 1)
        self.now += 2                 # 剩不到 60 秒 → 刷新
        main.push_text("U1", "c")
        self.assertEqual(len(self.net.token_calls), 2)
        self.assertEqual(self.net.bearers(), ["Bearer tok-1", "Bearer tok-1", "Bearer tok-2"])

    def test_early_refresh_failure_keeps_old_token_until_expiry(self):
        main.push_text("U1", "a")
        self.now += 899 - 30
        self.net.token_script = [FakeResp(500), FakeResp(500)]
        main.push_text("U1", "b")     # 刷新失敗，舊 token 還有效
        self.assertEqual(self.net.bearers()[-1], "Bearer tok-1")
        self.now += 31                # 已過期，刷新仍失敗 → 不送出
        main.push_text("U1", "c")
        self.assertEqual(len(self.net.api_calls), 2)
        self.assertIn("沒有可用的 LINE access token", self.out.getvalue())

    def test_concurrent_first_use_fetches_once(self):
        self.net.token_delay = 0.05
        threads = [threading.Thread(target=main.push_text, args=(f"U{i}", "x")) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.net.token_calls), 1)
        self.assertEqual(self.net.bearers(), ["Bearer tok-1"] * 8)

    # ── 401 重試 ─────────────────────────────────────────────────
    def test_401_refreshes_and_retries_once(self):
        self.net.api_script = [FakeResp(401), FakeResp(200)]
        main.push_text("U1", "hi")
        self.assertEqual(self.net.bearers(), ["Bearer tok-1", "Bearer tok-2"])
        self.assertEqual(len(self.net.token_calls), 2)
        self.assertEqual(self.net.api_calls[0]["json"], self.net.api_calls[1]["json"])
        self.assertNotIn("push_text ERROR", self.out.getvalue())

    def test_second_401_not_retried(self):
        self.net.api_script = [FakeResp(401), FakeResp(401)]
        main.push_text("U1", "hi")
        self.assertEqual(len(self.net.api_calls), 2)
        self.assertEqual(len(self.net.token_calls), 2)
        self.assertIn("status=401", self.out.getvalue())

    def test_401_uses_token_already_refreshed_by_other_thread(self):
        main._line_token, main._line_token_expires_at = "tok-new", self.now + 899
        self.assertEqual(main.get_line_token(rejected="tok-old"), "tok-new")
        self.assertEqual(self.net.token_calls, [])

    def test_401_refresh_failure_does_not_retry(self):
        self.net.token_script = [token_resp("tok-1"), FakeResp(500)]
        self.net.api_script = [FakeResp(401)]
        main.push_text("U1", "hi")
        self.assertEqual(len(self.net.api_calls), 1)
        self.assertEqual(main._line_token, "")         # 被拒的 token 不再沿用
        self.assertIn("status=401", self.out.getvalue())

    def test_timeout_and_other_errors_not_retried(self):
        self.net.api_script = [TimeoutError("t")]
        with self.assertRaises(TimeoutError):
            main.push_text("U1", "hi")
        self.net.api_script = [FakeResp(500)]
        main.push_text("U1", "hi")
        self.net.api_script = [FakeResp(403)]
        main.reply_text("rt", "hi")
        self.assertEqual(len(self.net.api_calls), 3)
        self.assertEqual(len(self.net.token_calls), 1)

    # ── 所有 LINE API 呼叫 ───────────────────────────────────────
    def test_all_line_api_calls_use_managed_token(self):
        self.assertEqual(main.fetch_display_name("Uabc"), "小明")
        main.reply_messages("rt", [{"type": "text", "text": "a"}])
        main.reply_text("rt", "b")
        main.push_text("U1", "c")
        urls = [(c["method"], c["url"]) for c in self.net.api_calls]
        self.assertEqual(urls, [
            ("GET", "https://api.line.me/v2/bot/profile/Uabc"),
            ("POST", "https://api.line.me/v2/bot/message/reply"),
            ("POST", "https://api.line.me/v2/bot/message/reply"),
            ("POST", "https://api.line.me/v2/bot/message/push"),
        ])
        self.assertEqual(self.net.bearers(), ["Bearer tok-1"] * 4)
        for c in self.net.api_calls[1:]:
            self.assertEqual(c["headers"]["Content-Type"], "application/json")

    def test_profile_401_retry(self):
        self.net.api_script = [FakeResp(401), FakeResp(200, {"displayName": "阿華"})]
        self.assertEqual(main.fetch_display_name("Uabc"), "阿華")
        self.assertEqual(self.net.bearers(), ["Bearer tok-1", "Bearer tok-2"])

    def test_source_only_line_request_sets_bearer(self):
        src = inspect.getsource(main)
        self.assertEqual(src.count('f"Bearer {token}"'), 1)       # _line_request 首次
        self.assertEqual(src.count('f"Bearer {new_token}"'), 1)   # _line_request 401 重試
        self.assertEqual(src.count('f"Bearer {'), 3)              # 另一個是 MiniMax
        self.assertEqual(src.count("api.line.me/v2/bot/"), 3)
        for name in ("fetch_display_name", "reply_messages", "push_text"):
            fn_src = inspect.getsource(getattr(main, name))
            self.assertIn("_line_request(", fn_src)
            self.assertNotIn("LINE_TOKEN", fn_src)

    # ── 舊模式：LINE_TOKEN ───────────────────────────────────────
    def test_legacy_line_token_without_channel_id(self):
        main.LINE_CHANNEL_ID = ""
        main.fetch_display_name("Uabc")
        main.reply_text("rt", "a")
        main.push_text("U1", "b")
        self.assertEqual(self.net.token_calls, [])
        self.assertEqual(self.net.bearers(), [f"Bearer {OLD_TOKEN}"] * 3)
        self.assertEqual(self.net.api_calls[0]["headers"], {"Authorization": f"Bearer {OLD_TOKEN}"})
        self.assertEqual(self.net.api_calls[0]["timeout"], 5)
        self.assertEqual(self.net.api_calls[1]["timeout"], 10)

    def test_legacy_401_not_retried(self):
        main.LINE_CHANNEL_ID = ""
        self.net.api_script = [FakeResp(401)]
        main.push_text("U1", "b")
        self.assertEqual(len(self.net.api_calls), 1)
        self.assertEqual(self.net.token_calls, [])

    # ── 取得失敗 ─────────────────────────────────────────────────
    def test_fetch_failures_never_fall_back_to_line_token(self):
        cases = [
            ("missing-secret", None),
            ("http-400", FakeResp(400, {"error": "invalid_client", "error_description": SECRET})),
            ("exception", ConnectionError(f"boom {SECRET}")),
            ("bad-json", FakeResp(200, {"token_type": "Bearer"})),
            ("bad-expiry", FakeResp(200, {"access_token": "tok-x", "expires_in": "soon"})),
        ]
        for label, resp in cases:
            with self.subTest(label):
                main._line_token, main._line_token_expires_at = "", 0.0
                main.LINE_SECRET = "" if label == "missing-secret" else SECRET
                before = len(self.net.token_calls)
                if resp is not None:
                    self.net.token_script = [resp] * 4   # 每次呼叫都取不到
                self.assertEqual(main.get_line_token(), "")
                main.push_text("U1", "a")       # 不會丟例外，也不會送出
                main.reply_text("rt", "b")
                self.assertEqual(main.fetch_display_name("Uabc"), "")
                self.assertEqual(self.net.api_calls, [])
                if label == "missing-secret":
                    self.assertEqual(len(self.net.token_calls), before)
        log = self.out.getvalue()
        self.assertIn("未設定 LINE_SECRET", log)
        self.assertIn("status=400", log)
        self.assertIn("error=ConnectionError", log)
        self.assertIn("error=KeyError", log)
        self.assertIn("error=ValueError", log)
        self.assertNotIn("invalid_client", log)       # 不記錄 token 端點回應內容
        self.assert_no_secrets_logged("tok-x")

    def test_webhook_keeps_working_when_token_unavailable(self):
        self.net.token_script = [FakeResp(500)] * 5
        main.reply_text("rt", "a")
        self.assertEqual(self.net.api_calls, [])
        self.assertIn("[reply ERROR]", self.out.getvalue())

    # ── 日誌 ────────────────────────────────────────────────────
    def test_logs_never_contain_secrets_or_tokens(self):
        self.net.api_script = [FakeResp(401), FakeResp(200)]
        main.push_text("U1", "a")
        self.now += 899
        main.reply_text("rt", "b")
        self.net.token_script = [FakeResp(401, {"access_token": "leak-tok", "client_secret": SECRET})]
        self.now += 899
        main.push_text("U1", "c")
        self.assert_no_secrets_logged("leak-tok", CHANNEL_ID)

    def test_startup_logs_auth_mode_without_fetching(self):
        with mock.patch.object(main, "load_config", return_value=True), \
             mock.patch.object(main, "init_human_state"):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                asyncio.run(main.on_startup())
            self.assertIn("[line-auth] mode=channel-id", out.getvalue())
            main.LINE_CHANNEL_ID = ""
            with contextlib.redirect_stdout(io.StringIO()) as out:
                asyncio.run(main.on_startup())
            self.assertIn("[line-auth] mode=static-token", out.getvalue())
            main.LINE_CHANNEL_ID, main.LINE_SECRET = CHANNEL_ID, ""
            with contextlib.redirect_stdout(io.StringIO()) as out:
                asyncio.run(main.on_startup())
            self.assertIn("未設定 LINE_SECRET", out.getvalue())
        self.assertEqual(self.net.token_calls, [])
        self.assertEqual(self.net.api_calls, [])
        for s in (SECRET, OLD_TOKEN, CHANNEL_ID):
            self.assertNotIn(s, out.getvalue())


if __name__ == "__main__":
    unittest.main()
