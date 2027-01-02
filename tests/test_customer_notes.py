"""客人備註測試（v1.14.0）。

沿用 test_ai_muted 的 mock 環境：Anthropic 連本機假伺服器，GitHub / MiniMax / LINE 全部是假的，
LINE API 預設直接讓測試失敗，不會送出任何真實請求或 LINE 訊息。
備註、對話紀錄都寫在每個測試自己的暫存目錄；後台 JavaScript 用 node 的 vm 搭配假 DOM 執行。
"""
import asyncio
import base64
import contextlib
import hashlib
import hmac
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

try:
    import test_llm as base
    import test_ai_muted as am
except ImportError:
    from tests import test_llm as base
    from tests import test_ai_muted as am

main = base.main
PW = am.PW
BAD_PW = {"X-Admin-Password": "wrong"}
UID, UID2, UID3 = am.UID, am.UID2, am.UID3
NOTE = "3/21 喜宴已訂，訂金 2000 已收"
PHONE = "0912345678"
GROUP_ID = "C" + "d4" * 16


class CustomerNotesBase(am.AiMutedBase):
    def setUp(self):
        super().setUp()
        self._saved_env_notes = os.environ.pop("CUSTOMER_NOTES_PATH", None)
        main.BUFFER_SECONDS = 0          # LLMTestBase 會還原
        self.notes_path = os.path.join(self.tmp, "customer_notes.json")
        main._user_profiles[UID] = "測試顧客"

    def tearDown(self):
        os.environ.pop("CUSTOMER_NOTES_PATH", None)
        if self._saved_env_notes is not None:
            os.environ["CUSTOMER_NOTES_PATH"] = self._saved_env_notes
        super().tearDown()

    # ── helpers ─────────────────────────────────────────────────
    def use_volume(self):
        super().use_volume()
        self.quiet(main.init_customer_notes)

    def call(self, method, path, headers=PW, **kw):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = self.client().request(method, path, headers=headers, **kw)
        self.last_log = out.getvalue()
        return r

    def set_note(self, uid, note, headers=PW):
        return self.call("POST", f"/admin/customers/line/{uid}/note", headers=headers, json={"note": note})

    def add(self, headers=PW, **body):
        return self.call("POST", "/admin/customers", headers=headers, json=body)

    def add_ok(self, **body) -> str:
        r = self.add(**body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["customer"]["id"]

    def memory(self):
        r = self.call("GET", "/admin/memory")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def raw(self) -> bytes:
        with open(self.notes_path, "rb") as f:
            return f.read()

    def file_data(self):
        with open(self.notes_path, encoding="utf-8") as f:
            return json.load(f)

    def post_events(self, events):
        body = json.dumps({"events": events}).encode()
        sig = base64.b64encode(hmac.new(main.LINE_SECRET.encode(), body, hashlib.sha256).digest()).decode()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = self.client().post("/webhook", content=body, headers={"X-Line-Signature": sig})
        self.assertEqual(r.status_code, 200)
        self.last_log = out.getvalue()

    def say(self, text, uid=UID):
        """客人在一對一聊天傳訊息（只跑 webhook，不等 5 秒緩衝的回覆）。"""
        self.post_events([{"type": "message", "message": {"type": "text", "text": text},
                           "source": {"type": "user", "userId": uid}, "replyToken": "tok"}])
        for d in (main._pending_tasks, main._pending_messages, main._pending_tokens):
            d.clear()

    def spy_llm(self, reply="好的"):
        calls = []
        main.ask_llm = lambda msg, history=None, summary="", customer_note="": \
            calls.append({"msg": msg, "summary": summary, "note": customer_note}) or reply
        return calls

    def round(self, text, uid=UID):
        main._pending_messages[uid] = [text]
        main._pending_tokens[uid] = "tok"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            asyncio.run(main.process_buffered(uid))
        self.last_log = out.getvalue()

    def prompt(self, uid=UID):
        with contextlib.redirect_stdout(io.StringIO()):
            return main.customer_note_prompt(uid)

    def manual(self, cid):
        return main.customer_notes_snapshot()["manual"][cid]


# ── 後台讀寫與權限 ───────────────────────────────────────────────
class NoteApiTests(CustomerNotesBase):
    def test_add_update_clear_user_note(self):
        self.use_volume()
        self.seed_history()
        r = self.set_note(UID, f"  {NOTE}\r\n第二行  ")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["saved"])
        self.assertEqual(self.file_data()["user_notes"][UID]["note"], f"{NOTE}\n第二行")
        u = {x["user_id"]: x for x in self.memory()["users"]}[UID]
        self.assertEqual(u["note"], f"{NOTE}\n第二行")
        self.assertEqual(u["messages"], 1)   # 既有的對話記憶欄位照舊
        # 修改
        self.assertEqual(self.set_note(UID, "改成 3/22").status_code, 200)
        self.assertEqual(self.file_data()["user_notes"][UID]["note"], "改成 3/22")
        # 清空
        r = self.set_note(UID, "   ")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(UID, self.file_data()["user_notes"])
        u = {x["user_id"]: x for x in self.memory()["users"]}[UID]
        self.assertEqual(u["note"], "")
        self.assertEqual(self.prompt(), "")
        # note: null 也視為清空
        self.set_note(UID, NOTE)
        self.assertEqual(self.call("POST", f"/admin/customers/line/{UID}/note", json={"note": None}).status_code, 200)
        self.assertEqual(main.customer_notes_snapshot()["user_notes"], {})

    def seed_history(self, uid=UID):
        with contextlib.redirect_stdout(io.StringIO()):
            main.append_history(uid, "user", "你好")
            main.record_user_activity(uid, "你好")

    def test_note_for_user_without_history_listed(self):
        self.use_volume()
        self.set_note(UID2, NOTE)
        users = {x["user_id"]: x for x in self.memory()["users"]}
        self.assertEqual(users[UID2]["note"], NOTE)
        self.assertEqual(users[UID2]["messages"], 0)

    def test_requires_admin_password(self):
        self.use_volume()
        cid = self.add_ok(display_name="王小明", note=NOTE)
        self.set_note(UID, NOTE)
        before = self.raw()
        for headers in ({}, BAD_PW):
            self.assertEqual(self.call("GET", "/admin/customers", headers=headers).status_code, 401)
            self.assertEqual(self.set_note(UID, "x", headers=headers).status_code, 401)
            self.assertEqual(self.add(headers=headers, display_name="x").status_code, 401)
            self.assertEqual(self.call("POST", f"/admin/customers/{cid}", headers=headers,
                                       json={"note": "x"}).status_code, 401)
            self.assertEqual(self.call("DELETE", f"/admin/customers/{cid}", headers=headers).status_code, 401)
            self.assertEqual(self.call("GET", "/admin/memory", headers=headers).status_code, 401)
        main.ADMIN_PASSWORD = ""   # 沒設定密碼時一律拒絕
        self.assertEqual(self.call("GET", "/admin/customers", headers={"X-Admin-Password": ""}).status_code, 401)
        self.assertEqual(self.raw(), before)

    def test_validation(self):
        self.use_volume()
        self.assertEqual(self.set_note("not-a-user", NOTE).status_code, 400)
        self.assertEqual(self.set_note(UID, "字" * 1001).status_code, 400)
        self.assertEqual(self.call("POST", f"/admin/customers/line/{UID}/note", json={"note": 1}).status_code, 400)
        self.assertEqual(self.call("POST", f"/admin/customers/line/{UID}/note", content=b"{bad").status_code, 400)
        self.assertEqual(self.add(note=NOTE).status_code, 400)                      # 名稱、電話都沒填
        r = self.add(display_name="  ", phone=" ", note=NOTE)
        self.assertEqual(r.status_code, 400)
        self.assertIn("至少要填一個", r.json()["error"])
        self.assertEqual(self.add(phone="12345").status_code, 400)                  # 不像電話
        self.assertEqual(self.add(phone="+1 415 555 0100").status_code, 400)        # 其他國碼
        self.assertEqual(self.add(display_name="名" * 51).status_code, 400)
        self.assertEqual(self.add(display_name="王", note="字" * 1001).status_code, 400)
        self.assertEqual(self.add(display_name=["王"]).status_code, 400)
        self.assertEqual(self.call("POST", "/admin/customers/xyz", json={"note": ""}).status_code, 400)
        self.assertEqual(self.call("POST", "/admin/customers/" + "0" * 32, json={"note": ""}).status_code, 404)
        self.assertFalse(os.path.exists(self.notes_path))   # 全部被拒，沒有寫檔

    def test_manual_customer_create_update(self):
        self.use_volume()
        cid = self.add_ok(display_name=" 王小明 ", phone="0912-345-678", note=NOTE)
        c = self.file_data()["manual"][cid]
        self.assertEqual((c["display_name"], c["phone"], c["note"], c["user_id"]), ("王小明", PHONE, NOTE, None))
        self.add_ok(phone="05-2398979")      # 只填電話
        self.add_ok(display_name="陳先生")   # 只填名稱
        data = self.memory()
        self.assertEqual(len(data["manual_customers"]), 3)
        self.assertTrue(data["notes_persistent"])
        self.assertEqual(data["notes_warning"], "")
        # 修改備註：名稱電話不變；清空備註：客人保留
        r = self.call("POST", f"/admin/customers/{cid}", json={"note": "改期 3/28"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.manual(cid)["note"], "改期 3/28")
        self.assertEqual(self.manual(cid)["phone"], PHONE)
        self.call("POST", f"/admin/customers/{cid}", json={"note": ""})
        self.assertEqual(self.manual(cid)["note"], "")
        self.assertEqual(self.call("POST", f"/admin/customers/{cid}",
                                   json={"display_name": "", "phone": ""}).status_code, 400)
        self.assertEqual(self.manual(cid)["display_name"], "王小明")

    def test_delete_manual_customer(self):
        self.use_volume()
        keep = self.add_ok(display_name="留著")
        cid = self.add_ok(display_name="王小明", phone=PHONE, note=NOTE)
        r = self.call("DELETE", f"/admin/customers/{cid}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(set(self.file_data()["manual"]), {keep})
        self.assertEqual(self.call("DELETE", f"/admin/customers/{cid}").status_code, 404)
        self.assertEqual(self.call("DELETE", "/admin/customers/../x").status_code, 404)
        self.assertEqual(self.call("DELETE", "/admin/customers/bad-id").status_code, 400)
        # 已綁定的不能刪
        bound = self.add_ok(phone="0922333444", note="熟客")
        self.say("電話 0922-333-444")
        r = self.call("DELETE", f"/admin/customers/{bound}")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.manual(bound)["user_id"], UID)

    def test_notes_coexist_with_memory_clear_and_takeover(self):
        self.use_volume()
        self.seed_history()
        self.set_note(UID, NOTE)
        self.assertEqual(self.call("POST", f"/admin/memory/{UID}/clear").status_code, 200)
        self.assertEqual(main.customer_notes_snapshot()["user_notes"][UID]["note"], NOTE)
        self.assertEqual(self.call("POST", f"/admin/memory/{UID}/restore").status_code, 200)
        self.assertEqual(main.customer_notes_snapshot()["user_notes"][UID]["note"], NOTE)
        self.assertEqual(self.call("POST", f"/admin/humans/{UID}").status_code, 200)
        self.call("DELETE", f"/admin/humans/{UID}", json={"note": "已處理"})
        self.assertEqual(main.customer_notes_snapshot()["user_notes"][UID]["note"], NOTE)
        self.assertEqual(main.latest_staff_note(main.load_history(UID))["content"], "已處理")
        self.assertIn(UID, main._user_index)

    def test_logs_do_not_contain_customer_data(self):
        self.use_volume()
        logs = io.StringIO()
        with contextlib.redirect_stdout(logs):
            self.client().post(f"/admin/customers/line/{UID}/note", headers=PW, json={"note": NOTE})
            self.client().post("/admin/customers", headers=PW,
                               json={"display_name": "王小明", "phone": PHONE, "note": "祕密備註"})
        self.say("我是王小明 0912345678")
        text = logs.getvalue() + self.last_log
        for secret in (NOTE, "祕密備註", "王小明", PHONE, UID):
            self.assertNotIn(secret, text)


# ── 儲存：原子寫入、重啟、沒有 volume ────────────────────────────
class NoteStorageTests(CustomerNotesBase):
    def test_atomic_write_and_restart(self):
        self.use_volume()
        writes = []
        real = main._atomic_write_json
        with mock.patch.object(main, "_atomic_write_json", side_effect=lambda p, d, **kw: writes.append(p) or real(p, d, **kw)):
            self.set_note(UID, NOTE)
            cid = self.add_ok(display_name="王小明", phone=PHONE, note="手動備註")
        self.assertIn(self.notes_path, writes)
        self.assertIn(self.notes_path + ".bak", writes)
        self.assertFalse([n for n in os.listdir(self.tmp) if n.endswith(".tmp")])   # 沒有殘留暫存檔
        self.assertEqual(self.file_data()["version"], 1)
        # 重新部署
        self.restart()
        self.quiet(main.init_customer_notes)
        snap = main.customer_notes_snapshot()
        self.assertEqual(snap["user_notes"][UID]["note"], NOTE)
        self.assertEqual(snap["manual"][cid]["note"], "手動備註")
        self.assertIn("[customer-notes] loaded user_notes=1 manual=1", self.last_log)

    def test_write_failure_keeps_old_note_and_file(self):
        self.use_volume()
        self.set_note(UID, NOTE)
        before = self.raw()
        with mock.patch.object(main, "_atomic_write_bytes", side_effect=OSError("disk full")):
            r = self.set_note(UID, "新備註")
            r2 = self.add(display_name="王小明")
        self.assertEqual(r.status_code, 500)
        self.assertIn("未變更", r.json()["error"])
        self.assertEqual(r2.status_code, 500)
        self.assertEqual(self.raw(), before)
        self.assertEqual(main.customer_notes_snapshot()["user_notes"][UID]["note"], NOTE)
        self.assertEqual(main.customer_notes_snapshot()["manual"], {})

    def test_corrupt_file_recovers_from_backup(self):
        self.use_volume()
        self.set_note(UID, NOTE)
        with open(self.notes_path, "w", encoding="utf-8") as f:
            f.write("{broken")
        self._clear_state()
        self.quiet(main.init_customer_notes)
        self.assertEqual(main.customer_notes_snapshot()["user_notes"][UID]["note"], NOTE)
        self.assertEqual(self.file_data()["user_notes"][UID]["note"], NOTE)   # 主檔已用備份重寫
        self.assertTrue([n for n in os.listdir(self.tmp) if ".corrupt-" in n])  # 損壞的原檔留備份

    def test_corrupt_without_backup_starts_empty_with_warning(self):
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = self.tmp
        with open(self.notes_path, "w", encoding="utf-8") as f:
            f.write("[]")
        self.quiet(main.init_customer_notes)
        self.assertEqual(main.customer_notes_snapshot(), main._empty_customer_notes())
        self.assertIn("損壞", main.customer_notes_storage_warning())

    def test_explicit_path_and_volume_path(self):
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = self.tmp
        self.assertEqual(main._resolve_customer_notes_path(), (self.notes_path, "RAILWAY_VOLUME_MOUNT_PATH"))
        other = os.path.join(self.tmp, "sub", "notes.json")
        os.environ["CUSTOMER_NOTES_PATH"] = other
        self.assertEqual(main._resolve_customer_notes_path(), (other, "CUSTOMER_NOTES_PATH"))
        os.environ["CUSTOMER_NOTES_PATH"] = " "
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = ""
        self.assertEqual(main._resolve_customer_notes_path(), (None, ""))

    def test_no_volume_memory_only_and_safe(self):
        repo_before = sorted(os.listdir(base.REPO))
        self.quiet(main.init_customer_notes)
        self.assertIsNone(main._customer_notes_path)
        self.assertIn("persistence disabled", self.last_log)
        r = self.set_note(UID, NOTE)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["saved"])
        self.assertIn("重新啟動後會遺失", r.json()["warning"])
        self.assertEqual(self.memory()["notes_warning"], main.CUSTOMER_NOTES_NO_VOLUME_MSG)
        self.assertEqual(main.customer_notes_snapshot()["user_notes"][UID]["note"], NOTE)
        self.assertEqual(sorted(os.listdir(base.REPO)), repo_before)   # 沒在 repo 建檔
        self.assertEqual(os.listdir(self.tmp), [])

    def test_refuses_path_inside_git_repo(self):
        if not (base.REPO / ".git").exists():
            self.skipTest("不是 git working tree")
        os.environ["CUSTOMER_NOTES_PATH"] = str(base.REPO / "customer_notes.json")
        self.quiet(main.init_customer_notes)
        self.assertIsNone(main._customer_notes_path)
        self.assertIn("拒絕使用", self.last_log)
        self.set_note(UID, NOTE)
        self.assertFalse((base.REPO / "customer_notes.json").exists())

    def test_startup_loads_notes(self):
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = self.tmp
        out = self.startup()
        self.assertIn(f"[customer-notes] persistence enabled path={self.notes_path}", out)


