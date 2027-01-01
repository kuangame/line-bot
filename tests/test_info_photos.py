"""v1.12.0：「餐廳資料」段落照片的測試。

照片只傳給客人，模型只看到文字清單（編號、段落、說明），不會收到圖片或網址。
沿用 test_llm 的 mock 環境：Claude 連本機假伺服器、MiniMax / GitHub / LINE 都是假的，回覆用 spy 接住，
不會送出任何 LINE 訊息；每個測試用自己的暫存目錄當 volume，不動 repo 的 config.json。
"""
import asyncio
import contextlib
import io
import json
import os
import subprocess
import unittest

try:
    import test_llm as base
    import test_multi_images as mi
    import test_admin_sorting as adm
except ImportError:
    from tests import test_llm as base
    from tests import test_multi_images as mi
    from tests import test_admin_sorting as adm

main = base.main
ANTH = base.ANTH
HDR = mi.HDR
UID = mi.UID

U = [f"https://example.test/images/room{i}.jpg" for i in range(12)]
INFO = "你是象象\n\n## 基本資料\n- 地址\n\n##場地\n- 包廂\n### 小標題\n\n## 場地\n- 第二個同名段落\n\n## 回覆規則\n1. 問\n"
PHOTOS = [
    {"persona": True, "photos": [{"url": U[0], "caption": "象象人偶"}]},
    {"title": "場地", "nth": 0, "photos": [{"url": U[1], "caption": "大象廳照片"}, {"url": U[2], "caption": "小象廳照片"}]},
    {"title": "場地", "nth": 1, "photos": [{"url": U[3], "caption": "龍鳳廳照片"}]},
]
CFG = {"restaurant_info": INFO, "keyword_replies": [], "info_photos": PHOTOS}


def catalog_urls():
    return {p["id"]: p["url"] for p in main.info_photo_catalog()}


class _Base(mi._Base):
    def setUp(self):
        super().setUp()
        self._saved_admins = main.ADMIN_USER_IDS
        main.ADMIN_USER_IDS = []

    def tearDown(self):
        main.ADMIN_USER_IDS = self._saved_admins
        super().tearDown()

    def chat(self, text: str):
        """用真正的 ask_llm（Claude 假伺服器 / MiniMax 假回應）跑一次緩衝回覆，回傳送出的 LINE 訊息。"""
        main.BUFFER_SECONDS = 0
        main.ask_llm = self._saved_fn["ask_llm"]
        main._pending_messages[UID] = [text]
        main._pending_tokens[UID] = "tok"
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(main.process_buffered(UID))
        self.assertEqual(len(self.sent), 1, "每次只能有一次回覆")
        self.assertEqual(self.pushed, [], "不可另外用 push 傳照片")
        return self.sent.pop()[1]

    def claude_says(self, text: str):
        ANTH["script"].append("text:" + text)

    def minimax_says(self, text: str):
        ANTH["script"].append("401")   # Claude 失敗 → MiniMax
        self.net.minimax = base.FakeResp(200, {"choices": [{"message": {"content": text}}]})

    def chat_bodies(self):
        return [r["body"] for r in ANTH["requests"] if r["body"].get("system") != main.SUMMARY_SYSTEM_PROMPT]

    def assistant_records(self):
        return [r for r in main.load_history(UID) if r["role"] == "assistant"]

    @staticmethod
    def image_urls(msgs):
        return [m["originalContentUrl"] for m in msgs if m["type"] == "image"]


