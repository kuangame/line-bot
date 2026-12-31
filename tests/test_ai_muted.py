"""不由 AI 回覆名單測試。

沿用 test_human_mode 的 mock 環境：Anthropic / GitHub / MiniMax / LINE 全部是假的，
LINE profile API 用 mock 取代，不會送出任何真實請求或 LINE 訊息。
每個測試在自己的暫存目錄跑，並清掉 AI_MUTED_PATH / USER_INDEX_PATH / HISTORY_DIR /
HUMAN_STATE_PATH / RAILWAY_VOLUME_MOUNT_PATH，不受執行環境影響。
"""
import asyncio
import base64
import contextlib
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

try:
    import test_llm as base
    import test_human_mode as hm
except ImportError:
    from tests import test_llm as base
    from tests import test_human_mode as hm

main = base.main
PW = hm.PW
UID = "U" + "a1" * 16             # 符合 LINE user ID 格式的假 ID
UID2 = "U" + "b2" * 16
UID3 = "U" + "c3" * 16
ENV_KEYS = ("AI_MUTED_PATH", "USER_INDEX_PATH", "HISTORY_DIR", "HUMAN_STATE_PATH", "RAILWAY_VOLUME_MOUNT_PATH")
HANDOFF = "好的，我幫您轉交給專人處理"


def profile_ok(name):
    return lambda method, url, **kw: base.FakeResp(200, {"displayName": name})


def profile_fail(method, url, **kw):
    return base.FakeResp(404, {})


def file_sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def no_line_api(method, url, **kw):
    raise AssertionError(f"不應呼叫 LINE API: {url}")


class AiMutedBase(hm.HumanTakeoverTests):
    def setUp(self):
        super().setUp()
        self._saved_env = {k: os.environ.pop(k, None) for k in ENV_KEYS}
        self._saved_mute = {n: getattr(main, n) for n in (
            "ADMIN_USER_IDS", "_human_state_path", "push_text", "_line_request")}
        main.ADMIN_USER_IDS = []
        main._human_state_path = None
        main._line_request = no_line_api
        self.pushes = []
        main.push_text = lambda to, text: self.pushes.append((to, text))
        main._config = {"restaurant_info": "你是象象", "keyword_replies": [
            {"keywords": ["菜單"], "message_type": "both", "text": "這是我們的菜單", "image_url": "https://img/menu.jpg"},
        ]}
        main._config_source = "github"
        self.tmp = tempfile.mkdtemp(prefix="linebot-ai-muted-")
        self.path = os.path.join(self.tmp, "ai_muted.json")

    def tearDown(self):
        self.wait_name_fill()
        for n, v in self._saved_mute.items():
            setattr(main, n, v)
        for k, v in self._saved_env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)   # 只清測試自己建立的暫存目錄
        super().tearDown()

    def _clear_state(self):
        super()._clear_state()
        for d in (main._ai_muted, main._user_index, main._ai_send_locks, main._name_fail_until):
            d.clear()

    def wait_name_fill(self):
        t = main._name_fill_thread
        if t is not None:
            t.join(10)
            self.assertFalse(t.is_alive())

    # ── helpers ─────────────────────────────────────────────────
    def quiet(self, fn, *a, **kw):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            result = fn(*a, **kw)
        self.last_log = out.getvalue()
        return result

    def init_muted(self) -> str:
        self.quiet(main.init_ai_muted)
        return self.last_log

    def use_volume(self):
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = self.tmp
        self.init_muted()
        self.quiet(main.init_history)
        self.quiet(main.init_user_index)

    def restart(self) -> str:
        """模擬重新部署：清掉記憶體狀態後依啟動順序重新載入。"""
        self._clear_state()
        base.reset_history_state()
        logs = io.StringIO()
        with contextlib.redirect_stdout(logs):
            main.init_human_state()
            main.init_ai_muted()
            main.init_history()
            main.init_user_index()
        return logs.getvalue()

    def add(self, uid=UID, note="", line=profile_fail):
        main._line_request = line
        try:
            return self.quiet(main.add_ai_muted, uid, note)
        finally:
            main._line_request = no_line_api

    def send_as(self, uid, text, token="reply-token-1"):
        body = json.dumps({"events": [{
            "type": "message", "message": {"type": "text", "text": text},
            "source": {"userId": uid}, "replyToken": token,
        }]}).encode()
        sig = base64.b64encode(hmac.new(main.LINE_SECRET.encode(), body, hashlib.sha256).digest()).decode()
        with contextlib.redirect_stdout(io.StringIO()):
            r = self.client().post("/webhook", content=body, headers={"X-Line-Signature": sig})
        self.assertEqual(r.status_code, 200)

    def flush(self, uid=UID):
        """立刻處理合併緩衝（webhook 建立的 5 秒任務在 TestClient 結束時就取消了）。"""
        main.BUFFER_SECONDS = 0   # LLMTestBase 會還原
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(main.process_buffered(uid))

    def history(self, uid=UID):
        return main.load_history(uid)

    def read_file(self, path=None) -> dict:
        with open(path or self.path, encoding="utf-8") as f:
            return json.load(f)


