"""LINE 群組（group）與多人聊天（room）略過測試（v1.10.0）。

沿用 test_ai_muted 的 mock 環境：Anthropic / GitHub / MiniMax / LINE 全部是假的，
不會送出任何真實請求或 LINE 訊息。對話紀錄、名單都寫在每個測試自己的暫存目錄。
"""
import base64
import contextlib
import hashlib
import hmac
import io
import json
import os
import unittest
from unittest import mock

try:
    import test_llm as base
    import test_ai_muted as am
except ImportError:
    from tests import test_llm as base
    from tests import test_ai_muted as am

main = base.main
UID, UID2 = am.UID, am.UID2
GROUP_ID = "C" + "d4" * 16
ROOM_ID = "R" + "e5" * 16


def text_event(text, source, token="reply-token-1"):
    return {"type": "message", "message": {"type": "text", "text": text},
            "source": source, "replyToken": token}


def group_src(uid=UID):
    src = {"type": "group", "groupId": GROUP_ID}
    if uid:
        src["userId"] = uid
    return src


def room_src(uid=UID):
    src = {"type": "room", "roomId": ROOM_ID}
    if uid:
        src["userId"] = uid
    return src


def user_src(uid=UID):
    return {"type": "user", "userId": uid}


class GroupSkipBase(am.AiMutedBase):
    def setUp(self):
        super().setUp()
        self._saved_env_extra = os.environ.pop("CONFIG_PATH", None)
        self.use_volume()   # 對話紀錄、名單寫在暫存目錄
        main._user_profiles[UID2] = "另一位顧客"

    def tearDown(self):
        if self._saved_env_extra is not None:
            os.environ["CONFIG_PATH"] = self._saved_env_extra
        super().tearDown()

    def post_events(self, events):
        body = json.dumps({"events": events}).encode()
        sig = base64.b64encode(hmac.new(main.LINE_SECRET.encode(), body, hashlib.sha256).digest()).decode()
        with contextlib.redirect_stdout(io.StringIO()):
            r = self.client().post("/webhook", content=body, headers={"X-Line-Signature": sig})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "ok"})
        return r

    def assert_untouched(self, uid=UID):
        self.assertEqual(self.replies, [])
        self.assertEqual(self.llm_calls, [])
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.history(uid), [])
        self.assertNotIn(uid, main._recent_users)
        self.assertNotIn(uid, main._user_index)
        self.assertNotIn(uid, main._pending_messages)
        self.assertNotIn(uid, main._pending_tokens)
        self.assertNotIn(uid, main._pending_tasks)
        self.assertNotIn(uid, main._rate_timestamps)
        self.assertNotIn(uid, main._rate_warned)
        self.assertFalse(main.is_human_mode(uid))
        self.assertNotIn(uid, main._takeover_users)