# ── 段落對應 ───────────────────────────────────────────────────────
class SectionMappingTests(_Base):
    def test_section_keys_match_admin_parser(self):
        self.assertEqual(main.info_section_keys(INFO),
                         [(None, 0), ("基本資料", 0), ("場地", 0), ("場地", 1), ("回覆規則", 0)])
        self.assertEqual(main.info_section_keys("## 開頭\n內容"), [("開頭", 0)])   # 沒有人設段落
        self.assertEqual(main.info_section_keys(""), [(None, 0)])
        self.assertEqual(main.info_section_keys("人設\n###不是段落\n##\n## 真的"), [(None, 0), ("真的", 0)])

    def test_catalog_order_ids_and_duplicate_titles(self):
        main._config = CFG
        cat = main.info_photo_catalog()
        self.assertEqual([(p["id"], p["section"], p["caption"], p["url"]) for p in cat], [
            ("p1", "人設與指示", "象象人偶", U[0]),
            ("p2", "場地", "大象廳照片", U[1]),
            ("p3", "場地", "小象廳照片", U[2]),
            ("p4", "場地", "龍鳳廳照片", U[3]),
        ])

    def test_catalog_follows_text_order_not_entry_order(self):
        text = "你是象象\n## 場地\n- 第二個\n## 基本資料\n##場地\n- 第一個"
        main._config = {"restaurant_info": text, "keyword_replies": [],
                        "info_photos": list(reversed(PHOTOS))}
        self.assertEqual([p["caption"] for p in main.info_photo_catalog()],
                         ["象象人偶", "大象廳照片", "小象廳照片", "龍鳳廳照片"])

    def test_unmatched_entries_ignored(self):
        main._config = {"restaurant_info": "## 基本資料\n- 地址", "keyword_replies": [], "info_photos": PHOTOS}
        self.assertEqual(main.info_photo_catalog(), [])   # 沒有人設段落、也沒有「場地」
        self.assertEqual(main.photo_catalog_prompt(), "")

    def test_catalog_prompt_is_mechanical_only(self):
        """v1.12.1：提示只說明照片可以傳、標記語法和張數上限，不規定什麼時候附照片。"""
        main._config = CFG
        self.assertEqual(main.photo_catalog_prompt(), (
            "【可以傳給客人的照片】\n"
            "下面這些照片可以傳給客人。"
            "要附照片時，在回覆裡放 [[圖:編號]]，例如 [[圖:p1]]；系統會移除標記，在文字後面傳送照片。"
            "每次回覆最多傳 4 張照片。\n"
            "- p1｜人設與指示｜象象人偶\n"
            "- p2｜場地｜大象廳照片\n"
            "- p3｜場地｜小象廳照片\n"
            "- p4｜場地｜龍鳳廳照片"))
        prompt = main.photo_catalog_prompt()
        for phrase in ("節制", "大多數", "不需要照片", "想看", "明顯有幫助", "才在回覆"):
            self.assertNotIn(phrase, prompt)

    def test_normalize_drops_bad_items(self):
        raw = [
            "x", {"title": "", "photos": [{"url": U[0], "caption": "a"}]},
            {"title": "場地", "nth": -1, "photos": [{"url": U[0], "caption": "a"}]},
            {"title": "場地", "nth": True, "photos": [{"url": U[0], "caption": "a"}]},
            {"title": " 場地 ", "photos": [{"url": "http://x/a.jpg", "caption": "a"}, {"url": U[4], "caption": ""},
                                          {"url": f" {U[5]} ", "caption": " 大象廳\n照片 [[圖:p9]]"}, "bad"]},
            {"title": "空的", "photos": []},
        ]
        self.assertEqual(main.normalize_info_photos(raw),
                         [{"title": "場地", "nth": 0, "photos": [{"url": U[5], "caption": "大象廳 照片"}]}])
        self.assertEqual(main.normalize_info_photos(None), [])