# 只沿用 helper，不重跑人工接管的既有測試
for _name in dir(hm.HumanTakeoverTests):
    if _name.startswith("test_"):
        setattr(AiMutedBase, _name, None)


# ── 名單本身：加入、移除、名稱、持久化、損壞 ─────────────────────────
class AiMutedListTests(AiMutedBase):
    def test_add_fetches_display_name(self):
        r = self.add(note="熟客", line=profile_ok("王小明"))
        self.assertTrue(main.is_ai_muted(UID))
        self.assertTrue(r["created"])
        self.assertTrue(r["name_fetched"])
        self.assertEqual(r["user"]["display_name"], "王小明")
        self.assertEqual(r["user"]["note"], "熟客")
        self.assertGreater(r["user"]["added_at"], 0)

    def test_add_when_name_lookup_fails(self):
        for line in (profile_fail, mock.Mock(side_effect=OSError("network down"))):
            with self.subTest(line=line):
                self._clear_state()
                r = self.add(line=line)
                self.assertTrue(main.is_ai_muted(UID))
                self.assertFalse(r["name_fetched"])
                self.assertEqual(r["user"]["display_name"], "")

    def test_add_uses_known_name_without_line_api(self):
        main._user_profiles[UID] = "快取名稱"
        r = self.add(line=no_line_api)
        self.assertEqual(r["user"]["display_name"], "快取名稱")

    def test_add_again_keeps_added_at_and_updates_note(self):
        first = self.add(note="廠商")["user"]
        again = self.add(note="員工")
        self.assertFalse(again["created"])
        self.assertEqual(again["user"]["added_at"], first["added_at"])
        self.assertEqual(again["user"]["note"], "員工")
        self.assertEqual(self.add(note="")["user"]["note"], "員工")   # 空備註不覆蓋
        self.assertEqual(len(main.list_ai_muted()), 1)

    def test_remove(self):
        self.add()
        self.assertEqual(self.quiet(main.remove_ai_muted, UID)[0], True)
        self.assertFalse(main.is_ai_muted(UID))
        self.assertEqual(self.quiet(main.remove_ai_muted, UID)[0], False)

    def test_persist_across_restart(self):
        self.use_volume()
        self.add(note="熟客", line=profile_ok("王小明"))
        self.add(UID2)
        self.assertEqual(set(self.read_file()["users"]), {UID, UID2})
        self.assertEqual(self.read_file(self.path + ".bak"), self.read_file())
        self.quiet(main.remove_ai_muted, UID2)
        log = self.restart()
        self.assertTrue(main.is_ai_muted(UID))
        self.assertFalse(main.is_ai_muted(UID2))
        self.assertEqual(main._ai_muted[UID]["note"], "熟客")
        self.assertEqual(main._ai_muted[UID]["display_name"], "王小明")
        self.assertIn("users=1", log)

    def test_explicit_path_env(self):
        custom = os.path.join(self.tmp, "sub", "muted.json")
        os.environ["AI_MUTED_PATH"] = custom
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = os.path.join(self.tmp, "volume")
        self.init_muted()
        self.assertEqual(main._ai_muted_path, custom)
        self.add()
        self.assertIn(UID, self.read_file(custom)["users"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "volume", "ai_muted.json")))

    def test_no_volume_memory_only(self):
        log = self.init_muted()
        self.assertIsNone(main._ai_muted_path)
        self.assertIn("persistence disabled", log)
        r = self.add()
        self.assertFalse(r["saved"])
        self.assertTrue(main.is_ai_muted(UID))
        self.assertIn("尚未接上儲存空間", main.ai_muted_storage_warning())
        self.assertEqual(os.listdir(self.tmp), [])

    def test_refuses_path_inside_repo(self):
        target = base.REPO / "ai_muted_test_should_not_exist.json"
        os.environ["AI_MUTED_PATH"] = str(target)
        log = self.init_muted()
        self.assertIsNone(main._ai_muted_path)
        self.assertIn("拒絕使用", log)
        self.add()
        self.assertFalse(target.exists())
        os.environ["AI_MUTED_PATH"] = str(base.LOCAL_CONFIG)
        self.init_muted()
        self.assertIsNone(main._ai_muted_path)

    def test_corrupt_file_recovers_from_backup(self):
        self.use_volume()
        self.add(note="熟客")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('{"users": {broken')
        log = self.restart()
        self.assertTrue(main.is_ai_muted(UID))
        self.assertEqual(main._ai_muted[UID]["note"], "熟客")
        self.assertIn("已從備份副本恢復", log)
        self.assertEqual(main.ai_muted_storage_warning(), "")
        corrupt = [n for n in os.listdir(self.tmp) if n.startswith("ai_muted.json.corrupt-")]
        self.assertEqual(len(corrupt), 1)
        with open(os.path.join(self.tmp, corrupt[0]), encoding="utf-8") as f:
            self.assertEqual(f.read(), '{"users": {broken')
        self.assertIn(UID, self.read_file()["users"])   # 主檔已用備份重寫

    def test_missing_main_file_uses_backup(self):
        self.use_volume()
        self.add()
        os.replace(self.path, self.path + ".moved")   # 模擬主檔不見（不刪檔，改名）
        self.restart()
        self.assertTrue(main.is_ai_muted(UID))

    def test_corrupt_without_backup_does_not_crash(self):
        os.environ["AI_MUTED_PATH"] = self.path
        for content in ("not json", "[]", '{"users": []}', "\x00\x01"):
            with self.subTest(content=content):
                for n in os.listdir(self.tmp):
                    os.replace(os.path.join(self.tmp, n), os.path.join(self.tmp, "old-" + n))
                with open(self.path, "w", encoding="utf-8") as f:
                    f.write(content)
                self._clear_state()
                log = self.init_muted()
                self.assertEqual(main._ai_muted, {})
                self.assertIn("以空名單啟動", log)
                self.assertIn("損壞", main.ai_muted_storage_warning())
                self.assertTrue(any(n.startswith("ai_muted.json.corrupt-") for n in os.listdir(self.tmp)))

    def test_bad_entries_still_muted(self):
        os.environ["AI_MUTED_PATH"] = self.path
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "users": {UID: "壞掉的資料", "not-a-line-id": {}, UID2: {"note": 5}}}, f)
        log = self.init_muted()
        self.assertTrue(main.is_ai_muted(UID))
        self.assertTrue(main.is_ai_muted(UID2))
        self.assertIn("skipped=1", log)

    def test_write_failure_keeps_memory(self):
        self.use_volume()
        with mock.patch.object(main, "_atomic_write_json", side_effect=OSError("disk full")):
            r = self.add()
        self.assertFalse(r["saved"])
        self.assertTrue(main.is_ai_muted(UID))

    def test_thread_safe_concurrent_adds(self):
        self.use_volume()
        main._line_request = profile_fail
        uids = ["U" + f"{i:032x}" for i in range(30)]
        threads = [threading.Thread(target=main.add_ai_muted, args=(u, "n")) for u in uids]
        with contextlib.redirect_stdout(io.StringIO()):
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(set(self.read_file()["users"]), set(uids))
        self.assertEqual(len(main._ai_muted), 30)

    def test_logs_have_no_customer_data(self):
        self.use_volume()
        logs = io.StringIO()
        with contextlib.redirect_stdout(logs):
            main._line_request = profile_ok("王小明")
            main.add_ai_muted(UID, "秘密備註")
            main._line_request = mock.Mock(side_effect=OSError(f"https://api.line.me/v2/bot/profile/{UID2}"))
            main.add_ai_muted(UID2, "")
            main.remove_ai_muted(UID)
            main.init_ai_muted()
            main.init_user_index()
        out = logs.getvalue()
        for secret in (UID, UID2, "王小明", "秘密備註"):
            self.assertNotIn(secret, out)


