"""每位使用者滾動摘要測試。

沿用 test_history 的 mock 環境：Anthropic 連本機假伺服器，GitHub / MiniMax / LINE 都是假的，
不會送出任何真實請求或 LINE 訊息。每個測試在自己的暫存目錄跑；背景摘要只在這裡開啟。
"""
import contextlib
import hashlib
import io
import json
import os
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
ANTH = base.ANTH
UID = th.UID
SUMMARY_TEXT = "客人詢問 3/15 春酒尾牙，約 5 桌，預算每桌 12000，看過牡丹廳。"


def minimax_text(text):
    return base.FakeResp(200, {"choices": [{"message": {"content": text}}]})


class SummaryTests(th.HistoryTests):
    def setUp(self):
        super().setUp()
        main.schedule_summary = base.REAL_SCHEDULE_SUMMARY   # 這裡要測真正的背景摘要

    def tearDown(self):
        for t in list(main._summary_threads.values()):
            t.join(timeout=5)
        super().tearDown()

    # ── helpers ─────────────────────────────────────────────────
    def seed_n(self, n, uid=UID, start=0):
        self.seed(uid, [("user" if i % 2 == 0 else "assistant", f"m{i}") for i in range(start, start + n)])

    def update(self, uid=UID):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            ok = main.update_summary(uid)
        return ok, out.getvalue()

    def state(self, uid=UID):
        with contextlib.redirect_stdout(io.StringIO()):
            return main.load_summary_state(uid)

    def summary_requests(self):
        return [r["body"] for r in ANTH["requests"] if r["body"].get("system") == main.SUMMARY_SYSTEM_PROMPT]

    def summary_file(self, uid=UID) -> Path:
        return Path(self.tmp, hashlib.sha256(uid.encode()).hexdigest() + ".summary.json")

    def wait(self, uid=UID):
        t = main._summary_threads.get(uid)
        if t:
            t.join(timeout=5)
            self.assertFalse(t.is_alive())

    def expected_system(self, summary=SUMMARY_TEXT):
        return "你是象象\n\n" + main.SUMMARY_PROMPT_HEADER + summary

    # ── 觸發門檻 ────────────────────────────────────────────────
    def test_threshold_below_and_at(self):
        self.use_dir()
        self.seed_n(29)                        # 視窗 20 以外只有 9 則
        ok, _ = self.update()
        self.assertFalse(ok)
        self.assertEqual(ANTH["requests"], [])
        self.assertFalse(self.summary_file().exists())
        self.seed_n(1, start=29)               # 第 10 則較舊訊息
        ANTH["script"].append("text:" + SUMMARY_TEXT)
        ok, _ = self.update()
        self.assertTrue(ok)
        reqs = self.summary_requests()
        self.assertEqual(len(reqs), 1)
        content = reqs[0]["messages"][0]["content"]
        for i in range(10):
            self.assertIn(f"m{i}\n", content + "\n")
        self.assertNotIn("m10", content)       # 最近 20 則不摘要
        st = self.state()
        self.assertEqual((st["summary"], st["summarized_count"]), (SUMMARY_TEXT, 10))
        self.assertEqual(st["last_id"], self.hist()[9]["id"])

    def test_custom_window(self):
        os.environ["HISTORY_CONTEXT_MESSAGES"] = "4"
        self.seed_n(13)                        # 視窗 4 以外 9 則
        self.assertFalse(self.update()[0])
        self.seed_n(1, start=13)
        self.assertTrue(self.update()[0])
        self.assertEqual(self.state()["summarized_count"], 10)

    # ── 摘要更新：舊摘要 + 新內容 ───────────────────────────────
    def test_update_includes_old_summary_and_only_new_messages(self):
        self.seed_n(30)
        ANTH["script"].append("text:第一版摘要")
        self.update()
        self.seed_n(9, start=30)               # 新增 9 則較舊 → 還不到門檻
        self.assertFalse(self.update()[0])
        self.seed_n(1, start=39)
        ANTH["script"].append("text:第二版摘要")
        self.assertTrue(self.update()[0])
        content = self.summary_requests()[-1]["messages"][0]["content"]
        self.assertIn("【舊摘要】\n第一版摘要", content)
        self.assertNotIn("：m9\n", content)
        self.assertIn("m10", content)
        self.assertIn("m19", content)
        self.assertNotIn("m20", content)
        st = self.state()
        self.assertEqual((st["summary"], st["summarized_count"]), ("第二版摘要", 20))

    def test_large_backlog_batched(self):
        self.seed_n(120)                       # 100 則較舊 → 40 + 40 + 20
        ANTH["script"][:] = ["text:s1", "text:s2", "text:s3"]
        self.update()
        reqs = self.summary_requests()
        self.assertEqual(len(reqs), 3)
        self.assertIn("【舊摘要】\ns1", reqs[1]["messages"][0]["content"])
        self.assertIn("【舊摘要】\ns2", reqs[2]["messages"][0]["content"])
        self.assertEqual(self.state()["summarized_count"], 100)
        self.assertEqual(self.state()["summary"], "s3")

    def test_leftover_below_threshold_waits(self):
        self.seed_n(65)                        # 45 則較舊 → 40 一批，剩 5 則等下次
        self.update()
        self.assertEqual(len(self.summary_requests()), 1)
        self.assertEqual(self.state()["summarized_count"], 40)

    # ── Claude 請求設定、MiniMax 備援 ───────────────────────────
    def test_claude_request_low_max_tokens_with_thinking(self):
        self.seed_n(30)
        ANTH["script"].append("text:**" + SUMMARY_TEXT + "**")
        self.update()
        body = self.summary_requests()[0]
        self.assertEqual(body["max_tokens"], main.SUMMARY_MAX_TOKENS)
        self.assertLess(body["max_tokens"], main.ANTHROPIC_MAX_TOKENS)
        self.assertGreaterEqual(body["max_tokens"], 1024)   # thinking 之後仍有空間輸出文字
        self.assertNotIn("thinking", body)                  # 不強制關閉 thinking（新模型會 400）
        self.assertEqual(body["model"], main.ANTHROPIC_MODEL)
        self.assertEqual(self.state()["summary"], SUMMARY_TEXT)   # 只取 text block，去掉 Markdown
        for kw in ("活動類型", "日期", "桌數", "預算", "包廂", "菜單", "聯絡資訊", "客訴", "轉人工", "300"):
            self.assertIn(kw, main.SUMMARY_SYSTEM_PROMPT)

    def test_summary_capped(self):
        self.seed_n(30)
        ANTH["script"].append("text:" + "長" * 1000)
        self.update()
        self.assertEqual(len(self.state()["summary"]), main.SUMMARY_MAX_CHARS)

    def test_fallback_to_minimax(self):
        self.seed_n(30)
        ANTH["script"].append("401")
        self.net.minimax = minimax_text("<think>x</think>MiniMax 摘要")
        ok, out = self.update()
        self.assertTrue(ok)
        self.assertEqual(self.state()["summary"], "MiniMax 摘要")
        mm = [p for p in self.net.posts if "minimax" in p["url"]][-1]["json"]["messages"]
        self.assertEqual(mm[0], {"role": "system", "content": main.SUMMARY_SYSTEM_PROMPT})
        self.assertIn("m0", mm[1]["content"])
        self.assertIn("fallback minimax", out)

    def test_claude_empty_text_falls_back(self):
        self.seed_n(30)
        ANTH["script"].append("empty")
        self.net.minimax = minimax_text("MiniMax 摘要")
        self.update()
        self.assertEqual(self.state()["summary"], "MiniMax 摘要")

    def test_minimax_only(self):
        main.ANTHROPIC_API_KEY = ""
        self.seed_n(30)
        self.net.minimax = minimax_text("只用 MiniMax")
        self.update()
        self.assertEqual(ANTH["requests"], [])
        self.assertEqual(self.state()["summary"], "只用 MiniMax")

    # ── 失敗保留舊摘要與進度 ────────────────────────────────────
    def test_failure_keeps_old_summary_and_retries_later(self):
        self.use_dir()
        self.seed_n(30)
        ANTH["script"].append("text:舊摘要")
        self.update()
        before = self.summary_file().read_bytes()
        self.seed_n(10, start=30)
        ANTH["script"].append("500")
        self.net.minimax = base.FakeResp(200, {"base_resp": {"status_code": 1008}})
        ok, out = self.update()
        self.assertFalse(ok)
        self.assertIn("摘要更新失敗，保留舊摘要", out)
        self.assertEqual(self.summary_file().read_bytes(), before)
        st = self.state()
        self.assertEqual((st["summary"], st["summarized_count"]), ("舊摘要", 10))
        # 之後再試成功
        ANTH["script"].append("text:新摘要")
        self.assertTrue(self.update()[0])
        st = self.state()
        self.assertEqual((st["summary"], st["summarized_count"]), ("新摘要", 20))

    def test_minimax_exception_keeps_old(self):
        self.seed_n(30)
        ANTH["script"].append("401")
        self.net.minimax = ConnectionError("down")
        self.assertFalse(self.update()[0])
        self.assertEqual(self.state(), main._empty_summary_state())

    def test_partial_batches_keep_progress(self):
        self.seed_n(120)
        ANTH["script"][:] = ["text:s1", "401"]
        self.net.minimax = ConnectionError("down")
        self.update()
        st = self.state()
        self.assertEqual((st["summary"], st["summarized_count"]), ("s1", 40))

    def test_summary_write_failure_kept_in_memory(self):
        self.use_dir()
        self.seed_n(30)
        ANTH["script"].append("text:" + SUMMARY_TEXT)
        with mock.patch.object(main, "_atomic_write_json", side_effect=OSError("disk full")):
            ok, out = self.update()
        self.assertTrue(ok)
        self.assertIn("摘要寫入失敗", out)
        self.assertEqual(self.state()["summary"], SUMMARY_TEXT)
        self.assertFalse(self.update()[0])              # 不會一直重做同一批
        self.assertEqual(len(self.summary_requests()), 1)

    # ── 持久化 ──────────────────────────────────────────────────
    def test_persisted_and_reloaded_after_restart(self):
        self.use_dir()
        self.seed_n(30)
        ANTH["script"].append("text:" + SUMMARY_TEXT)
        self.update()
        self.assertTrue(self.summary_file().exists())
        data = json.loads(self.summary_file().read_text(encoding="utf-8"))
        self.assertEqual((data["summary"], data["summarized_count"]), (SUMMARY_TEXT, 10))
        self.restart()
        st = self.state()
        self.assertEqual((st["summary"], st["summarized_count"]), (SUMMARY_TEXT, 10))
        self.assertFalse(self.update()[0])              # 重啟後不重做

    def test_volume_summary_in_history_dir(self):
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = self.tmp
        self.init()
        self.seed_n(30)
        self.update()
        name = hashlib.sha256(UID.encode()).hexdigest()
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp, "history"))),
                         [f"{name}.jsonl", f"{name}.summary.json"])

    def test_memory_only_without_volume(self):
        repo_before = sorted(os.listdir(base.REPO))
        self.init()
        self.seed_n(30)
        ANTH["script"].append("text:" + SUMMARY_TEXT)
        self.update()
        self.assertEqual(self.state()["summary"], SUMMARY_TEXT)
        self.assertEqual(self.files(), [])
        self.assertEqual(sorted(os.listdir(base.REPO)), repo_before)
        self.restart()
        self.assertEqual(self.state()["summary"], "")

    def test_corrupt_summary_file_no_crash(self):
        self.use_dir()
        self.seed_n(30)
        bad = b"{not json \xff"
        self.summary_file().write_bytes(bad)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main.get_summary(UID), "")
        self.assertIn("摘要檔損壞", out.getvalue())
        backups = [f for f in self.files() if ".summary.json.corrupt-" in f]
        self.assertEqual(len(backups), 1)
        self.assertEqual(Path(self.tmp, backups[0]).read_bytes(), bad)
        ANTH["script"].append("text:" + SUMMARY_TEXT)
        self.assertTrue(self.update()[0])               # 從頭重新摘要
        self.restart()
        self.assertEqual(self.state()["summary"], SUMMARY_TEXT)

    def test_invalid_summary_shapes(self):
        self.use_dir()
        for raw in (b"null", b"[]", b'{"summary": 1, "summarized_count": 0}',
                    b'{"summary": "x", "summarized_count": -1}', b'{"summary": "x", "summarized_count": true}'):
            with self.subTest(raw=raw):
                base.reset_history_state()
                self.init()
                self.summary_file().write_bytes(raw)
                self.assertEqual(self.state()["summary"], "")

    def test_full_history_kept(self):
        self.use_dir()
        self.seed_n(120)
        raw_before = self.file().read_bytes()
        self.update()
        self.assertEqual(self.file().read_bytes(), raw_before)   # 原始歷史不動
        self.restart()
        self.assertEqual([r["content"] for r in self.hist()], [f"m{i}" for i in range(120)])

    def test_concurrent_append_during_summary_not_lost(self):
        self.use_dir()
        self.seed_n(30)
        started, release = threading.Event(), threading.Event()

        def slow(old, records):
            started.set()
            release.wait(5)
            return "摘要"
        with mock.patch.object(main, "summarize_with_llm", side_effect=slow):
            t = threading.Thread(target=self.update)
            t.start()
            self.assertTrue(started.wait(5))
            self.seed_n(5, start=30)                # 摘要進行中有新訊息寫入
            release.set()
            t.join(5)
        self.assertEqual([r["content"] for r in self.hist()], [f"m{i}" for i in range(35)])
        self.assertEqual(self.state()["summarized_count"], 10)
        self.assertEqual(self.state()["last_id"], self.hist()[9]["id"])

    # ── 回覆後才非同步執行、同一使用者不重複 ───────────────────
    def test_runs_after_reply_without_delaying_it(self):
        self.use_dir()
        self.seed_n(30)
        self.spy_llm("好的")
        started, release = threading.Event(), threading.Event()
        seen_sent = []

        def slow(old, records):
            seen_sent.append(len(self.sent))
            started.set()
            release.wait(5)
            return SUMMARY_TEXT
        with mock.patch.object(main, "summarize_with_llm", side_effect=slow):
            t0 = time.monotonic()
            self.round("下一則")
            self.assertLess(time.monotonic() - t0, 2)   # 摘要卡住也不影響回覆
            self.assertEqual(len(self.sent), 1)
            self.assertTrue(started.wait(5))
            self.assertEqual(seen_sent, [1])            # 摘要開始時已經回覆
            self.assertEqual(self.state()["summary"], "")
            release.set()
            self.wait()
        self.assertEqual(self.state()["summary"], SUMMARY_TEXT)

    def test_reply_uses_previous_summary_while_updating(self):
        self.seed_n(30)
        main.save_summary_state(UID, {"summary": "舊的", "summarized_count": 0, "last_id": None, "updated_at": None})
        calls = []
        main.ask_llm = lambda msg, history=None, summary="", **kw: calls.append(summary) or "好的"
        with mock.patch.object(main, "summarize_with_llm", return_value="新的"):
            self.round("x")
            self.wait()
        self.assertEqual(calls, ["舊的"])
        self.assertEqual(self.state()["summary"], "新的")

    def test_single_summary_per_user(self):
        self.seed_n(30)
        started, release = threading.Event(), threading.Event()
        active, peak, calls = [0], [0], []
        lock = threading.Lock()

        def slow(old, records):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            calls.append(len(records))
            started.set()
            release.wait(5)
            with lock:
                active[0] -= 1
            return "摘要"
        with mock.patch.object(main, "summarize_with_llm", side_effect=slow), \
                contextlib.redirect_stdout(io.StringIO()):
            t1 = main.schedule_summary(UID)
            self.assertIsNotNone(t1)
            self.assertTrue(started.wait(5))
            self.seed_n(10, start=30)                 # 執行中又累積 10 則
            self.assertIsNone(main.schedule_summary(UID))
            self.assertIsNone(main.schedule_summary(UID))
            release.set()
            t1.join(5)
        self.assertEqual(peak[0], 1)
        self.assertEqual(calls, [10, 10])             # 跑完再檢查一次，補上新累積的
        self.assertEqual(self.state()["summarized_count"], 20)
        self.assertNotIn(UID, main._summary_running)

    def test_other_users_not_blocked(self):
        self.seed_n(30)
        self.seed_n(30, uid=th.UID2)
        release = threading.Event()

        def slow(old, records):
            release.wait(5)
            return "摘要"
        with mock.patch.object(main, "summarize_with_llm", side_effect=slow), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNotNone(main.schedule_summary(UID))
            self.assertIsNotNone(main.schedule_summary(th.UID2))
            release.set()
            self.wait(UID)
            self.wait(th.UID2)
        self.assertEqual(self.state(th.UID2)["summary"], "摘要")

    def test_not_scheduled_in_human_mode(self):
        self.seed_n(30)
        self.enable()
        with mock.patch.object(main, "schedule_summary") as sched:
            self.send("接管中")
        sched.assert_not_called()

    # ── Claude / MiniMax 回覆都收到摘要 ─────────────────────────
    def _set_summary(self):
        main.save_summary_state(UID, {"summary": SUMMARY_TEXT, "summarized_count": 0, "last_id": None,
                                      "updated_at": None})

    def test_claude_reply_receives_summary(self):
        self.use_dir()
        self.real_llm()
        main.schedule_summary = lambda uid: None
        self._set_summary()
        self.seed_n(40)
        self.round("那我要訂")
        body = self.claude_body()
        self.assertEqual(main.system_text(body["system"]), self.expected_system())
        self.assertIn("只是顧客背景資料", main.system_text(body["system"]))
        msgs = body["messages"]
        self.assertEqual(msgs[-1], {"role": "user", "content": "那我要訂"})
        self.assertEqual(msgs[0], {"role": "user", "content": "m20"})   # 仍是最近 20 則
        self.assertEqual(sum(1 for m in msgs[:-1]), 20)
        self.assertEqual(main._config["restaurant_info"], "你是象象")   # 後台設定不被改寫

    def test_minimax_reply_receives_summary(self):
        self.real_llm()
        main.schedule_summary = lambda uid: None
        self._set_summary()
        self.seed_n(40)
        ANTH["script"].append("401")
        self.round("那我要訂")
        mm = [p for p in self.net.posts if "minimax" in p["url"]][-1]["json"]["messages"]
        self.assertEqual(mm[0], {"role": "system", "content": self.expected_system()})
        self.assertEqual(mm[1:], self.claude_body()["messages"])
        self.assertEqual(len(mm) - 2, 20)

    def test_summary_follows_current_admin_config(self):
        self.real_llm()
        self._set_summary()
        main._config = {"restaurant_info": "後台新版設定", "keyword_replies": []}
        with contextlib.redirect_stdout(io.StringIO()):
            main.ask_llm("hi", [], summary=SUMMARY_TEXT)
        self.assertEqual(main.system_text(self.claude_body()["system"]),
                         "後台新版設定\n\n" + main.SUMMARY_PROMPT_HEADER + SUMMARY_TEXT)

    def test_no_summary_keeps_plain_system(self):
        self.real_llm()
        main.schedule_summary = lambda uid: None
        self.round("你好")
        self.assertEqual(main.system_text(self.claude_body()["system"]), "你是象象")

    def test_empty_config_still_fallback_reply(self):
        self.real_llm()
        main._config = {"restaurant_info": "", "keyword_replies": []}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main.ask_llm("hi", [], summary=SUMMARY_TEXT), main.FALLBACK_REPLY)
        self.assertEqual(ANTH["requests"], [])

    # ── 不寫 GitHub / config.json，日誌不含對話或摘要 ──────────
    def test_logs_and_github_clean(self):
        self.use_dir()
        self.seed(UID, [("user" if i % 2 == 0 else "assistant", f"私密{i} 電話0912") for i in range(30)])
        ANTH["script"].append("text:" + SUMMARY_TEXT)
        self.spy_llm()
        out = self.round("下一則")
        self.wait()
        ok, out2 = self.update()
        log = out + out2
        for s in ("私密", "0912", SUMMARY_TEXT, UID):
            self.assertNotIn(s, log)
        self.assertEqual(self.state()["summary"], SUMMARY_TEXT)
        self.assertEqual(self.net.puts, [])
        self.assertFalse([p for p in self.net.posts if "github" in p["url"]])
        self.assertNotIn(SUMMARY_TEXT, base.LOCAL_CONFIG.read_text(encoding="utf-8"))
        self.assertNotIn(SUMMARY_TEXT, json.dumps(main._config, ensure_ascii=False))


# 只借用父類別的 helper，父類別的測試已在 test_history / test_human_mode 跑過，這裡不重複
for _name in dir(th.HistoryTests):
    if _name.startswith("test_") and _name not in SummaryTests.__dict__:
        setattr(SummaryTests, _name, None)


if __name__ == "__main__":
    unittest.main()
