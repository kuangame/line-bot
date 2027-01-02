"""人工接管測試：接管不會自動過期，只能後台解除或顧客 /done 結束。

沿用 test_llm 的 mock 環境（清掉真實憑證、假 Anthropic 伺服器、假 requests），
LINE 回覆也另外攔截，不會送出任何真實訊息。
"""
import asyncio
import base64
import contextlib
import hashlib
import hmac
import io
import json
import time
import unittest

try:
    import test_llm as base          # python -m unittest discover -s tests
except ImportError:
    from tests import test_llm as base   # python -m unittest tests.test_human_mode

main = base.main

UID = "Utest-takeover-user"
PW = {"X-Admin-Password": "test-admin-pw"}
HOUR = 3600
DAY = 24 * HOUR


class HumanTakeoverTests(base.LLMTestBase):
    def setUp(self):
        super().setUp()
        self._saved_human = {n: getattr(main, n) for n in ("LINE_SECRET", "reply_text", "ask_llm")}
        main.ADMIN_PASSWORD = "test-admin-pw"
        main.LINE_SECRET = "test-fake-line-secret"
        self.replies = []
        self.llm_calls = []
        main.reply_text = lambda token, text: self.replies.append((token, text))
        main.reply_messages = lambda token, msgs: self.replies.append((token, msgs))
        main.ask_llm = lambda msg, history=None, summary="", **kw: self.llm_calls.append(msg) or "AI 回覆"
        self._clear_state()
        main._user_profiles[UID] = "測試顧客"   # 避免 fetch_display_name 打 LINE API

    def tearDown(self):
        self._clear_state()
        for n, v in self._saved_human.items():
            setattr(main, n, v)
        super().tearDown()

    def _clear_state(self):
        for task in main._pending_tasks.values():
            task.cancel()
        for d in (main._human_mode, main._takeover_users, main._recent_users, main._user_profiles,
                  main._pending_messages, main._pending_tokens, main._pending_tasks, main._rate_timestamps):
            d.clear()
        main._rate_warned.clear()

    def client(self):
        from fastapi.testclient import TestClient
        return TestClient(main.app)   # 不進 with：不跑 startup

    def enable(self, ago: float = 0):
        with contextlib.redirect_stdout(io.StringIO()):
            main.enable_human_mode(UID)
        main._human_mode[UID] = time.time() - ago   # 把接管時間往前推

    def send(self, text: str, token: str = "reply-token-1"):
        body = json.dumps({"events": [{
            "type": "message",
            "message": {"type": "text", "text": text},
            "source": {"userId": UID},
            "replyToken": token,
        }]}).encode()
        sig = base64.b64encode(hmac.new(main.LINE_SECRET.encode(), body, hashlib.sha256).digest()).decode()
        with contextlib.redirect_stdout(io.StringIO()):
            r = self.client().post("/webhook", content=body, headers={"X-Line-Signature": sig})
        self.assertEqual(r.status_code, 200)
        return r

    def list_humans(self):
        r = self.client().get("/admin/humans", headers=PW)
        self.assertEqual(r.status_code, 200)
        return {u["user_id"]: u for u in r.json()}

    # ── 不會自動過期 ─────────────────────────────────────────────
    def test_takeover_persists_past_two_hours_and_days(self):
        for ago in (2 * HOUR, 2 * HOUR + 1, 3 * HOUR, 3 * DAY, 30 * DAY):
            with self.subTest(ago=ago):
                self.enable(ago)
                self.assertTrue(main.is_human_mode(UID))
                self.assertIn(UID, main._human_mode)   # 查詢不會順手移除
                self.assertTrue(self.list_humans()[UID]["human_mode"])

    def test_no_timeout_constant_left(self):
        self.assertFalse(hasattr(main, "HUMAN_TIMEOUT_HR"))

    def test_messages_ignored_days_later(self):
        self.enable(5 * DAY)
        self.send("請問還有位子嗎？")
        self.assertNotIn(UID, main._pending_messages)
        self.assertNotIn(UID, main._pending_tasks)
        self.assertEqual(self.replies, [])
        self.assertTrue(main.is_human_mode(UID))

    def test_buffered_reply_skipped_days_later(self):
        main._pending_messages[UID] = ["你好"]
        main._pending_tokens[UID] = "reply-token-1"
        self.enable(5 * DAY)
        main.BUFFER_SECONDS = 0
        asyncio.run(main.process_buffered(UID))
        self.assertEqual(self.llm_calls, [])
        self.assertEqual(self.replies, [])

    # ── 後台解除 ─────────────────────────────────────────────────
    def test_admin_delete_releases_takeover(self):
        self.enable(5 * DAY)
        with contextlib.redirect_stdout(io.StringIO()):
            r = self.client().delete(f"/admin/humans/{UID}", headers=PW)
        self.assertEqual(r.json(), {"ok": True})
        self.assertFalse(main.is_human_mode(UID))
        # 接管記錄保留，顯示為已解除
        self.assertFalse(self.list_humans()[UID]["human_mode"])

    def test_admin_delete_requires_auth(self):
        self.enable(5 * DAY)
        r = self.client().delete(f"/admin/humans/{UID}", headers={"X-Admin-Password": "wrong"})
        self.assertEqual(r.status_code, 401)
        self.assertTrue(main.is_human_mode(UID))

    def test_admin_remove_still_deletes_record(self):
        self.enable(5 * DAY)
        with contextlib.redirect_stdout(io.StringIO()):
            r = self.client().delete(f"/admin/humans/{UID}/remove", headers=PW)
        self.assertEqual(r.json(), {"ok": True})
        self.assertFalse(main.is_human_mode(UID))
        self.assertNotIn(UID, self.list_humans())

    # ── 顧客 /done ───────────────────────────────────────────────
    def test_customer_done_releases_takeover(self):
        self.enable(5 * DAY)
        self.send(main.DONE_KEYWORD, token="done-token")
        self.assertFalse(main.is_human_mode(UID))
        self.assertEqual(self.replies, [("done-token", "已恢復 AI 自動回覆。")])
        # 記錄仍在後台，顯示為已解除
        self.assertFalse(self.list_humans()[UID]["human_mode"])
        # 之後的訊息重新進入 AI 緩衝
        self.send("請問營業時間？", token="next-token")
        self.assertEqual(main._pending_messages.get(UID), ["請問營業時間？"])


if __name__ == "__main__":
    unittest.main()