# ── 訊息處理：名單使用者完全不由 AI 回覆 ──────────────────────────
class AiMutedWebhookTests(AiMutedBase):
    def setUp(self):
        super().setUp()
        main._user_profiles[UID] = "名單顧客"
        main._user_profiles[UID2] = "一般顧客"
        self.add()

    def assert_silent(self):
        self.assertEqual(self.replies, [])
        self.assertEqual(self.llm_calls, [])
        self.assertEqual(self.pushes, [])

    def test_no_ai_reply_and_history_recorded(self):
        self.send_as(UID, "請問今天有開嗎？")
        self.assertNotIn(UID, main._pending_messages)
        self.assert_silent()
        h = self.history()
        self.assertEqual([(r["role"], r["content"], r.get("muted")) for r in h], [("user", "請問今天有開嗎？", True)])

    def test_no_keyword_reply_or_image(self):
        self.send_as(UID, "菜單")
        self.assert_silent()
        self.assertNotIn("assistant", [r["role"] for r in self.history()])

    def test_no_rate_limit_warning(self):
        for i in range(main.RATE_LIMIT_COUNT + 5):
            self.send_as(UID, f"訊息{i}", token=f"t{i}")
        self.assert_silent()
        self.assertEqual(len(self.history()), main.RATE_LIMIT_COUNT + 5)   # 全部記錄

    def test_done_does_not_unmute(self):
        self.send_as(UID, main.DONE_KEYWORD, token="done-token")
        self.assert_silent()
        self.assertTrue(main.is_ai_muted(UID))
        self.send_as(UID, "還在嗎")
        self.assert_silent()

    def test_done_keeps_takeover_state(self):
        self.quiet(main.enable_human_mode, UID)
        self.send_as(UID, main.DONE_KEYWORD)
        self.assertTrue(main.is_human_mode(UID))
        self.assert_silent()

    def test_myid_still_works(self):
        self.send_as(UID, "/myid", token="myid-token")
        self.assertEqual(self.replies, [("myid-token", f"你的 LINE User ID：\n{UID}")])
        self.send_as(UID2, "/myid", token="myid-2")
        self.assertEqual(self.replies[-1], ("myid-2", f"你的 LINE User ID：\n{UID2}"))

    def test_other_users_unaffected(self):
        self.send_as(UID2, "請問營業時間？")
        self.assertEqual(main._pending_messages.get(UID2), ["請問營業時間？"])
        self.flush(UID2)
        self.assertEqual(self.llm_calls, ["請問營業時間？"])
        self.assertEqual(self.replies, [("reply-token-1", [{"type": "text", "text": "AI 回覆"}])])
        self.assertNotIn("muted", self.history(UID2)[0])

    def test_other_users_still_rate_limited(self):
        for i in range(main.RATE_LIMIT_COUNT + 1):
            self.send_as(UID2, f"訊息{i}", token=f"t{i}")
        self.assertEqual(self.replies, [(f"t{main.RATE_LIMIT_COUNT}", "您傳送訊息的速度太快，請稍後再試。")])

    def test_handoff_phrase_never_notifies(self):
        main.ADMIN_USER_IDS = ["Uadmin-test"]
        main.ask_llm = lambda *a, **kw: HANDOFF
        self.send_as(UID, "我要找真人")
        main._pending_messages[UID] = ["我要找真人"]   # 就算有殘留緩衝也不會處理
        main._pending_tokens[UID] = "tok"
        self.flush()
        self.assert_silent()
        self.assertFalse(main.is_human_mode(UID))

    def test_added_during_buffer(self):
        main._line_request = profile_fail
        self.quiet(main.remove_ai_muted, UID)
        self.send_as(UID, "你好")
        self.assertEqual(main._pending_messages.get(UID), ["你好"])
        self.add()                       # 5 秒合併期間被加入名單
        self.flush()
        self.assert_silent()
        self.assertEqual([(r["role"], r.get("muted")) for r in self.history()], [("user", True)])

    def test_added_during_llm_generation(self):
        self.quiet(main.remove_ai_muted, UID)
        main.ADMIN_USER_IDS = ["Uadmin-test"]

        def slow_llm(msg, history=None, summary=""):
            self.llm_calls.append(msg)
            main._line_request = profile_fail
            main.add_ai_muted(UID, "")   # AI 想回覆的期間被加入名單
            return HANDOFF

        main.ask_llm = slow_llm
        main._pending_messages[UID] = ["我要找真人"]
        main._pending_tokens[UID] = "tok"
        self.flush()
        self.assertEqual(self.replies, [])
        self.assertEqual(self.pushes, [])
        self.assertFalse(main.is_human_mode(UID))
        self.assertEqual([r["role"] for r in self.history()], ["user"])   # 沒有捏造助理回覆

    def test_added_during_keyword_and_error_paths(self):
        self.quiet(main.remove_ai_muted, UID)

        def failing_llm(msg, history=None, summary=""):
            main._ai_muted[UID] = {"display_name": "", "note": "", "added_at": 1.0}
            raise RuntimeError("boom")

        main.ask_llm = failing_llm
        main._pending_messages[UID] = ["你好"]
        main._pending_tokens[UID] = "tok"
        self.flush()
        self.assertEqual(self.replies, [])
        self.assertEqual([r["role"] for r in self.history()], ["user"])

    def test_notify_rechecks_before_push(self):
        main._ai_muted.pop(UID)
        main._ai_muted[UID] = {"display_name": "", "note": "", "added_at": 1.0}
        main._notify_admin_unless_muted(UID, "Uadmin-test", "msg")
        self.assertEqual(self.pushes, [])
        main._notify_admin_unless_muted(UID2, "Uadmin-test", "msg")
        self.assertEqual(self.pushes, [("Uadmin-test", "msg")])

    def test_add_waits_for_inflight_send(self):
        """送出鎖：加入名單會等進行中的送出結束，返回後就不會再送出。"""
        self.quiet(main.remove_ai_muted, UID)
        lock = main._ai_send_lock(UID)
        lock.acquire()
        done = threading.Event()
        main._line_request = profile_fail
        t = threading.Thread(target=lambda: (self.quiet(main.add_ai_muted, UID), done.set()))
        t.start()
        self.assertFalse(done.wait(0.2))
        self.assertFalse(main.is_ai_muted(UID))
        lock.release()
        t.join(5)
        self.assertTrue(done.is_set())
        self.assertTrue(main.is_ai_muted(UID))

    def test_remove_keeps_takeover(self):
        self.quiet(main.enable_human_mode, UID)
        self.quiet(main.remove_ai_muted, UID)
        self.assertTrue(main.is_human_mode(UID))
        self.send_as(UID, "還在嗎")
        self.assertEqual(self.replies, [])
        self.assertEqual(self.history()[-1].get("human_mode"), True)

    def test_remove_restores_ai(self):
        self.quiet(main.remove_ai_muted, UID)
        self.send_as(UID, "請問營業時間？")
        self.flush()
        self.assertEqual(self.llm_calls, ["請問營業時間？"])
        self.assertEqual(len(self.replies), 1)


