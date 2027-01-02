"""v1.13.0：移除「關鍵字回覆」功能的測試。

- 關鍵字不再觸發：客人訊息不比對規則文字，AI 回覆文字也不再掃描關鍵字附照片。
- 資料不刪：volume 上的 keyword_replies 原樣保留，後台儲存、略過文字增減、還原備份、重新載入後都還在；
  登入後的 GET /admin/config 與還原的回應仍原樣回傳（向後相容），後台頁面不顯示。
- 「餐廳資料」的 [[圖:id]] 照片照常傳送（1 則文字 + 最多 4 張），後台仍可上傳照片。
- 後台移除「關鍵字回覆」分頁，預設顯示「餐廳資料」；頁首與分頁列固定在最上方。

沿用 test_llm 的 mock 環境：LLM、GitHub、LINE 全部是假的；回覆用 spy 接住，不會送出任何 LINE 訊息。
每個測試用自己的暫存目錄當 volume，不動 repo 的 config.json。
"""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from unittest import mock

try:
    import test_llm as base
    import test_config_storage as cs
    import test_admin_sorting as adm
except ImportError:
    from tests import test_llm as base
    from tests import test_config_storage as cs
    from tests import test_admin_sorting as adm

main = base.main
HDR = cs.HDR
PNG = cs.PNG
UID = "Utest-keyword-removal-user"

IMG = [f"https://example.test/images/p{i}.jpg" for i in range(10)]
RULES = [   # v1.10 ~ v1.12 各種格式的規則，都要原樣保留
    {"id": "1", "keywords": ["龍鳳廳"], "message_type": "image", "text": "", "image_url": IMG[5], "note": "保留"},
    {"id": "2", "keywords": ["營業時間"], "message_type": "text", "text": "11:00-21:00", "image_url": ""},
    {"id": "3", "keywords": ["年節菜單", "Menu"], "message_type": "both", "text": "這是年節菜單[[圖:p1]]",
     "image_urls": [IMG[0], IMG[1]], "image_url": IMG[0]},
]
OLD_CFG = {   # v1.12.1 的設定：關鍵字規則 + 餐廳資料 + 段落照片 + 略過文字 + 其他欄位
    "restaurant_info": "你是象象\n## 年節\n- 年節菜單 12880",
    "keyword_replies": RULES,
    "info_photos": [{"title": "年節", "nth": 0, "photos": [{"url": IMG[7], "caption": "年節菜單照片"}]}],
    "rich_menu_skip": [{"text": "菜單", "note": ""}],
    "custom_field": {"keep": True},
}


def deep(x):
    return json.loads(json.dumps(x))


