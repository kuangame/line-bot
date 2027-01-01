"""v1.11.0：關鍵字規則可以放多張照片（image_urls，最多 5 張）與規則排序的測試。

沿用 test_llm 的 mock 環境：LLM、GitHub、LINE 全部是假的；回覆用 spy 接住，不會送出任何 LINE 訊息。
每個測試用自己的暫存目錄當 volume，不動 repo 的 config.json。
"""
import asyncio
import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

try:
    import test_llm as base
    import test_config_storage as cs
except ImportError:
    from tests import test_llm as base
    from tests import test_config_storage as cs

main = base.main
HDR = cs.HDR
PNG = cs.PNG
UID = "Utest-multi-images-user"

IMG = [f"https://example.test/images/p{i}.jpg" for i in range(10)]
RULE_12880 = {"id": "a", "keywords": ["12880", "喜宴菜單"], "message_type": "image", "text": "",
              "image_urls": [IMG[0], IMG[1], IMG[2]]}
RULE_14880 = {"id": "b", "keywords": ["14880", "喜宴菜單"], "message_type": "image", "text": "",
              "image_urls": [IMG[2], IMG[3], IMG[4]]}   # IMG[2] 與 12880 重複
OLD_CFG = {   # v1.10.1 的舊格式：單一 image_url，外加其他欄位
    "restaurant_info": "你是象象\n##場地\n- 包廂",
    "keyword_replies": [
        {"id": "1", "keywords": ["龍鳳廳"], "message_type": "image", "text": "", "image_url": IMG[5], "note": "保留"},
        {"id": "2", "keywords": ["營業時間"], "message_type": "text", "text": "11:00-21:00", "image_url": ""},
    ],
    "rich_menu_skip": [{"text": "菜單", "note": ""}],
    "custom_field": {"keep": True},
}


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
        self.vol = tempfile.mkdtemp(prefix="linebot-multi-images-")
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

    def round(self, text: str, llm_reply: str = "AI 回覆"):
        """跑一次完整的緩衝回覆流程，回傳送出的 LINE 訊息清單。"""
        main.BUFFER_SECONDS = 0
        main.ask_llm = lambda msg, history=None, summary="": llm_reply
        main._pending_messages[UID] = [text]
        main._pending_tokens[UID] = "tok"
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(main.process_buffered(UID))
        self.assertEqual(len(self.sent), 1, "每次只能有一次回覆")
        self.assertEqual(self.pushed, [], "不可另外用 push 傳照片")
        return self.sent.pop()[1]