# ── 選擇清單與使用者索引 ──────────────────────────────────────────
class CandidatesTests(AiMutedBase):
    def write_history(self, uid, records):
        os.makedirs(os.path.join(self.tmp, "history"), exist_ok=True)
        path = os.path.join(self.tmp, "history", hashlib.sha256(uid.encode()).hexdigest() + ".jsonl")
        with open(path, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        return path

    def test_recent_users_listed(self):
        main._user_profiles[UID] = "王小明"
        self.send_as(UID, "<img src=x onerror=alert(1)>想訂位")
        data = self.quiet(main.list_user_candidates)
        u = {x["user_id"]: x for x in data["users"]}[UID]
        self.assertEqual(u["display_name"], "王小明")
        self.assertEqual(u["last_msg"], "<img src=x onerror=alert(1)>想訂位")
        self.assertFalse(u["muted"])
        self.assertGreater(u["timestamp"], 0)

    def test_index_persists_across_restart(self):
        self.use_volume()
        main._user_profiles[UID] = "王小明"
        self.send_as(UID, "第一則")
        self.send_as(UID2, "第二則")
        self.restart()
        users = {x["user_id"]: x for x in main.list_user_candidates()["users"]}
        self.assertEqual(users[UID]["display_name"], "王小明")
        self.assertEqual(users[UID]["last_msg"], "第一則")
        self.assertEqual(users[UID2]["last_msg"], "第二則")
        self.assertEqual(list(users)[:2], [UID2, UID])   # 新的在前

    def test_old_history_mapped_from_takeover_records(self):
        """升級前的部署：只有接管記錄與 sha256 歷史檔，沒有使用者索引。"""
        hist = self.write_history(UID, [
            {"id": "1", "role": "user", "content": "舊的問題", "timestamp": 1000.0},
            {"id": "2", "role": "assistant", "content": "舊的回答", "timestamp": 1001.0},
        ])
        self.write_history(UID3, [{"id": "3", "role": "user", "content": "對應不到", "timestamp": 5.0}])
        before = file_sha(hist)
        with open(os.path.join(self.tmp, "human_state.json"), "w", encoding="utf-8") as f:
            json.dump({"version": 1, "human_mode": {}, "takeover_users": {
                UID: {"last_msg": "", "timestamp": 10.0, "display_name": "老顧客"}}}, f)
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = self.tmp
        self.restart()
        data = main.list_user_candidates()
        u = {x["user_id"]: x for x in data["users"]}[UID]
        self.assertEqual((u["display_name"], u["last_msg"], u["timestamp"]), ("老顧客", "舊的問題", 1001.0))
        self.assertEqual(data["unmapped_history"], 1)
        self.assertEqual(file_sha(hist), before)   # 歷史檔沒被改
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "user_index.json")))
        self.restart()   # 第二次啟動直接從索引讀
        self.assertIn(UID, {x["user_id"] for x in main.list_user_candidates()["users"]})

    def test_list_user_candidates_does_not_call_line_api(self):
        for i in range(50):
            main._recent_users["U" + f"{i:032x}"] = {"last_msg": "hi", "timestamp": float(i)}
        main._line_request = no_line_api
        self.assertEqual(self.quiet(main.list_user_candidates)["total"], 50)

    def test_corrupt_index_does_not_crash(self):
        os.environ["USER_INDEX_PATH"] = os.path.join(self.tmp, "user_index.json")
        with open(os.environ["USER_INDEX_PATH"], "w") as f:
            f.write("{oops")
        self.quiet(main.init_user_index)
        self.assertEqual(main._user_index, {})
        self.assertTrue(any(n.startswith("user_index.json.corrupt-") for n in os.listdir(self.tmp)))

    def test_muted_flag_in_candidates_and_humans(self):
        main._user_profiles[UID] = "王小明"
        self.quiet(main.enable_human_mode, UID)
        self.add()
        users = {x["user_id"]: x for x in main.list_user_candidates()["users"]}
        self.assertTrue(users[UID]["muted"])
        humans = self.client().get("/admin/humans", headers=PW).json()
        self.assertTrue(humans[0]["ai_muted"])