class GroupSkipTests(GroupSkipBase):
    def test_group_and_room_messages_ignored(self):
        for src in (group_src, room_src):
            for text in ("你好，請問還有位子嗎？", "菜單", "/myid", main.DONE_KEYWORD, "請幫我轉真人"):
                with self.subTest(src=src.__name__, text=text):
                    self.post_events([text_event(text, src())])
                    self.assert_untouched()

    def test_group_handoff_reply_never_generated(self):
        main.ADMIN_USER_IDS = [UID2]
        main.ask_llm = lambda msg, history=None, summary="", **kw: self.llm_calls.append(msg) or am.HANDOFF
        self.post_events([text_event("我要找真人", group_src())])
        self.flush()   # 沒有緩衝內容：什麼都不會發生
        self.assert_untouched()

    def test_missing_user_id_does_not_crash(self):
        events = [
            text_event("群組訊息", group_src(uid=None)),
            text_event("多人聊天訊息", room_src(uid=None)),
            {"type": "message", "message": {"type": "image", "id": "1"}, "source": group_src(uid=None),
             "replyToken": "t"},
            {"type": "join", "source": {"type": "group", "groupId": GROUP_ID}, "replyToken": "t"},
            {"type": "leave", "source": {"type": "room", "roomId": ROOM_ID}},
            {"type": "memberJoined", "source": {"type": "group", "groupId": GROUP_ID}, "replyToken": "t"},
            {"type": "postback", "postback": {"data": "x"}, "source": group_src(uid=None), "replyToken": "t"},
        ]
        self.post_events(events)
        self.assertEqual(self.replies, [])
        self.assertEqual(main._pending_messages, {})
        self.assertEqual(main._recent_users, {})
        self.assertEqual(main._user_index, {})

    def test_group_events_all_types_skipped(self):
        """非文字事件在群組同樣略過（例如 follow/postback 帶 userId 也不處理）。"""
        with mock.patch.object(main, "record_user_activity") as rec, \
             mock.patch.object(main, "append_history") as app:
            self.post_events([
                {"type": "postback", "postback": {"data": "x"}, "source": group_src(), "replyToken": "t"},
                {"type": "message", "message": {"type": "sticker"}, "source": room_src(), "replyToken": "t"},
                text_event("hi", group_src()),
            ])
        rec.assert_not_called()
        app.assert_not_called()
        self.assert_untouched()

    def test_group_done_keeps_human_mode_and_myid_silent(self):
        self.quiet(main.enable_human_mode, UID)
        before = self.history()
        self.post_events([text_event(main.DONE_KEYWORD, group_src()), text_event("/myid", room_src())])
        self.assertTrue(main.is_human_mode(UID))
        self.assertEqual(self.replies, [])
        self.assertEqual(self.history(), before)

    def test_group_messages_from_muted_or_rich_menu_not_recorded(self):
        self.add(UID)
        main._config = {**main._config, "rich_menu_skip": [{"text": "訂位", "note": ""}]}
        self.post_events([text_event("哈囉", group_src()), text_event("訂位", room_src())])
        self.assertEqual(self.history(), [])
        self.assertEqual(self.replies, [])

    def test_group_flood_no_rate_limit_warning(self):
        self.post_events([text_event(f"訊息{i}", group_src(), token=f"t{i}") for i in range(40)])
        self.assert_untouched()

    def test_existing_history_kept(self):
        self.quiet(main.append_history, UID, "user", "之前的一對一訊息")
        self.quiet(main.append_history, UID, "assistant", "之前的回覆", source="llm")
        before = self.history()
        self.assertEqual(len(before), 2)
        self.post_events([text_event("群組裡說的話", group_src())])
        self.assertEqual(self.history(), before)

    def test_pending_one_to_one_buffer_not_cancelled_or_delayed(self):
        task = mock.Mock()
        main._pending_messages[UID] = ["一對一的訊息"]
        main._pending_tokens[UID] = "one-to-one-token"
        main._pending_tasks[UID] = task
        self.post_events([text_event("群組訊息", group_src(), token="group-token"),
                          text_event("多人聊天", room_src(), token="room-token")])
        task.cancel.assert_not_called()
        self.assertIs(main._pending_tasks[UID], task)
        self.assertEqual(main._pending_messages[UID], ["一對一的訊息"])
        self.assertEqual(main._pending_tokens[UID], "one-to-one-token")
        self.flush()
        self.assertEqual(self.llm_calls, ["一對一的訊息"])
        self.assertEqual([t for t, _ in self.replies], ["one-to-one-token"])
        self.assertNotIn("群組訊息", json.dumps(self.history(), ensure_ascii=False))


class OneToOneUnchangedTests(GroupSkipBase):
    def check_replied(self, src):
        self.post_events([text_event("你好", src)])
        self.assertEqual(main._pending_messages[UID], ["你好"])
        self.assertIn(UID, main._recent_users)
        self.assertIn(UID, main._user_index)
        self.flush()
        self.assertEqual(self.llm_calls, ["你好"])
        self.assertEqual(self.replies, [("reply-token-1", [{"type": "text", "text": "AI 回覆"}])])
        self.assertEqual([r["content"] for r in self.history()], ["你好", "AI 回覆"])

    def test_user_source_replied(self):
        self.check_replied(user_src())

    def test_source_without_type_replied(self):
        self.check_replied({"userId": UID})   # 沒有 type 欄位照舊處理

    def test_myid_in_one_to_one(self):
        self.post_events([text_event("/myid", user_src())])
        self.assertEqual(self.replies, [("reply-token-1", f"你的 LINE User ID：\n{UID}")])

    def test_mixed_batch_processes_one_to_one_after_group(self):
        self.post_events([
            text_event("群組訊息", group_src(uid=None), token="g1"),
            text_event("群組訊息2", group_src(UID2), token="g2"),
            text_event("請問營業時間", user_src(), token="u1"),
            text_event("多人聊天", room_src(UID2), token="r1"),
            text_event("/myid", user_src(UID2), token="u2"),
        ])
        self.assertEqual(main._pending_messages, {UID: ["請問營業時間"]})
        self.assertEqual(main._pending_tokens[UID], "u1")
        self.assertEqual(self.replies, [("u2", f"你的 LINE User ID：\n{UID2}")])
        self.flush()
        self.assertEqual(self.llm_calls, ["請問營業時間"])
        self.assertEqual(self.replies[-1][0], "u1")
        contents = [r["content"] for r in self.history()]
        self.assertIn("請問營業時間", contents)
        self.assertNotIn("群組訊息", contents)
        blob = json.dumps(self.history(UID2), ensure_ascii=False)
        self.assertNotIn("群組訊息2", blob)
        self.assertNotIn("多人聊天", blob)

    def test_is_group_event(self):
        self.assertTrue(main.is_group_event({"source": {"type": "group"}}))
        self.assertTrue(main.is_group_event({"source": {"type": "room", "userId": UID}}))
        for ev in ({"source": {"type": "user", "userId": UID}}, {"source": {"userId": UID}},
                   {"source": None}, {}, {"source": "group"}, None, []):
            self.assertFalse(main.is_group_event(ev), ev)


if __name__ == "__main__":
    unittest.main()