# ── 模型只收到文字 ─────────────────────────────────────────────────
class ModelRequestTests(_Base):
    def test_claude_request_has_text_only_and_cacheable_catalog(self):
        main._config = CFG
        self.claude_says("您好")
        self.chat("想看包廂")
        body = self.chat_bodies()[-1]
        raw = json.dumps(body, ensure_ascii=False)
        for u in U[:4]:
            self.assertNotIn(u, raw, "模型不可收到照片網址")
        self.assertNotIn('"image"', raw)
        self.assertNotIn("base64", raw)
        for m in body["messages"]:
            self.assertIsInstance(m["content"], str, "messages 只有純文字")
        system = body["system"]
        self.assertEqual(system[0]["cache_control"], {"type": "ephemeral"})
        self.assertTrue(system[0]["text"].startswith(INFO))
        self.assertIn("- p2｜場地｜大象廳照片", system[0]["text"])
        self.assertIn("[[圖:編號]]", system[0]["text"])
        self.assertEqual(len(system), 1, "沒有摘要時不多加區塊")

    def test_stable_block_identical_across_requests_summary_after_it(self):
        main._config = CFG
        self.claude_says("好")
        self.assertEqual(main.ask_llm("你好", [], summary="客人想訂大象廳"), "好")
        self.claude_says("好")
        main.ask_llm("再問一次", [{"role": "user", "content": "你好", "timestamp": 1.0},
                                  {"role": "assistant", "content": "好", "timestamp": 2.0}], summary="另一段摘要")
        a, b = self.chat_bodies()[-2:]
        self.assertEqual(a["system"][0], b["system"][0], "照片清單與餐廳資料要完全相同才能被快取")
        self.assertEqual(a["system"][1], {"type": "text", "text": main.SUMMARY_PROMPT_HEADER + "客人想訂大象廳"})
        self.assertNotIn("cache_control", a["system"][1])
        self.assertNotIn("客人想訂大象廳", a["system"][0]["text"])

    def test_minimax_gets_same_system_text(self):
        main._config = CFG
        self.minimax_says("好的")
        with contextlib.redirect_stdout(io.StringIO()):
            main.ask_llm("想看包廂", [], summary="摘要")
        claude = main.system_text(self.chat_bodies()[-1]["system"])
        mm = [p for p in self.net.posts if "minimax" in p["url"]][-1]["json"]["messages"]
        self.assertEqual(mm[0], {"role": "system", "content": claude})
        self.assertIn("p4｜場地｜龍鳳廳照片", claude)
        self.assertNotIn(U[3], json.dumps(mm, ensure_ascii=False))

    def test_legacy_config_without_photos_unchanged_prompt(self):
        main._config = {"restaurant_info": "你是象象", "keyword_replies": []}
        self.claude_says("您好")
        self.chat("你好")
        system = self.chat_bodies()[-1]["system"]
        self.assertEqual(system, [{"type": "text", "text": "你是象象", "cache_control": {"type": "ephemeral"}}])
        self.assertEqual(main.build_system_prompt("你是象象"), "你是象象")
        self.assertNotIn("照片", main.system_text(system))

    def test_history_photo_metadata_not_sent_to_model(self):
        main._config = CFG
        self.claude_says("大象廳如下 [[圖:p2]]")
        self.chat("想看大象廳")
        self.claude_says("好的")
        self.chat("謝謝")
        body = self.chat_bodies()[-1]
        self.assertEqual(body["messages"][1], {"role": "assistant", "content": "大象廳如下"})
        self.assertNotIn(U[1], json.dumps(body["messages"], ensure_ascii=False))