# ── 舊資料轉換 ────────────────────────────────────────────────────
class ConversionTests(_Base):
    def test_old_single_image_url_becomes_list(self):
        self.assertEqual(main.rule_image_urls({"image_url": IMG[0]}), [IMG[0]])
        self.assertEqual(main.rule_image_urls({"image_url": ""}), [])
        self.assertEqual(main.rule_image_urls({}), [])
        self.assertEqual(main.rule_image_urls({"image_url": f"  {IMG[0]} "}), [IMG[0]])

    def test_empty_image_urls_does_not_revive_old_image_url(self):
        rule = {"image_urls": [], "image_url": IMG[0]}
        self.assertEqual(main.rule_image_urls(rule), [])
        self.assertEqual(main.normalize_rule(rule), {"image_urls": [], "image_url": ""})
        main._config = {"restaurant_info": "", "keyword_replies": [{"keywords": ["菜單"], **rule}]}
        self.assertEqual(main.find_images_in_text("菜單"), [])

    def test_image_urls_cleaned_in_order(self):
        rule = {"image_urls": [IMG[2], " ", IMG[0], IMG[2], None, IMG[1]]}
        self.assertEqual(main.rule_image_urls(rule), [IMG[2], IMG[0], IMG[1]])

    def test_normalize_keeps_every_other_field(self):
        out = main.normalize_config(OLD_CFG)
        self.assertEqual(out["restaurant_info"], OLD_CFG["restaurant_info"])
        self.assertEqual(out["rich_menu_skip"], OLD_CFG["rich_menu_skip"])
        self.assertEqual(out["custom_field"], OLD_CFG["custom_field"])
        r1, r2 = out["keyword_replies"]
        self.assertEqual(r1, {**OLD_CFG["keyword_replies"][0], "image_urls": [IMG[5]], "image_url": IMG[5]})
        self.assertEqual(r2, {**OLD_CFG["keyword_replies"][1], "image_urls": [], "image_url": ""})
        self.assertEqual(OLD_CFG["keyword_replies"][0].get("image_urls"), None, "不可改到原本的 dict")
        self.assertEqual(main.normalize_config(out), out)   # 重複轉換結果不變
        odd = {"restaurant_info": "", "keyword_replies": ["not-a-rule", {"keywords": ["x"]}]}
        self.assertEqual(main.normalize_config(odd)["keyword_replies"],
                         ["not-a-rule", {"keywords": ["x"], "image_urls": []}])

    def test_startup_with_old_volume_file_does_not_rewrite_it(self):
        self.use_volume()
        self.write_cfg(OLD_CFG)
        with open(self.cfg_path, "rb") as f:
            raw = f.read()
        self.init()
        with open(self.cfg_path, "rb") as f:
            self.assertEqual(f.read(), raw, "啟動時不改寫 volume 上的設定檔")
        self.assertEqual(self.versions(), [])
        self.assertEqual(main.find_images_in_text("龍鳳廳很漂亮"), [IMG[5]])
        g = self.call("get", "/admin/config", headers=HDR).json()
        self.assertEqual(g, main.normalize_config(OLD_CFG))
        self.assertEqual(g["keyword_replies"][0]["image_urls"], [IMG[5]])

    def test_old_admin_sending_only_image_url(self):
        self.use_volume()
        self.write_cfg(OLD_CFG)
        self.init()
        cfg = json.loads(json.dumps(OLD_CFG))
        cfg["keyword_replies"][0] = {"id": "9", "keywords": ["龍鳳廳"], "message_type": "image",
                                     "text": "", "image_url": IMG[6]}
        self.assertEqual(self.save(cfg).json(), {"ok": True})
        saved = self.read_cfg()
        self.assertEqual(saved["keyword_replies"][0]["image_urls"], [IMG[6]])
        self.assertEqual(saved["keyword_replies"][0]["image_url"], IMG[6])
        self.assertEqual(saved["custom_field"], {"keep": True})
        self.assertEqual(saved["rich_menu_skip"], OLD_CFG["rich_menu_skip"])
        self.assertEqual(saved["restaurant_info"], OLD_CFG["restaurant_info"])

    def test_deleted_photos_stay_deleted_after_save(self):
        self.use_volume()
        self.write_cfg(OLD_CFG)
        self.init()
        cfg = main.normalize_config(OLD_CFG)
        cfg["keyword_replies"][0] = {**cfg["keyword_replies"][0], "image_urls": []}   # image_url 還是舊的
        self.assertTrue(self.save(cfg).json()["ok"])
        rule = self.read_cfg()["keyword_replies"][0]
        self.assertEqual((rule["image_urls"], rule["image_url"]), ([], ""))
        self.assertEqual(main.find_images_in_text("龍鳳廳"), [])
        self.init()   # 重新啟動後也不會復活
        self.assertEqual(main.find_images_in_text("龍鳳廳"), [])

    def test_restore_old_backup_converts_to_list(self):
        self.use_volume()
        self.write_cfg(OLD_CFG)
        self.init()
        os.makedirs(self.versions_dir)
        old_backup = os.path.join(self.versions_dir, "20261231T000000000000Z.json")
        with open(old_backup, "w", encoding="utf-8") as f:
            json.dump({"saved_at": "2026-12-31T00:00:00Z", "message": "舊版", "config": OLD_CFG}, f, ensure_ascii=False)
        with open(old_backup, "rb") as f:
            backup_bytes = f.read()
        listed = self.call("get", "/admin/versions", headers=HDR).json()
        self.assertTrue(listed[0]["current"], "舊格式的備份與目前設定內容相同，仍標示為目前版本")
        self.assertTrue(self.save({**main.normalize_config(OLD_CFG), "restaurant_info": "改過"}).json()["ok"])
        r = self.call("post", "/admin/versions/20261231T000000000000Z/restore", headers=HDR).json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["config"], main.normalize_config(OLD_CFG))
        self.assertEqual(self.read_cfg(), main.normalize_config(OLD_CFG))
        with open(old_backup, "rb") as f:
            self.assertEqual(f.read(), backup_bytes, "備份檔本身不改")
        self.assertEqual(len(self.versions()), 3)   # 舊備份 + 儲存 + 還原


