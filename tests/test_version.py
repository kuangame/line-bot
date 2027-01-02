"""應用程式版本與更新紀錄（CHANGELOG.json）的測試。

沿用 test_llm 的 mock 環境，不連任何外部服務；TestClient 不進 with，不跑 startup。
"""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import test_llm as base
except ImportError:
    from tests import test_llm as base

main = base.main
CHANGELOG_FILE = base.REPO / "CHANGELOG.json"
EXPECTED_VERSIONS = ["1.14.0", "1.13.1", "1.13.0", "1.12.1", "1.12.0", "1.11.0", "1.10.1", "1.10.0", "1.9.0", "1.8.0", "1.7.0", "1.6.0", "1.5.0", "1.4.0", "1.3.0", "1.2.0", "1.1.1", "1.1.0", "1.0.0"]


def _ver(v: str) -> tuple:
    return tuple(int(x) for x in v.split("."))


class ChangelogFileTests(unittest.TestCase):
    def setUp(self):
        self.entries = json.loads(CHANGELOG_FILE.read_text(encoding="utf-8"))

    def test_format(self):
        self.assertIsInstance(self.entries, list)
        for e in self.entries:
            self.assertEqual(set(e), {"version", "date", "items"}, e)
            self.assertRegex(e["version"], r"^\d+\.\d+\.\d+$")
            self.assertRegex(e["date"], r"^\d{4}-\d{2}-\d{2}$")
            self.assertTrue(e["items"], e["version"])
            for item in e["items"]:
                self.assertIsInstance(item, str)
                self.assertTrue(item.strip())
                self.assertRegex(item, r"[一-鿿]")   # 繁體中文說明

    def test_versions_and_dates(self):
        self.assertEqual([e["version"] for e in self.entries], EXPECTED_VERSIONS)
        dates = {e["version"]: e["date"] for e in self.entries}
        self.assertEqual(dates["1.0.0"], "2026-06-05")
        self.assertEqual(dates["1.14.0"], "2027-01-02")
        self.assertEqual(dates["1.13.1"], "2027-01-01")
        self.assertEqual(dates["1.13.0"], "2027-01-01")
        self.assertEqual(dates["1.12.1"], "2027-01-01")
        self.assertEqual(dates["1.12.0"], "2027-01-01")
        self.assertEqual(dates["1.11.0"], "2027-01-01")
        self.assertEqual(dates["1.10.1"], "2027-01-01")
        self.assertEqual(dates["1.10.0"], "2027-01-01")
        for v in EXPECTED_VERSIONS[8:-1]:
            self.assertEqual(dates[v], "2026-12-31", v)

    def test_newest_first(self):
        vers = [_ver(e["version"]) for e in self.entries]
        self.assertEqual(vers, sorted(vers, reverse=True))
        self.assertEqual(len(set(vers)), len(vers))
        dates = [e["date"] for e in self.entries]
        self.assertEqual(dates, sorted(dates, reverse=True))

    def test_latest_version(self):
        self.assertEqual(self.entries[0]["version"], "1.14.0")
        self.assertEqual(main.APP_VERSION, "1.14.0")
        self.assertEqual(main.CHANGELOG, self.entries)
        v1140 = "".join(self.entries[0]["items"])
        for phrase in ("客人備註", "對話記憶", "編輯備註", "3/21 喜宴已訂，訂金 2000 已收", "修改或清空", "新客人",
                       "不會把備註原文念給客人", "其他客人", "更優先", "+ 新增客人", "至少一個", "刪除前會先跳出確認",
                       "已綁定", "+886", "確認訂位姓名或電話", "好幾位客人", "搜尋", "手機", "群組"):
            self.assertIn(phrase, v1140)
        self.assertNotRegex(v1140, r"user_id|JSON|NFKC|system|prompt|volume")   # 白話說明，不放程式用語
        self.entries = self.entries[1:]
        v1131 = "".join(self.entries[0]["items"])
        for phrase in ("圖文選單", "預約團體用餐", "請問公休日", "最新問的那一句", "已經存下來的對話", "摘要", "不回話"):
            self.assertIn(phrase, v1131)
        v1130 = "".join(self.entries[1]["items"])
        for phrase in ("關鍵字回覆", "年節菜單", "餐廳資料", "4 張照片", "只傳一次", "沒有刪除", "保留",
                       "還原設定備份", "照片檔全部保留", "固定在畫面最上面", "手機"):
            self.assertIn(phrase, v1130)
        self.assertNotRegex(v1130, r"keyword|sticky|z-index|\[\[")   # 白話說明，不放程式用語
        self.entries = self.entries[2:]   # 以下檢查舊版本紀錄保留不變
        v1121 = "".join(self.entries[0]["items"])
        for phrase in ("餐廳資料", "人設與指示", "2027春節", "4 張照片", "只傳一次"):
            self.assertIn(phrase, v1121)
        latest = "".join(self.entries[1]["items"])                           # 1.12.0
        for phrase in ("餐廳資料", "人設與指示", "簡短說明", "大象廳照片", "看不到照片", "4 張照片", "只傳一次",
                       "改名字", "同名", "照片檔不會刪", "關鍵字規則", "還原設定備份"):
            self.assertIn(phrase, latest)
        self.assertNotIn("開場白", latest)                                   # 已取消的功能不可出現
        v1110 = "".join(self.entries[2]["items"])                            # 舊版本紀錄保留
        for phrase in ("多張照片", "最多 5 張", "最多附 4 張照片", "12880", "調整順序", "人設與指示", "##場地"):
            self.assertIn(phrase, v1110)
        self.assertIn("真人處理重點", "".join(self.entries[3]["items"]))
        self.assertIn("群組", "".join(self.entries[4]["items"]))
        self.assertIn("一對一聊天", "".join(self.entries[4]["items"]))
        self.assertIn("清空記憶", "".join(self.entries[5]["items"]))

    def test_no_customer_data(self):
        blob = CHANGELOG_FILE.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"\bU[0-9a-f]{32}\b", blob))   # LINE user id
        self.assertIsNone(re.search(r"09\d{2}-?\d{3}-?\d{3}", blob))  # 手機號碼
        self.assertIsNone(re.search(r"[\w.+-]+@[\w-]+\.\w+", blob))   # email

    def test_included_in_deploy(self):
        """Railway 從 git 建置：檔案不能被 ignore，且要放在 main.py 讀取的位置。"""
        self.assertEqual(main.CHANGELOG_PATH, CHANGELOG_FILE.resolve())
        for name in (".gitignore", ".dockerignore", ".railwayignore"):
            p = base.REPO / name
            if p.exists():
                self.assertNotIn("CHANGELOG", p.read_text(encoding="utf-8"), name)
        if shutil.which("git"):
            r = subprocess.run(["git", "check-ignore", "-q", "CHANGELOG.json"], cwd=base.REPO)
            self.assertEqual(r.returncode, 1, "CHANGELOG.json 被 git ignore，部署不會包含")


class LoadChangelogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="linebot-changelog-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)   # 只清測試自己建立的暫存目錄

    def load(self, text):
        p = self.tmp / "CHANGELOG.json"
        if text is not None:
            p.write_text(text, encoding="utf-8")
        return main.load_changelog(p)

    def test_missing_or_bad_file_returns_empty(self):
        for text in (None, "{bad", "{}", '[{"version": "1.0.0"}]',
                     '[{"version": "1.0.0", "date": "2026-01-01", "items": [1]}]'):
            self.assertEqual(self.load(text), [], text)

    def test_valid_file(self):
        data = [{"version": "9.9.9", "date": "2026-01-01", "items": ["測試"]}]
        self.assertEqual(self.load(json.dumps(data)), data)


class VersionEndpointTests(unittest.TestCase):
    def client(self):
        from fastapi.testclient import TestClient
        return TestClient(main.app)   # 不進 with：不跑 startup

    def test_root(self):
        r = self.client().get("/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "LINE Bot is running", "version": "1.14.0"})

    def test_admin_page_shows_changelog(self):
        r = self.client().get("/admin")
        self.assertEqual(r.status_code, 200)
        page = r.text
        self.assertNotIn("__APP_VERSION__", page)
        self.assertNotIn("__CHANGELOG_HTML__", page)
        self.assertIn('<span class="app-version">v1.14.0</span>', page)      # 頁首
        self.assertIn("新象園 LINE Bot v1.14.0</footer>", page)              # 頁尾
        tab = page.split('id="tab-versions"')[1].split("</footer>")[0]
        # 更新紀錄在最上方，設定備份歷史是下面獨立的區塊
        self.assertLess(tab.index("應用程式更新紀錄"), tab.index("設定備份歷史"))
        self.assertLess(tab.index('id="changelogList"'), tab.index('id="versionList"'))
        self.assertIn("loadVersions()", tab)
        # 每個版本與每個重點都有顯示，最新的在前
        positions = [tab.index(f'changelog-ver">v{v}<') for v in EXPECTED_VERSIONS]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(tab.index('id="changelogList"'), positions[0])
        self.assertLess(positions[-1], tab.index('id="versionList"'))
        for e in main.CHANGELOG:
            for item in e["items"]:
                self.assertIn(f"<li>{item}</li>", tab)
        self.assertEqual(tab.count("changelog-entry latest"), 1)

    def test_changelog_html_escaped(self):
        out = main.render_changelog_html([{"version": "1<b>", "date": "2026-01-01", "items": ["<script>x</script>"]}])
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;", out)
        self.assertIn("讀不到更新紀錄", main.render_changelog_html([]))


if __name__ == "__main__":
    unittest.main()
