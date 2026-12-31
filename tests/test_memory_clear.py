"""後台「清空記憶／復原上一次清空」測試（v1.9.0）。

沿用 test_history 的 mock 環境：Anthropic 連本機假伺服器，GitHub / MiniMax / LINE 都是假的，
不會送出任何真實請求或 LINE 訊息。每個測試在自己的暫存目錄跑。
"""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

try:
    import test_llm as base
    import test_history as th
except ImportError:
    from tests import test_llm as base
    from tests import test_history as th

main = base.main
UID = th.UID
UID2 = th.UID2
UID3 = "Uonly-id-customer-3"           # 只有 ID、沒有名稱的舊資料
PW = th.PW
BAD_PW = {"X-Admin-Password": "wrong"}
NOTE = "已報春酒 5000 元菜單，客人考慮中"
SUMMARY = "客人詢問 3/15 春酒，約 5 桌，看過牡丹廳。"
SUMMARY2 = "客人改問 4/1 喜宴，約 10 桌。"


class _Base(th.HistoryTests):
    """只借用 HistoryTests 的環境與 helper，不重跑它的測試。"""


for _name in dir(th.HistoryTests):
    if _name.startswith("test_"):
        setattr(_Base, _name, None)


class MemoryClearTests(_Base):
    def setUp(self):
        super().setUp()
        self._saved_mc = {n: getattr(main, n) for n in ("MEMORY_LOCK_WAIT", "_line_request")}
        main._line_request = mock.Mock(side_effect=AssertionError("不應呼叫 LINE API"))

    def tearDown(self):
        for t in list(main._summary_threads.values()):
            t.join(timeout=5)
        for n, v in self._saved_mc.items():
            setattr(main, n, v)
        super().tearDown()

    # ── helpers ─────────────────────────────────────────────────
    def quiet(self, fn, *a, **kw):
        with contextlib.redirect_stdout(io.StringIO()):
            return fn(*a, **kw)

    def call(self, method, path, headers=PW, **kw):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = self.client().request(method, path, headers=headers, **kw)
        self.last_log = out.getvalue()
        return r

    def clear(self, uid=UID, headers=PW):
        return self.call("POST", f"/admin/memory/{uid}/clear", headers=headers)

    def restore(self, uid=UID, headers=PW):
        return self.call("POST", f"/admin/memory/{uid}/restore", headers=headers)

    def set_summary(self, uid=UID, text=SUMMARY, count=0, last_id=None):
        self.quiet(main.save_summary_state, uid, {"summary": text, "summarized_count": count,
                                                  "last_id": last_id, "updated_at": 1.0})

    def state(self, uid=UID):
        return self.quiet(main.load_summary_state, uid)

    def h(self, uid=UID) -> str:
        return hashlib.sha256(uid.encode()).hexdigest()

    def sum_file(self, uid=UID) -> Path:
        return Path(self.tmp, self.h(uid) + ".summary.json")

    def archive_dir(self) -> Path:
        return Path(self.tmp, "archive")

    def archived(self, sub="") -> list[str]:
        d = self.archive_dir() / sub if sub else self.archive_dir()
        return sorted(n for n in os.listdir(d) if os.path.isfile(d / n)) if d.is_dir() else []

    def seed_conv(self, uid=UID, n=4, prefix="舊"):
        self.seed(uid, [("user" if i % 2 == 0 else "assistant", f"{prefix}{i}") for i in range(n)])

    def memory_list(self):
        r = self.call("GET", "/admin/memory")
        self.assertEqual(r.status_code, 200, r.text)
        return {u["user_id"]: u for u in r.json()["users"]}, r.json()

    def tree(self) -> dict:
        out = {}
        for root, _, names in os.walk(self.tmp):
            for n in names:
                p = os.path.join(root, n)
                out[os.path.relpath(p, self.tmp)] = Path(p).read_bytes()
        return out

    # ── 權限 ────────────────────────────────────────────────────
    def test_all_endpoints_require_auth(self):
        self.use_dir()
        self.seed_conv()
        self.set_summary()
        before = self.tree()
        for headers in ({}, BAD_PW):
            self.assertEqual(self.call("GET", "/admin/memory", headers=headers).status_code, 401)
            self.assertEqual(self.clear(headers=headers).status_code, 401)
            self.assertEqual(self.restore(headers=headers).status_code, 401)
        main.ADMIN_PASSWORD = ""                       # 沒設定密碼時一律拒絕
        self.assertEqual(self.clear(headers={"X-Admin-Password": ""}).status_code, 401)
        self.assertEqual(self.tree(), before)
        self.assertEqual(len(self.hist()), 4)
        self.assertEqual(self.state()["summary"], SUMMARY)

    def test_invalid_user_id_rejected(self):
        self.use_dir()
        before = self.tree()
        for bad in ("bad-id", "U..", "Uab%2F..%2F..", "x" * 10):
            for action in ("clear", "restore"):
                r = self.call("POST", f"/admin/memory/{bad}/{action}")
                self.assertIn(r.status_code, (400, 404), (bad, action))
        r = self.call("POST", "/admin/memory/..%2F..%2Fetc/clear")
        self.assertIn(r.status_code, (400, 404))
        self.assertEqual(self.tree(), before)

    # ── 清空：封存（volume） ────────────────────────────────────
    def test_clear_archives_history_and_summary(self):
        self.use_dir()
        self.seed_conv()
        self.quiet(main.release_human_mode, UID, NOTE)          # 含 staff_note
        self.set_summary(count=2, last_id=self.hist()[1]["id"])
        raw_hist, raw_sum = self.file().read_bytes(), self.sum_file().read_bytes()
        r = self.clear()
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["cleared"])
        self.assertEqual(body["archived_messages"], 5)
        self.assertTrue(body["summary"])
        self.assertEqual(body["archives"], 1)
        self.assertEqual(body["messages"], 0)                     # 目前則數
        self.assertTrue(body["persistent"])
        # 原檔已不在歷史目錄；封存檔內容一模一樣
        self.assertFalse(self.file().exists())
        self.assertFalse(self.sum_file().exists())
        names = self.archived()
        self.assertEqual(len(names), 2)
        for n in names:
            self.assertRegex(n, r"^" + self.h() + r"-\d{8}T\d{12}Z\.(jsonl|summary\.json)$")
        jsonl = next(n for n in names if n.endswith(".jsonl"))
        self.assertEqual((self.archive_dir() / jsonl).read_bytes(), raw_hist)
        self.assertEqual((self.archive_dir() / jsonl.replace(".jsonl", ".summary.json")).read_bytes(), raw_sum)
        # 讀取時已經沒有任何前文、摘要、staff_note
        self.assertEqual(self.hist(), [])
        self.assertEqual(main.get_summary(UID), "")
        self.assertEqual(self.state(), main._empty_summary_state())
        self.assertEqual(self.net.puts, [])                       # 不寫 GitHub

    def test_next_reply_has_no_previous_context(self):
        self.use_dir()
        self.seed_conv()
        self.quiet(main.release_human_mode, UID, NOTE)
        self.set_summary()
        self.clear()
        calls = []
        main.ask_llm = lambda msg, history=None, summary="": calls.append((msg, list(history or []), summary)) or "好"
        self.round("你好")
        self.assertEqual(calls, [("你好", [], "")])
        # 真正組 system prompt：沒有摘要、沒有真人處理重點
        prompt = main.build_system_prompt("你是象象", main.get_summary(UID), calls[0][1])
        self.assertEqual(prompt, "你是象象")
        self.assertEqual(self.pairs(), [("user", "你好"), ("assistant", "好")])

    def test_next_reply_real_llm_request_has_no_context(self):
        self.use_dir()
        main.ANTHROPIC_API_KEY = "test-fake-anthropic-key"
        self.seed_conv()
        self.quiet(main.release_human_mode, UID, NOTE)
        self.set_summary()
        self.clear()
        self.real_llm()
        base.ANTH["script"].append("text:您好")
        self.round("請問營業時間")
        req = [r["body"] for r in base.ANTH["requests"] if r["body"].get("system") != main.SUMMARY_SYSTEM_PROMPT]
        self.assertEqual(len(req), 1)
        self.assertEqual(req[0]["messages"], [{"role": "user", "content": "請問營業時間"}])
        system = json.dumps(req[0]["system"], ensure_ascii=False)
        for gone in (SUMMARY, NOTE, "舊0", main.STAFF_NOTE_PROMPT_HEADER.strip(), "先前的對話重點"):
            self.assertNotIn(gone, system)

    def test_clear_includes_unsaved_records(self):
        self.use_dir()
        self.seed_conv(n=2)
        with mock.patch.object(main, "_append_lines", side_effect=OSError("disk")):
            self.seed(UID, [("user", "還沒寫進磁碟")])
        self.assertIn(UID, main._history_unsaved)
        r = self.clear()
        self.assertEqual(r.json()["archived_messages"], 3)
        self.assertNotIn(UID, main._history_unsaved)
        jsonl = next(n for n in self.archived() if n.endswith(".jsonl"))
        content = (self.archive_dir() / jsonl).read_text(encoding="utf-8")
        self.assertIn("還沒寫進磁碟", content)
        self.assertEqual(self.hist(), [])

    def test_clear_aborts_when_unsaved_cannot_be_written(self):
        self.use_dir()
        self.seed_conv(n=2)
        with mock.patch.object(main, "_append_lines", side_effect=OSError("disk")):
            self.seed(UID, [("user", "還沒寫進磁碟")])
            r = self.clear()
        self.assertEqual(r.status_code, 500)
        self.assertFalse(r.json()["ok"])
        self.assertEqual(self.archived(), [])
        self.assertEqual([c for _, c in self.pairs()], ["舊0", "舊1", "還沒寫進磁碟"])

    def test_clear_archives_newer_in_memory_summary(self):
        """摘要寫檔失敗只存在記憶體時，封存的是記憶體裡較新的版本，之後也不會再讀到。"""
        self.use_dir()
        self.seed_conv()
        self.set_summary(text="舊摘要")
        with mock.patch.object(main, "_atomic_write_json", side_effect=OSError("disk")):
            self.set_summary(text=SUMMARY)
        self.assertEqual(json.loads(self.sum_file().read_text(encoding="utf-8"))["summary"], "舊摘要")
        self.clear()
        sfile = next(n for n in self.archived() if n.endswith(".summary.json"))
        self.assertEqual(json.loads((self.archive_dir() / sfile).read_text(encoding="utf-8"))["summary"], SUMMARY)
        self.assertEqual(main.get_summary(UID), "")
        self.restart()
        self.assertEqual(main.get_summary(UID), "")

    def test_clear_rolls_back_when_history_move_fails(self):
        self.use_dir()
        self.seed_conv()
        self.set_summary()
        raw = self.sum_file().read_bytes()
        real = main._move_no_overwrite

        def flaky(src, dst):
            if src.endswith(".jsonl"):
                raise OSError("disk")
            return real(src, dst)
        with mock.patch.object(main, "_move_no_overwrite", side_effect=flaky):
            r = self.clear()
        self.assertEqual(r.status_code, 500)
        self.assertEqual(self.sum_file().read_bytes(), raw)      # 摘要放回原位
        self.assertEqual(self.archived(), [])
        self.assertEqual(len(self.hist()), 4)
        self.assertEqual(main.get_summary(UID), SUMMARY)

    def test_clear_nothing(self):
        self.use_dir()
        r = self.clear()
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["cleared"])
        self.assertEqual(r.json()["archives"], 0)
        self.assertFalse(self.archive_dir().exists())

    def test_clear_updates_user_index_but_keeps_name(self):
        self.use_dir()
        main._user_index_path = os.path.join(self.tmp, "user_index.json")
        self.send("我想訂 3/15 春酒")
        self.quiet(main.remember_display_name, UID, "測試顧客")
        self.assertEqual(main._user_index[UID]["last_msg"], "我想訂 3/15 春酒")
        self.clear()
        self.assertEqual(main._user_index[UID]["last_msg"], "")
        self.assertEqual(main._user_index[UID]["display_name"], "測試顧客")
        self.assertEqual(main._recent_users[UID]["last_msg"], "")
        saved = json.loads(Path(main._user_index_path).read_text(encoding="utf-8"))
        self.assertNotIn("春酒", json.dumps(saved, ensure_ascii=False))
        self.restore()                                           # 復原時片段也回來
        self.assertEqual(main._user_index[UID]["last_msg"], "我想訂 3/15 春酒")

    # ── 接管、不回覆名單、其他顧客都不受影響 ─────────────────────
    def test_takeover_and_muted_unchanged(self):
        self.use_dir()
        main._human_state_path = os.path.join(self.tmp, "human_state.json")
        main._ai_muted_path = os.path.join(self.tmp, "ai_muted.json")
        self.seed_conv()
        self.enable()
        self.quiet(main.add_ai_muted, UID, "熟客")
        files = {p: Path(p).read_bytes() for p in (main._human_state_path, main._ai_muted_path,
                                                   main._ai_muted_path + ".bak")}
        takeover, muted, human = (json.loads(json.dumps(d)) for d in (main._takeover_users, main._ai_muted,
                                                                         main._human_mode))
        for fn in (self.clear, self.restore, self.clear):
            self.assertEqual(fn().status_code, 200)
            self.assertTrue(main.is_human_mode(UID))
            self.assertTrue(main.is_ai_muted(UID))
            self.assertEqual(main._takeover_users, takeover)
            self.assertEqual(main._ai_muted, muted)
            self.assertEqual(main._human_mode, human)
            for p, raw in files.items():
                self.assertEqual(Path(p).read_bytes(), raw, p)
        r = self.clear().json()
        self.assertTrue(r["human_mode"])
        self.assertTrue(r["ai_muted"])

    def test_released_takeover_stays_released(self):
        self.use_dir()
        self.enable()
        self.quiet(main.release_human_mode, UID, NOTE)
        self.clear()
        self.assertFalse(main.is_human_mode(UID))
        self.assertIn(UID, main._takeover_users)
        self.assertFalse(main.is_ai_muted(UID))

    def test_other_customers_not_affected(self):
        self.use_dir()
        self.seed_conv()
        self.seed_conv(UID2, prefix="二")
        self.set_summary()
        self.set_summary(UID2, text=SUMMARY2)
        raw2, sum2 = self.file(UID2).read_bytes(), self.sum_file(UID2).read_bytes()
        self.clear()
        self.seed_conv(n=2, prefix="新")
        self.restore()
        self.assertEqual(self.file(UID2).read_bytes(), raw2)
        self.assertEqual(self.sum_file(UID2).read_bytes(), sum2)
        self.assertEqual(main.get_summary(UID2), SUMMARY2)
        self.assertTrue(all(n.startswith(self.h(UID) + "-") for n in self.archived() + self.archived("restored")))
        self.assertEqual(main.memory_epoch(UID2), 0)

    # ── 復原 ────────────────────────────────────────────────────
    def test_restore_without_new_conversation_is_exact(self):
        self.use_dir()
        self.seed_conv()
        self.set_summary(count=2, last_id=self.hist()[1]["id"])
        raw_hist, state = self.file().read_bytes(), self.state()
        self.clear()
        r = self.restore()
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertFalse(body["merged"])
        self.assertEqual(body["restored_messages"], 4)
        self.assertEqual(body["archives"], 0)
        self.assertEqual(body["restored"], 1)
        self.assertEqual(self.file().read_bytes(), raw_hist)
        self.assertEqual(self.state(), state)
        # 復原過的封存移到 restored/，沒有刪除，也不能再復原一次
        self.assertEqual(self.archived(), [])
        self.assertEqual(len(self.archived("restored")), 2)
        r2 = self.restore()
        self.assertEqual(r2.status_code, 404)
        self.assertEqual(self.file().read_bytes(), raw_hist)

    def test_restore_merges_when_new_messages_exist(self):
        self.use_dir()
        self.seed_conv(n=4, prefix="舊")
        self.set_summary(text=SUMMARY, count=2, last_id=self.hist()[1]["id"])
        self.clear()
        self.seed_conv(n=3, prefix="新")
        self.quiet(main.release_human_mode, UID, NOTE)
        r = self.restore().json()
        self.assertTrue(r["merged"])
        self.assertEqual((r["messages"], r["restored_messages"]), (8, 4))
        self.assertEqual([c for _, c in self.pairs()], ["舊0", "舊1", "舊2", "舊3", "新0", "新1", "新2", NOTE])
        ids = [x["id"] for x in self.hist()]
        self.assertEqual(len(ids), len(set(ids)))
        st = self.state()
        self.assertEqual(st["summary"], SUMMARY)
        self.assertEqual(st["summarized_count"], 2)              # 進度仍指向封存裡的位置
        self.assertEqual(st["last_id"], self.hist()[1]["id"])
        self.restart()                                           # 寫進檔案，重啟後一樣
        self.assertEqual(len(self.hist()), 8)
        self.assertEqual(main.get_summary(UID), SUMMARY)

    def test_restore_merges_both_summaries_without_loss(self):
        self.use_dir()
        self.seed_conv(n=30, prefix="舊")
        self.set_summary(text=SUMMARY, count=30, last_id=self.hist()[-1]["id"])
        self.clear()
        self.seed_conv(n=50, prefix="新")
        new_ids = [x["id"] for x in self.hist()]
        self.set_summary(text=SUMMARY2, count=10, last_id=new_ids[9])
        self.restore()
        st = self.state()
        self.assertIn(SUMMARY, st["summary"])
        self.assertIn(SUMMARY2, st["summary"])
        self.assertLess(st["summary"].index(SUMMARY), st["summary"].index(SUMMARY2))
        self.assertEqual(st["summarized_count"], 40)
        self.assertEqual(st["last_id"], new_ids[9])
        # 之後的摘要從正確位置接著做（最近 20 則視窗以外：新10 ~ 新29）
        pending = main._summary_pending(self.hist(), st)
        self.assertEqual([x["content"] for x in pending], [f"新{i}" for i in range(10, 30)])

    def test_merge_summary_rules(self):
        rec = lambda p, n: [{"id": f"{p}{i}", "role": "user", "content": "x", "timestamp": 1.0} for i in range(n)]
        e = main._empty_summary_state()
        a, c = rec("a", 5), rec("c", 3)
        # 封存只摘要到一半：從封存的位置重新摘要，兩份摘要都保留
        st = main._merge_summary(a, {**e, "summary": "A", "summarized_count": 2, "last_id": "a1"},
                                 c, {**e, "summary": "C", "summarized_count": 3, "last_id": "c2"})
        self.assertEqual((st["summary"], st["summarized_count"], st["last_id"]), ("A\nC", 2, "a1"))
        # 封存全部摘要過：接上目前的進度
        st = main._merge_summary(a, {**e, "summary": "A", "summarized_count": 5, "last_id": "a4"},
                                 c, {**e, "summary": "C", "summarized_count": 2, "last_id": "c1"})
        self.assertEqual((st["summarized_count"], st["last_id"]), (7, "c1"))
        # 封存全部摘要過、目前沒有摘要
        st = main._merge_summary(a, {**e, "summary": "A", "summarized_count": 5, "last_id": "a4"}, c, e)
        self.assertEqual((st["summary"], st["summarized_count"], st["last_id"]), ("A", 5, "a4"))
        # 只有目前有摘要：封存的舊對話還沒摘要過，從頭重新摘要，目前的摘要保留
        st = main._merge_summary(a, e, c, {**e, "summary": "C", "summarized_count": 3, "last_id": "c2"})
        self.assertEqual((st["summary"], st["summarized_count"], st["last_id"]), ("C", 0, None))
        # 都沒有摘要
        self.assertIsNone(main._merge_summary(a, e, c, e))
        # 進度超過長度（舊格式）也不會出錯
        st = main._merge_summary(a, {**e, "summary": "A", "summarized_count": 99}, [], e)
        self.assertEqual((st["summarized_count"], st["last_id"]), (5, "a4"))

    def test_restore_latest_of_multiple_archives(self):
        self.use_dir()
        main._recent_users[UID] = {"last_msg": "", "timestamp": time.time()}
        self.seed_conv(n=2, prefix="第一次")
        self.clear()
        self.seed_conv(n=2, prefix="第二次")
        self.clear()
        self.assertEqual(self.memory_list()[0][UID]["archives"], 2)
        r = self.restore().json()
        self.assertEqual(r["archives"], 1)
        self.assertEqual([c for _, c in self.pairs()], ["第二次0", "第二次1"])
        r = self.restore().json()                                # 再復原較早那一份：接在前面
        self.assertTrue(r["merged"])
        self.assertEqual(r["archives"], 0)
        self.assertEqual([c for _, c in self.pairs()], ["第一次0", "第一次1", "第二次0", "第二次1"])
        self.assertEqual(len(self.archived("restored")), 2)

    def test_archive_name_collision_not_overwritten(self):
        self.use_dir()
        with mock.patch.object(main, "_archive_stamp", return_value="20261231T120000000000Z"):
            self.seed_conv(n=2, prefix="一")
            self.clear()
            self.seed_conv(n=2, prefix="二")
            self.clear()
            self.seed_conv(n=2, prefix="三")
            self.clear()
        names = sorted(self.archived(), key=lambda n: main._archive_sort_key(n.split(".")[0]))
        self.assertEqual(names, [f"{self.h()}-20261231T120000000000Z{s}.jsonl" for s in ("", "-1", "-2")])
        contents = [(self.archive_dir() / n).read_text(encoding="utf-8") for n in names]
        for text, prefix in zip(contents, "一二三"):
            self.assertIn(prefix + "0", text)
        r = self.restore().json()                                # 最新的是 -2
        self.assertEqual([c for _, c in self.pairs()], ["三0", "三1"])
        self.assertEqual(r["archives"], 2)

    def test_restore_is_idempotent_if_restored_move_failed(self):
        """封存移到 restored/ 失敗時，再按一次復原也不會重複資料。"""
        self.use_dir()
        self.seed_conv()
        self.clear()
        self.seed_conv(n=2, prefix="新")
        real = main._move_no_overwrite
        with mock.patch.object(main, "_move_no_overwrite",
                               side_effect=lambda s, d: (_ for _ in ()).throw(OSError("disk"))
                               if "restored" in d else real(s, d)):
            r = self.restore().json()
        self.assertTrue(r["ok"])
        self.assertFalse(r["archive_moved"])
        self.restore()
        self.assertEqual([c for _, c in self.pairs()], ["舊0", "舊1", "舊2", "舊3", "新0", "新1"])

    def test_restore_write_failure_changes_nothing(self):
        self.use_dir()
        self.seed_conv()
        self.clear()
        self.seed_conv(n=1, prefix="新")
        raw = self.file().read_bytes()
        with mock.patch.object(main, "_atomic_write_bytes", side_effect=OSError("disk")):
            r = self.restore()
        self.assertEqual(r.status_code, 500)
        self.assertEqual(self.file().read_bytes(), raw)
        self.assertEqual(len([n for n in self.archived() if n.endswith(".jsonl")]), 1)

    # ── 封存目錄不會被當成一般顧客歷史 ──────────────────────────
    def test_archive_not_reindexed(self):
        self.use_dir()
        main._recent_users[UID] = {"last_msg": "", "timestamp": time.time()}
        self.seed_conv()
        self.clear()
        self.seed_conv(n=2, prefix="新")
        self.restore()
        self.clear()
        self.assertEqual(main._count_unmapped_history({UID}), 0)
        self.assertEqual(main.list_user_candidates()["unmapped_history"], 0)
        self.quiet(main._backfill_user_index)
        users, data = self.memory_list()
        self.assertEqual(set(users), {UID})
        self.assertEqual(users[UID]["messages"], 0)
        self.assertEqual(users[UID]["archives"], 1)
        self.assertEqual(users[UID]["restored"], 1)
        self.assertEqual(data["unmapped_history"], 0)

    def test_unrelated_files_in_archive_ignored(self):
        self.use_dir()
        self.seed_conv()
        self.clear()
        for junk in ("notes.txt", f"{self.h()}-bad.jsonl", f"../{self.h()}-x.jsonl", f"{self.h()}.jsonl"):
            p = self.archive_dir() / os.path.basename(junk)
            p.write_text("{}", encoding="utf-8")
        (self.archive_dir() / f"{self.h()}-20990101T000000000000Z.jsonl").mkdir()   # 目錄不算
        self.assertEqual(len(main._user_archives(UID)), 1)
        self.restore()
        self.assertEqual(len(self.hist()), 4)

    def test_symlinked_archive_dir_refused(self):
        self.use_dir()
        outside = tempfile.mkdtemp(prefix="linebot-outside-")
        try:
            os.symlink(outside, self.archive_dir())
            self.seed_conv()
            r = self.clear()
            self.assertEqual(r.status_code, 500)
            self.assertEqual(os.listdir(outside), [])
            self.assertEqual(len(self.hist()), 4)
        finally:
            os.unlink(self.archive_dir())                       # 只移除測試自己建立的 symlink
            shutil.rmtree(outside, ignore_errors=True)

    # ── 重啟後持久化 ────────────────────────────────────────────
    def test_persistence_across_restart(self):
        self.use_dir()
        self.seed_conv()
        self.set_summary()
        self.clear()
        self.restart()
        self.assertEqual(self.hist(), [])
        self.assertEqual(main.get_summary(UID), "")
        self.assertEqual(main.memory_status(UID)["archives"], 1)
        self.seed_conv(n=2, prefix="新")
        self.restore()
        self.restart()
        self.assertEqual([c for _, c in self.pairs()], ["舊0", "舊1", "舊2", "舊3", "新0", "新1"])
        self.assertEqual(main.get_summary(UID), SUMMARY)
        st = main.memory_status(UID)
        self.assertEqual((st["archives"], st["restored"]), (0, 1))

    # ── 沒有 volume：記憶體模式 ─────────────────────────────────
    def test_memory_mode(self):
        repo_before = sorted(os.listdir(base.REPO))
        self.init()
        self.assertIsNone(main._history_dir)
        self.seed_conv()
        self.set_summary()
        r = self.clear()
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["cleared"])
        self.assertFalse(body["persistent"])
        self.assertIn("只存在記憶體", body["warning"])
        self.assertEqual(body["archives"], 1)
        self.assertEqual(self.hist(), [])
        self.assertEqual(main.get_summary(UID), "")
        # 沒有新對話：原樣復原
        r = self.restore().json()
        self.assertFalse(r["merged"])
        self.assertEqual([c for _, c in self.pairs()], ["舊0", "舊1", "舊2", "舊3"])
        self.assertEqual(main.get_summary(UID), SUMMARY)
        self.assertEqual(self.restore().status_code, 404)
        # 有新對話：接在前面
        self.clear()
        self.seed_conv(n=2, prefix="新")
        r = self.restore().json()
        self.assertTrue(r["merged"])
        self.assertEqual([c for _, c in self.pairs()], ["舊0", "舊1", "舊2", "舊3", "新0", "新1"])
        self.assertEqual(main.memory_status(UID)["restored"], 2)
        self.assertEqual(os.listdir(self.tmp), [])
        self.assertEqual(sorted(os.listdir(base.REPO)), repo_before)
        users, data = self.memory_list()
        self.assertIn("只存在記憶體", data["warning"])
        self.assertEqual(users[UID]["messages"], 6)
        self.restart()                                           # 記憶體模式重啟後封存也不在
        self.assertEqual(main.memory_status(UID)["archives"], 0)

    def test_memory_mode_summary_race(self):
        self.init()
        self.seed_conv(n=30)
        started, release = threading.Event(), threading.Event()

        def slow(old, records):
            started.set()
            release.wait(5)
            return "舊對話的摘要"
        with mock.patch.object(main, "summarize_with_llm", side_effect=slow):
            t = threading.Thread(target=self.quiet, args=(main.update_summary, UID))
            t.start()
            self.assertTrue(started.wait(5))
            self.clear()
            release.set()
            t.join(5)
        self.assertEqual(main.get_summary(UID), "")

    # ── 摘要競態 ────────────────────────────────────────────────
    def test_running_summary_not_written_back_after_clear(self):
        self.use_dir()
        self.seed_conv(n=30)
        started, release = threading.Event(), threading.Event()

        def slow(old, records):
            started.set()
            release.wait(5)
            return "舊對話的摘要"
        with mock.patch.object(main, "summarize_with_llm", side_effect=slow):
            t = threading.Thread(target=self.quiet, args=(main.update_summary, UID))
            t.start()
            self.assertTrue(started.wait(5))
            self.assertEqual(self.clear().status_code, 200)
            release.set()
            t.join(5)
        self.assertEqual(main.get_summary(UID), "")
        self.assertFalse(self.sum_file().exists())
        self.restart()
        self.assertEqual(main.get_summary(UID), "")

    def test_scheduled_summary_rerun_cancelled(self):
        self.use_dir()
        main.schedule_summary = base.REAL_SCHEDULE_SUMMARY
        self.seed_conv(n=30)
        started, release = threading.Event(), threading.Event()
        calls = []

        def slow(old, records):
            calls.append(len(records))
            started.set()
            release.wait(5)
            return "舊對話的摘要"
        with mock.patch.object(main, "summarize_with_llm", side_effect=slow), \
                contextlib.redirect_stdout(io.StringIO()):
            t = main.schedule_summary(UID)
            self.assertTrue(started.wait(5))
            self.seed_conv(n=10, prefix="後")                    # 執行中又累積 → 排了重跑
            self.assertIsNone(main.schedule_summary(UID))
            self.assertIn(UID, main._summary_rerun)
            self.clear()
            self.assertNotIn(UID, main._summary_rerun)            # 待處理的重跑已取消
            release.set()
            t.join(5)
        self.assertEqual(calls, [10])
        self.assertEqual(main.get_summary(UID), "")
        self.assertNotIn(UID, main._summary_running)

    def test_running_summary_not_written_over_restore(self):
        self.use_dir()
        self.seed_conv(n=4)
        self.set_summary(text=SUMMARY)
        self.clear()
        self.seed_conv(n=30, prefix="新")
        started, release = threading.Event(), threading.Event()

        def slow(old, records):
            started.set()
            release.wait(5)
            return "只有新對話的摘要"
        with mock.patch.object(main, "summarize_with_llm", side_effect=slow):
            t = threading.Thread(target=self.quiet, args=(main.update_summary, UID))
            t.start()
            self.assertTrue(started.wait(5))
            self.restore()
            release.set()
            t.join(5)
        self.assertEqual(main.get_summary(UID), SUMMARY)        # 復原後的摘要沒被蓋掉
        self.assertEqual(len(self.hist()), 34)

    def test_concurrent_appends_during_clear_not_lost(self):
        self.use_dir()
        self.seed_conv(n=20)
        n = 60
        threads = [threading.Thread(target=self.quiet, args=(main.append_history, UID, "user", f"並行{i}"))
                   for i in range(n)]
        for t in threads:
            t.start()
        self.quiet(main.clear_memory, UID)
        for t in threads:
            t.join(5)
        archived = []
        for name in self.archived():
            if name.endswith(".jsonl"):
                archived += self.quiet(main._read_history_file, str(self.archive_dir() / name))
        contents = [r["content"] for r in archived + self.hist()]
        self.assertEqual(len(contents), 20 + n)
        self.assertEqual(sorted(c for c in contents if c.startswith("並行")), sorted(f"並行{i}" for i in range(n)))
        self.quiet(main.restore_memory, UID)
        self.assertEqual(len(self.hist()), 20 + n)

    def test_clear_waits_for_in_flight_reply(self):
        """回覆進行中（持有 process lock）時，清空會等它完成；等太久回 None（API 回 409）。"""
        order = []

        async def scenario():
            lock = main._user_process_lock(UID)
            await lock.acquire()
            task = asyncio.create_task(main._when_user_idle(UID, lambda uid: order.append("clear") or "done"))
            await asyncio.sleep(0.05)
            order.append("reply-done")
            self.assertFalse(task.done())
            lock.release()
            return await task
        self.assertEqual(asyncio.run(scenario()), "done")
        self.assertEqual(order, ["reply-done", "clear"])
        main._user_process_locks.clear()

        main.MEMORY_LOCK_WAIT = 0.05

        async def timeout():
            lock = main._user_process_lock(UID)
            await lock.acquire()
            try:
                return await main._when_user_idle(UID, lambda uid: order.append("never"))
            finally:
                lock.release()
        self.assertIsNone(asyncio.run(timeout()))
        self.assertNotIn("never", order)
        main._user_process_locks.clear()

    # ── 後台清單 ────────────────────────────────────────────────
    def test_memory_list_fields_and_id_only_customer(self):
        self.use_dir()
        main._user_index_path = os.path.join(self.tmp, "user_index.json")
        self.seed_conv()
        self.set_summary(text="摘" * 100)
        self.seed(UID3, [("user", "只有 ID 的客人")])
        main._user_index[UID3] = {"display_name": "", "last_msg": "", "timestamp": 1.0}
        main._user_index[UID] = {"display_name": "測試顧客", "last_msg": "x", "timestamp": 2.0}
        main._user_index[UID2] = {"display_name": "沒有記憶", "last_msg": "", "timestamp": 3.0}
        main._line_request = lambda method, url, **kw: base.FakeResp(404, {})   # 名稱查不到也能顯示
        users, data = self.memory_list()
        self.assertEqual(set(users), {UID, UID3})                # 沒有記憶的人不列
        u = users[UID]
        self.assertEqual(u["display_name"], "測試顧客")
        self.assertEqual(u["messages"], 4)
        self.assertEqual(u["last_message_at"], self.hist()[-1]["timestamp"])
        self.assertEqual(u["summary_snippet"], "摘" * main.MEMORY_SNIPPET_CHARS + "…")
        self.assertTrue(u["has_summary"])
        self.assertEqual(u["archives"], 0)
        self.assertEqual(users[UID3]["display_name"], "")
        self.assertEqual(users[UID3]["messages"], 1)
        self.assertIn("names_pending", data)
        self.assertTrue(data["persistent"])
        self.assertEqual(data["warning"], "")
        self.assertEqual(list(users), [UID3, UID] if users[UID3]["last_message_at"] > u["last_message_at"]
                         else [UID, UID3])
        # 清空後仍列出（有封存可復原）
        r = self.clear(UID3)
        self.assertEqual(r.status_code, 200)
        users, _ = self.memory_list()
        self.assertEqual((users[UID3]["messages"], users[UID3]["archives"]), (0, 1))

    def test_memory_list_fills_missing_names_in_background(self):
        self.use_dir()
        main._user_profiles.pop(UID2, None)
        self.seed(UID2, [("user", "嗨")])
        main._user_index[UID2] = {"display_name": "", "last_msg": "嗨", "timestamp": 1.0}
        main._line_request = lambda method, url, **kw: base.FakeResp(200, {"displayName": "補到的名稱"})
        users, _ = self.memory_list()
        if main._name_fill_thread:
            main._name_fill_thread.join(5)
        users, _ = self.memory_list()
        self.assertEqual(users[UID2]["display_name"], "補到的名稱")

    def test_humans_and_muted_lists_have_memory_counts(self):
        self.use_dir()
        self.seed_conv()
        self.enable()
        self.quiet(main.add_ai_muted, UID, "")
        humans = {u["user_id"]: u for u in self.call("GET", "/admin/humans").json()}
        self.assertEqual((humans[UID]["memory_messages"], humans[UID]["memory_archives"]), (4, 0))
        self.clear()
        humans = {u["user_id"]: u for u in self.call("GET", "/admin/humans").json()}
        self.assertEqual((humans[UID]["memory_messages"], humans[UID]["memory_archives"]), (0, 1))
        muted = {u["user_id"]: u for u in self.call("GET", "/admin/ai-muted").json()["users"]}
        self.assertEqual((muted[UID]["memory_messages"], muted[UID]["memory_archives"]), (0, 1))
        self.assertEqual(muted[UID]["note"], "")

    # ── 日誌與 GitHub ───────────────────────────────────────────
    def test_logs_have_no_customer_data(self):
        self.use_dir()
        self.seed(UID, [("user", "我的電話 0912-345-678")])
        self.set_summary(text=SUMMARY)
        logs = []
        for fn in (self.clear, self.restore, self.clear):
            fn()
            logs.append(self.last_log)
        self.call("GET", "/admin/memory")
        logs.append(self.last_log)
        blob = "\n".join(logs)
        self.assertIn("[memory] cleared=True", blob)
        self.assertIn("[memory] restored", blob)
        for secret in (UID, self.h(), "0912-345-678", SUMMARY, "測試顧客"):
            self.assertNotIn(secret, blob)
        self.assertEqual(self.net.puts, [])