class _Base(base.LLMTestBase):
    use_volume = cs.ConfigStorageTests.use_volume
    write_cfg = cs.ConfigStorageTests.write_cfg
    read_cfg = cs.ConfigStorageTests.read_cfg
    init = cs.ConfigStorageTests.init
    client = cs.ConfigStorageTests.client
    call = cs.ConfigStorageTests.call
    save = cs.ConfigStorageTests.save
    upload = cs.ConfigStorageTests.upload

    def setUp(self):
        super().setUp()
        main.ADMIN_PASSWORD = cs.PW
        self._saved_env = {k: os.environ.pop(k, None) for k in cs.ENV_KEYS}
        self._saved_fn = {n: getattr(main, n) for n in ("ask_llm", "push_text", "_human_state_path")}
        self.vol = tempfile.mkdtemp(prefix="linebot-keyword-removal-")
        self.cfg_path = os.path.join(self.vol, "config.json")
        self.versions_dir = os.path.join(self.vol, "config_versions")
        self.images_dir = os.path.join(self.vol, "images")
        self.sent, self.pushed = [], []
        main.reply_messages = lambda token, msgs: self.sent.append((token, msgs))
        main.push_text = lambda uid, text: self.pushed.append((uid, text))
        main._human_state_path = None
        self._clear_user()

    def _clear_user(self):
        for d in (main._human_mode, main._takeover_users, main._recent_users, main._pending_messages, main._pending_tokens):
            d.pop(UID, None)

    def tearDown(self):
        self._clear_user()
        for n, v in self._saved_fn.items():
            setattr(main, n, v)
        for k, v in self._saved_env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        shutil.rmtree(self.vol, ignore_errors=True)   # 只清測試自己建立的暫存目錄
        super().tearDown()

    def versions(self) -> list[str]:
        try:
            return sorted(os.listdir(self.versions_dir))
        except FileNotFoundError:
            return []

    def backup(self, vid: str) -> dict:
        with open(os.path.join(self.versions_dir, vid), encoding="utf-8") as f:
            return json.load(f)

    def write_backup(self, vid: str, cfg: dict, message: str = "舊版") -> bytes:
        os.makedirs(self.versions_dir, exist_ok=True)
        path = os.path.join(self.versions_dir, f"{vid}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"saved_at": "2026-12-31T00:00:00Z", "message": message, "config": cfg}, f, ensure_ascii=False)
        with open(path, "rb") as f:
            return f.read()

    def round(self, text: str, llm_reply: str = "AI 回覆"):
        """跑一次完整的緩衝回覆流程，回傳 (送出的 LINE 訊息, 模型收到的訊息)。"""
        main.BUFFER_SECONDS = 0
        calls = []
        main.ask_llm = lambda msg, history=None, summary="", **kw: calls.append(msg) or llm_reply
        main._pending_messages[UID] = [text]
        main._pending_tokens[UID] = "tok"
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(main.process_buffered(UID))
        self.assertEqual(len(self.sent), 1, "每次只能有一次回覆")
        self.assertEqual(self.pushed, [], "不可另外用 push 傳照片")
        return self.sent.pop()[1], calls

    @staticmethod
    def image_urls(msgs):
        return [m["originalContentUrl"] for m in msgs if m["type"] == "image"]


# ── 關鍵字不再觸發 ────────────────────────────────────────────────
class NoKeywordTriggerTests(_Base):
    def setUp(self):
        super().setUp()
        main._config = deep(OLD_CFG)

    def test_matching_code_removed(self):
        for name in ("find_text_rule", "find_images_in_text", "rule_image_urls", "normalize_rule",
                     "keyword_images_error", "MAX_IMAGES_PER_RULE"):
            self.assertFalse(hasattr(main, name), name)

    def test_customer_keyword_goes_to_ai(self):
        for text in ("營業時間", "請問營業時間？", "龍鳳廳", "年節菜單", "MENU", "menu 看一下"):
            msgs, calls = self.round(text, llm_reply="AI 的回答")
            self.assertEqual(calls, [text], "一律交給 AI")
            self.assertEqual(msgs, [{"type": "text", "text": "AI 的回答"}], text)
            rec = [r for r in main.load_history(UID) if r["role"] == "assistant"][-1]
            self.assertEqual(rec["source"], "llm")
            self.assertNotIn("photos", rec)

    def test_ai_reply_mentioning_keyword_sends_no_rule_photos(self):
        """原本的問題：AI 回覆提到「年節菜單」就多傳關鍵字規則的照片。"""
        msgs, _ = self.round("過年有什麼菜色", llm_reply="我們有年節菜單，也可以在龍鳳廳用餐，Menu 請洽櫃台")
        self.assertEqual(msgs, [{"type": "text", "text": "我們有年節菜單，也可以在龍鳳廳用餐，Menu 請洽櫃台"}])

    def test_ai_reply_with_marker_only_sends_marked_photo(self):
        msgs, _ = self.round("年節菜單", llm_reply="這是年節菜單 [[圖:p1]]，龍鳳廳也可以訂")
        self.assertEqual(msgs[0], {"type": "text", "text": "這是年節菜單 ，龍鳳廳也可以訂"})
        self.assertEqual(self.image_urls(msgs), [IMG[7]], "只有餐廳資料的照片，沒有關鍵字規則的照片")

    def test_webhook_keyword_not_answered_immediately(self):
        """webhook 收到關鍵字時不會直接回固定文字，照常進入緩衝等 AI。"""
        replies = []
        saved = main.reply_text, main.verify_signature
        main.reply_text = lambda token, text: replies.append(text)
        main.verify_signature = lambda body, sig: True
        try:
            body = {"events": [{"type": "message", "replyToken": "tok", "source": {"type": "user", "userId": UID},
                                "message": {"type": "text", "text": "營業時間"}}]}
            with mock.patch.object(main, "record_user_activity", lambda *a: None):
                r = self.call("post", "/webhook", content=json.dumps(body), headers={"X-Line-Signature": "x"})
        finally:
            main.reply_text, main.verify_signature = saved
            task = main._pending_tasks.pop(UID, None)
            if task:
                task.cancel()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(replies, [])
        self.assertEqual(self.sent, [])
        self.assertEqual(main._pending_messages.get(UID), ["營業時間"])


# ── 資料保留 ──────────────────────────────────────────────────────
class DataPreservedTests(_Base):
    def setUp(self):
        super().setUp()
        self.use_volume()
        self.write_cfg(OLD_CFG)
        os.makedirs(self.images_dir)
        for name in ("old-a.png", "old-b.jpg"):
            with open(os.path.join(self.images_dir, name), "wb") as f:
                f.write(PNG)
        self.init()

    def rules(self):
        return self.read_cfg()["keyword_replies"]

    def images(self):
        return {n: open(os.path.join(self.images_dir, n), "rb").read() for n in sorted(os.listdir(self.images_dir))}

    def test_startup_does_not_rewrite_or_convert(self):
        with open(self.cfg_path, "rb") as f:
            raw = f.read()
        self.init()
        with open(self.cfg_path, "rb") as f:
            self.assertEqual(f.read(), raw, "啟動時不改寫 volume 上的設定檔")
        self.assertEqual(self.versions(), [])
        self.assertEqual(main._config["keyword_replies"], RULES)
        self.assertNotIn("image_urls", main._config["keyword_replies"][0], "舊格式規則不轉換")

    def test_admin_get_config_still_returns_rules(self):
        """向後相容：登入後的 GET /admin/config 仍回傳伺服器保存的 keyword_replies（原樣、不轉換）。"""
        g = self.call("get", "/admin/config", headers=HDR).json()
        self.assertEqual(g["keyword_replies"], RULES)
        self.assertNotIn("image_urls", g["keyword_replies"][0], "舊格式規則不轉換")
        self.assertEqual(g["restaurant_info"], OLD_CFG["restaurant_info"])
        self.assertEqual(g["info_photos"], OLD_CFG["info_photos"])
        self.assertEqual(g["custom_field"], {"keep": True})
        self.assertEqual(main._config["keyword_replies"], RULES)

    def test_admin_get_config_requires_password(self):
        for hdr in ({}, {"X-Admin-Password": "wrong"}):
            r = self.call("get", "/admin/config", headers=hdr)
            self.assertEqual(r.status_code, 401, hdr)
            self.assertNotIn("keyword_replies", r.text, hdr)

    def test_admin_get_config_without_rules_on_server(self):
        self.write_cfg({"restaurant_info": "沒有關鍵字的設定"})
        self.init()
        self.assertNotIn("keyword_replies", self.call("get", "/admin/config", headers=HDR).json())

    def test_new_page_save_keeps_rules_exactly(self):
        g = self.call("get", "/admin/config", headers=HDR).json()
        self.assertEqual(self.save({**g, "restaurant_info": "改過的餐廳資料"}).json(), {"ok": True})
        cfg = self.read_cfg()
        self.assertEqual(cfg["keyword_replies"], RULES)
        self.assertEqual(cfg["restaurant_info"], "改過的餐廳資料")
        self.assertEqual(cfg["rich_menu_skip"], OLD_CFG["rich_menu_skip"])
        self.assertEqual(cfg["custom_field"], {"keep": True})
        self.assertEqual(main._config["keyword_replies"], RULES)
        self.assertEqual(self.backup(self.versions()[-1])["config"]["keyword_replies"], RULES, "備份也有")

    def test_stale_or_empty_rules_from_page_ignored(self):
        """舊版（快取）頁面送來的規則一律不採用，以伺服器目前保存的為準。"""
        for sent in ([], RULES[:1], [{"keywords": ["新"], "message_type": "text", "text": "新規則"}]):
            r = self.save({"restaurant_info": "x", "keyword_replies": sent}).json()
            self.assertEqual(r, {"ok": True}, sent)
            self.assertEqual(self.rules(), RULES, sent)

    def test_save_without_any_rules_on_server_adds_nothing(self):
        self.write_cfg({"restaurant_info": "沒有關鍵字的設定"})
        self.init()
        self.assertTrue(self.save({"restaurant_info": "x", "keyword_replies": RULES}).json()["ok"])
        self.assertNotIn("keyword_replies", self.read_cfg())

    def test_many_saves_and_rich_menu_changes_keep_rules(self):
        for i in range(3):
            self.assertTrue(self.save({"restaurant_info": f"第 {i} 版"}).json()["ok"])
        self.assertEqual(self.call("post", "/admin/rich-menu-skip", json={"text": "訂位"}, headers=HDR).status_code, 200)
        self.assertEqual(self.call("post", "/admin/rich-menu-skip/remove", json={"text": "菜單"}, headers=HDR).status_code, 200)
        self.assertEqual(self.rules(), RULES)
        for vid in self.versions():
            self.assertEqual(self.backup(vid)["config"]["keyword_replies"], RULES, vid)

    def test_reload_keeps_rules(self):
        self.save({"restaurant_info": "y"})
        self.assertTrue(self.call("post", "/admin/reload", headers=HDR).json()["ok"])
        self.assertEqual(main._config["keyword_replies"], RULES)

    def test_restore_backup_with_other_rules_keeps_current(self):
        other = [{"id": "old", "keywords": ["舊"], "message_type": "text", "text": "很久以前的規則"}]
        raw = self.write_backup("20261201T000000000000Z", {"restaurant_info": "十二月的版本", "keyword_replies": other})
        r = self.call("post", "/admin/versions/20261201T000000000000Z/restore", headers=HDR).json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["config"]["restaurant_info"], "十二月的版本")
        self.assertEqual(r["config"]["keyword_replies"], RULES, "回應帶著伺服器目前保存的資料")
        self.assertEqual(self.rules(), RULES, "還原不會讓目前保存的資料消失")
        with open(os.path.join(self.versions_dir, "20261201T000000000000Z.json"), "rb") as f:
            self.assertEqual(f.read(), raw, "備份檔本身不改")

    def test_restore_backup_without_rules_keeps_current(self):
        for vid, cfg in (("20261202T000000000000Z", {"restaurant_info": "沒有欄位"}),
                         ("20261203T000000000000Z", {"restaurant_info": "空清單", "keyword_replies": []})):
            self.write_backup(vid, cfg)
            self.assertTrue(self.call("post", f"/admin/versions/{vid}/restore", headers=HDR).json()["ok"])
            self.assertEqual(self.rules(), RULES, vid)
            self.assertEqual(self.read_cfg()["restaurant_info"], cfg["restaurant_info"])

    def test_restore_brings_back_rules_when_server_has_none(self):
        self.write_cfg({"restaurant_info": "目前沒有規則", "keyword_replies": []})
        self.init()
        self.write_backup("20261204T000000000000Z", OLD_CFG)
        self.assertTrue(self.call("post", "/admin/versions/20261204T000000000000Z/restore", headers=HDR).json()["ok"])
        self.assertEqual(self.rules(), RULES)
        self.assertEqual(self.read_cfg()["info_photos"], OLD_CFG["info_photos"])

    def test_restore_after_save_roundtrip_and_current_flag(self):
        self.assertTrue(self.save({"restaurant_info": "A"}).json()["ok"])
        self.assertTrue(self.save({"restaurant_info": "B"}).json()["ok"])
        vs = self.call("get", "/admin/versions", headers=HDR).json()
        self.assertEqual([v["current"] for v in vs], [True, False])
        r = self.call("post", f"/admin/versions/{vs[1]['id']}/restore", headers=HDR).json()
        self.assertTrue(r["ok"])
        self.assertEqual(self.read_cfg()["restaurant_info"], "A")
        self.assertEqual(self.rules(), RULES)
        self.assertTrue(self.call("get", "/admin/versions", headers=HDR).json()[0]["current"])

    def test_images_never_deleted(self):
        before = self.images()
        self.save({"restaurant_info": "x", "info_photos": []})
        self.write_backup("20261205T000000000000Z", {"restaurant_info": "y"})
        self.call("post", "/admin/versions/20261205T000000000000Z/restore", headers=HDR)
        self.assertEqual(self.images(), before)

    def test_no_volume_save_keeps_rules_in_memory(self):
        os.environ.pop("RAILWAY_VOLUME_MOUNT_PATH")
        main._config_path = None
        main._config = deep(OLD_CFG)
        r = self.save({"restaurant_info": "記憶體"}).json()
        self.assertFalse(r["ok"])
        self.assertEqual(main._config["keyword_replies"], RULES)

    def test_repo_config_untouched(self):
        digest = hashlib.sha256(base.LOCAL_CONFIG.read_bytes()).hexdigest()
        self.save({"restaurant_info": "z"})
        self.write_backup("20261206T000000000000Z", OLD_CFG)
        self.call("post", "/admin/versions/20261206T000000000000Z/restore", headers=HDR)
        self.assertEqual(hashlib.sha256(base.LOCAL_CONFIG.read_bytes()).hexdigest(), digest)
        self.assertIn("keyword_replies", json.loads(base.LOCAL_CONFIG.read_text(encoding="utf-8")))


