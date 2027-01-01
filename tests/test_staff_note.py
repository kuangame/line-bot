"""真人客服處理完成標記（staff_note）測試。

沿用 test_history 的 mock 環境：Anthropic 連本機假伺服器，GitHub / MiniMax / LINE 都是假的，
不會送出任何真實請求或 LINE 訊息。每個測試在自己的暫存目錄跑。
"""
import contextlib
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

try:
    import test_llm as base
    import test_history as th
except ImportError:
    from tests import test_llm as base
    from tests import test_history as th

main = base.main
ANTH = base.ANTH
UID = th.UID
PW = th.PW
NOTE = "已報春酒 5000 元菜單，客人考慮中"
HANDOFF = "好的，幫您轉交給專人處理，請稍候"


class _Base(th.HistoryTests):
    """只借用 HistoryTests 的環境與 helper，不重跑它的測試。"""


for _name in dir(th.HistoryTests):
    if _name.startswith("test_"):
        setattr(_Base, _name, None)


class StaffNoteTests(_Base):
    def setUp(self):
        super().setUp()
        main.ANTHROPIC_API_KEY = "test-fake-anthropic-key"

    # ── helpers ─────────────────────────────────────────────────
    def release(self, headers=PW, url_suffix="", **kw):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = self.client().request("DELETE", f"/admin/humans/{UID}{url_suffix}", headers=headers, **kw)
        self.last_log = out.getvalue()
        return r

    def notes(self, uid=UID):
        return [r for r in self.hist(uid) if r["role"] == "staff_note"]

    def seed_takeover(self):
        """之前的對話：轉交專人 → 接管期間顧客訊息。"""
        self.seed(UID, [("user", "我想辦春酒，大概 5 桌")])
        with contextlib.redirect_stdout(io.StringIO()):
            main.append_history(UID, "assistant", HANDOFF, source="handoff")
        self.enable()
        self.send("好")
        self.send("菜單多少錢？")

    def assert_alternating(self, messages):
        self.assertTrue(messages)
        self.assertEqual(messages[0]["role"], "user")
        self.assertEqual(messages[-1]["role"], "user")
        for a, b in zip(messages, messages[1:]):
            self.assertNotEqual(a["role"], b["role"])
        for m in messages:
            self.assertIn(m["role"], ("user", "assistant"))

    def expected_staff(self, note=NOTE):
        return (f"真人客服已處理完先前轉交的問題：{note}。"
                "不要再說已轉交專人或請客人稍候，除非客人提出新的需要轉交的問題。")

    # ── 後台解除 ────────────────────────────────────────────────
    def test_admin_release_with_note(self):
        self.use_dir()
        self.seed_takeover()
        r = self.release(json={"note": f"  {NOTE}  "})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"ok": True})
        self.assertFalse(main.is_human_mode(UID))
        last = self.hist()[-1]
        self.assertEqual(last["role"], "staff_note")
        self.assertEqual(last["content"], NOTE)
        self.assertEqual(last["released_by"], "admin")
        self.assertIsInstance(last["timestamp"], float)
        self.assertNotIn(NOTE, self.last_log)          # 日誌不印重點
        self.assertEqual(self.net.puts, [])            # 不寫 GitHub

    def test_admin_release_without_note_backward_compatible(self):
        self.use_dir()
        self.seed_takeover()
        r = self.release()                             # 原本的呼叫方式：沒有 body
        self.assertEqual(r.json(), {"ok": True})
        self.assertFalse(main.is_human_mode(UID))
        self.assertEqual([(n["content"], n["released_by"]) for n in self.notes()], [("", "admin")])
        # 空白重點也視為沒有重點
        self.enable()
        self.release(json={"note": "   "})
        self.release(json={})
        self.assertEqual([n["content"] for n in self.notes()], ["", ""])

    def test_admin_release_query_param(self):
        self.use_dir()
        self.enable()
        r = self.release(params={"note": NOTE})
        self.assertEqual(r.json(), {"ok": True})
        self.assertEqual([n["content"] for n in self.notes()], [NOTE])

    def test_admin_release_multiline_note_and_max_length(self):
        self.use_dir()
        self.enable()
        self.release(json={"note": "第一行\r\n第二行"})
        self.assertEqual(self.notes()[-1]["content"], "第一行\n第二行")
        self.enable()
        r = self.release(json={"note": "字" * main.STAFF_NOTE_MAX})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.notes()[-1]["content"]), main.STAFF_NOTE_MAX)

    def test_admin_release_bad_format_rejected(self):
        self.use_dir()
        self.enable()
        cases = [
            {"content": b"not json", "headers": {**PW, "Content-Type": "application/json"}},
            {"json": ["a"]},
            {"json": "note"},
            {"json": {"note": 5}},
            {"json": {"note": ["x"]}},
            {"json": {"note": "字" * (main.STAFF_NOTE_MAX + 1)}},
            {"params": {"note": "字" * (main.STAFF_NOTE_MAX + 1)}},
        ]
        for kw in cases:
            headers = kw.pop("headers", PW)
            r = self.release(headers=headers, **kw)
            self.assertEqual(r.status_code, 400, kw)
            self.assertFalse(r.json()["ok"])
            self.assertTrue(main.is_human_mode(UID), kw)   # 格式錯誤不解除
        self.assertEqual(self.notes(), [])

    def test_admin_release_requires_password(self):
        self.use_dir()
        self.enable()
        for headers in ({}, {"X-Admin-Password": "wrong"}):
            r = self.release(headers=headers, json={"note": NOTE})
            self.assertEqual(r.status_code, 401)
            r = self.release(headers=headers, content=b"bad")   # 密碼優先檢查，不回 400
            self.assertEqual(r.status_code, 401)
        self.assertTrue(main.is_human_mode(UID))
        self.assertEqual(self.notes(), [])

    def test_release_when_not_in_takeover(self):
        self.use_dir()
        self.release()                                  # 沒在接管、沒填重點：不新增記錄
        self.assertEqual(self.notes(), [])
        self.release(json={"note": NOTE})               # 客人已自己 /done，工作人員補上重點
        self.assertEqual([n["content"] for n in self.notes()], [NOTE])

    def test_admin_remove_record_unchanged(self):
        self.use_dir()
        self.seed(UID, [("user", "a"), ("assistant", "b")])
        self.enable()
        r = self.release(url_suffix="/remove")
        self.assertEqual(r.json(), {"ok": True})
        self.assertFalse(main.is_human_mode(UID))
        self.assertNotIn(UID, self.list_humans())
        self.assertEqual(self.pairs(), [("user", "a"), ("assistant", "b")])

    def test_release_keeps_takeover_list_entry(self):
        self.use_dir()
        self.enable()
        self.release(json={"note": NOTE})
        self.assertFalse(self.list_humans()[UID]["human_mode"])

    # ── 顧客 /done ──────────────────────────────────────────────
    def test_customer_done_adds_marker_without_note(self):
        self.use_dir()
        self.seed_takeover()
        self.send(main.DONE_KEYWORD, token="done-token")
        self.assertEqual(self.replies, [("done-token", "已恢復 AI 自動回覆。")])
        self.assertFalse(main.is_human_mode(UID))
        last = self.hist()[-1]
        self.assertEqual((last["role"], last["content"], last["released_by"]), ("staff_note", "", "customer"))
        self.assertNotIn(main.DONE_KEYWORD, [r["content"] for r in self.hist()])

    def test_customer_done_without_takeover_no_marker(self):
        self.use_dir()
        self.send(main.DONE_KEYWORD, token="done-token")
        self.assertEqual(self.replies, [("done-token", "已恢復 AI 自動回覆。")])
        self.assertEqual(self.hist(), [])

    # ── 不由 AI 回覆名單 ────────────────────────────────────────
    def test_ai_muted_behavior_kept(self):
        self.use_dir()
        self.enable()
        with contextlib.redirect_stdout(io.StringIO()):
            main.add_ai_muted(UID)
        self.send(main.DONE_KEYWORD, token="done-token")   # 名單內 /done 無效
        self.assertTrue(main.is_human_mode(UID))
        self.assertEqual(self.notes(), [])
        self.assertEqual(self.replies, [])
        self.release(json={"note": NOTE})                  # 後台解除仍記錄，但 AI 仍不回覆
        self.assertEqual([n["content"] for n in self.notes()], [NOTE])
        self.assertTrue(main.is_ai_muted(UID))
        calls = self.spy_llm()
        self.send("請問結果呢")
        self.assertEqual(calls, [])
        self.assertEqual(self.sent, [])

    # ── 持久化 ──────────────────────────────────────────────────
    def test_persisted_and_valid_after_restart(self):
        self.use_dir()
        self.seed_takeover()
        self.release(json={"note": NOTE})
        out = self.restart()
        self.assertNotIn(NOTE, out)
        h = self.hist()
        self.assertEqual([(r["role"], r["content"]) for r in h][-1], ("staff_note", NOTE))
        lines = [json.loads(l) for l in self.file().read_text(encoding="utf-8").splitlines()]
        self.assertEqual(lines[-1]["role"], "staff_note")
        # 不被當成損壞記錄：沒有備份檔、沒有警告
        with contextlib.redirect_stdout(io.StringIO()) as log:
            main.load_history(UID)
        self.assertNotIn("損壞", log.getvalue())
        self.assertEqual(self.files(), [self.file().name])
        # 重啟後的下一次回覆仍帶到處理重點
        self.real_llm()
        main._config = {"restaurant_info": "你是象象", "keyword_replies": []}
        self.round("請問結果呢")
        self.assertIn(self.expected_staff(), main.system_text(ANTH["requests"][-1]["body"]["system"]))

    def test_legacy_history_compatible(self):
        self.use_dir()
        legacy = [
            {"id": "a1", "role": "user", "content": "我要訂位", "timestamp": 1700000000.0},
            {"id": "a2", "role": "assistant", "content": HANDOFF, "timestamp": 1700000001.0, "source": "handoff"},
            {"id": "a3", "role": "user", "content": "好", "timestamp": 1700000002, "human_mode": True},
        ]
        self.file().write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in legacy), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as log:
            h = main.load_history(UID)
        self.assertEqual(h, legacy)
        self.assertNotIn("損壞", log.getvalue())
        self.assertIsNone(main.latest_staff_note(h))
        self.assertEqual(main.build_system_prompt("你是象象", "", h), "你是象象")
        # 舊格式之後再加上新標記，也能一起讀
        self.enable()
        self.release(json={"note": NOTE})
        self.assertEqual([r["id"] for r in self.hist()[:3]], ["a1", "a2", "a3"])
        self.assertEqual(self.hist()[-1]["content"], NOTE)
        # 真正壞掉的行（未知 role）仍視為損壞
        self.assertFalse(main._valid_record({"role": "system", "content": "x", "timestamp": 1.0}))
        self.assertTrue(main._valid_record({"role": "staff_note", "content": "", "timestamp": 1.0}))

    def test_user_index_ignores_staff_note(self):
        self.use_dir()
        self.seed(UID, [("user", "最後一則顧客訊息")])
        with contextlib.redirect_stdout(io.StringIO()):
            main.append_history(UID, "staff_note", NOTE)
        msg, _ = main._history_last_message(str(self.file()))
        self.assertEqual(msg, "最後一則顧客訊息")

    # ── 提供給 Claude 與 MiniMax ─────────────────────────────────
    def test_claude_and_minimax_receive_note(self):
        self.use_dir()
        self.seed_takeover()
        self.release(json={"note": NOTE})
        self.real_llm()
        main._config = {"restaurant_info": "你是象象", "keyword_replies": []}
        # Claude
        self.round("請問結果呢")
        body = ANTH["requests"][-1]["body"]
        self.assertEqual(main.system_text(body["system"]), "你是象象\n\n" + main.STAFF_NOTE_PROMPT_HEADER + self.expected_staff())
        self.assert_alternating(body["messages"])
        self.assertEqual(body["messages"][-1]["content"], "好\n菜單多少錢？\n請問結果呢")
        for m in body["messages"]:
            self.assertNotIn(NOTE, m["content"])
        # MiniMax（Claude 失敗時）：system 相同
        ANTH["script"].append("401")
        self.round("那我再想想")
        mm = [p for p in self.net.posts if "minimax" in p["url"]][-1]["json"]["messages"]
        self.assertEqual(mm[0], {"role": "system", "content": main.system_text(body["system"])})
        self.assert_alternating(mm[1:])
        # 客服設定沒被改
        self.assertEqual(main._config["restaurant_info"], "你是象象")
        self.assertEqual(self.net.puts, [])

    def test_no_note_prompt_and_with_summary(self):
        self.use_dir()
        self.enable()
        self.send(main.DONE_KEYWORD, token="done")
        prompt = main.build_system_prompt("你是象象", "舊摘要", self.hist())
        self.assertEqual(prompt, "你是象象\n\n" + main.SUMMARY_PROMPT_HEADER + "舊摘要\n\n"
                         + main.STAFF_NOTE_PROMPT_HEADER + self.expected_staff("未提供重點"))

    def test_roles_alternate_with_note_in_middle(self):
        self.use_dir()
        self.seed(UID, [("assistant", "歡迎"), ("user", "a"), ("assistant", HANDOFF), ("user", "b")])
        with contextlib.redirect_stdout(io.StringIO()):
            main.append_history(UID, "staff_note", NOTE)
        self.seed(UID, [("user", "c"), ("assistant", "d"), ("staff_note", "")])
        msgs = main.build_llm_messages(self.hist(), "e")
        self.assert_alternating(msgs)
        self.assertEqual(msgs, [{"role": "user", "content": "a"}, {"role": "assistant", "content": HANDOFF},
                                {"role": "user", "content": "b\nc"}, {"role": "assistant", "content": "d"},
                                {"role": "user", "content": "e"}])

    def test_older_marker_superseded_by_newer_takeover(self):
        hist = [
            {"role": "assistant", "content": HANDOFF, "source": "handoff"},
            {"role": "staff_note", "content": "舊重點"},
            {"role": "user", "content": "又有問題"},
            {"role": "assistant", "content": HANDOFF, "source": "handoff"},
            {"role": "user", "content": "好", "human_mode": True},
        ]
        # 較新的轉交之後沒有結束記錄：舊標記不再提示
        self.assertIsNone(main.latest_staff_note(hist))
        self.assertEqual(main.staff_note_prompt(hist), "")
        # 較新的接管結束後：只強調最近一次
        hist.append({"role": "staff_note", "content": "新重點"})
        prompt = main.staff_note_prompt(hist)
        self.assertIn("新重點", prompt)
        self.assertNotIn("舊重點", prompt)
        # 結束後的一般回覆不影響
        hist += [{"role": "user", "content": "x"}, {"role": "assistant", "content": "y", "source": "llm"}]
        self.assertIn("新重點", main.staff_note_prompt(hist))

    # ── 順序 ────────────────────────────────────────────────────
    def test_next_reply_reads_note(self):
        self.use_dir()
        self.seed_takeover()
        calls = self.spy_llm()
        self.release(json={"note": NOTE})
        self.round("請問結果呢")
        self.assertEqual(calls[0][1][-1]["role"], "staff_note")
        self.assertEqual(calls[0][1][-1]["content"], NOTE)

    def test_release_and_record_atomic_for_history_readers(self):
        """解除與寫入在同一個歷史鎖內：讀到「已解除」的流程，讀歷史時一定有這筆記錄。"""
        self.use_dir()
        self.enable()
        lock = main._user_history_lock(UID)
        lock.acquire()
        try:
            t = threading.Thread(target=lambda: main.release_human_mode(UID, NOTE))
            with contextlib.redirect_stdout(io.StringIO()):
                t.start()
                time.sleep(0.1)
            self.assertTrue(main.is_human_mode(UID))   # 拿不到鎖就還沒解除
        finally:
            lock.release()
        t.join(timeout=5)
        self.assertFalse(main.is_human_mode(UID))
        self.assertEqual(self.notes()[-1]["content"], NOTE)

    # ── 滾動摘要 ────────────────────────────────────────────────
    def test_summary_includes_note(self):
        text = main._format_for_summary([
            {"role": "user", "content": "我想辦春酒"},
            {"role": "assistant", "content": HANDOFF, "source": "handoff"},
            {"role": "staff_note", "content": NOTE},
            {"role": "staff_note", "content": ""},
        ])
        self.assertEqual(text.splitlines(), [
            "顧客：我想辦春酒",
            f"客服（已轉人工）：{HANDOFF}",
            f"真人客服：已處理完先前轉交的問題，處理重點：{NOTE}",
            "真人客服：已處理完先前轉交的問題，處理重點：未提供重點",
        ])

    def test_summary_input_contains_older_note(self):
        self.use_dir()
        main.schedule_summary = base.REAL_SCHEDULE_SUMMARY
        self.seed(UID, [("user", "我想辦春酒"), ("assistant", HANDOFF)])
        with contextlib.redirect_stdout(io.StringIO()):
            main.append_history(UID, "staff_note", NOTE)
        self.seed(UID, [("user" if i % 2 == 0 else "assistant", f"m{i}") for i in range(30)])
        ANTH["script"].append("text:客人辦春酒，真人已報 5000 元菜單，客人考慮中。")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            ok = main.update_summary(UID)
        self.assertTrue(ok)
        self.assertNotIn(NOTE, out.getvalue())
        req = [r["body"] for r in ANTH["requests"] if r["body"].get("system") == main.SUMMARY_SYSTEM_PROMPT]
        self.assertEqual(len(req), 1)
        self.assertIn(f"真人客服：已處理完先前轉交的問題，處理重點：{NOTE}", req[0]["messages"][0]["content"])
        self.assertIn("真人客服", main.SUMMARY_SYSTEM_PROMPT)
        self.assertIn("5000", main.get_summary(UID))


