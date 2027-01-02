"""每位使用者永久對話記憶測試。

沿用 test_human_mode 的 mock 環境：Anthropic 連本機假伺服器，GitHub / MiniMax / LINE 都是假的，
不會送出任何真實請求或 LINE 訊息。每個測試在自己的暫存目錄跑，並清掉
HISTORY_DIR / RAILWAY_VOLUME_MOUNT_PATH / HISTORY_CONTEXT_MESSAGES，不受執行環境影響。
"""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

try:
    import test_llm as base
    import test_human_mode as hm
except ImportError:
    from tests import test_llm as base
    from tests import test_human_mode as hm

main = base.main
ANTH = base.ANTH
UID = hm.UID
UID2 = "Utest-history-user-2"
PW = hm.PW
ENV_KEYS = ("HISTORY_DIR", "RAILWAY_VOLUME_MOUNT_PATH", "HISTORY_CONTEXT_MESSAGES", "HUMAN_STATE_PATH")
MENU = "請問是哪一種訂位呢？1 一般訂位 / 2 團體 / 3 喜宴 / 4 春酒尾牙"


class HistoryTests(hm.HumanTakeoverTests):
    def setUp(self):
        super().setUp()
        self._saved_env = {k: os.environ.pop(k, None) for k in ENV_KEYS}
        self._saved_hist = {n: getattr(main, n) for n in ("ADMIN_USER_IDS", "_human_state_path")}
        main.ADMIN_USER_IDS = []
        main._human_state_path = None
        main.BUFFER_SECONDS = 0
        main._config = {"restaurant_info": "你是象象", "keyword_replies": [
            {"keywords": ["菜單"], "message_type": "both", "text": "這是我們的菜單", "image_url": "https://img/menu.jpg"},
        ]}
        main._config_source = "github"
        self.tmp = tempfile.mkdtemp(prefix="linebot-history-")
        main._user_profiles[UID2] = "第二位顧客"
        self.sent = []
        main.reply_messages = lambda tok, msgs: self.sent.append((tok, msgs))

    def tearDown(self):
        for n, v in self._saved_hist.items():
            setattr(main, n, v)
        for k, v in self._saved_env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)   # 只清測試自己建立的暫存目錄
        super().tearDown()

    # ── helpers ─────────────────────────────────────────────────
    def init(self) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            main.init_history()
        return out.getvalue()

    def use_dir(self) -> str:
        os.environ["HISTORY_DIR"] = self.tmp
        return self.init()

    def restart(self) -> str:
        """模擬重新部署：清掉所有記憶體狀態後重新決定目錄。"""
        self._clear_state()
        base.reset_history_state()
        main._user_profiles[UID] = "測試顧客"
        main._user_profiles[UID2] = "第二位顧客"
        return self.init()

    def real_llm(self):
        main.ask_llm = self._saved_human["ask_llm"]

    def spy_llm(self, reply="AI 回覆"):
        calls = []
        main.ask_llm = lambda msg, history=None, summary="", **kw: calls.append((msg, list(history or []))) or reply
        return calls

    def round(self, text: str, uid: str = UID, token: str = "tok") -> str:
        main._pending_messages[uid] = text if isinstance(text, list) else [text]
        main._pending_tokens[uid] = token
        with contextlib.redirect_stdout(io.StringIO()) as out:
            asyncio.run(main.process_buffered(uid))
        return out.getvalue()

    def hist(self, uid: str = UID) -> list[dict]:
        with contextlib.redirect_stdout(io.StringIO()):
            return main.load_history(uid)

    def pairs(self, uid: str = UID) -> list[tuple]:
        return [(r["role"], r["content"]) for r in self.hist(uid)]

    def file(self, uid: str = UID) -> Path:
        return Path(self.tmp, hashlib.sha256(uid.encode()).hexdigest() + ".jsonl")

    def seed(self, uid: str, items: list[tuple]):
        with contextlib.redirect_stdout(io.StringIO()):
            for role, content in items:
                main.append_history(uid, role, content)

    def files(self) -> list[str]:
        return sorted(os.listdir(self.tmp))

    # ── 路徑選擇 ────────────────────────────────────────────────
    def test_path_priority(self):
        vol = os.path.join(self.tmp, "vol")
        os.environ["HISTORY_DIR"] = self.tmp
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = vol
        self.assertEqual(main._resolve_history_dir(), (self.tmp, "HISTORY_DIR"))
        os.environ["HISTORY_DIR"] = "  "                 # 空白視為未設定
        self.assertEqual(main._resolve_history_dir(), (os.path.join(vol, "history"), "RAILWAY_VOLUME_MOUNT_PATH"))
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = ""
        self.assertEqual(main._resolve_history_dir(), (None, ""))

    def test_volume_history_subdir_used(self):
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = self.tmp
        out = self.init()
        d = os.path.join(self.tmp, "history")
        self.assertIn(f"[history] persistence enabled dir={d} (from RAILWAY_VOLUME_MOUNT_PATH) context_messages=20", out)
        self.assertTrue(os.path.isdir(d))
        self.seed(UID, [("user", "你好")])
        self.assertEqual(os.listdir(d), [hashlib.sha256(UID.encode()).hexdigest() + ".jsonl"])

    def test_startup_log(self):
        os.environ["HISTORY_DIR"] = self.tmp
        out = self.startup()
        self.assertIn(f"[history] persistence enabled dir={self.tmp} (from HISTORY_DIR) context_messages=20", out)

    # ── 沒有 volume：只存在記憶體 ───────────────────────────────
    def test_no_volume_memory_only(self):
        repo_before = sorted(os.listdir(base.REPO))
        out = self.init()
        self.assertIsNone(main._history_dir)
        self.assertEqual(out.count("\n"), 1)   # 只記錄一行
        self.assertIn("[history] persistence disabled", out)
        self.spy_llm()
        self.round("你好")
        self.assertEqual(self.pairs(), [("user", "你好"), ("assistant", "AI 回覆")])
        self.assertEqual(self.files(), [])
        self.assertEqual(sorted(os.listdir(base.REPO)), repo_before)   # 沒在 repo 建檔
        self.restart()
        self.assertEqual(self.hist(), [])

    def test_refuses_dir_inside_git_repo(self):
        if not (base.REPO / ".git").exists():
            self.skipTest("不是 git working tree")
        os.environ["HISTORY_DIR"] = str(base.REPO / "history")
        out = self.init()
        self.assertIsNone(main._history_dir)
        self.assertIn("拒絕使用", out)
        self.assertFalse((base.REPO / "history").exists())

    # ── 持久化與重啟 ────────────────────────────────────────────
    def test_persist_and_reload_after_restart(self):
        self.use_dir()
        calls = self.spy_llm("好的，請問幾位？")
        self.round("我想訂位")
        out = self.restart()
        self.assertNotIn(UID, out)
        self.assertEqual(self.pairs(), [("user", "我想訂位"), ("assistant", "好的，請問幾位？")])
        for r in self.hist():
            self.assertIsInstance(r["timestamp"], float)
        calls.clear()
        self.round("4 位")
        self.assertEqual(calls[0], ("4 位", self.hist()[:2]))   # 前文不含目前這則

    def test_filename_is_hash_and_safe(self):
        self.use_dir()
        evil = "../../etc/passwd"
        self.seed(evil, [("user", "x")])
        self.assertEqual(self.files(), [hashlib.sha256(evil.encode()).hexdigest() + ".jsonl"])
        self.assertEqual(self.pairs(evil), [("user", "x")])

    def test_full_history_kept_on_disk(self):
        self.use_dir()
        self.spy_llm()
        for i in range(40):
            self.round(f"第 {i} 則")
        self.assertEqual(len(self.file().read_text(encoding="utf-8").splitlines()), 80)
        self.restart()
        self.assertEqual(len(self.hist()), 80)
        self.assertEqual(self.hist()[0]["content"], "第 0 則")

    def test_concurrent_appends_not_lost(self):
        self.use_dir()
        with contextlib.redirect_stdout(io.StringIO()):
            ts = [threading.Thread(target=main.append_history, args=(UID, "user", f"m{i}")) for i in range(50)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual({r["content"] for r in self.hist()}, {f"m{i}" for i in range(50)})

    # ── 使用者隔離 ──────────────────────────────────────────────
    def test_users_isolated(self):
        self.use_dir()
        self.real_llm()
        self.seed(UID, [("user", "A 的祕密"), ("assistant", "A 的回覆")])
        self.round("我是 B", uid=UID2)
        msgs = self.claude_body()["messages"]
        self.assertEqual(msgs, [{"role": "user", "content": "我是 B"}])
        self.assertEqual(self.pairs(UID2), [("user", "我是 B"), ("assistant", "您好！我是象象～")])
        self.assertEqual(self.pairs(), [("user", "A 的祕密"), ("assistant", "A 的回覆")])
        self.assertEqual(len(self.files()), 2)

    # ── 上下文視窗 ──────────────────────────────────────────────
    def _alternating(self, n):
        return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}", "timestamp": 1.0}
                for i in range(n)]

    def test_default_window_20(self):
        hist = self._alternating(31)   # 結尾是 user
        msgs = main.build_llm_messages(hist, "現在")
        # 最近 20 則是 m11..m30；m11 是 assistant 被移除；m30(user)+現在 合併
        self.assertEqual(msgs[0], {"role": "user", "content": "m12"})
        self.assertEqual(msgs[-1], {"role": "user", "content": "m30\n現在"})
        self.assertEqual(len(msgs), 19)

    def test_custom_and_invalid_env(self):
        hist = self._alternating(30)
        for raw, expected in (("4", 4), ("0", 0), ("abc", 20), ("-3", 20), ("", 20), ("1.5", 20)):
            with self.subTest(raw=raw):
                os.environ["HISTORY_CONTEXT_MESSAGES"] = raw
                self.assertEqual(main.history_context_limit(), expected)
                msgs = main.build_llm_messages(hist, "現在")
                prior = sum(m["content"].count("m") for m in msgs)
                self.assertLessEqual(prior, expected)
                self.assertEqual(msgs[-1]["content"].split("\n")[-1], "現在")
        os.environ["HISTORY_CONTEXT_MESSAGES"] = "abc"
        self.assertIn("HISTORY_CONTEXT_MESSAGES 無效", self.init())
        os.environ["HISTORY_CONTEXT_MESSAGES"] = "4"
        self.assertEqual(main.build_llm_messages(hist, "x")[0], {"role": "user", "content": "m26"})

    def test_alternation_first_user_skip_blank(self):
        hist = [
            {"role": "assistant", "content": "開頭助理", "timestamp": 1.0},
            {"role": "user", "content": "  ", "timestamp": 1.0},
            {"role": "user", "content": "u1", "timestamp": 1.0},
            {"role": "user", "content": "u2", "timestamp": 1.0},
            {"role": "assistant", "content": "a1", "timestamp": 1.0},
            {"role": "assistant", "content": "", "timestamp": 1.0},
            {"role": "assistant", "content": "a2", "timestamp": 1.0},
        ]
        self.assertEqual(main.build_llm_messages(hist, "現在"), [
            {"role": "user", "content": "u1\nu2"},
            {"role": "assistant", "content": "a1\na2"},
            {"role": "user", "content": "現在"},
        ])
        self.assertEqual(main.build_llm_messages([], "hi"), [{"role": "user", "content": "hi"}])
        only_assistant = [{"role": "assistant", "content": "a", "timestamp": 1.0}]
        self.assertEqual(main.build_llm_messages(only_assistant, "hi"), [{"role": "user", "content": "hi"}])

    # ── Claude / MiniMax 都收到歷史 ─────────────────────────────
    def _expected_menu_context(self):
        return [{"role": "user", "content": "我要訂位"},
                {"role": "assistant", "content": MENU},
                {"role": "user", "content": "4"}]

    def test_claude_receives_history(self):
        self.use_dir()
        self.real_llm()
        self.seed(UID, [("user", "我要訂位"), ("assistant", MENU)])
        self.round("4")
        body = self.claude_body()
        self.assertEqual(main.system_text(body["system"]), "你是象象")
        self.assertEqual(body["messages"], self._expected_menu_context())
        self.assertEqual(self.pairs()[-2:], [("user", "4"), ("assistant", "您好！我是象象～")])

    def test_claude_retry_and_minimax_use_same_history(self):
        self.use_dir()
        self.real_llm()
        self.seed(UID, [("user", "我要訂位"), ("assistant", MENU)])
        ANTH["script"][:] = ["529", "401"]
        self.round("4")
        self.assertEqual(len(ANTH["requests"]), 2)
        for req in ANTH["requests"]:
            self.assertEqual(req["body"]["messages"], self._expected_menu_context())
        mm = [p for p in self.net.posts if "minimax" in p["url"]][-1]["json"]["messages"]
        self.assertEqual(mm, [{"role": "system", "content": "你是象象"}] + self._expected_menu_context())
        self.assertEqual(self.pairs()[-1], ("assistant", "MiniMax 回覆"))

    def test_minimax_only_receives_history(self):
        main.ANTHROPIC_API_KEY = ""
        self.real_llm()
        self.seed(UID, [("user", "我要訂位"), ("assistant", MENU)])
        self.round("4")
        mm = [p for p in self.net.posts if "minimax" in p["url"]][-1]["json"]["messages"]
        self.assertEqual(mm[1:], self._expected_menu_context())
        self.assertEqual(ANTH["requests"], [])

    # ── 舊關鍵字記錄 / 轉人工 / 錯誤 ──────────────────────────────
    def test_keyword_message_goes_to_ai_without_rule_images(self):
        """v1.13.0 起關鍵字回覆已移除：命中舊規則的訊息也交給 AI，不附規則照片。"""
        self.use_dir()
        calls = self.spy_llm("菜單請參考官網")
        self.round("想看菜單")
        self.assertEqual(len(calls), 1)
        h = self.hist()
        self.assertEqual([(r["role"], r["content"]) for r in h], [("user", "想看菜單"), ("assistant", "菜單請參考官網")])
        self.assertEqual(h[1]["source"], "llm")
        self.assertEqual(self.sent[-1][1], [{"type": "text", "text": "菜單請參考官網"}])

    def test_old_keyword_source_records_still_readable(self):
        self.use_dir()
        path = main._history_file(UID)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        old = [{"role": "user", "content": "想看菜單", "timestamp": 1.0},
               {"role": "assistant", "content": "這是我們的菜單", "timestamp": 2.0, "source": "keyword"}]
        with open(path, "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in old))
        h = self.hist()
        self.assertEqual([(r["role"], r["content"], r.get("source")) for r in h],
                         [("user", "想看菜單", None), ("assistant", "這是我們的菜單", "keyword")])
        self.assertEqual(main.build_llm_messages(h, "還有別的嗎"),
                         [{"role": "user", "content": "想看菜單"}, {"role": "assistant", "content": "這是我們的菜單"},
                          {"role": "user", "content": "還有別的嗎"}])
        self.assertIn("客服：這是我們的菜單", main._format_for_summary(h))

    def test_handoff_reply_recorded(self):
        self.use_dir()
        self.spy_llm("好的，幫您轉交給專人處理")
        self.round("我要客訴")
        self.assertTrue(main.is_human_mode(UID))
        h = self.hist()
        self.assertEqual(h[-1]["content"], "好的，幫您轉交給專人處理")
        self.assertEqual(h[-1]["source"], "handoff")

    def test_error_reply_recorded(self):
        self.use_dir()
        main.ask_llm = mock.Mock(side_effect=RuntimeError("boom"))
        self.round("你好")
        self.assertEqual(self.pairs(), [("user", "你好"), ("assistant", main.FALLBACK_REPLY)])
        self.assertEqual(self.hist()[-1]["source"], "error")
        self.assertEqual(self.replies, [("tok", main.FALLBACK_REPLY)])

    def test_recorded_before_line_reply_even_if_it_fails(self):
        self.use_dir()
        self.spy_llm("回覆內容")
        order = []

        def failing_reply(tok, msgs):
            order.append(self.pairs()[-1])
            raise ConnectionError("LINE down")
        main.reply_messages = failing_reply
        with self.assertRaises(ConnectionError):
            self.round("你好")
        self.assertEqual(order, [("assistant", "回覆內容")])
        self.restart()
        self.assertEqual(self.pairs(), [("user", "你好"), ("assistant", "回覆內容")])

    # ── 人工接管期間 ────────────────────────────────────────────
    def test_takeover_messages_recorded_and_used_after_release(self):
        self.use_dir()
        self.seed(UID, [("user", "我要訂位"), ("assistant", MENU)])
        self.enable()
        self.send("4")
        self.send("大概 30 人")
        self.assertEqual(self.replies, [])
        h = self.hist()
        self.assertEqual([(r["role"], r["content"], r.get("human_mode")) for r in h[-2:]],
                         [("user", "4", True), ("user", "大概 30 人", True)])
        self.assertNotIn(UID, main._pending_messages)
        self.send(main.DONE_KEYWORD, token="done")
        # /done 不記錄指令本身、不捏造助理回覆，只多一筆真人處理完成標記（v1.8.0）
        self.assertEqual([(r["role"], r["content"]) for r in self.hist()[4:]], [("staff_note", "")])
        calls = self.spy_llm()
        self.round("那下週六可以嗎")
        self.assertEqual(main.build_llm_messages(calls[0][1], calls[0][0]), [
            {"role": "user", "content": "我要訂位"},
            {"role": "assistant", "content": MENU},
            {"role": "user", "content": "4\n大概 30 人\n那下週六可以嗎"},
        ])

    def test_takeover_during_buffer_recorded(self):
        self.use_dir()
        calls = self.spy_llm()
        main._pending_messages[UID] = ["你好", "我要訂位"]
        main._pending_tokens[UID] = "tok"
        self.enable()   # 5 秒合併期間進入接管
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(main.process_buffered(UID))
        self.assertEqual(calls, [])
        self.assertEqual(self.sent, [])
        h = self.hist()
        self.assertEqual([(r["role"], r["content"], r.get("human_mode")) for r in h],
                         [("user", "你好\n我要訂位", True)])

    def test_admin_remove_keeps_history(self):
        self.use_dir()
        self.seed(UID, [("user", "a"), ("assistant", "b")])
        self.enable()
        with contextlib.redirect_stdout(io.StringIO()):
            self.client().delete(f"/admin/humans/{UID}/remove", headers=PW)
        self.assertNotIn(UID, self.list_humans())
        self.assertEqual(self.pairs(), [("user", "a"), ("assistant", "b")])
        self.assertTrue(self.file().exists())

    # ── 順序 ────────────────────────────────────────────────────
    def test_same_user_rounds_processed_in_order(self):
        self.use_dir()
        seen = []

        def slow_llm(msg, history=None, summary="", **kw):
            seen.append((msg, [r["content"] for r in history or []]))
            time.sleep(0.2)
            return f"回覆:{msg}"
        main.ask_llm = slow_llm

        async def two_rounds():
            main._pending_messages[UID], main._pending_tokens[UID] = ["第一批"], "t1"
            t1 = asyncio.create_task(main.process_buffered(UID))
            await asyncio.sleep(0.05)
            main._pending_messages[UID], main._pending_tokens[UID] = ["第二批"], "t2"
            t2 = asyncio.create_task(main.process_buffered(UID))
            await asyncio.gather(t1, t2)
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(two_rounds())
        self.assertEqual(seen[1], ("第二批", ["第一批", "回覆:第一批"]))
        self.assertEqual([t for t, _ in self.sent], ["t1", "t2"])

    # ── 損壞 / 缺檔 / 寫入失敗 ──────────────────────────────────
    def test_missing_file_and_dir(self):
        os.environ["HISTORY_DIR"] = os.path.join(self.tmp, "a", "b")
        self.init()
        self.assertEqual(self.hist(), [])
        shutil.rmtree(os.path.join(self.tmp, "a"))   # 啟動後目錄被移除
        self.seed(UID, [("user", "x")])
        self.assertEqual(self.pairs(), [("user", "x")])

    def test_partially_corrupt_file_backed_up_not_overwritten(self):
        self.use_dir()
        self.seed(UID, [("user", "好的一行")])
        good = self.file().read_bytes()
        bad = good + b"{not json\n\xff\xfe\n[1,2]\n" + b'{"role": "user", "content": "trunc'
        self.file().write_bytes(bad)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            h = main.load_history(UID)
        self.assertEqual([r["content"] for r in h], ["好的一行"])
        log = out.getvalue()
        self.assertIn("4 行損壞已略過", log)
        self.assertNotIn("trunc", log)
        backups = [f for f in self.files() if ".corrupt-" in f]
        self.assertEqual(len(backups), 1)
        self.assertEqual(Path(self.tmp, backups[0]).read_bytes(), bad)
        # 繼續寫入：原檔內容保留、新記錄不會黏在壞掉的那行
        self.spy_llm()
        self.round("新訊息")
        self.assertTrue(self.file().read_bytes().startswith(bad))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual([r["content"] for r in main.load_history(UID)], ["好的一行", "新訊息", "AI 回覆"])
        self.assertEqual(len([f for f in self.files() if ".corrupt-" in f]), 1)   # 同一檔只備份一次

    def test_fully_corrupt_file(self):
        self.use_dir()
        self.file().write_bytes(b"\x00\x01garbage\nnull\n")
        self.real_llm()
        out = self.round("你好")
        self.assertIn("損壞", out)
        self.assertEqual(self.claude_body()["messages"], [{"role": "user", "content": "你好"}])
        self.assertTrue(self.file().read_bytes().startswith(b"\x00\x01garbage\nnull\n"))
        self.assertEqual(len(self.sent), 1)

    def test_unreadable_file_does_not_crash(self):
        self.use_dir()
        os.makedirs(self.file())   # 路徑是資料夾 → 讀寫都失敗
        self.spy_llm()
        out = self.round("你好")
        self.assertIn("無法讀取歷史檔", out)
        self.assertIn("寫入失敗", out)
        self.assertNotIn("你好", out)
        self.assertEqual(len(self.sent), 1)                 # 照常回覆
        self.assertEqual(self.pairs(), [("user", "你好"), ("assistant", "AI 回覆")])   # 暫存在記憶體

    def test_write_failure_retried_without_loss(self):
        self.use_dir()
        self.spy_llm()
        with mock.patch.object(main, "_append_lines", side_effect=OSError("disk full")):
            out = self.round("第一則")
        self.assertIn("[history] 警告：寫入失敗", out)
        self.assertFalse(self.file().exists())
        self.assertEqual(len(self.pairs()), 2)
        self.round("第二則")   # 下次寫入時補寫
        self.restart()
        self.assertEqual([c for _, c in self.pairs()], ["第一則", "AI 回覆", "第二則", "AI 回覆"])

    # ── 不寫入 GitHub / config.json，日誌不含個資 ───────────────
    def test_never_writes_github_or_config(self):
        self.use_dir()
        self.real_llm()
        out = self.round("私人訊息：我的電話 0912")
        self.enable()
        self.send("接管中的私人訊息")
        self.assertEqual(self.net.puts, [])
        self.assertFalse([p for p in self.net.posts if "github" in p["url"]])
        cfg = json.dumps(main._config, ensure_ascii=False)
        local = base.LOCAL_CONFIG.read_text(encoding="utf-8")
        for s in ("私人訊息", UID):
            self.assertNotIn(s, cfg)
            self.assertNotIn(s, local)
            self.assertNotIn(s, out)
        self.assertFalse((base.REPO / "history").exists())

    def test_no_new_endpoints(self):
        paths = {r.path for r in main.app.routes}
        self.assertFalse([p for p in paths if "history" in p])


# 只借用父類別的 helper，父類別的測試已在 test_human_mode 跑過，這裡不重複
for _name in dir(hm.HumanTakeoverTests):
    if _name.startswith("test_") and _name not in HistoryTests.__dict__:
        setattr(HistoryTests, _name, None)


if __name__ == "__main__":
    unittest.main()