# ── 多張照片、5 張上限、合併去重 ─────────────────────────────────
class MatchAndReplyTests(_Base):
    def setUp(self):
        super().setUp()
        main._config = {"restaurant_info": "你是象象", "keyword_replies": [
            {"keywords": ["停車場"], "message_type": "image", "text": "", "image_urls": [IMG[7], IMG[8]]},
            RULE_12880, RULE_14880,
            {"keywords": ["看菜單"], "message_type": "both", "text": "歡迎看菜單", "image_url": IMG[9]},
        ]}

    def test_all_photos_of_a_rule_in_order(self):
        self.assertEqual(main.find_images_in_text("停車場在後面"), [IMG[7], IMG[8]])
        msgs = self.round("請問停車", llm_reply="停車場在餐廳後面")
        self.assertEqual(msgs, [{"type": "text", "text": "停車場在餐廳後面"},
                                {"type": "image", "originalContentUrl": IMG[7], "previewImageUrl": IMG[7]},
                                {"type": "image", "originalContentUrl": IMG[8], "previewImageUrl": IMG[8]}])

    def test_multiple_rules_merged_deduped_and_capped(self):
        self.assertEqual(main.find_images_in_text("喜宴菜單", limit=10), [IMG[0], IMG[1], IMG[2], IMG[3], IMG[4]])
        self.assertEqual(main.find_images_in_text("喜宴菜單"), [IMG[0], IMG[1], IMG[2], IMG[3]])
        msgs = self.round("想看喜宴", llm_reply="這是喜宴菜單，請參考")
        self.assertEqual(len(msgs), 5)
        self.assertEqual(msgs[0], {"type": "text", "text": "這是喜宴菜單，請參考"})   # AI 文字不會被丟掉
        self.assertEqual([m["originalContentUrl"] for m in msgs[1:]], [IMG[0], IMG[1], IMG[2], IMG[3]])

    def test_merge_follows_rule_order(self):
        rules = main._config["keyword_replies"]
        rules[1], rules[2] = rules[2], rules[1]   # 14880 排到 12880 前面
        self.assertEqual(main.find_images_in_text("喜宴菜單"), [IMG[2], IMG[3], IMG[4], IMG[0]])

    def test_keyword_text_rule_with_photos(self):
        msgs = self.round("我想看菜單")
        self.assertEqual(msgs[0], {"type": "text", "text": "歡迎看菜單"})
        self.assertEqual([m["originalContentUrl"] for m in msgs[1:]], [IMG[9]])

    def test_no_match_only_text(self):
        self.assertEqual(self.round("你好", llm_reply="您好！"), [{"type": "text", "text": "您好！"}])

    def test_handoff_text_kept_with_photos(self):
        main.ADMIN_USER_IDS, saved = [], main.ADMIN_USER_IDS
        try:
            msgs = self.round("停車", llm_reply="停車場的問題我幫您轉交給專人")
        finally:
            main.ADMIN_USER_IDS = saved
        self.assertEqual(msgs[0]["text"], "停車場的問題我幫您轉交給專人")
        self.assertEqual(len(msgs), 3)

    def test_build_reply_messages_limit(self):
        msgs = main.build_reply_messages("文字", IMG[:8])
        self.assertEqual(len(msgs), 5)
        self.assertEqual(msgs[0]["type"], "text")
        msgs = main.build_reply_messages("", IMG[:8])
        self.assertEqual([m["originalContentUrl"] for m in msgs], IMG[:5])