# ── 後台對話框 ────────────────────────────────────────────────────
class ReleaseDialogTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.page = TestClient(main.app).get("/admin").text
        self.script = re.search(r"<script>(.*?)</script>", self.page, re.S).group(1)

    def func(self, name):
        m = re.search(r"function " + name + r"\(.*?\n}\n", self.script, re.S)
        self.assertIsNotNone(m, name)
        return m.group(0)

    def test_dialog_markup(self):
        dlg = self.page.split('id="releaseOverlay"')[1].split('id="toast"')[0]
        for needle in ("真人處理重點（選填）", "<textarea",
                       'id="releaseNote"', 'maxlength="500"', ">確認</button>", ">取消</button>",
                       "confirmRelease()", "closeRelease()"):
            self.assertIn(needle, dlg)
        # v1.10.1：輸入框完全空白，不放範例 placeholder
        textarea = re.search(r'<textarea id="releaseNote"[^>]*>(.*?)</textarea>', dlg, re.S)
        self.assertIsNotNone(textarea)
        self.assertNotIn("placeholder", textarea.group(0))
        self.assertEqual(textarea.group(1), "")
        self.assertNotIn("已報春酒", dlg)
        self.assertEqual(main.STAFF_NOTE_MAX, 500)

    def test_release_button_opens_dialog(self):
        body = self.func("renderHumans")
        self.assertIn("openRelease(u)", body)
        self.assertNotIn("setHuman(u.user_id, false)", body)
        self.assertIn("setHuman(u.user_id, true)", body)          # 接管按鈕不變
        self.assertIn("removeHuman(u.user_id)", body)             # 刪除按鈕不變

    def test_cancel_does_not_release(self):
        body = self.func("closeRelease")
        self.assertNotIn("adminFetch", body)
        self.assertIn("classList.remove('open')", body)

    def test_confirm_prevents_double_submit(self):
        body = self.func("confirmRelease")
        self.assertIn("if (releaseBusy || !releaseUserId) return;", body)
        self.assertIn("releaseBusy = true;", body)
        self.assertIn("btn.disabled = true;", body)
        self.assertLess(body.index("releaseBusy = true;"), body.index("adminFetch("))
        self.assertIn("adminFetch('/humans/' + encodeURIComponent(releaseUserId), 'DELETE', note ? { note } : null)",
                      body)
        self.assertIn("btn.disabled = false;", body.split(".catch(")[1])   # 失敗可重試
        self.assertIn("if (releaseBusy) return;", self.func("closeRelease"))

    def test_no_html_injection(self):
        for name in ("openRelease", "closeRelease", "confirmRelease", "renderHumans"):
            body = self.func(name)
            self.assertNotIn("innerHTML", body, name)
            self.assertNotIn("${", body, name)
        self.assertIn("textContent = u.display_name || u.user_id", self.func("openRelease"))
        self.assertIn("getElementById('releaseNote').value = ''", self.func("openRelease"))   # 每次打開都清空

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