# ── 餐廳資料照片照常傳送、照片照常上傳 ─────────────────────────────
class InfoPhotosStillWorkTests(_Base):
    def setUp(self):
        super().setUp()
        main._config = deep(OLD_CFG)
        main._config["info_photos"] = [{"title": "年節", "nth": 0, "photos": [
            {"url": IMG[i], "caption": f"年節照片{i}"} for i in range(6)]}]

    def test_marked_photos_sent_max_four(self):
        msgs, _ = self.round("年節", llm_reply="請參考 " + "".join(f"[[圖:p{i}]]" for i in range(1, 7)))
        self.assertEqual(len(msgs), 5)
        self.assertEqual(msgs[0], {"type": "text", "text": "請參考"})
        self.assertEqual(self.image_urls(msgs), IMG[:4])

    def test_duplicate_marker_sent_once(self):
        msgs, _ = self.round("年節", llm_reply="[[圖:p2]]看這張[[圖:p2]][[圖:p1]]")
        self.assertEqual(self.image_urls(msgs), [IMG[1], IMG[0]])

    def test_build_reply_messages_limit(self):
        msgs = main.build_reply_messages("文字", IMG[:8])
        self.assertEqual(len(msgs), 5)
        self.assertEqual(msgs[0]["type"], "text")
        self.assertEqual(main.merge_reply_images(IMG[:8]), IMG[:4])