# ── 名稱與電話正規化、比對、綁定 ─────────────────────────────────
class MatchingTests(CustomerNotesBase):
    def test_normalize_name(self):
        n = main.normalize_customer_name
        self.assertEqual(n("  Wang 小明 "), n("ｗＡＮＧ　小明"))
        self.assertEqual(n("ABC"), n("abc"))
        self.assertEqual(n("Ａｍｙ"), "amy")
        self.assertNotEqual(n("王小明"), n("王小名"))
        self.assertEqual(n(None), "")

    def test_normalize_phone(self):
        for raw in ("0912345678", "0912-345-678", "0912 345 678", "(0912)345-678", "０９１２３４５６７８",
                    "０９１２－３４５－６７８", "+886912345678", "+886 912 345 678", "+886-912-345-678",
                    "+886 (0)912 345 678", "886912345678", "（０９１２）３４５６７８"):
            self.assertEqual(main.normalize_phone(raw), PHONE, raw)
        self.assertEqual(main.normalize_phone("(05) 239-8979"), "052398979")
        self.assertEqual(main.normalize_phone("+886 5 2398979"), "052398979")
        for bad in ("12345", "", "+1 415 555 0100", "09123456789012", None):
            self.assertEqual(main.normalize_phone(bad), "", bad)

    def test_extract_phones(self):
        self.assertEqual(main.extract_phones("我的電話是 0912 345 678，謝謝"), {PHONE})
        self.assertEqual(main.extract_phones("訂位 2 位，0912-345-678"), {PHONE})
        self.assertEqual(main.extract_phones("手機＋８８６　９１２－３４５－６７８"), {PHONE})
        self.assertEqual(main.extract_phones("3/21 10 桌"), set())

    def test_name_match_is_only_suspected(self):
        self.use_volume()
        cid = self.add_ok(display_name="  ＷＡＮＧ 小明 ", note=NOTE)
        main._user_profiles[UID] = "wang 小明"
        p = self.prompt()
        self.assertIn(main.SUSPECTED_NOTE_HEADER.strip(), p)
        self.assertIn("疑似", p)
        self.assertIn("先禮貌確認身分", p)
        self.assertIn(NOTE, p)
        self.assertNotIn(main.CUSTOMER_NOTE_HEADER.strip(), p)   # 不當成已確認
        self.assertIsNone(self.manual(cid)["user_id"])           # 不合併、不綁定
        self.say("你好")
        self.assertIsNone(self.manual(cid)["user_id"])
        self.assertEqual(self.memory()["manual_customers"][0]["id"], cid)
        # 名稱不同的客人看不到
        main._user_profiles[UID2] = "王大明"
        self.assertEqual(self.prompt(UID2), "")

    def test_name_match_fetches_display_name_once(self):
        self.use_volume()
        self.add_ok(display_name="Amy", note=NOTE)
        main._user_profiles.pop(UID, None)
        calls = []
        main._line_request = lambda m, url, **kw: calls.append(url) or base.FakeResp(200, {"displayName": "AMY"})
        self.assertIn(NOTE, self.prompt())
        self.assertIn(NOTE, self.prompt())
        self.assertEqual(len(calls), 1)   # 之後用快取
        # 查不到名稱：不比對，短時間內不再查
        main._user_profiles.pop(UID2, None)
        main._line_request = am.profile_fail
        self.assertEqual(self.prompt(UID2), "")
        main._line_request = am.no_line_api
        self.assertEqual(self.prompt(UID2), "")

    def test_no_manual_customers_no_line_api(self):
        self.use_volume()
        main._user_profiles.pop(UID, None)
        self.set_note(UID, NOTE)
        self.assertIn(NOTE, self.prompt())   # no_line_api 沒被呼叫

    def test_same_name_multiple_customers_not_chosen(self):
        self.use_volume()
        a = self.add_ok(display_name="王小明", note="A 的備註")
        b = self.add_ok(display_name="王小明 ", phone="0922333444", note="B 的備註")
        main._user_profiles[UID] = "王小明"
        p = self.prompt()
        self.assertNotIn("A 的備註", p)
        self.assertNotIn("B 的備註", p)
        self.assertIn("多位", p)
        self.assertIn("訂位姓名或電話", p)
        self.say("你好")
        self.assertIsNone(self.manual(a)["user_id"])
        self.assertIsNone(self.manual(b)["user_id"])

    def test_name_match_bound_to_other_user_ignored(self):
        self.use_volume()
        cid = self.add_ok(display_name="王小明", phone=PHONE, note=NOTE)
        self.say("0912345678", uid=UID2)             # 另一位客人用電話綁定了
        self.assertEqual(self.manual(cid)["user_id"], UID2)
        main._user_profiles[UID] = "王小明"
        self.assertEqual(self.prompt(), "")          # 不當成這位客人的資料
        self.assertIn(NOTE, self.prompt(UID2))
        self.assertIn(main.CUSTOMER_NOTE_HEADER.strip(), self.prompt(UID2))

    def test_phone_binds_and_becomes_confirmed(self):
        self.use_volume()
        cid = self.add_ok(display_name="王小明", phone="0912-345-678", note=NOTE)
        main._user_profiles[UID] = "王小明"
        self.assertIn(main.SUSPECTED_NOTE_HEADER.strip(), self.prompt())
        self.say("訂位電話是 ０９１２ ３４５ ６７８")
        c = self.manual(cid)
        self.assertEqual(c["user_id"], UID)
        self.assertGreater(c["bound_at"], 0)
        self.assertEqual(self.file_data()["manual"][cid]["user_id"], UID)   # 已寫檔
        p = self.prompt()
        self.assertIn(main.CUSTOMER_NOTE_HEADER.strip(), p)
        self.assertIn(NOTE, p)
        self.assertNotIn("疑似", p)
        # 後台：顯示在這位客人底下、已綁定；不再出現在未綁定清單
        data = self.memory()
        self.assertEqual(data["manual_customers"], [])
        u = {x["user_id"]: x for x in data["users"]}[UID]
        self.assertEqual([(b["id"], b["bound"]) for b in u["bound_customers"]], [(cid, True)])
        # 重啟後綁定仍在
        self.restart()
        self.quiet(main.init_customer_notes)
        self.assertEqual(self.manual(cid)["user_id"], UID)
        # 再報一次不會改變，也不會綁給別人
        self.say("0912345678", uid=UID2)
        self.assertEqual(self.manual(cid)["user_id"], UID)
        self.assertEqual(self.prompt(UID2), "")

    def test_same_phone_multiple_customers_not_bound(self):
        self.use_volume()
        a = self.add_ok(display_name="甲", phone=PHONE, note="A")
        b = self.add_ok(display_name="乙", phone="+886 912 345 678", note="B")
        self.say("我的電話 0912345678")
        self.assertIsNone(self.manual(a)["user_id"])
        self.assertIsNone(self.manual(b)["user_id"])
        self.assertEqual(self.prompt(), "")

    def test_phone_bound_to_other_user_not_rebound(self):
        self.use_volume()
        cid = self.add_ok(phone=PHONE, note=NOTE)
        self.say(PHONE, uid=UID2)
        self.say(PHONE, uid=UID)
        self.assertEqual(self.manual(cid)["user_id"], UID2)
        self.assertEqual(self.prompt(), "")

    def test_group_and_room_never_processed(self):
        self.use_volume()
        cid = self.add_ok(display_name="王小明", phone=PHONE, note=NOTE)
        before = self.raw()
        with mock.patch.object(main, "customer_note_prompt", side_effect=AssertionError("不應比對")), \
                mock.patch.object(main, "fetch_display_name", side_effect=AssertionError("不應查名稱")):
            for src in ({"type": "group", "groupId": GROUP_ID, "userId": UID},
                        {"type": "room", "roomId": "R" + "e5" * 16, "userId": UID},
                        {"type": "group", "groupId": GROUP_ID}):
                self.post_events([{"type": "message", "message": {"type": "text", "text": f"電話 {PHONE}"},
                                   "source": src, "replyToken": "tok"}])
        self.assertIsNone(self.manual(cid)["user_id"])
        self.assertEqual(self.raw(), before)
        self.assertEqual(self.replies, [])
        self.assertEqual(self.llm_calls, [])
        self.assertNotIn(UID, main._user_index)