# ── 管理 API ──────────────────────────────────────────────────────
class AiMutedApiTests(AiMutedBase):
    ENDPOINTS = [("get", "/admin/ai-muted", None), ("get", "/admin/ai-muted/candidates", None),
                 ("post", "/admin/ai-muted", {"user_id": UID}), ("delete", f"/admin/ai-muted/{UID}", None)]

    def call(self, method, path, body=None, headers=PW):
        c = self.client()
        with contextlib.redirect_stdout(io.StringIO()):
            if method == "post":
                return c.post(path, json=body, headers=headers)
            return getattr(c, method)(path, headers=headers)

    def test_all_endpoints_require_password(self):
        for headers in ({}, {"X-Admin-Password": "wrong"}, {"X-Admin-Password": ""}):
            for method, path, body in self.ENDPOINTS:
                with self.subTest(headers=headers, path=path, method=method):
                    self.assertEqual(self.call(method, path, body, headers).status_code, 401)
        self.assertFalse(main.is_ai_muted(UID))

    def test_password_unset_rejects(self):
        main.ADMIN_PASSWORD = ""
        self.assertEqual(self.call("get", "/admin/ai-muted", headers={"X-Admin-Password": ""}).status_code, 401)

    def test_add_list_remove(self):
        main._line_request = profile_ok("王小明")
        r = self.call("post", "/admin/ai-muted", {"user_id": f"  {UID} ", "note": " 熟客 "})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])
        self.assertTrue(r.json()["name_fetched"])
        data = self.call("get", "/admin/ai-muted").json()
        self.assertFalse(data["persistent"])
        self.assertIn("尚未接上儲存空間", data["warning"])
        self.assertEqual(len(data["users"]), 1)
        u = data["users"][0]
        self.assertEqual((u["user_id"], u["display_name"], u["note"]), (UID, "王小明", "熟客"))
        r = self.call("delete", f"/admin/ai-muted/{UID}").json()
        self.assertEqual((r["ok"], r["removed"]), (True, True))
        self.assertEqual(self.call("get", "/admin/ai-muted").json()["users"], [])

    def test_add_with_name_failure(self):
        main._line_request = profile_fail
        r = self.call("post", "/admin/ai-muted", {"user_id": UID}).json()
        self.assertTrue(r["ok"])
        self.assertFalse(r["name_fetched"])
        self.assertTrue(main.is_ai_muted(UID))

    def test_persistent_flag_with_volume(self):
        self.use_volume()
        data = self.call("get", "/admin/ai-muted").json()
        self.assertTrue(data["persistent"])
        self.assertEqual(data["warning"], "")

    def test_validation(self):
        for body in (None, [], {"user_id": ""}, {"user_id": "abc"}, {"user_id": "U1 2"}, {"user_id": 5},
                     {"user_id": UID, "note": "字" * 101}, {"user_id": UID, "note": 3}):
            with self.subTest(body=body):
                self.assertEqual(self.call("post", "/admin/ai-muted", body).status_code, 400)
        self.assertEqual(self.call("delete", "/admin/ai-muted/not-an-id").status_code, 400)
        self.assertEqual(main._ai_muted, {})

    def test_remove_keeps_takeover_via_api(self):
        main._user_profiles[UID] = "王小明"
        self.quiet(main.enable_human_mode, UID)
        self.add()
        r = self.call("delete", f"/admin/ai-muted/{UID}").json()
        self.assertTrue(r["human_mode"])
        self.assertTrue(main.is_human_mode(UID))