class UploadStillWorksTests(_Base):
    def setUp(self):
        super().setUp()
        self.use_volume()
        self.write_cfg(OLD_CFG)
        self.init()

    def test_upload_then_use_in_info_section(self):
        r = self.upload("年節.png", PNG).json()
        self.assertTrue(r["ok"])
        self.assertTrue(r["url"].startswith("https://"))
        self.assertEqual(self.call("get", "/images/" + r["url"].rsplit("/", 1)[1]).status_code, 200)
        g = self.call("get", "/admin/config", headers=HDR).json()
        photos = [{"title": "年節", "nth": 0, "photos": [{"url": r["url"], "caption": "年節菜單"}]}]
        self.assertTrue(self.save({**g, "info_photos": photos}).json()["ok"])
        self.assertEqual(main.info_photo_catalog()[0]["url"], r["url"])
        self.assertEqual(self.read_cfg()["keyword_replies"], RULES)

    def test_multiple_uploads_never_overwrite(self):
        names = set()
        for _ in range(5):
            r = self.upload("same name.png", PNG).json()
            self.assertTrue(r["ok"])
            names.add(r["url"].rsplit("/", 1)[1])
        self.assertEqual(len(names), 5)
        self.assertEqual(sorted(os.listdir(self.images_dir)), sorted(names))

    def test_upload_name_collision_keeps_existing_file(self):
        os.makedirs(self.images_dir, exist_ok=True)
        existing = os.path.join(self.images_dir, "menu-aaaaaaaa.png")
        with open(existing, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nORIGINAL")
        hexes = iter(["aaaaaaaa" + "0" * 24, "bbbbbbbb" + "0" * 24])
        with mock.patch.object(main.uuid, "uuid4", side_effect=lambda: mock.Mock(hex=next(hexes))):
            r = self.upload("menu.png", PNG).json()
        self.assertTrue(r["url"].endswith("/images/menu-bbbbbbbb.png"))
        with open(existing, "rb") as f:
            self.assertEqual(f.read(), b"\x89PNG\r\n\x1a\nORIGINAL")
        self.assertEqual(sorted(os.listdir(self.images_dir)), ["menu-aaaaaaaa.png", "menu-bbbbbbbb.png"])


# ── 後台頁面 ──────────────────────────────────────────────────────
TAB_NAMES = ["info", "humans", "muted", "memory", "richmenu", "versions"]


class AdminPageTests(_Base):
    def setUp(self):
        super().setUp()
        self.page = self.call("get", "/admin").text
        self.css = re.search(r"<style>(.*?)</style>", self.page, re.S).group(1)
        self.script = re.search(r"<script>(.*?)</script>", self.page, re.S).group(1)

    def rule(self, selector):
        m = re.search(r"(?m)^" + re.escape(selector) + r" \{([^}]*)\}", self.css)
        self.assertIsNotNone(m, selector)
        return m.group(1)

    def test_keyword_tab_and_ui_removed(self):
        # 只有「版本記錄」裡的更新紀錄會提到關鍵字回覆（說明已移除）
        ui = self.page.replace(self.page.split('id="changelogList">')[1].split('<div class="section-header"')[0], "")
        self.assertNotIn("關鍵字", ui)
        self.assertNotIn("tab-keywords", self.page)
        self.assertNotIn("switchTab('keywords')", self.page)
        for gone in ('id="modalOverlay"', 'id="ruleList"', 'id="fKeywords"', 'id="fImageFile"',
                     "function renderRules", "function saveRules", "function moveRule", "function saveRule",
                     "function deleteRule", "function openModal", "function handleUpload", "function addImageUrl",
                     "function reloadKeywords", "renderRules(", "keyword_replies", "ruleImages"):
            self.assertNotIn(gone, self.page, gone)

    def test_tabs_match_names_and_info_is_default(self):
        tabs = re.findall(r"<div class=\"(tab(?: active)?)\" onclick=\"switchTab\('(\w+)'\)\">", self.page)
        self.assertEqual([t[1] for t in tabs], TAB_NAMES)
        self.assertEqual([t[1] for t in tabs if t[0] == "tab active"], ["info"])
        self.assertIn("const names = " + json.dumps(TAB_NAMES).replace('", "', "','").replace('"', "'") + ";",
                      self.script)
        self.assertIn('<div id="tab-info" class="container">', self.page)   # 沒有 hidden
        for name in TAB_NAMES[1:]:
            self.assertIn(f'<div id="tab-{name}" class="container hidden">', self.page)

    def test_info_upload_ui_kept(self):
        tab = self.page.split('id="tab-info"')[1].split('id="tab-humans"')[0]
        self.assertIn("saveInfo()", tab)
        for needle in ("function handleInfoUpload", "fetch('/admin/upload'", "ph-file", "addInfoPhotoUrl",
                       "moveInfoPhoto", "removeInfoPhoto", "MAX_SECTION_PHOTOS", "configSaving"):
            self.assertIn(needle, self.script, needle)
        # 與關鍵字共用過的樣式仍在（餐廳資料照片用到）
        for cls in (".img-list", ".img-item", ".img-item img", ".img-item .img-no", ".move-btns", ".move-btn",
                    ".upload-status", ".tag", ".unsaved-note"):
            self.rule(cls)

    def test_sticky_topbar(self):
        topbar = self.rule(".topbar")
        self.assertIn("position: sticky", topbar)
        self.assertIn("top: 0", topbar)
        self.assertRegex(topbar, r"background: #[0-9a-f]{3,6}")
        z = int(re.search(r"z-index: (\d+)", topbar).group(1))
        self.assertLess(z, int(re.search(r"z-index: (\d+)", self.rule(".overlay")).group(1)), "對話框要在分頁列上方")
        self.assertLess(z, int(re.search(r"z-index: (\d+)", self.rule(".toast")).group(1)))
        self.assertNotIn("sticky", self.rule("header"), "只固定外層，避免兩層 sticky 互相疊住")
        self.assertRegex(self.rule("header"), r"background: #")
        self.assertRegex(self.rule(".tabs"), r"background: #")
        # 頁首與分頁列都在固定的外層裡，且外層是 appWrap 的第一個元素
        app = self.page.split('<div id="appWrap" class="hidden">')[1]
        self.assertTrue(app.lstrip().startswith('<div class="topbar" id="topbar">'))
        bar = app.split('<div id="tab-info"')[0]
        self.assertIn("<header>", bar)
        self.assertIn('<div class="tabs">', bar)
        self.assertEqual(bar.count("<div"), bar.count("</div>"), "topbar 在第一個分頁內容之前結束")
        # 手機寬度：分頁可以橫向捲動
        mobile = self.css.split("@media (max-width: 600px)")[1]
        self.assertIn("overflow-x: auto", mobile.split(".tabs {")[1].split("}")[0])


class AdminJsTests(adm.AdminJsBase):
    SETUP = """
const tabs = ['info','humans','muted','memory','richmenu','versions'].map(() => {
  const s = new Set();
  return { classList: { toggle: (c, f) => { f ? s.add(c) : s.delete(c); }, contains: c => s.has(c) } };
});
document.querySelectorAll = sel => sel === '.tab' ? tabs : [];
const state = () => ({ active: tabs.map(t => t.classList.contains('active')),
  hidden: ['info','humans','muted','memory','richmenu','versions'].map(n => els['tab-' + n].classList.contains('hidden')) });
loadHumans = loadMuted = loadMutedCandidates = loadMemory = loadRichMenuSkip = loadVersions = () => {};
const flush = () => new Promise(r => setTimeout(r, 0));
"""

    def test_switch_tab_index_matches_names(self):
        out = self.run_js(self.SETUP + """
            const res = {};
            for (const n of ['info','humans','muted','memory','richmenu','versions']) { switchTab(n); res[n] = state(); }
            return res;""")
        for i, name in enumerate(TAB_NAMES):
            expect = [j == i for j in range(len(TAB_NAMES))]
            self.assertEqual(out[name]["active"], expect, name)
            self.assertEqual(out[name]["hidden"], [not x for x in expect], name)

    def test_login_shows_info_even_after_other_tab(self):
        out = self.run_js(self.SETUP + """
            let rendered = null;
            renderInfoSections = t => { rendered = t; };
            fetch = () => Promise.resolve({ ok: true, json: () => Promise.resolve({ restaurant_info: 'SERVER' }) });
            switchTab('versions');
            doLogout();
            els.pwInput.value = 'pw';
            doLogin();
            await flush(); await flush();
            return { s: state(), rendered, app: els.appWrap.classList.contains('hidden') };""")
        self.assertEqual(out["s"]["active"], [True] + [False] * 5)
        self.assertEqual(out["s"]["hidden"], [False] + [True] * 5)
        self.assertEqual(out["rendered"], "SERVER")
        self.assertFalse(out["app"])

    def test_info_save_does_not_send_rules(self):
        out = self.run_js(self.SETUP + """
            config = { restaurant_info: 'OLD', info_photos: [], custom_field: 1 };
            collectInfoText = () => 'NEW';
            collectInfoPhotos = () => [];
            renderInfoSections = () => {};
            const posts = [];
            api = (p, m, b) => { if (m === 'POST') posts.push(JSON.parse(JSON.stringify(b))); return Promise.resolve({ ok: true }); };
            saveInfo();
            await flush(); await flush();
            return { posts, saving: configSaving };""")
        self.assertEqual(out["posts"], [{"restaurant_info": "NEW", "info_photos": [], "custom_field": 1}])
        self.assertFalse(out["saving"])


if __name__ == "__main__":
    unittest.main()