# ── 系統提示內容、優先順序、快取 ─────────────────────────────────
class PromptTests(CustomerNotesBase):
    def test_prompt_rules(self):
        self.use_volume()
        self.set_note(UID, NOTE)
        p = self.prompt()
        for phrase in ("這是員工寫的內部備註", "可以依此得知客人已訂位等狀況", "不要把備註原文念給客人",
                       "不要洩漏其他客人的資料", "比下面的舊對話摘要更優先", NOTE):
            self.assertIn(phrase, p)

    def test_suspected_prompt_rules(self):
        self.use_volume()
        self.add_ok(display_name="王小明", note=NOTE)
        main._user_profiles[UID] = "王小明"
        p = self.prompt()
        for phrase in ("疑似", "尚未確認身分", "不能當成已確認的資料", "請問訂位姓名或電話", "確認前不要透露",
                       "不要把備註原文念給客人", "不要洩漏其他客人的資料"):
            self.assertIn(phrase, p)

    def test_only_own_notes_included(self):
        self.use_volume()
        self.set_note(UID, NOTE)
        self.set_note(UID2, "別人的祕密")
        self.add_ok(display_name="別人", phone="0922333444", note="手動的祕密")
        p = self.prompt()
        self.assertNotIn("別人的祕密", p)
        self.assertNotIn("手動的祕密", p)
        self.assertNotIn(UID, p)

    def test_order_and_cache_split(self):
        """備註在變動部分最前面（摘要之前），固定部分完全不受影響。"""
        h = [{"role": main.STAFF_NOTE_ROLE, "content": "已處理", "timestamp": 1.0, "id": "x"}]
        stable0, dyn0 = main.build_system_parts("你是象象", "舊摘要", h)
        stable, dyn = main.build_system_parts("你是象象", "舊摘要", h, "【員工內部備註：這位客人】\n" + NOTE)
        self.assertEqual(stable, stable0)
        self.assertNotIn(NOTE, stable)
        self.assertLess(dyn.index(NOTE), dyn.index("舊摘要"))
        self.assertLess(dyn.index("舊摘要"), dyn.index("已處理"))
        self.assertTrue(dyn.endswith(dyn0))
        self.assertEqual(main.build_system_prompt("你是象象", "", None, ""), "你是象象")
        self.assertEqual(main.build_system_prompt("你是象象", "舊摘要", h), "\n\n".join((stable0, dyn0)))

    def test_claude_and_minimax_get_note_in_dynamic_block(self):
        self.use_volume()
        self.set_note(UID, NOTE)
        main.ask_llm = self._saved_human["ask_llm"]   # 真正的 ask_llm，送到假 Anthropic / 假 MiniMax
        with contextlib.redirect_stdout(io.StringIO()):
            main.save_summary_state(UID, {"summary": "客人問過菜單", "summarized_count": 0,
                                          "last_id": None, "updated_at": 1.0})
        self.round("我想確認訂位")
        self.assertIn("customer_note=yes", self.last_log)
        self.assertNotIn(NOTE, self.last_log)
        system = base.ANTH["requests"][-1]["body"]["system"]
        self.assertEqual(len(system), 2)
        self.assertIn("cache_control", system[0])
        self.assertNotIn(NOTE, system[0]["text"])
        self.assertNotIn("cache_control", system[1])
        self.assertIn(NOTE, system[1]["text"])
        self.assertLess(system[1]["text"].index(NOTE), system[1]["text"].index("客人問過菜單"))
        # MiniMax 備援：同一份內容
        base.ANTH["script"].append("401")
        self.round("再問一次")
        self.assertEqual(self.net.minimax_system()[-1]["content"], main.system_text(system))

    def test_reply_flow_passes_note(self):
        self.use_volume()
        calls = self.spy_llm()
        self.round("你好")
        self.assertEqual(calls[-1]["note"], "")
        self.set_note(UID, NOTE)
        self.round("我訂的喜宴還好嗎")
        self.assertIn(NOTE, calls[-1]["note"])
        self.assertEqual(self.sent_texts()[-1], "好的")

    def sent_texts(self):
        return [m[0]["text"] if isinstance(m, list) else m for _, m in self.replies]

    def test_note_read_failure_does_not_break_reply(self):
        self.use_volume()
        calls = self.spy_llm()
        with mock.patch.object(main, "customer_note_context", side_effect=RuntimeError("boom")):
            self.round("你好")
        self.assertEqual(calls[-1]["note"], "")
        self.assertEqual(self.sent_texts()[-1], "好的")