# ── 組合回覆 ───────────────────────────────────────────────────────
class ReplyTests(_Base):
    def setUp(self):
        super().setUp()
        main._config = json.loads(json.dumps(CFG))

    def test_claude_markers_removed_photos_after_text_in_marker_order(self):
        self.claude_says("大象廳和龍鳳廳都很適合 [[圖:p4]]\n\n[[圖:p2]]\n歡迎來參觀！")
        msgs = self.chat("包廂長怎樣")
        self.assertEqual(msgs[0], {"type": "text", "text": "大象廳和龍鳳廳都很適合\n\n歡迎來參觀！"})
        self.assertEqual(self.image_urls(msgs), [U[3], U[1]])
        rec = self.assistant_records()[-1]
        self.assertEqual(rec["content"], "大象廳和龍鳳廳都很適合\n\n歡迎來參觀！")
        self.assertNotIn("[[", json.dumps(main.load_history(UID), ensure_ascii=False))
        self.assertEqual([(p["id"], p["caption"]) for p in rec["photos"]], [("p4", "龍鳳廳照片"), ("p2", "大象廳照片")])

    def test_minimax_markers_removed(self):
        self.minimax_says("<think>x</think>這是小象廳[[圖：P3]]")
        msgs = self.chat("小象廳")
        self.assertEqual(msgs[0], {"type": "text", "text": "這是小象廳"})
        self.assertEqual(self.image_urls(msgs), [U[2]])
        self.assertEqual(self.assistant_records()[-1]["content"], "這是小象廳")

    def test_unknown_ids_ignored_and_duplicates_removed(self):
        self.claude_says("請看 [[圖:p2]][[圖:p99]][[圖:p2]][[圖:abc]] [[圖:p1]]")
        msgs = self.chat("照片")
        self.assertEqual(msgs[0]["text"], "請看")
        self.assertEqual(self.image_urls(msgs), [U[1], U[0]])
        self.assertEqual([p["id"] for p in self.assistant_records()[-1]["photos"]], ["p2", "p1"])

    def test_same_url_in_two_sections_sent_once(self):
        main._config["info_photos"][2]["photos"].append({"url": U[1], "caption": "大象廳另一個說明"})
        cat = catalog_urls()
        self.assertEqual(cat["p5"], U[1])
        self.claude_says("[[圖:p2]][[圖:p5]]好的")
        self.assertEqual(self.image_urls(self.chat("照片")), [U[1]])

    def test_no_marker_reply_unchanged(self):
        self.claude_says("營業到 21:00，[圖] 這不是標記")
        msgs = self.chat("幾點關")
        self.assertEqual(msgs, [{"type": "text", "text": "營業到 21:00，[圖] 這不是標記"}])
        self.assertNotIn("photos", self.assistant_records()[-1])

    def test_only_markers_gets_short_text(self):
        self.claude_says("[[圖:p2]]")
        msgs = self.chat("照片")
        self.assertEqual(msgs[0], {"type": "text", "text": main.PHOTO_ONLY_REPLY})
        self.assertEqual(self.image_urls(msgs), [U[1]])
        self.claude_says("[[圖:p404]]")
        msgs = self.chat("照片")
        self.assertEqual(msgs, [{"type": "text", "text": main.FALLBACK_REPLY}])

    def test_at_most_four_photos(self):
        main._config["info_photos"][0]["photos"] += [{"url": U[i], "caption": f"照片{i}"} for i in (6, 7, 8)]
        self.claude_says("全部 " + "".join(f"[[圖:p{i}]]" for i in range(1, 8)))
        msgs = self.chat("全部照片")
        self.assertEqual(len(msgs), 5)
        self.assertEqual(msgs[0]["type"], "text")
        self.assertEqual(len(self.assistant_records()[-1]["photos"]), 4, "只記錄真的有傳出的照片")

    def test_merged_with_keyword_photos_deduped_and_capped(self):
        main._config["keyword_replies"] = [
            {"keywords": ["大象廳"], "message_type": "image", "text": "", "image_urls": [U[1], U[9]]},
            {"keywords": ["停車場"], "message_type": "image", "text": "", "image_urls": [U[10], U[11]]},
        ]
        self.claude_says("大象廳在一樓，停車場在後面 [[圖:p3]][[圖:p2]]")
        msgs = self.chat("大象廳")
        self.assertEqual(len(msgs), 5)
        # 先放標記的照片，再放關鍵字照片；U[1] 兩邊都有只傳一次；超過 4 張的不傳
        self.assertEqual(self.image_urls(msgs), [U[2], U[1], U[9], U[10]])
        self.assertEqual(msgs[0]["text"], "大象廳在一樓，停車場在後面")

    def test_keyword_text_rule_markers(self):
        main._config["keyword_replies"] = [{"keywords": ["包廂"], "message_type": "text", "text": "包廂介紹[[圖:p4]]"}]
        msgs = self.chat("有包廂嗎")
        self.assertEqual(msgs[0]["text"], "包廂介紹")
        self.assertEqual(self.image_urls(msgs), [U[3]])

    def test_handoff_detected_on_cleaned_text(self):
        self.claude_says("這個問題我幫您轉交[[圖:p2]]給專人處理，請稍候")
        msgs = self.chat("我要客訴")
        self.assertEqual(msgs[0]["text"], "這個問題我幫您轉交給專人處理，請稍候")
        self.assertTrue(main.is_human_mode(UID))
        rec = self.assistant_records()[-1]
        self.assertEqual(rec["source"], "handoff")
        self.assertEqual(rec["content"], "這個問題我幫您轉交給專人處理，請稍候")

    def test_summary_never_sees_markers(self):
        records = [{"role": "user", "content": "想看包廂", "timestamp": 1.0},
                   {"role": "assistant", "content": "請看 [[圖:p2]]", "timestamp": 2.0}]
        self.assertEqual(main._format_for_summary(records), "顧客：想看包廂\n客服：請看")
        ANTH["script"].append("text:客人想看包廂[[圖:p2]]")
        with contextlib.redirect_stdout(io.StringIO()):
            summary = main.summarize_with_llm("", records)
        self.assertEqual(summary, "客人想看包廂")
        req = [r["body"] for r in ANTH["requests"] if r["body"].get("system") == main.SUMMARY_SYSTEM_PROMPT][-1]
        self.assertNotIn("[[圖", json.dumps(req, ensure_ascii=False))

    def test_build_llm_messages_strips_old_markers(self):
        hist = [{"role": "user", "content": "看照片", "timestamp": 1.0},
                {"role": "assistant", "content": "好的[[圖:p1]]", "timestamp": 2.0}]
        self.assertEqual(main.build_llm_messages(hist, "謝謝")[1], {"role": "assistant", "content": "好的"})

    def test_extract_helpers(self):
        self.assertEqual(main.extract_photo_markers("A [[圖:p1]] B [[圖片: p2 ]] [[ 圖 ： P1 ]]"), ("A B", ["p1", "p2"]))
        self.assertEqual(main.merge_reply_images([U[0], U[1]], [U[1], U[2], U[3], U[4]]), [U[0], U[1], U[2], U[3]])