# ── 選擇清單補齊 LINE 顯示名稱 ────────────────────────────────────
class NameFillTests(AiMutedBase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.calls_lock = threading.Lock()

    def line(self, names=None, fail=(), delay=0.0, raise_for=()):
        """假的 LINE profile API：names={uid: 名稱}；fail / raise_for 裡的 uid 回 404 / 丟例外。"""
        names = names or {}

        def fake(method, url, **kw):
            uid = url.rsplit("/", 1)[1]
            with self.calls_lock:
                self.calls.append(uid)
            if delay:
                threading.Event().wait(delay)
            if uid in raise_for:
                raise OSError(f"boom {url}")
            if uid in fail:
                return base.FakeResp(404, {})
            return base.FakeResp(200, {"displayName": names.get(uid, "名稱-" + uid[-4:])})
        return fake

    def get(self):
        with contextlib.redirect_stdout(io.StringIO()):
            r = self.client().get("/admin/ai-muted/candidates", headers=PW)
        self.assertEqual(r.status_code, 200)
        return r.json()

    def by_id(self, data):
        return {u["user_id"]: u for u in data["users"]}

    def test_fills_missing_names_and_persists(self):
        self.use_volume()
        self.send_as(UID, "想訂位")
        self.send_as(UID2, "營業時間？")
        main._user_profiles[UID3] = "已知名稱"
        self.send_as(UID3, "謝謝")
        self.assertEqual(self.by_id(self.quiet(main.list_user_candidates))[UID]["display_name"], "")
        main._line_request = self.line({UID: "王小明", UID2: "陳小華"})
        data = self.get()
        self.wait_name_fill()
        users = self.by_id(data)
        self.assertEqual((users[UID]["display_name"], users[UID]["last_msg"]), ("王小明", "想訂位"))
        self.assertEqual(users[UID2]["display_name"], "陳小華")
        self.assertGreater(users[UID]["timestamp"], 0)
        self.assertFalse(data["names_pending"])
        self.assertEqual(sorted(self.calls), sorted([UID, UID2]))   # 已知名稱的人不查
        main._line_request = no_line_api
        self.restart()   # 名稱已寫進 volume 上的索引
        users = self.by_id(self.quiet(main.list_user_candidates))
        self.assertEqual(users[UID]["display_name"], "王小明")
        self.assertEqual(self.get()["names_pending"], False)   # 都有名稱了，不再呼叫 LINE

    def test_saves_name_for_recent_user_missing_from_index(self):
        main._recent_users[UID] = {"last_msg": "x" * 100, "timestamp": 50.0}
        main._line_request = self.line({UID: "王小明"})
        self.get()
        self.wait_name_fill()
        self.assertEqual(main._user_index[UID], {"display_name": "王小明", "last_msg": "x" * 60, "timestamp": 50.0})

    def test_batch_limit_and_follow_up_refresh(self):
        n = main.NAME_FILL_BATCH + 5
        uids = ["U" + f"{i:032x}" for i in range(n)]
        for i, uid in enumerate(uids):
            main._recent_users[uid] = {"last_msg": "hi", "timestamp": float(i)}
        main._line_request = self.line()
        first = self.get()
        self.wait_name_fill()
        self.assertEqual(len(self.calls), main.NAME_FILL_BATCH)
        self.assertEqual(set(self.calls), set(uids[-main.NAME_FILL_BATCH:]))   # 先補最近的
        self.assertTrue(first["names_pending"])   # 還有人沒補，前端會再整理
        second = self.get()
        self.wait_name_fill()
        self.assertEqual(len(self.calls), n)
        third = self.get()
        self.assertFalse(third["names_pending"])
        self.assertTrue(all(u["display_name"] for u in third["users"]))

    def test_failures_cooldown_and_keep_user_id(self):
        main._recent_users[UID] = {"last_msg": "a", "timestamp": 2.0}
        main._recent_users[UID2] = {"last_msg": "b", "timestamp": 1.0}
        main._line_request = self.line(fail={UID}, raise_for={UID2})
        data = self.get()
        self.wait_name_fill()
        self.assertEqual(sorted(self.calls), sorted([UID, UID2]))
        data = self.get()
        self.assertEqual(sorted(self.calls), sorted([UID, UID2]))   # 冷卻中不重試
        self.assertFalse(data["names_pending"])                       # 前端不會一直重新整理
        users = self.by_id(data)
        self.assertEqual((users[UID]["user_id"], users[UID]["display_name"]), (UID, ""))
        with mock.patch.object(main.time, "time", return_value=main.time.time() + main.NAME_FAIL_COOLDOWN + 1):
            self.assertEqual(sorted(main._names_to_fill(data["users"])), sorted([UID, UID2]))   # 冷卻結束可再查

    def test_manual_add_ignores_cooldown(self):
        main._recent_users[UID] = {"last_msg": "a", "timestamp": 2.0}
        main._line_request = self.line(fail={UID})
        self.get()
        self.wait_name_fill()
        r = self.add(line=profile_ok("王小明"))   # 後台手動加入仍會查
        self.assertEqual(r["user"]["display_name"], "王小明")
        self.assertNotIn(UID, main._name_fail_until)

    def test_wait_is_bounded_and_single_flight(self):
        main.NAME_FILL_WAIT, saved = 0.05, main.NAME_FILL_WAIT
        self.addCleanup(setattr, main, "NAME_FILL_WAIT", saved)
        for i in range(3):
            main._recent_users["U" + f"{i:032x}"] = {"last_msg": "hi", "timestamp": float(i)}
        main._line_request = self.line(delay=0.5)
        start = main.time.monotonic()
        data = self.get()
        self.assertLess(main.time.monotonic() - start, 0.45)   # 不等查詢完成就回傳
        self.assertTrue(data["names_pending"])
        self.assertTrue(all(u["display_name"] == "" for u in data["users"]))
        self.get()   # 前一輪還在跑：不重複啟動
        self.wait_name_fill()
        self.assertEqual(len(self.calls), 3)
        self.assertTrue(all(u["display_name"] for u in self.get()["users"]))

    def test_total_budget_limits_lookups(self):
        main.NAME_FILL_BUDGET, saved = 0.15, main.NAME_FILL_BUDGET
        self.addCleanup(setattr, main, "NAME_FILL_BUDGET", saved)
        for i in range(main.NAME_FILL_BATCH):
            main._recent_users["U" + f"{i:032x}"] = {"last_msg": "hi", "timestamp": float(i)}
        main._line_request = self.line(delay=0.1)
        self.get()
        self.wait_name_fill()
        self.assertLessEqual(len(self.calls), main.NAME_FILL_WORKERS * 2)
        self.assertEqual(main._name_fail_until, {})   # 沒查到的人不算失敗，下次再查

    def test_webhook_not_blocked_by_name_fill(self):
        main._recent_users[UID2] = {"last_msg": "hi", "timestamp": 1.0}
        main.NAME_FILL_WAIT, saved = 0.0, main.NAME_FILL_WAIT
        self.addCleanup(setattr, main, "NAME_FILL_WAIT", saved)
        main._line_request = self.line(delay=0.5)
        self.get()
        self.assertTrue(main.name_fill_running())
        main._user_profiles[UID] = "顧客"
        start = main.time.monotonic()
        self.send_as(UID, "你好")
        self.assertLess(main.time.monotonic() - start, 0.4)
        self.wait_name_fill()

    def test_removed_then_readded_uses_filled_name(self):
        main._recent_users[UID] = {"last_msg": "a", "timestamp": 2.0}
        self.add()                                  # 加入時查名稱失敗 → 進入冷卻
        self.assertIn(UID, main._name_fail_until)
        self.quiet(main.remove_ai_muted, UID)
        main._line_request = self.line({UID: "王小明"})
        self.get()
        self.wait_name_fill()
        self.assertEqual(self.calls, [])             # 冷卻中，開清單不查
        main._name_fail_until.clear()                # 冷卻結束
        self.get()
        self.wait_name_fill()
        self.assertFalse(self.by_id(self.get())[UID]["muted"])
        r = self.add(line=profile_fail)   # 再次加入：LINE 失敗也沿用已補到的名稱
        self.assertTrue(r["created"])
        self.assertEqual(r["user"]["display_name"], "王小明")
        self.assertTrue(r["name_fetched"])
        self.assertTrue(self.by_id(self.get())[UID]["muted"])

    def test_logs_have_no_customer_data(self):
        main._recent_users[UID] = {"last_msg": "秘密訊息", "timestamp": 2.0}
        main._recent_users[UID2] = {"last_msg": "b", "timestamp": 1.0}
        main._line_request = self.line({UID: "王小明"}, raise_for={UID2})
        logs = io.StringIO()
        with contextlib.redirect_stdout(logs):
            self.client().get("/admin/ai-muted/candidates", headers=PW)
            self.wait_name_fill()
        for secret in (UID, UID2, "王小明", "秘密訊息"):
            self.assertNotIn(secret, logs.getvalue())

    def test_frontend_refreshes_while_pending(self):
        page = main.admin_page()
        body = page.split("function loadMutedCandidates")[1].split("\nfunction ")[0]
        self.assertIn("data.names_pending", body)
        self.assertIn("setTimeout(() => loadMutedCandidates(attempt + 1)", body)
        self.assertIn("attempt < 5", body)


# ── 後台頁面 ──────────────────────────────────────────────────────
class AdminPageTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.page = TestClient(main.app).get("/admin").text
        self.script = re.search(r"<script>(.*?)</script>", self.page, re.S).group(1)

    def func(self, name):
        m = re.search(r"function " + name + r"\(.*?\n}\n", self.script, re.S)
        self.assertIsNotNone(m, name)
        return m.group(0)

    def test_tab_and_controls(self):
        self.assertIn("switchTab('muted')\">不由 AI 回覆</div>", self.page)
        self.assertIn("names = ['keywords','info','humans','muted','memory','richmenu','versions']", self.script)
        tab = self.page.split('id="tab-muted"')[1].split('id="tab-versions"')[0]
        for needle in ('id="mutedUid"', 'id="mutedNote"', "addMutedFromForm()", 'id="mutedList"',
                       'id="mutedCandidates"', "loadMutedCandidates()", 'id="mutedStorageWarn"', "熟客／廠商／員工"):
            self.assertIn(needle, tab)
        self.assertIn("'移除'", self.func("renderMuted"))
        self.assertIn("'加入名單'", self.func("renderMutedCandidates"))
        self.assertIn("'加入不回覆名單'", self.func("renderHumans"))

    def test_api_paths(self):
        self.assertIn("adminFetch('/ai-muted', 'POST'", self.script)
        self.assertIn("adminFetch('/ai-muted/' + encodeURIComponent(userId), 'DELETE')", self.script)
        self.assertIn("adminFetch('/ai-muted/candidates')", self.script)
        self.assertIn("'X-Admin-Password': pw", self.func("adminFetch"))

    def test_customer_data_not_rendered_as_html(self):
        for name in ("renderMuted", "renderMutedCandidates", "renderHumans"):
            body = self.func(name)
            self.assertNotIn("innerHTML", body, name)
            self.assertNotIn("${", body, name)
            self.assertNotIn("onclick=\"", body, name)
        self.assertIn("e.append(c instanceof Node ? c : String(c))", self.func("h"))

    @unittest.skipUnless(shutil.which("node"), "沒有 node")
    def test_javascript_syntax(self):
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
            f.write(self.script)
        try:
            r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        finally:
            os.unlink(f.name)   # 只刪測試自己建立的暫存檔


if __name__ == "__main__":
    unittest.main()