# ── 後台 UI ─────────────────────────────────────────────────────
NODE = shutil.which("node")

HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const scenario = fs.readFileSync(process.argv[3], 'utf8');
const innerHTMLWrites = [];
class Node {
  constructor(tag) {
    this.tagName = tag; this.children = []; this.attrs = {}; this.listeners = {};
    this.className = ''; this.value = ''; this.disabled = false; this.style = { cssText: '' };
    const s = new Set(); this._cls = s;
    this.classList = { add: c => s.add(c), remove: c => s.delete(c), contains: c => s.has(c),
      toggle: (c, f) => { if (f === undefined) f = !s.has(c); f ? s.add(c) : s.delete(c); return f; } };
  }
  append(...cs) { for (const c of cs) this.children.push(c instanceof Node ? c : { text: String(c) }); }
  replaceChildren(...cs) { this.children = []; this.append(...cs); }
  get textContent() { return this.children.map(c => c instanceof Node ? c.textContent : c.text).join(''); }
  set textContent(v) { this.children = [{ text: String(v) }]; }
  set innerHTML(v) { innerHTMLWrites.push(v); }
  get innerHTML() { return ''; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener(t, f) { this.listeners[t] = f; }
  querySelector() { return new Node('div'); }
  querySelectorAll() { return []; }
  appendChild(c) { this.append(c); }
  focus() {} select() {}
}
const els = {};
const fetches = [], toasts = [], confirms = [];
const nextResponse = { ok: true };
const ctx = { console, setTimeout: () => 0, clearTimeout() {}, Promise, JSON, Node, innerHTMLWrites, fetches, confirms, toasts,
  document: { getElementById: id => els[id] || (els[id] = new Node('div')), querySelectorAll: () => [],
              createElement: tag => new Node(tag) },
  fetch: (url, opts) => { fetches.push({ url, method: opts.method, headers: opts.headers, body: opts.body && JSON.parse(opts.body) });
                          return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(nextResponse) }); },
  FormData: class { append() {} } };