# ── 後台儲存 ───────────────────────────────────────────────────────
class AdminSaveTests(_Base):
    def setUp(self):
        super().setUp()
        self.use_volume()
        self.write_cfg({**mi.OLD_CFG, "restaurant_info": INFO})
        self.init()

    def save_info(self, text, photos):
        cfg = self.call("get", "/admin/config", headers=HDR).json()
        return self.save({**cfg, "restaurant_info": text, "info_photos": photos}).json()

    def test_legacy_config_loads_without_photos(self):
        g = self.call("get", "/admin/config", headers=HDR).json()
        self.assertNotIn("info_photos", g)
        self.assertEqual(g["restaurant_info"], INFO)
        self.assertEqual(main.info_photo_catalog(), [])

    def test_save_and_reload(self):
        self.assertEqual(self.save_info(INFO, PHOTOS), {"ok": True})
        self.assertEqual(self.read_cfg()["info_photos"], PHOTOS)
        self.assertEqual(self.read_cfg()["restaurant_info"], INFO, "restaurant_info 維持純文字")
        self.assertEqual(self.read_cfg()["custom_field"], {"keep": True})
        self.init()
        self.assertEqual(len(main.info_photo_catalog()), 4)
        self.assertEqual(self.call("get", "/admin/config", headers=HDR).json()["info_photos"], PHOTOS)

    def test_rename_and_reorder_follow_section(self):
        self.save_info(INFO, PHOTOS)
        # 後台把第一個「場地」改名為「包廂」並移到最後；第二個「場地」變成唯一的「場地」（nth 0）
        text = "你是象象\n\n## 基本資料\n- 地址\n\n## 場地\n- 第二個同名段落\n\n## 回覆規則\n1. 問\n\n## 包廂\n- 包廂\n### 小標題"
        photos = [PHOTOS[0], {"title": "場地", "nth": 0, "photos": PHOTOS[2]["photos"]},
                  {"title": "包廂", "nth": 0, "photos": PHOTOS[1]["photos"]}]
        self.assertTrue(self.save_info(text, photos)["ok"])
        self.assertEqual([(p["id"], p["section"], p["caption"]) for p in main.info_photo_catalog()], [
            ("p1", "人設與指示", "象象人偶"), ("p2", "場地", "龍鳳廳照片"),
            ("p3", "包廂", "大象廳照片"), ("p4", "包廂", "小象廳照片")])

    def test_delete_section_removes_photos_but_keeps_files(self):
        uploaded = self.upload("room.png", mi.PNG).json()["url"]
        files_before = sorted(os.listdir(self.images_dir))
        photos = [PHOTOS[0], {"title": "場地", "nth": 1, "photos": [{"url": uploaded, "caption": "龍鳳廳"}]}]
        self.assertTrue(self.save_info(INFO, photos)["ok"])
        text = INFO.replace("## 場地\n- 第二個同名段落\n\n", "")
        self.assertTrue(self.save_info(text, [PHOTOS[0]])["ok"])
        self.assertEqual(self.read_cfg()["info_photos"], [PHOTOS[0]])
        self.assertEqual([p["url"] for p in main.info_photo_catalog()], [U[0]])
        self.assertEqual(sorted(os.listdir(self.images_dir)), files_before, "伺服器上的照片檔不刪")

    def test_validation(self):
        bad = [
            ([{"title": "場地", "photos": [{"url": U[1], "caption": " "}]}], "還沒填寫說明"),
            ([{"title": "場地", "photos": [{"url": "http://x/a.jpg", "caption": "a"}]}], "https://"),
            ([{"title": "場地", "photos": [{"url": U[1], "caption": "字" * 41}]}], "40"),
            ([{"title": "場地", "photos": [{"url": U[0], "caption": "a"}] * 11}], "10"),
            ("nope", "格式不正確"),
            ([{"title": "", "photos": []}], "格式不正確"),
        ]
        before = self.read_cfg()
        for photos, msg in bad:
            r = self.save({**before, "info_photos": photos})
            self.assertEqual(r.status_code, 400, photos)
            self.assertIn(msg, r.json()["error"])
        self.assertEqual(self.read_cfg(), before)

    def test_keyword_save_keeps_photos_and_info_save_keeps_rules(self):
        self.save_info(INFO, PHOTOS)
        # 後台新版頁面存關鍵字規則：送出的 config 帶著目前的照片
        cfg = self.call("get", "/admin/config", headers=HDR).json()
        cfg["keyword_replies"].append({"id": "n", "keywords": ["新"], "message_type": "text", "text": "新規則"})
        self.assertTrue(self.save(cfg).json()["ok"])
        self.assertEqual(self.read_cfg()["info_photos"], PHOTOS)
        # 舊版頁面（沒有 info_photos 欄位）存關鍵字規則：照片沿用伺服器目前的版本
        old_page = {k: v for k, v in cfg.items() if k != "info_photos"}
        old_page["keyword_replies"] = old_page["keyword_replies"][:1]
        self.assertTrue(self.save(old_page).json()["ok"])
        self.assertEqual(self.read_cfg()["info_photos"], PHOTOS)
        self.assertEqual(len(self.read_cfg()["keyword_replies"]), 1)
        # 圖文選單略過文字
        r = self.call("post", "/admin/rich-menu-skip", json={"text": "看菜單"}, headers=HDR)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.read_cfg()["info_photos"], PHOTOS)
        # 反過來：儲存餐廳資料不動關鍵字規則與略過清單
        rules, skip = self.read_cfg()["keyword_replies"], self.read_cfg()["rich_menu_skip"]
        self.assertTrue(self.save_info(INFO + "\n## 新段落\n內容", PHOTOS[:1])["ok"])
        self.assertEqual(self.read_cfg()["keyword_replies"], rules)
        self.assertEqual(self.read_cfg()["rich_menu_skip"], skip)
        self.assertEqual(self.read_cfg()["info_photos"], PHOTOS[:1])

    def test_clearing_all_photos_sticks(self):
        self.save_info(INFO, PHOTOS)
        self.assertTrue(self.save_info(INFO, [])["ok"])
        self.assertEqual(self.read_cfg()["info_photos"], [])
        self.assertEqual(main.info_photo_catalog(), [])

    def test_backup_and_restore_include_photos(self):
        self.save_info(INFO, PHOTOS)
        self.save_info(INFO, [])
        versions = self.call("get", "/admin/versions", headers=HDR).json()
        with_photos = versions[1]
        self.assertFalse(with_photos["current"])
        r = self.call("post", f"/admin/versions/{with_photos['id']}/restore", headers=HDR).json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["config"]["info_photos"], PHOTOS)
        self.assertEqual(len(main.info_photo_catalog()), 4)
        # 還原到 v1.11.0 以前（沒有照片欄位）的舊備份：照片跟著回到那個版本（沒有照片），備份檔本身不改
        legacy = os.path.join(self.versions_dir, "20261231T000000000000Z.json")
        with open(legacy, "w", encoding="utf-8") as f:
            json.dump({"saved_at": "2026-12-31T00:00:00Z", "message": "舊版", "config": mi.OLD_CFG}, f, ensure_ascii=False)
        with open(legacy, "rb") as f:
            raw = f.read()
        r = self.call("post", "/admin/versions/20261231T000000000000Z/restore", headers=HDR).json()
        self.assertTrue(r["ok"])
        self.assertEqual(main.info_photo_catalog(), [])
        self.assertEqual(self.read_cfg()["restaurant_info"], mi.OLD_CFG["restaurant_info"])
        with open(legacy, "rb") as f:
            self.assertEqual(f.read(), raw)


