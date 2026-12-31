"""圖文選單略過文字測試。

沿用 test_ai_muted 的 mock 環境：Anthropic / GitHub / MiniMax / LINE 全部是假的，
不會送出任何真實請求或 LINE 訊息。每個測試在自己的暫存目錄跑，並清掉 CONFIG_PATH /
IMAGES_DIR / RAILWAY_VOLUME_MOUNT_PATH 等環境變數，不受執行環境影響。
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
UID, UID2 = am.UID, am.UID2
KEY = "rich_menu_skip"
EXTRA_ENV = ("CONFIG_PATH", "IMAGES_DIR")
VOLUME_CFG = {"restaurant_info": "你是象象（volume 版本）", "keyword_replies": [
    {"keywords": ["菜單"], "message_type": "both", "text": "這是我們的菜單", "image_url": "https://img/menu.jpg"}]}


class RichMenuBase(am.AiMutedBase):
    def setUp(self):
        super().setUp()
        self._saved_extra_env = {k: os.environ.pop(k, None) for k in EXTRA_ENV}
        main._user_profiles[UID2] = "另一位顧客"

    def tearDown(self):
        for k, v in self._saved_extra_env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        super().tearDown()

    def set_skip(self, *texts):
        main._config = {**main._config, KEY: [{"text": t, "note": ""} for t in texts]}

    def assert_silent(self):
        self.assertEqual(self.replies, [])
        self.assertEqual(self.llm_calls, [])
        self.assertEqual(self.pushes, [])

    def flags(self, uid=UID):
        return [(r["role"], r["content"], r.get("rich_menu"), r.get("muted"), r.get("human_mode"))
                for r in self.history(uid)]

    # ── volume 上的設定檔 ───────────────────────────────────────
    @property
    def cfg_path(self):
        return os.path.join(self.tmp, "config.json")

    def use_config_volume(self, cfg=VOLUME_CFG):
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = self.tmp
        if cfg is not None:
            with open(self.cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False)
        self.quiet(main.init_config)

    def read_cfg(self):
        with open(self.cfg_path, encoding="utf-8") as f:
            return json.load(f)

    def call(self, method, path, body=None, headers=PW):
        c = self.client()
        with contextlib.redirect_stdout(io.StringIO()):
            if method == "post":
                return c.post(path, json=body, headers=headers)
            return getattr(c, method)(path, headers=headers)

    def add_item(self, text, note=""):
        return self.call("post", "/admin/rich-menu-skip", {"text": text, "note": note})

    def remove_item(self, text):
        return self.call("post", "/admin/rich-menu-skip/remove", {"text": text})

    def items(self):
        return self.call("get", "/admin/rich-menu-skip").json()["items"]

    def assert_no_github_writes(self):
        self.assertEqual(self.net.puts, [])
        self.assertFalse([p for p in self.net.posts if "github" in p["url"]])


# ── 比對規則 ──────────────────────────────────────────────────────
class MatchTests(RichMenuBase):
    def test_normalize(self):
        for raw, expected in (("  Menu  ", "menu"), ("ＭＥＮＵ", "menu"), ("　營業時間 ", "營業時間"),
                              ("ａｂｃ１２３", "abc123"), ("Straße", "strasse"), ("　", "")):
            self.assertEqual(main.normalize_skip_text(raw), expected, raw)

    def test_exact_whitespace_case_and_width(self):
        self.set_skip("Menu", "營業時間", "ＢＯＯＫ ")
        for msg in ("Menu", "  menu  ", "MENU", "ＭＥＮＵ", "ｍｅｎｕ", "　營業時間　", "book", " Book\n"):
            self.assertTrue(main.is_rich_menu_skip(msg), msg)

    def test_partial_or_different_not_skipped(self):
        self.set_skip("菜單", "營業時間")
        for msg in ("我想看菜單", "菜單？", "菜單 營業時間", "菜", "營業 時間", "", "   "):
            self.assertFalse(main.is_rich_menu_skip(msg), msg)

    def test_system_commands_never_skipped(self):
        self.set_skip("/myid", "/done")
        self.assertFalse(main.is_rich_menu_skip("/myid"))
        self.assertFalse(main.is_rich_menu_skip(main.DONE_KEYWORD))

    def test_old_config_without_field_is_empty(self):
        main._config = {"restaurant_info": "x", "keyword_replies": []}
        self.assertEqual(main.rich_menu_skip_items(), [])
        self.assertFalse(main.is_rich_menu_skip("菜單"))

    def test_malformed_field_tolerated(self):
        for bad in ("菜單", None, 3, {"text": "菜單"}):
            main._config = {"restaurant_info": "", "keyword_replies": [], KEY: bad}
            self.assertEqual(main.rich_menu_skip_items(), [], bad)
        main._config = {"restaurant_info": "", "keyword_replies": [],
                        KEY: [1, {"text": 3}, {"text": "  "}, {"note": "x"}, {"text": "菜單", "note": 5}]}
        self.assertEqual(main.rich_menu_skip_items(), [{"text": "菜單", "note": ""}])


# ── 訊息處理 ──────────────────────────────────────────────────────
class WebhookTests(RichMenuBase):
    def test_skip_is_silent_and_recorded(self):
        self.set_skip("菜單")
        self.send_as(UID, "  菜單 ")
        self.assertNotIn(UID, main._pending_messages)
        self.assertNotIn(UID, main._pending_tasks)
        self.assert_silent()
        self.assertEqual(self.flags(), [("user", "菜單", True, None, None)])

    def test_variants_all_skipped(self):
        self.set_skip("Menu")
        for i, msg in enumerate(("menu", "ＭＥＮＵ", "　MeNu ")):
            self.send_as(UID, msg, token=f"t{i}")
        self.assert_silent()
        self.assertNotIn(UID, main._pending_messages)
        self.assertEqual([r.get("rich_menu") for r in self.history()], [True, True, True])

    def test_no_ai_keyword_image_or_handoff(self):
        main.ADMIN_USER_IDS = ["Uadmin-test"]
        main.ask_llm = lambda msg, history=None, summary="": self.llm_calls.append(msg) or am.HANDOFF
        self.set_skip("菜單", "我要找真人")
        self.send_as(UID, "菜單")             # 關鍵字規則含圖片，也不送
        self.send_as(UID, "我要找真人")
        self.assert_silent()
        self.assertFalse(main.is_human_mode(UID))
        self.assertNotIn(UID, main._takeover_users)
        self.assertNotIn("assistant", [r["role"] for r in self.history()])

    def test_partial_match_processed_normally(self):
        self.set_skip("菜單")
        self.send_as(UID, "我想看菜單")
        self.assertEqual(main._pending_messages.get(UID), ["我想看菜單"])
        self.flush()
        self.assertEqual(self.replies, [("reply-token-1", [
            {"type": "text", "text": "這是我們的菜單"},
            {"type": "image", "originalContentUrl": "https://img/menu.jpg", "previewImageUrl": "https://img/menu.jpg"}])])
        self.assertIsNone(self.history()[0].get("rich_menu"))

    def test_other_messages_unchanged(self):
        self.set_skip("菜單")
        self.send_as(UID2, "請問營業時間？")
        self.flush(UID2)
        self.assertEqual(self.llm_calls, ["請問營業時間？"])
        self.assertEqual(self.replies, [("reply-token-1", [{"type": "text", "text": "AI 回覆"}])])
        self.assertEqual([(r["role"], r.get("rich_menu")) for r in self.history(UID2)],
                         [("user", None), ("assistant", None)])

    def test_does_not_touch_existing_buffer(self):
        self.set_skip("菜單")
        self.send_as(UID, "你好", token="t1")
        task = main._pending_tasks[UID]
        self.send_as(UID, "菜單", token="t2")
        self.assertEqual(main._pending_messages[UID], ["你好"])      # 不合併
        self.assertEqual(main._pending_tokens[UID], "t1")            # 不改 reply token
        self.assertIs(main._pending_tasks[UID], task)                 # 不取消、不延後
        self.flush()
        self.assertEqual(self.llm_calls, ["你好"])
        self.assertEqual(self.replies, [("t1", [{"type": "text", "text": "AI 回覆"}])])
        self.assertEqual([(r["role"], r["content"], r.get("rich_menu")) for r in self.history()],
                         [("user", "菜單", True), ("user", "你好", None), ("assistant", "AI 回覆", None)])

    def test_added_after_buffering_excluded(self):
        self.send_as(UID, "菜單", token="t1")
        self.send_as(UID, "你好", token="t2")
        self.assertEqual(main._pending_messages[UID], ["菜單", "你好"])
        self.set_skip("菜單")                                        # 處理前才新增
        self.flush()
        self.assertEqual(self.llm_calls, ["你好"])
        self.assertEqual(self.replies, [("t2", [{"type": "text", "text": "AI 回覆"}])])
        self.assertEqual([(r["role"], r["content"], r.get("rich_menu")) for r in self.history()],
                         [("user", "菜單", True), ("user", "你好", None), ("assistant", "AI 回覆", None)])

    def test_added_after_buffering_only_skip_text(self):
        self.send_as(UID, "菜單")
        self.set_skip("ＭＥＮＵ", "菜單")
        self.flush()
        self.assert_silent()
        self.assertEqual(self.flags(), [("user", "菜單", True, None, None)])

    def test_muted_user_recorded_not_replied(self):
        self.add()
        self.set_skip("菜單")
        self.send_as(UID, "菜單")
        self.send_as(UID, "其他問題")
        self.assert_silent()
        self.assertEqual(self.flags(), [("user", "菜單", True, True, None), ("user", "其他問題", None, True, None)])

    def test_human_mode_recorded_not_replied(self):
        self.quiet(main.enable_human_mode, UID)
        self.set_skip("菜單")
        self.send_as(UID, "菜單")
        self.assert_silent()
        self.assertTrue(main.is_human_mode(UID))
        self.assertEqual(self.flags(), [("user", "菜單", True, None, True)])

    def test_system_commands_unchanged(self):
        self.set_skip("/myid", "/done")   # 直接寫進設定（API 會拒絕），系統指令仍照舊
        self.send_as(UID, "/myid", token="myid-token")
        self.assertEqual(self.replies, [("myid-token", f"你的 LINE User ID：\n{UID}")])
        self.quiet(main.enable_human_mode, UID)
        self.send_as(UID, main.DONE_KEYWORD, token="done-token")
        self.assertFalse(main.is_human_mode(UID))
        self.assertEqual(self.replies[-1], ("done-token", "已恢復 AI 自動回覆。"))

    def test_no_rate_limit_warning(self):
        self.set_skip("菜單")
        for i in range(main.RATE_LIMIT_COUNT + 3):
            self.send_as(UID, "菜單", token=f"t{i}")
        self.assert_silent()
        self.assertEqual(len(self.history()), main.RATE_LIMIT_COUNT + 3)
        self.send_as(UID, "你好", token="after")
        self.assertEqual(main._pending_messages.get(UID), ["你好"])   # 一般訊息照常進緩衝


# ── 管理 API ──────────────────────────────────────────────────────
class ApiTests(RichMenuBase):
    def test_requires_password(self):
        endpoints = [("get", "/admin/rich-menu-skip", None), ("post", "/admin/rich-menu-skip", {"text": "菜單"}),
                     ("post", "/admin/rich-menu-skip/remove", {"text": "菜單"})]
        for headers in ({}, {"X-Admin-Password": "wrong"}, {"X-Admin-Password": ""}):
            for method, path, body in endpoints:
                with self.subTest(headers=headers, path=path):
                    self.assertEqual(self.call(method, path, body, headers).status_code, 401)
        main.ADMIN_PASSWORD = ""
        self.assertEqual(self.call("get", "/admin/rich-menu-skip", headers={"X-Admin-Password": ""}).status_code, 401)
        self.assertEqual(main.rich_menu_skip_items(), [])

    def test_add_list_remove_without_volume(self):
        r = self.add_item("  菜單 ", " 左上角 ")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["saved"])
        self.assertFalse(data["persistent"])
        self.assertIn("尚未接上儲存空間", data["warning"])
        self.assertEqual(data["items"], [{"text": "菜單", "note": "左上角"}])
        self.assertEqual(self.items(), [{"text": "菜單", "note": "左上角"}])
        self.assertTrue(main.is_rich_menu_skip("菜單"))
        r = self.remove_item("菜單").json()
        self.assertEqual((r["ok"], r["removed"], r["items"]), (True, True, []))
        self.assertFalse(main.is_rich_menu_skip("菜單"))
        self.assert_no_github_writes()

    def test_remove_by_normalized_text_and_missing(self):
        self.add_item("Menu")
        self.add_item("訂位")
        r = self.remove_item(" ＭＥＮＵ ").json()
        self.assertTrue(r["removed"])
        self.assertEqual([i["text"] for i in r["items"]], ["訂位"])
        r = self.remove_item("不存在").json()
        self.assertEqual((r["ok"], r["removed"]), (True, False))
        for body in (None, [], {}, {"text": ""}, {"text": "  "}, {"text": 3}):
            self.assertEqual(self.call("post", "/admin/rich-menu-skip/remove", body).status_code, 400, body)
        self.assertEqual([i["text"] for i in self.items()], ["訂位"])

    def test_validation(self):
        for body in (None, [], {}, {"text": ""}, {"text": "   "}, {"text": "　"}, {"text": 5}, {"text": None},
                     {"text": "字" * 301}, {"text": "菜單", "note": "字" * 101}, {"text": "菜單", "note": 3},
                     {"text": "/myid"}, {"text": " ／ＤＯＮＥ "}):
            with self.subTest(body=body):
                self.assertEqual(self.call("post", "/admin/rich-menu-skip", body).status_code, 400)
        self.assertEqual(self.items(), [])
        self.assertEqual(self.add_item("字" * 300).status_code, 200)

    def test_duplicates_rejected(self):
        self.assertEqual(self.add_item("Menu").status_code, 200)
        for dup in ("Menu", "menu", "  ＭＥＮＵ ", "ｍｅｎｕ"):
            r = self.add_item(dup, "另一個備註")
            self.assertEqual(r.status_code, 409, dup)
            self.assertIn("已經有相同的文字", r.json()["error"])
        self.assertEqual(self.items(), [{"text": "Menu", "note": ""}])

    def test_note_optional(self):
        r = self.call("post", "/admin/rich-menu-skip", {"text": "訂位"})
        self.assertEqual(r.status_code, 200)
        r = self.call("post", "/admin/rich-menu-skip", {"text": "外送", "note": None})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.items(), [{"text": "訂位", "note": ""}, {"text": "外送", "note": ""}])


# ── 持久化、備份還原、與其他設定共存 ──────────────────────────────
class PersistenceTests(RichMenuBase):
    def versions(self):
        return self.call("get", "/admin/versions").json()

    def test_saved_atomically_with_other_settings(self):
        self.use_config_volume()
        data = self.add_item("菜單", "左上角").json()
        self.assertTrue(data["saved"])
        self.assertTrue(data["persistent"])
        self.assertEqual(data["warning"], "")
        cfg = self.read_cfg()
        self.assertEqual(cfg[KEY], [{"text": "菜單", "note": "左上角"}])
        self.assertEqual(cfg["restaurant_info"], VOLUME_CFG["restaurant_info"])   # 不覆蓋其他設定
        self.assertEqual(cfg["keyword_replies"], VOLUME_CFG["keyword_replies"])
        self.assertEqual([f for f in os.listdir(self.tmp) if f.endswith(".tmp")], [])
        vs = self.versions()
        self.assertTrue(vs[0]["current"])
        self.assertIn("圖文選單略過文字", vs[0]["message"])
        self.assert_no_github_writes()

    def test_persists_across_restart(self):
        self.use_config_volume()
        self.add_item("菜單")
        self.add_item("訂位")
        self.remove_item("菜單")
        main._config = {"restaurant_info": "", "keyword_replies": []}
        self.quiet(main.init_config)
        self.assertEqual(main.rich_menu_skip_items(), [{"text": "訂位", "note": ""}])
        self.assertTrue(main.is_rich_menu_skip("訂位"))
        self.assert_no_github_writes()

    def test_old_volume_config_loads_as_empty(self):
        self.use_config_volume()
        self.assertEqual(main._config_source, "volume")
        self.assertEqual(main._config, VOLUME_CFG)
        self.assertEqual(self.items(), [])

    def test_malformed_field_does_not_trigger_reseed(self):
        self.use_config_volume({**VOLUME_CFG, KEY: "壞掉"})
        self.assertEqual(main._config_source, "volume")   # 不當成損壞檔、不從 GitHub 重建
        self.assertEqual(self.items(), [])
        self.assertEqual(self.add_item("菜單").status_code, 200)
        self.assertEqual(self.read_cfg()[KEY], [{"text": "菜單", "note": ""}])

    def test_other_settings_save_keeps_list(self):
        self.use_config_volume()
        self.add_item("菜單")
        new_cfg = {"restaurant_info": "新的餐廳資料", "keyword_replies": []}
        self.assertTrue(self.call("post", "/admin/config", new_cfg).json()["ok"])
        cfg = self.read_cfg()
        self.assertEqual(cfg["restaurant_info"], "新的餐廳資料")
        self.assertEqual(cfg[KEY], [{"text": "菜單", "note": ""}])
        # 舊頁面帶著過期（或空的）清單儲存，也不會覆蓋
        for stale in ([], [{"text": "舊的", "note": ""}], "亂寫"):
            self.assertTrue(self.call("post", "/admin/config", {**new_cfg, KEY: stale}).json()["ok"])
            self.assertEqual(self.read_cfg()[KEY], [{"text": "菜單", "note": ""}])
            self.assertEqual(main.rich_menu_skip_items(), [{"text": "菜單", "note": ""}])
        self.assertEqual(self.call("get", "/admin/config").json()[KEY], [{"text": "菜單", "note": ""}])

    def test_other_settings_save_without_list_stays_without(self):
        self.use_config_volume()
        self.call("post", "/admin/config", {**VOLUME_CFG, KEY: [{"text": "偷塞", "note": ""}]})
        self.assertNotIn(KEY, self.read_cfg())
        self.assertEqual(self.items(), [])

    def test_other_settings_save_keeps_list_without_volume(self):
        self.add_item("菜單")
        r = self.call("post", "/admin/config", {"restaurant_info": "x", "keyword_replies": [], KEY: []}).json()
        self.assertFalse(r["ok"])
        self.assertIn("尚未接上儲存空間", r["error"])
        self.assertEqual(main._config["restaurant_info"], "x")
        self.assertEqual(main.rich_menu_skip_items(), [{"text": "菜單", "note": ""}])

    def test_list_save_keeps_concurrent_other_settings(self):
        self.use_config_volume()
        self.call("post", "/admin/config", {"restaurant_info": "後台剛改", "keyword_replies": []})
        self.add_item("菜單")
        cfg = self.read_cfg()
        self.assertEqual(cfg["restaurant_info"], "後台剛改")
        self.assertEqual(cfg[KEY], [{"text": "菜單", "note": ""}])

    def test_concurrent_adds_all_kept(self):
        self.use_config_volume()
        errors = []

        def worker(i):
            try:
                main.add_rich_menu_skip(f"按鈕{i}", "")
            except Exception as e:   # pragma: no cover
                errors.append(e)

        with contextlib.redirect_stdout(io.StringIO()):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(15)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(i["text"] for i in self.read_cfg()[KEY]), sorted(f"按鈕{i}" for i in range(15)))

    def test_backup_restore(self):
        self.use_config_volume()
        self.call("post", "/admin/config", VOLUME_CFG)      # 舊格式備份：沒有清單欄位
        self.add_item("菜單")                                # 備份：[菜單]
        self.add_item("訂位")                                # 備份：[菜單, 訂位]
        vs = self.versions()
        self.assertEqual(len(vs), 3)
        r = self.call("post", f"/admin/versions/{vs[1]['id']}/restore").json()
        self.assertTrue(r["ok"])
        self.assertEqual(self.read_cfg()[KEY], [{"text": "菜單", "note": ""}])
        self.assertEqual([i["text"] for i in self.items()], ["菜單"])
        self.assertFalse(main.is_rich_menu_skip("訂位"))
        # 還原到沒有清單欄位的舊備份 → 空清單
        r = self.call("post", f"/admin/versions/{vs[2]['id']}/restore").json()
        self.assertTrue(r["ok"])
        self.assertNotIn(KEY, self.read_cfg())
        self.assertEqual(self.items(), [])
        self.assertFalse(main.is_rich_menu_skip("菜單"))
        self.assert_no_github_writes()

    def test_write_failure_keeps_file_and_memory(self):
        self.use_config_volume()
        self.add_item("菜單")
        before = self.read_cfg()
        with mock.patch.object(main, "_atomic_write_json", side_effect=OSError("disk full")):
            r = self.add_item("訂位")
            self.assertEqual(r.status_code, 500)
            self.assertFalse(r.json()["ok"])
            r = self.remove_item("菜單")
            self.assertEqual(r.status_code, 500)
        self.assertEqual(self.read_cfg(), before)
        self.assertEqual(main.rich_menu_skip_items(), [{"text": "菜單", "note": ""}])

    def test_not_written_to_repo_or_github(self):
        repo_before = sorted(os.listdir(base.REPO))
        self.use_config_volume()
        self.add_item("菜單")
        self.assertEqual(sorted(os.listdir(base.REPO)), repo_before)
        self.assertNotIn(KEY, json.loads(base.LOCAL_CONFIG.read_text(encoding="utf-8")))
        self.assert_no_github_writes()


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
        self.assertIn("switchTab('richmenu')\">圖文選單略過文字</div>", self.page)
        self.assertIn("names = ['keywords','info','humans','muted','memory','richmenu','versions']", self.script)
        self.assertIn("if (name === 'richmenu') loadRichMenuSkip();", self.func("switchTab"))
        tab = self.page.split('id="tab-richmenu"')[1].split('id="tab-versions"')[0]
        for needle in ('id="richMenuText"', 'id="richMenuNote"', 'maxlength="300"', 'maxlength="100"',
                       "addRichMenuSkip()", ">新增略過文字</button>", 'id="richMenuList"',
                       'id="richMenuStorageWarn"', "loadRichMenuSkip()"):
            self.assertIn(needle, tab)
        self.assertIn("'移除'", self.func("renderRichMenuSkip"))
        self.assertIn("loadRichMenuSkip()", self.func("restoreVersion"))

    def test_api_paths(self):
        self.assertIn("adminFetch('/rich-menu-skip')", self.func("loadRichMenuSkip"))
        self.assertIn("adminFetch('/rich-menu-skip', 'POST', { text: text, note: noteEl.value.trim() })",
                      self.func("addRichMenuSkip"))
        self.assertIn("adminFetch('/rich-menu-skip/remove', 'POST', { text: text })", self.func("removeRichMenuSkip"))

    def test_user_input_not_rendered_as_html(self):
        for name in ("renderRichMenuSkip", "addRichMenuSkip", "removeRichMenuSkip"):
            body = self.func(name)
            self.assertNotIn("innerHTML", body, name)
            self.assertNotIn("${", body, name)
            self.assertNotIn("onclick=\"", body, name)
        self.assertIn("h('div', { className: 'user-name' }, it.text)", self.func("renderRichMenuSkip"))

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
