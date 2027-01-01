"""後台設定與圖片改存 Railway Volume 的測試。

沿用 test_llm 的 mock 環境：Anthropic 連本機假伺服器，GitHub / MiniMax / LINE 都是假的，
任何 PUT（推送 GitHub）都會被記錄並直接失敗。每個測試在自己的暫存目錄跑，並清掉
CONFIG_PATH / IMAGES_DIR / RAILWAY_VOLUME_MOUNT_PATH 等環境變數，不受執行環境影響。
"""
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
except ImportError:
    from tests import test_llm as base

main = base.main
PW = "test-admin-pw"
HDR = {"X-Admin-Password": PW}
ENV_KEYS = ("CONFIG_PATH", "IMAGES_DIR", "RAILWAY_VOLUME_MOUNT_PATH", "HUMAN_STATE_PATH", "HISTORY_DIR")
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
VOLUME_CFG = {"restaurant_info": "你是象象（volume 版本）", "keyword_replies": [
    {"keywords": ["菜單"], "message_type": "image", "text": "",
     "image_url": "https://raw.githubusercontent.com/kuangame/line-bot/main/images/IMG_3064.jpeg"}]}


class ConfigStorageTests(base.LLMTestBase):
    def setUp(self):
        super().setUp()
        main.ADMIN_PASSWORD = PW
        self._saved_env = {k: os.environ.pop(k, None) for k in ENV_KEYS}
        self._saved_hs = main._human_state_path
        self.vol = tempfile.mkdtemp(prefix="linebot-volume-")
        self.cfg_path = os.path.join(self.vol, "config.json")
        self.versions_dir = os.path.join(self.vol, "config_versions")
        self.images_dir = os.path.join(self.vol, "images")

    def tearDown(self):
        main._human_state_path = self._saved_hs
        for k, v in self._saved_env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        shutil.rmtree(self.vol, ignore_errors=True)   # 只清測試自己建立的暫存目錄
        super().tearDown()

    # ── helpers ─────────────────────────────────────────────────
    def use_volume(self):
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = self.vol

    def write_cfg(self, data):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False))

    def read_cfg(self) -> dict:
        with open(self.cfg_path, encoding="utf-8") as f:
            return json.load(f)

    def init(self) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            main.init_config()
        return out.getvalue()

    def client(self):
        from fastapi.testclient import TestClient
        return TestClient(main.app)   # 不進 with：不跑 startup

    def call(self, method, url, **kw):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            r = getattr(self.client(), method)(url, **kw)
        self.last_log = out.getvalue()
        return r

    def save(self, cfg):
        return self.call("post", "/admin/config", json=cfg, headers=HDR)

    def versions(self):
        return self.call("get", "/admin/versions", headers=HDR).json()

    def version_files(self):
        return sorted(os.listdir(self.versions_dir)) if os.path.isdir(self.versions_dir) else []

    def upload(self, name, content, ctype="image/png"):
        return self.call("post", "/admin/upload", headers=HDR, files={"file": (name, content, ctype)})

    def assert_no_github_writes(self):
        self.assertEqual(self.net.puts, [])
        self.assertFalse([p for p in self.net.posts if "github" in p["url"]])

    # ── 路徑 ────────────────────────────────────────────────────
    def test_path_resolution(self):
        self.assertEqual(main._resolve_config_path(), (None, ""))
        self.use_volume()
        self.assertEqual(main._resolve_config_path(), (self.cfg_path, "RAILWAY_VOLUME_MOUNT_PATH"))
        self.assertEqual(main._resolve_images_dir(), (self.images_dir, "RAILWAY_VOLUME_MOUNT_PATH"))
        explicit = os.path.join(self.vol, "other", "cfg.json")
        os.environ["CONFIG_PATH"] = explicit
        self.assertEqual(main._resolve_config_path(), (explicit, "CONFIG_PATH"))
        os.environ["CONFIG_PATH"] = "  "   # 空白視為未設定
        self.assertEqual(main._resolve_config_path()[1], "RAILWAY_VOLUME_MOUNT_PATH")

    def test_refuses_repo_config_path(self):
        os.environ["CONFIG_PATH"] = str(base.LOCAL_CONFIG)
        self.net.github_auth = base.gh_file(base.REMOTE_CFG)
        out = self.init()
        self.assertIsNone(main._config_path)
        self.assertIn("拒絕使用", out)

    # ── 啟動 ────────────────────────────────────────────────────
    def test_startup_uses_existing_volume_config_without_github(self):
        self.use_volume()
        self.write_cfg(VOLUME_CFG)
        self.net.github_auth = base.gh_file(base.REMOTE_CFG)
        out = self.startup()
        self.assertEqual(main._config, VOLUME_CFG)
        self.assertEqual(main._config_source, "volume")
        self.assertEqual(self.net.gets, [], "volume 已有設定時不讀 GitHub")
        self.assertIn(f"[config] persistence enabled path={self.cfg_path} (from RAILWAY_VOLUME_MOUNT_PATH)", out)
        self.assertIn("[config] 已從 volume 載入 source=volume", out)
        self.assertIn(f"[images] storage enabled dir={self.images_dir}", out)
        self.assert_same_system_both_models(VOLUME_CFG["restaurant_info"])
        self.assert_no_github_writes()

    def test_first_start_seeds_from_github_read_only(self):
        self.use_volume()
        self.net.github_auth = base.gh_file(base.REMOTE_CFG, "sha-x")
        out = self.startup()
        self.assertEqual(self.read_cfg(), base.REMOTE_CFG)
        self.assertEqual(main._config_source, "volume")
        self.assertIn("volume 尚無設定檔", out)
        self.assertIn("[config] 已從 github 建立初始設定並寫入 volume", out)
        self.assertEqual(len(self.version_files()), 1)
        self.assertEqual(self.versions()[0]["message"], "初始設定（來源：github）")
        self.assertTrue(self.versions()[0]["current"])
        self.assert_no_github_writes()

    def test_first_start_seeds_from_local_when_github_down(self):
        self.use_volume()
        self.net.github_auth = ConnectionError("down")
        self.net.github_public = ConnectionError("down")
        out = self.startup()
        self.assertEqual(self.read_cfg(), self.local_cfg)
        self.assertIn("[config] 已從 local 建立初始設定並寫入 volume", out)
        self.assert_same_system_both_models(self.local_cfg["restaurant_info"])
        self.assert_no_github_writes()

    def test_no_initial_source_does_not_write_empty_config(self):
        self.use_volume()
        self.net.github_auth = self.net.github_public = FakeDown()
        with mock.patch.object(main, "_load_local_config", return_value=None):
            out = self.init()
        self.assertFalse(os.path.exists(self.cfg_path))
        self.assertIn("沒有任何初始客服設定", out)
        # 之後 GitHub 恢復：限時重試會建立初始設定
        self.net.github_auth = base.gh_file(base.REMOTE_CFG)
        main._config_last_remote_try -= main.CONFIG_RETRY_INTERVAL + 1
        with contextlib.redirect_stdout(io.StringIO()):
            main.maybe_retry_remote_config()
        self.assertEqual(self.read_cfg(), base.REMOTE_CFG)

    def test_retry_never_overwrites_volume_config(self):
        self.use_volume()
        self.net.github_auth = self.net.github_public = FakeDown()
        self.init()                                  # GitHub 掛掉 → 用本機建立 volume 設定
        self.assertEqual(self.read_cfg(), self.local_cfg)
        self.net.github_auth = base.gh_file(base.REMOTE_CFG)
        n = len(self.net.gets)
        main._config_source = "local"                # 就算來源標示為 local 也不能重試
        main._config_last_remote_try -= main.CONFIG_RETRY_INTERVAL + 1
        with contextlib.redirect_stdout(io.StringIO()):
            main.maybe_retry_remote_config()
        self.assertEqual(len(self.net.gets), n)
        self.assertEqual(self.read_cfg(), self.local_cfg)
        self.assertEqual(main._config, self.local_cfg)

    def test_seed_does_not_clobber_concurrent_admin_save(self):
        self.use_volume()
        self.net.github_auth = self.net.github_public = FakeDown()
        with mock.patch.object(main, "_load_local_config", return_value=None):
            self.init()
        new_cfg = {"restaurant_info": "後台剛存的", "keyword_replies": []}

        def slow_fetch():   # 等 GitHub 期間後台儲存
            self.assertTrue(self.save(new_cfg).json()["ok"])
            return base.REMOTE_CFG, "sha", "github"
        with mock.patch.object(main, "_fetch_remote_config", side_effect=slow_fetch), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(main._seed_volume_config())
        self.assertEqual(self.read_cfg(), new_cfg)
        self.assertEqual(main._config, new_cfg)

    # ── 損壞檔案 ────────────────────────────────────────────────
    def test_corrupt_volume_config_backed_up_and_rebuilt(self):
        for bad in ("{not json", "[]", json.dumps({"restaurant_info": 5}), json.dumps({"keyword_replies": "x"})):
            with self.subTest(bad=bad):
                for name in os.listdir(self.vol):
                    p = os.path.join(self.vol, name)
                    shutil.rmtree(p) if os.path.isdir(p) else os.unlink(p)
                self.use_volume()
                self.write_cfg(bad)
                self.net.github_auth = base.gh_file(base.REMOTE_CFG)
                main._config_source = "none"
                out = self.startup()   # 不可崩潰
                backups = [n for n in os.listdir(self.vol) if n.startswith("config.json.corrupt-")]
                self.assertEqual(len(backups), 1)
                with open(os.path.join(self.vol, backups[0]), encoding="utf-8") as f:
                    self.assertEqual(f.read(), bad)
                self.assertIn("volume 設定檔損壞，原檔已備份到", out)
                self.assertEqual(self.read_cfg(), base.REMOTE_CFG)
                self.assertEqual(main._config, base.REMOTE_CFG)

    def test_corrupt_and_backup_fails_keeps_original(self):
        self.use_volume()
        self.write_cfg("{broken")
        self.net.github_auth = base.gh_file(base.REMOTE_CFG)
        with mock.patch.object(main, "_backup_corrupt_file", return_value=None):
            out = self.init()
        with open(self.cfg_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{broken")
        self.assertIn("無法備份，保留原檔不覆蓋", out)
        self.assertEqual(main._config, base.REMOTE_CFG)   # 服務仍有設定可用

    def test_unreadable_volume_config_does_not_crash(self):
        self.use_volume()
        os.makedirs(self.cfg_path)                    # 路徑是目錄 → 讀取失敗
        self.net.github_auth = base.gh_file(base.REMOTE_CFG)
        out = self.startup()
        self.assertIn("無法讀取 volume 設定檔", out)
        self.assertTrue(os.path.isdir(self.cfg_path))
        self.assertEqual(main._config, base.REMOTE_CFG)

    # ── 儲存 ────────────────────────────────────────────────────
    def test_admin_save_atomic_and_used_by_next_reply(self):
        self.use_volume()
        self.write_cfg(VOLUME_CFG)
        self.init()
        new_cfg = {"restaurant_info": "後台新版：營業到 22:00", "keyword_replies": VOLUME_CFG["keyword_replies"]}
        real_replace = os.replace
        with mock.patch.object(main.os, "replace", side_effect=real_replace) as spy:
            r = self.save(new_cfg)
        self.assertEqual(r.json(), {"ok": True})
        self.assertTrue(any(c.args[1] == self.cfg_path for c in spy.call_args_list), "要用 os.replace 寫入")
        self.assertEqual(self.read_cfg(), main.normalize_config(new_cfg))   # 舊 image_url 存成照片清單
        self.assertEqual([n for n in os.listdir(self.vol) if n.endswith(".tmp")], [])
        self.assert_same_system_both_models("後台新版：營業到 22:00")
        self.assert_no_github_writes()

    def test_save_failure_keeps_file_and_memory(self):
        self.use_volume()
        self.write_cfg(VOLUME_CFG)
        self.init()
        with mock.patch.object(main.os, "replace", side_effect=OSError("disk full")):
            r = self.save({"restaurant_info": "寫不進去", "keyword_replies": []})
        self.assertEqual(r.json()["ok"], False)
        self.assertIn("寫入儲存空間失敗", r.json()["error"])
        self.assertEqual(self.read_cfg(), VOLUME_CFG)
        self.assertEqual(main._config, VOLUME_CFG)
        self.assertEqual([n for n in os.listdir(self.vol) if n.endswith(".tmp")], [], "暫存檔要清掉")

    def test_invalid_config_rejected(self):
        self.use_volume()
        self.write_cfg(VOLUME_CFG)
        self.init()
        for bad in ([], {"restaurant_info": 1}, {"restaurant_info": "x", "keyword_replies": {}}):
            with self.subTest(bad=bad):
                r = self.save(bad)
                self.assertEqual(r.status_code, 400)
                self.assertFalse(r.json()["ok"])
        self.assertEqual(self.read_cfg(), VOLUME_CFG)

    def test_save_requires_auth(self):
        self.use_volume()
        self.init()
        r = self.call("post", "/admin/config", json=VOLUME_CFG, headers={"X-Admin-Password": "wrong"})
        self.assertEqual(r.status_code, 401)

    # ── 重新載入 ────────────────────────────────────────────────
    def test_reload_reads_volume_not_github(self):
        self.use_volume()
        self.write_cfg(VOLUME_CFG)
        self.init()
        edited = {"restaurant_info": "直接改了 volume 上的檔案", "keyword_replies": []}
        self.write_cfg(edited)
        self.net.github_auth = base.gh_file(base.REMOTE_CFG)   # GitHub 上是舊設定
        r = self.call("post", "/admin/reload", headers=HDR)
        self.assertEqual(r.json(), {"ok": True, "source": "volume"})
        self.assertEqual(main._config, edited)
        self.assertEqual(self.net.gets, [])
        self.assertEqual(self.read_cfg(), edited)
        self.ask()
        self.assertEqual(main.system_text(self.claude_body()["system"]), edited["restaurant_info"])

    def test_reload_corrupt_or_missing_keeps_current(self):
        self.use_volume()
        self.write_cfg(VOLUME_CFG)
        self.init()
        self.write_cfg("{oops")
        r = self.call("post", "/admin/reload", headers=HDR).json()
        self.assertFalse(r["ok"])
        self.assertIn("損壞", r["error"])
        self.assertEqual(main._config, VOLUME_CFG)
        self.assertTrue([n for n in os.listdir(self.vol) if n.startswith("config.json.corrupt-")])
        os.unlink(self.cfg_path)
        r = self.call("post", "/admin/reload", headers=HDR).json()
        self.assertFalse(r["ok"])
        self.assertEqual(main._config, VOLUME_CFG)
        self.assertFalse(os.path.exists(self.cfg_path), "重新載入不可用 GitHub 重建")
        self.assertEqual(self.net.gets, [])

    # ── 版本備份與還原 ──────────────────────────────────────────
    def test_versions_and_restore(self):
        self.use_volume()
        self.write_cfg(VOLUME_CFG)
        self.init()
        cfgs = [{"restaurant_info": f"第 {i} 版", "keyword_replies": []} for i in range(3)]
        for c in cfgs:
            self.assertTrue(self.save(c).json()["ok"])
        vs = self.versions()
        self.assertEqual(len(vs), 3)
        self.assertTrue(vs[0]["current"])
        self.assertEqual([v["current"] for v in vs[1:]], [False, False])
        self.assertEqual(vs[0]["sha"], vs[0]["id"])   # 舊前端欄位
        oldest = vs[-1]["id"]
        r = self.call("post", f"/admin/versions/{oldest}/restore", headers=HDR).json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["config"], cfgs[0])
        self.assertEqual(self.read_cfg(), cfgs[0])
        self.assertEqual(main._config, cfgs[0])
        self.assertEqual(len(self.version_files()), 4, "還原也留備份，舊備份不刪")
        vs = self.versions()
        self.assertTrue(vs[0]["current"])
        self.assertTrue(vs[0]["message"].startswith("還原"))
        self.ask()
        self.assertEqual(main.system_text(self.claude_body()["system"]), "第 0 版")
        self.assert_no_github_writes()

    def test_versions_show_latest_20_and_keep_old_files(self):
        self.use_volume()
        self.write_cfg(VOLUME_CFG)
        self.init()
        for i in range(25):
            self.assertTrue(self.save({"restaurant_info": f"v{i}", "keyword_replies": []}).json()["ok"])
        vs = self.versions()
        self.assertEqual(len(vs), 20)
        self.assertEqual(len(self.version_files()), 25)
        ids = [v["id"] for v in vs]
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual(vs[0]["current"], True)

    def test_bad_version_ids_and_corrupt_backup(self):
        self.use_volume()
        self.write_cfg(VOLUME_CFG)
        self.init()
        self.save({"restaurant_info": "a", "keyword_replies": []})
        os.makedirs(self.versions_dir, exist_ok=True)
        with open(os.path.join(self.versions_dir, "20990101T000000000000Z.json"), "w") as f:
            f.write("{bad")
        vs = self.versions()
        self.assertEqual(len(vs), 1, "損壞的備份要略過")
        for bad in ("..%2Fconfig", "20990101T000000000000Z", "nope"):
            with self.subTest(bad=bad):
                r = self.call("post", f"/admin/versions/{bad}/restore", headers=HDR)
                self.assertNotEqual(r.status_code, 200)
                self.assertFalse(r.json().get("ok"))
        self.assertEqual(self.read_cfg()["restaurant_info"], "a")

    # ── 圖片 ────────────────────────────────────────────────────
    def test_upload_and_public_get(self):
        self.use_volume()
        self.init()
        r = self.upload("menu photo.png", PNG).json()
        self.assertTrue(r["ok"])
        self.assertTrue(r["url"].startswith("https://web-production-5c2ea.up.railway.app/images/menu_photo-"))
        name = r["url"].rsplit("/", 1)[1]
        self.assertTrue(name.endswith(".png"))
        self.assertEqual(os.listdir(self.images_dir), [name])
        g = self.call("get", f"/images/{name}")
        self.assertEqual(g.status_code, 200)
        self.assertEqual(g.content, PNG)
        self.assertEqual(g.headers["content-type"], "image/png")
        self.assertEqual(g.headers["x-content-type-options"], "nosniff")
        # 副檔名依內容決定，不相信使用者給的檔名
        r = self.upload("fake.png", JPG).json()
        self.assertTrue(r["url"].endswith(".jpg"))
        g = self.call("get", "/images/" + r["url"].rsplit("/", 1)[1])
        self.assertEqual(g.headers["content-type"], "image/jpeg")
        self.assert_no_github_writes()

    def test_upload_rejects_non_images_and_large_files(self):
        self.use_volume()
        self.init()
        for name, content in (("x.png", b"<svg onload=alert(1)>"), ("x.html", b"<html>"), ("x.png", b"")):
            with self.subTest(name=name):
                r = self.upload(name, content, "image/png")
                self.assertEqual(r.status_code, 400)
                self.assertIn("不是圖片", r.json()["error"])
        r = self.upload("big.png", PNG + b"\x00" * main.IMAGE_MAX_BYTES)
        self.assertEqual(r.status_code, 400)
        self.assertFalse(os.path.exists(self.images_dir) and os.listdir(self.images_dir))

    def test_upload_unsafe_filenames_stay_inside_images_dir(self):
        self.use_volume()
        self.init()
        for name in ("../../config.json.png", "..\\..\\evil.png", "/etc/passwd", ".hidden.png", "圖片.png", ""):
            with self.subTest(name=name):
                r = self.upload(name or "x", PNG).json()
                fname = r["url"].rsplit("/", 1)[1]
                self.assertRegex(fname, main.IMAGE_NAME_RE)
                self.assertTrue(os.path.isfile(os.path.join(self.images_dir, fname)))
        self.assertEqual(sorted(os.listdir(self.vol)), ["config.json", "config_versions", "images"])

    def test_public_get_rejects_unsafe_and_private_files(self):
        self.use_volume()
        self.init()
        # volume 上的私人資料：接管狀態、對話記憶
        with open(os.path.join(self.vol, "human_state.json"), "w") as f:
            f.write('{"human_mode": {"Uprivate": 1}}')
        os.makedirs(os.path.join(self.vol, "history"))
        with open(os.path.join(self.vol, "history", "a.jsonl"), "w") as f:
            f.write("私人對話")
        os.makedirs(self.images_dir, exist_ok=True)
        with open(os.path.join(self.images_dir, "note.txt"), "w") as f:
            f.write("not an image")
        os.symlink(os.path.join(self.vol, "human_state.json"), os.path.join(self.images_dir, "link.png"))
        for path in ("/images/..%2Fhuman_state.json", "/images/..%2F..%2Fetc%2Fpasswd", "/images/note.txt",
                     "/images/link.png", "/images/.hidden.png", "/images/config.json", "/images/missing.png",
                     "/images/a%2Fb.png", "/images/human_state.json"):
            with self.subTest(path=path):
                r = self.call("get", path)
                self.assertNotEqual(r.status_code, 200)
                self.assertNotIn(b"Uprivate", r.content)
                self.assertNotIn("私人對話".encode(), r.content)

    def test_no_volume_upload_and_get(self):
        out = self.init()
        self.assertIn("[images] 警告：尚未接上儲存空間", out)
        r = self.upload("x.png", PNG)
        self.assertEqual(r.status_code, 503)
        self.assertIn("尚未接上儲存空間", r.json()["error"])
        self.assertEqual(self.call("get", "/images/x.png").status_code, 404)
        self.assert_no_github_writes()

    def test_existing_github_image_urls_still_work(self):
        self.use_volume()
        self.write_cfg(VOLUME_CFG)
        self.init()
        url = VOLUME_CFG["keyword_replies"][0]["image_url"]
        self.assertEqual(main.find_images_in_text("這是菜單"), [url])
        self.assertTrue(self.save(VOLUME_CFG).json()["ok"])
        self.assertEqual(self.read_cfg()["keyword_replies"][0]["image_url"], url)

    # ── 沒有 volume ─────────────────────────────────────────────
    def test_no_volume_memory_only(self):
        repo_before = sorted(os.listdir(base.REPO))
        self.net.github_auth = base.gh_file(base.REMOTE_CFG)
        out = self.startup()
        self.assertIsNone(main._config_path)
        self.assertIn("[config] 警告：尚未接上儲存空間（CONFIG_PATH / RAILWAY_VOLUME_MOUNT_PATH 未設定）", out)
        self.assertEqual(main._config, base.REMOTE_CFG)
        new_cfg = {"restaurant_info": "記憶體中的版本", "keyword_replies": []}
        r = self.save(new_cfg).json()
        self.assertEqual(r["ok"], False)
        self.assertIn("尚未接上儲存空間", r["error"])
        self.assertEqual(main._config, new_cfg)   # 保留在記憶體
        self.assertEqual(self.versions(), [])
        r = self.call("post", "/admin/versions/20260101T000000000000Z/restore", headers=HDR).json()
        self.assertFalse(r["ok"])
        self.assertIn("尚未接上儲存空間", r["error"])
        self.assertEqual(sorted(os.listdir(base.REPO)), repo_before)
        self.assert_no_github_writes()

    def test_admin_ui_shows_server_error(self):
        html = main.ADMIN_HTML
        self.assertIn("function saveFailed(r, fallback)", html)
        self.assertIn("r && r.error ? fallback + '：' + r.error", html)
        self.assertIn("data && data.error ? '（' + data.error + '）'", html)   # 上傳失敗顯示伺服器原因
        self.assertIn("'還原失敗：' + r.error", html)
        for fn in ("saveRules", "saveInfo"):
            body = html.split(f"function {fn}(")[1].split("\nfunction ")[0]
            self.assertIn("saveFailed(r,", body, fn)
        for fn in ("saveRule", "deleteRule", "moveRule"):   # 關鍵字的儲存都經過 saveRules
            body = html.split(f"function {fn}(")[1].split("\nfunction ")[0]
            self.assertIn("saveRules(", body, fn)

    # ── 不把私人資料放進設定 ────────────────────────────────────
    def test_private_data_not_in_config_or_images(self):
        self.use_volume()
        self.write_cfg(VOLUME_CFG)
        os.environ["HISTORY_DIR"] = os.path.join(self.vol, "history")
        main._human_state_path = os.path.join(self.vol, "human_state.json")
        self.startup()
        main.append_history("Uprivate-user", "user", "我的電話 0912")
        main.enable_human_mode("Uprivate-user")
        self.save(VOLUME_CFG)
        blob = json.dumps(self.read_cfg(), ensure_ascii=False)
        for f in self.version_files():
            with open(os.path.join(self.versions_dir, f), encoding="utf-8") as fh:
                blob += fh.read()
        for secret in ("Uprivate-user", "0912"):
            self.assertNotIn(secret, blob)
        self.assertFalse(os.path.exists(self.images_dir) and os.listdir(self.images_dir))


class FakeDown(ConnectionError):
    def __init__(self):
        super().__init__("down")


if __name__ == "__main__":
    unittest.main()