# ── 後台 JavaScript ───────────────────────────────────────────────
class AdminJsTests(adm.AdminJsBase):
    def test_js_sections_match_server(self):
        for text in (INFO, "", "## 開頭\n內容", "人設\n###不是段落\n##\n## 真的\n## 真的"):
            js = [(None if x["persona"] else x["title"], x["nth"]) for x in self.parse(text)]
            self.assertEqual(js, main.info_section_keys(text), repr(text))

    def test_constants_match_server(self):
        js = adm.admin_js()
        self.assertIn(f"const MAX_SECTION_PHOTOS = {main.MAX_PHOTOS_PER_SECTION};", js)
        self.assertIn(f"const MAX_PHOTO_CAPTION = {main.INFO_PHOTO_CAPTION_MAX};", js)

    def test_match_photos_by_title_and_nth(self):
        out = self.run_js(f"""
            const s = parseInfoSections({json.dumps(INFO)});
            const orphans = matchInfoPhotos(s, {json.dumps(PHOTOS + [{"title": "不存在", "photos": [{"url": U[9], "caption": "x"}]}])});
            return {{ orphans, photos: s.map(x => x.photos.map(p => p.caption)) }};""")
        self.assertEqual(out["orphans"], 1)
        self.assertEqual(out["photos"], [["象象人偶"], [], ["大象廳照片", "小象廳照片"], ["龍鳳廳照片"], []])

    def test_rename_reorder_delete_keep_photos_with_card(self):
        out = self.run_js(f"""
            let s = parseInfoSections({json.dumps(INFO)});
            matchInfoPhotos(s, {json.dumps(PHOTOS)});
            // 第一個「場地」改名「包廂」移到最後、刪掉「回覆規則」
            s = [s[0], s[1], s[3], Object.assign({{}}, s[2], {{ title: '包廂' }})];
            const text = buildInfoText(s);
            const photos = buildInfoPhotos(s);
            const again = parseInfoSections(text);
            const orphans = matchInfoPhotos(again, photos);
            return {{ text, photos, orphans, after: again.map(x => [x.title, x.photos.map(p => p.caption)]) }};""")
        self.assertEqual(out["orphans"], 0)
        self.assertEqual(out["after"], [["人設與指示", ["象象人偶"]], ["基本資料", []], ["場地", ["龍鳳廳照片"]],
                                        ["包廂", ["大象廳照片", "小象廳照片"]]])
        self.assertNotIn("回覆規則", out["text"])
        # 伺服器用同一份文字與照片設定，得到相同的對應
        main._config = {"restaurant_info": out["text"], "keyword_replies": [], "info_photos": out["photos"]}
        self.assertEqual([(p["section"], p["caption"]) for p in main.info_photo_catalog()],
                         [("人設與指示", "象象人偶"), ("場地", "龍鳳廳照片"), ("包廂", "大象廳照片"), ("包廂", "小象廳照片")])

    def test_swap_duplicate_titles(self):
        out = self.run_js(f"""
            let s = parseInfoSections({json.dumps(INFO)});
            matchInfoPhotos(s, {json.dumps(PHOTOS)});
            s = [s[0], s[1], s[3], s[2], s[4]];   // 兩個同名「場地」對調
            const text = buildInfoText(s);
            const again = parseInfoSections(text);
            matchInfoPhotos(again, buildInfoPhotos(s));
            return again.map(x => [x.title, x.content.split('\\n')[0], x.photos.map(p => p.caption)]);""")
        self.assertEqual(out[2], ["場地", "- 第二個同名段落", ["龍鳳廳照片"]])
        self.assertEqual(out[3], ["場地", "- 包廂", ["大象廳照片", "小象廳照片"]])

    def test_heading_typed_inside_content_counted(self):
        out = self.run_js(f"""
            let s = parseInfoSections("人設\\n## 場地\\nA\\n## 場地\\nB");
            matchInfoPhotos(s, []);
            s[1].content = 'A\\n## 場地\\n新打的同名段落';
            s[2].photos = [{{ url: {json.dumps(U[1])}, caption: ' B 的照片 ' }}];
            const text = buildInfoText(s);
            const photos = buildInfoPhotos(s);
            const again = parseInfoSections(text);
            matchInfoPhotos(again, photos);
            return {{ photos, after: again.map(x => x.photos.map(p => p.caption)) }};""")
        self.assertEqual(out["photos"], [{"title": "場地", "nth": 2, "photos": [{"url": U[1], "caption": "B 的照片"}]}])
        self.assertEqual(out["after"], [[], [], [], ["B 的照片"]])

    def test_syntax_of_full_page_script(self):
        js = main.ADMIN_PAGE[main.ADMIN_PAGE.index("<script>") + 8:main.ADMIN_PAGE.rindex("</script>")]
        path = os.path.join(self.tmp, "page.js")
        with open(path, "w", encoding="utf-8") as f:
            f.write(js)
        r = subprocess.run([adm.NODE, "--check", path], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