# ── 後台頁面 ──────────────────────────────────────────────────────
class MemoryAdminPageTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.page = TestClient(main.app).get("/admin").text
        self.script = re.search(r"<script>(.*?)</script>", self.page, re.S).group(1)

    def func(self, name):
        m = re.search(r"function " + name + r"\(.*?\n}\n", self.script, re.S)
        self.assertIsNotNone(m, name)
        return m.group(0)

    def test_tab_markup(self):
        self.assertIn("switchTab('memory')\">對話記憶</div>", self.page)
        tabs = re.findall(r"switchTab\('(\w+)'\)\">", self.page)
        self.assertEqual(tabs, ['keywords', 'info', 'humans', 'muted', 'memory', 'richmenu', 'versions'])
        self.assertIn("names = ['keywords','info','humans','muted','memory','richmenu','versions']", self.script)
        self.assertIn("if (name === 'memory') loadMemory();", self.func("switchTab"))
        tab = self.page.split('id="tab-memory"')[1].split('id="tab-richmenu"')[0]
        for needle in ('id="memoryList"', 'id="memoryFilter"', 'id="memoryStorageWarn"', "loadMemory()"):
            self.assertIn(needle, tab)

    def test_buttons_on_every_list(self):
        for name, after in (("renderHumans", "loadHumans"), ("renderMuted", "loadMuted"),
                            ("renderMemory", "loadMemory")):
            self.assertIn("...memoryButtons(", self.func(name), name)
            self.assertIn(after + ")", self.func(name).split("...memoryButtons(")[1].split("\n")[1]
                          if name == "renderMemory" else self.func(name).split("...memoryButtons(")[1], name)
        btns = self.func("memoryButtons")
        self.assertIn("'清空記憶'", btns)
        self.assertIn("'復原上一次清空（封存 ' + u.memory_archives + ' 份）'", btns)
        self.assertIn("if (u.memory_archives)", btns)
        self.assertIn("openMemoryDialog('clear', u, after)", btns)
        self.assertIn("openMemoryDialog('restore', u, after)", btns)
        render = self.func("renderMemory")
        for needle in ("u.messages + ' 則訊息'", "'最後訊息：' + fmtTime(u.last_message_at)", "'摘要：' + u.summary_snippet",
                       "'封存 ' + u.archives + ' 份'", "'（未取得名稱）'", "'（正在取得名稱…）'"):
            self.assertIn(needle, render)
        self.assertIn("setTimeout(() => loadMemory(attempt + 1)", self.func("loadMemory"))
        self.assertIn("attempt < 5", self.func("loadMemory"))

    def test_confirm_dialog_names_customer(self):
        dlg = self.page.split('id="memoryOverlay"')[1].split('id="toast"')[0]
        for needle in ('id="memoryWho"', 'id="memoryWhoId"', 'id="memoryDesc"', 'id="memoryConfirm"',
                       "confirmMemoryDialog()", "closeMemoryDialog()", ">取消</button>", 'role="dialog"'):
            self.assertIn(needle, dlg)
        body = self.func("openMemoryDialog")
        self.assertIn("getElementById('memoryWho').textContent = u.display_name || '（未取得名稱）'", body)
        self.assertIn("getElementById('memoryWhoId').textContent = u.user_id", body)
        self.assertIn("確定要清空這位客人的對話記憶嗎", body)
        self.assertIn("接管狀態和「不由 AI 回覆」名單不會改變", body)
        self.assertNotIn("adminFetch", body)                      # 打開視窗不會清空

    def test_cancel_and_double_submit(self):
        self.assertNotIn("adminFetch", self.func("closeMemoryDialog"))
        self.assertIn("if (memoryBusy) return;", self.func("closeMemoryDialog"))
        body = self.func("confirmMemoryDialog")
        self.assertIn("if (memoryBusy || !memoryDialog) return;", body)
        self.assertLess(body.index("memoryBusy = true;"), body.index("adminFetch("))
        self.assertIn("btn.disabled = true;", body)
        self.assertIn("adminFetch('/memory/' + encodeURIComponent(d.userId) + '/' + "
                      "(d.mode === 'clear' ? 'clear' : 'restore'), 'POST')", body)
        self.assertIn("btn.disabled = false;", body.split(".catch(")[1])   # 失敗可重試
        self.assertIn("adminFetch('/memory')", self.func("loadMemory"))
        self.assertIn("'X-Admin-Password': pw", self.func("adminFetch"))

    def test_no_html_injection(self):
        for name in ("loadMemory", "renderMemory", "memoryButtons", "openMemoryDialog", "closeMemoryDialog",
                     "confirmMemoryDialog", "renderHumans", "renderMuted"):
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

    @unittest.skipUnless(shutil.which("node"), "沒有 node")
    def test_dialog_behaviour_in_fake_dom(self):
        """用最小的假 DOM 實際跑前端：惡意名稱只當文字、確認前不呼叫 API、只送出一次、取消不呼叫。"""
        harness = r"""
const elements = {};
function el(id) {
  if (!elements[id]) elements[id] = { id, textContent: '', value: '', disabled: false, className: '', style: {},
    classList: { set: new Set(), add(c) { this.set.add(c); }, remove(c) { this.set.delete(c); },
                 toggle(c, on) { on ? this.set.add(c) : this.set.delete(c); }, contains(c) { return this.set.has(c); } },
    addEventListener() {}, focus() {}, replaceChildren() {}, append() {} };
  return elements[id];
}
global.document = { getElementById: el, querySelectorAll: () => [], createElement: () => el('x' + Math.random()) };
global.window = global;
const calls = [];
let resolveFetch;
global.fetch = (url, opts) => { calls.push([url, opts.method]);
  return new Promise(r => { resolveFetch = () => r({ ok: true, json: () => Promise.resolve({ ok: true, cleared: true }) }); }); };
global.setTimeout = () => 0; global.clearTimeout = () => {};
""" + self.script.replace("document.getElementById('pwInput').addEventListener", "void 0 && document.getElementById('pwInput').addEventListener") + r"""
pw = 'pw';
const evil = '<img src=x onerror=alert(1)>';
let after = 0;
openMemoryDialog('clear', { user_id: 'Uabc', display_name: evil }, () => after++);
if (el('memoryWho').textContent !== evil) throw new Error('name not text');
if (calls.length) throw new Error('fetched before confirm');
if (!el('memoryOverlay').classList.contains('open')) throw new Error('not open');
closeMemoryDialog();
if (calls.length || el('memoryOverlay').classList.contains('open')) throw new Error('cancel failed');
openMemoryDialog('clear', { user_id: 'Uabc', display_name: '' }, () => after++);
if (el('memoryWho').textContent !== '（未取得名稱）') throw new Error('fallback name');
confirmMemoryDialog(); confirmMemoryDialog();
if (calls.length !== 1) throw new Error('double submit ' + calls.length);
if (calls[0][0] !== '/admin/memory/Uabc/clear' || calls[0][1] !== 'POST') throw new Error('bad call ' + calls[0]);
resolveFetch();
setImmediate(() => setImmediate(() => {
  if (after !== 1) throw new Error('after not called');
  if (el('memoryOverlay').classList.contains('open')) throw new Error('not closed');
  console.log('ok');
}));
"""
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
            f.write(harness)
        try:
            r = subprocess.run(["node", f.name], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), "ok")
        finally:
            os.unlink(f.name)   # 只刪測試自己建立的暫存檔


if __name__ == "__main__":
    unittest.main()