class AdminImagesApiTests(_Base):
    def setUp(self):
        super().setUp()
        self.use_volume()
        self.write_cfg(OLD_CFG)
        self.init()

    def test_save_five_photos_in_order(self):
        cfg = main.normalize_config(OLD_CFG)
        cfg["keyword_replies"][0]["image_urls"] = [IMG[4], IMG[3], IMG[2], IMG[1], IMG[0]]
        self.assertEqual(self.save(cfg).json(), {"ok": True})
        rule = self.read_cfg()["keyword_replies"][0]
        self.assertEqual(rule["image_urls"], [IMG[4], IMG[3], IMG[2], IMG[1], IMG[0]])
        self.assertEqual(rule["image_url"], IMG[4])
        self.assertEqual(rule["note"], "保留")

    def test_more_than_five_rejected(self):
        before = self.read_cfg()
        n_versions = len(self.versions())
        cfg = main.normalize_config(OLD_CFG)
        cfg["keyword_replies"][0]["image_urls"] = IMG[:6]
        r = self.save(cfg)
        self.assertEqual(r.status_code, 400)
        self.assertIn("5 張", r.json()["error"])
        self.assertEqual(self.read_cfg(), before)
        self.assertEqual(len(self.versions()), n_versions)
        self.assertEqual(main._config, OLD_CFG)

    def test_bad_image_urls_rejected(self):
        for bad in ("https://x", [1, 2], {"a": 1}):
            cfg = main.normalize_config(OLD_CFG)
            cfg["keyword_replies"][0]["image_urls"] = bad
            self.assertEqual(self.save(cfg).status_code, 400, bad)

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
        self.assertEqual(sorted(n for n in os.listdir(self.images_dir)), ["menu-aaaaaaaa.png", "menu-bbbbbbbb.png"])

    def test_keyword_order_saved_and_used(self):
        cfg = main.normalize_config(OLD_CFG)
        cfg["keyword_replies"] = [RULE_12880, RULE_14880]
        self.assertTrue(self.save(cfg).json()["ok"])
        cfg["keyword_replies"] = [RULE_14880, RULE_12880]
        n = len(self.versions())
        self.assertTrue(self.save(cfg).json()["ok"])
        self.assertEqual([r["id"] for r in self.read_cfg()["keyword_replies"]], ["b", "a"])
        self.assertEqual(len(self.versions()), n + 1, "排序也走一般儲存，會留備份")
        self.assertEqual(main.find_images_in_text("喜宴菜單"), [IMG[2], IMG[3], IMG[4], IMG[0]])
        self.assertEqual(self.read_cfg()["restaurant_info"], OLD_CFG["restaurant_info"])


class AdminPageTests(_Base):
    def test_page_explains_limits(self):
        page = self.call("get", "/admin").text
        self.assertIn('id="fImageFile" accept="image/*" multiple', page)
        self.assertIn("一條規則最多放 5 張照片", page)
        self.assertIn("一次最多收到 4 張照片", page)
        self.assertIn("一次最多傳 4 張照片", page)
        self.assertIn("加入網址", page)
        self.assertIn("moveRule(", page)
        self.assertIn("moveImage(", page)
        self.assertIn("removeImage(", page)
        self.assertIn("moveInfoSection(", page)


if __name__ == "__main__":
    unittest.main()