ctx.confirm = m => { confirms.push(m); return ctx.confirmAnswer; };
ctx.confirmAnswer = true;
ctx.alert = () => {};
ctx.els = els;
ctx.walk = function walk(n, out = []) { out.push(n); for (const c of n.children || []) if (c instanceof Node) walk(c, out); return out; };
ctx.byAction = (root, a) => ctx.walk(root).filter(n => n.attrs && n.attrs['data-action'] === a);
vm.createContext(ctx);
vm.runInContext(src, ctx);
vm.runInContext('showToast = (m, e) => toasts.push([m, !!e]); pw = "test-pw";', ctx);
vm.runInContext('globalThis.__done = (async () => {\n' + scenario + '\n})();', ctx);
ctx.__done.then(out => { process.stdout.write(JSON.stringify(out)); },
                e => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
"""

XSS = '<img src=x onerror=alert(1)>'
DATA_JS = f"""
memoryUsers = [{{ user_id: '{UID}', display_name: {json.dumps(XSS)}, messages: 3, last_message_at: 1, has_summary: false,
                  archives: 0, restored: 0, note: {json.dumps(NOTE + XSS)},
                  bound_customers: [{{ id: 'b'.repeat(32), display_name: '林小姐', phone: '0933111222', note: '綁定備註',
                                       user_id: '{UID}', bound: true }}] }},
               {{ user_id: '{UID2}', display_name: '陳先生', messages: 1, last_message_at: 1, archives: 0, note: '',
                  bound_customers: [] }}];
manualCustomers = [{{ id: 'a'.repeat(32), display_name: 'Ｗａｎｇ 小明', phone: '0912345678', note: '手動備註', bound: false }},
                   {{ id: 'c'.repeat(32), display_name: '', phone: '0222334455', note: '', bound: false }}];
const list = document.getElementById('memoryList');
const filter = document.getElementById('memoryFilter');
const cards = () => list.children.filter(c => c instanceof Node);
"""


@unittest.skipUnless(NODE, "需要 node 才能測試後台 JavaScript")
class AdminUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="linebot-customer-notes-js-")
        html = main.ADMIN_HTML
        cls.js = os.path.join(cls.tmp, "admin.js")
        with open(cls.js, "w", encoding="utf-8") as f:
            f.write(html[html.index("<script>") + len("<script>"):html.rindex("</script>")])
        cls.harness = os.path.join(cls.tmp, "harness.js")
        with open(cls.harness, "w", encoding="utf-8") as f:
            f.write(HARNESS)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)   # 只清測試自己建立的暫存目錄

    def run_js(self, scenario):
        path = os.path.join(self.tmp, "scenario.js")
        with open(path, "w", encoding="utf-8") as f:
            f.write(DATA_JS + scenario)
        r = subprocess.run([NODE, self.harness, self.js, path], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_js_syntax(self):
        r = subprocess.run([NODE, "--check", self.js], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_page_elements(self):
        page = main.ADMIN_PAGE
        tab = page.split('id="tab-memory"')[1].split('id="tab-richmenu"')[0]
        self.assertIn("+ 新增客人", tab)
        self.assertLess(tab.index("+ 新增客人"), tab.index('id="memoryList"'))   # 在清單上方
        self.assertIn("搜尋名稱、電話", tab)
        self.assertIn('id="notesStorageWarn"', tab)
        for needle in ('id="memoryList"', 'id="memoryFilter"', 'id="memoryStorageWarn"', "loadMemory()"):
            self.assertIn(needle, tab)   # 既有的對話記憶功能保留
        dialog = page.split('id="customerOverlay"')[1].split("</div>\n</div>")[0]
        for needle in ('id="customerName"', 'type="tel"', 'id="customerPhone"', 'id="customerNote"', "清空備註", "儲存"):
            self.assertIn(needle, dialog)
        self.assertIn('name="viewport"', page)
        self.assertEqual(page.count('onclick="switchTab('), 6)   # 沒有另外做分頁

    def test_render_uses_text_only(self):
        out = self.run_js("""
            renderMemory();
            const all = walk(list);
            return { cards: cards().length, writes: innerHTMLWrites.length,
                     text: list.textContent,
                     imgs: all.filter(n => n.tagName === 'img').length,
                     editButtons: byAction(list, 'edit-note').length,
                     deleteButtons: byAction(list, 'delete-customer').length };""")
        self.assertEqual(out["cards"], 4)   # 2 位手動 + 2 位 LINE 客人
        self.assertEqual(out["writes"], 0)
        self.assertEqual(out["imgs"], 0)
        self.assertIn(XSS, out["text"])     # 原樣當文字顯示
        self.assertIn(NOTE, out["text"])
        self.assertIn("手動新增・尚未綁定", out["text"])
        self.assertIn("已綁定", out["text"])
        self.assertIn("林小姐・0933-111-222", out["text"])
        self.assertIn("尚無客人備註", out["text"])
        self.assertEqual(out["editButtons"], 5)   # 2 手動 + 2 LINE 客人 + 1 筆已綁定
        self.assertEqual(out["deleteButtons"], 2)  # 只有未綁定的手動客人能刪

    def test_search_by_name_and_phone(self):
        out = self.run_js("""
            const res = {};
            for (const q of ['0912-345-678', '+886 912 345 678', 'wang', 'ＷＡＮＧ', '0933 111', '陳先生', '喜宴', '02-2233', 'zzz']) {
              filter.value = q; renderMemory();
              res[q] = list.textContent;
            }
            return res;""")
        self.assertIn("小明", out["0912-345-678"])
        self.assertNotIn("陳先生", out["0912-345-678"])
        self.assertIn("小明", out["+886 912 345 678"])
        self.assertIn("小明", out["wang"])
        self.assertIn("小明", out["ＷＡＮＧ"])
        self.assertIn("林小姐", out["0933 111"])     # 已綁定客人的電話也能搜
        self.assertNotIn("小明", out["0933 111"])
        self.assertIn("陳先生", out["陳先生"])
        self.assertIn(XSS, out["喜宴"])               # 搜備註
        self.assertIn("0222-334455".replace("-", ""), out["02-2233"])
        self.assertIn("找不到符合的客人", out["zzz"])

    def test_delete_requires_confirm(self):
        out = self.run_js("""
            renderMemory();
            globalThis.confirmAnswer = false;
            byAction(list, 'delete-customer')[0].listeners.click();
            const afterCancel = fetches.length;
            globalThis.confirmAnswer = true;
            await byAction(list, 'delete-customer')[0].listeners.click();
            return { afterCancel, confirms, fetches: fetches.filter(f => f.method === 'DELETE') };""")
        self.assertEqual(out["afterCancel"], 0)
        self.assertEqual(len(out["confirms"]), 2)
        self.assertIn("Ｗａｎｇ 小明", out["confirms"][0])
        self.assertEqual(out["fetches"][0]["url"], "/admin/customers/" + "a" * 32)
        self.assertEqual(out["fetches"][0]["headers"]["X-Admin-Password"], "test-pw")

    def test_bound_customer_delete_blocked(self):
        out = self.run_js("""
            deleteCustomer({ id: 'b'.repeat(32), display_name: '林小姐', bound: true });
            return { fetches: fetches.length, confirms: confirms.length, toasts };""")
        self.assertEqual(out["fetches"], 0)
        self.assertEqual(out["confirms"], 0)
        self.assertTrue(out["toasts"][0][1])

    def test_edit_line_user_note_and_clear(self):
        out = self.run_js(f"""
            renderMemory();
            const u = memoryUsers[0];   // 儲存後會重新載入清單
            openCustomerDialog('line', u);
            const fieldsHidden = document.getElementById('customerFields').classList.contains('hidden');
            const who = document.getElementById('customerWho').textContent;
            const prefilled = document.getElementById('customerNote').value;
            document.getElementById('customerNote').value = '改成 3/22';
            await saveCustomerDialog();
            openCustomerDialog('line', u);
            document.getElementById('customerNote').value = '';
            await saveCustomerDialog();
            return {{ fieldsHidden, who, prefilled, posts: fetches.filter(f => f.method === 'POST'),
                      open: document.getElementById('customerOverlay').classList.contains('open') }};""")
        self.assertTrue(out["fieldsHidden"])
        self.assertEqual(out["who"], XSS)
        self.assertEqual(out["prefilled"], NOTE + XSS)
        self.assertEqual(out["posts"][0], {"url": f"/admin/customers/line/{UID}/note", "method": "POST",
                                           "headers": out["posts"][0]["headers"], "body": {"note": "改成 3/22"}})
        self.assertEqual(out["posts"][1]["body"], {"note": ""})
        self.assertFalse(out["open"])

    def test_add_customer_dialog(self):
        out = self.run_js("""
            const m = manualCustomers[0];   // 儲存後會重新載入清單
            openCustomerDialog('add');
            const title = document.getElementById('customerTitle').textContent;
            const fieldsHidden = document.getElementById('customerFields').classList.contains('hidden');
            document.getElementById('customerNote').value = '只有備註';
            await saveCustomerDialog();
            const blocked = fetches.length;
            document.getElementById('customerPhone').value = '0912 345 678';
            await saveCustomerDialog();
            openCustomerDialog('manual', m);
            const name = document.getElementById('customerName').value;
            document.getElementById('customerNote').value = '新的';
            await saveCustomerDialog();
            return { title, fieldsHidden, blocked, name, toasts, posts: fetches.filter(f => f.method === 'POST') };""")
        self.assertEqual(out["title"], "新增客人")
        self.assertFalse(out["fieldsHidden"])
        self.assertEqual(out["blocked"], 0)
        self.assertIn("至少要填一個", out["toasts"][0][0])
        self.assertEqual(out["posts"][0]["url"], "/admin/customers")
        self.assertEqual(out["posts"][0]["body"], {"display_name": "", "phone": "0912 345 678", "note": "只有備註"})
        self.assertEqual(out["name"], "Ｗａｎｇ 小明")
        self.assertEqual(out["posts"][1]["url"], "/admin/customers/" + "a" * 32)
        self.assertEqual(out["posts"][1]["body"]["note"], "新的")


if __name__ == "__main__":
    unittest.main()
