"""人工接管狀態持久化測試（Railway Volume 上的 JSON 檔）。

沿用 test_human_mode 的 mock 環境：GitHub / LINE / Anthropic 全部是假的，不會送出任何真實請求。
每個測試都在自己的暫存目錄裡跑，並清掉 HUMAN_STATE_PATH / RAILWAY_VOLUME_MOUNT_PATH，
不受執行環境影響。
"""
import contextlib
import io
import json
import os
import shutil
import tempfile
import threading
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
UID = hm.UID
UID2 = "Utest-takeover-user-2"
PW = hm.PW
ENV_KEYS = ("HUMAN_STATE_PATH", "RAILWAY_VOLUME_MOUNT_PATH")


class HumanStateTests(hm.HumanTakeoverTests):
    def setUp(self):
        super().setUp()
        self._saved_env = {k: os.environ.pop(k, None) for k in ENV_KEYS}
        self._saved_path = main._human_state_path
        self.tmp = tempfile.mkdtemp(prefix="linebot-human-state-")
        self.path = os.path.join(self.tmp, "human_state.json")
        main._user_profiles[UID2] = "第二位顧客"

    def tearDown(self):
        main._human_state_path = self._saved_path
        for k, v in self._saved_env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)   # 只清測試自己建立的暫存目錄
        super().tearDown()

    # ── helpers ─────────────────────────────────────────────────
    def init(self) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            main.init_human_state()
        return out.getvalue()

    def use_path(self):
        os.environ["HUMAN_STATE_PATH"] = self.path
        self.init()

    def restart(self) -> str:
        """模擬重新部署：清空記憶體後重新載入。"""
        self._clear_state()
        main._user_profiles[UID] = "測試顧客"
        main._user_profiles[UID2] = "第二位顧客"
        return self.init()

    def read_file(self) -> dict:
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)

    def write_file(self, content: str):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(content)

    def quiet(self, fn, *a):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            fn(*a)
        return out.getvalue()

    # ── 路徑選擇 ────────────────────────────────────────────────
    def test_path_priority(self):
        vol = os.path.join(self.tmp, "vol")
        os.environ["HUMAN_STATE_PATH"] = self.path
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = vol
        self.assertEqual(main._resolve_human_state_path(), (self.path, "HUMAN_STATE_PATH"))

        os.environ["HUMAN_STATE_PATH"] = ""          # 空字串視為未設定
        self.assertEqual(main._resolve_human_state_path(),
                         (os.path.join(vol, "human_state.json"), "RAILWAY_VOLUME_MOUNT_PATH"))

        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = ""
        self.assertEqual(main._resolve_human_state_path(), (None, ""))

        del os.environ["HUMAN_STATE_PATH"], os.environ["RAILWAY_VOLUME_MOUNT_PATH"]
        self.assertEqual(main._resolve_human_state_path(), (None, ""))

    def test_volume_path_used_for_save(self):
        vol = os.path.join(self.tmp, "vol")
        os.makedirs(vol)
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = vol
        out = self.init()
        expected = os.path.join(vol, "human_state.json")
        self.assertIn(f"[human-state] persistence enabled path={expected} (from RAILWAY_VOLUME_MOUNT_PATH)", out)
        self.enable()
        self.assertIn(UID, json.loads(Path(expected).read_text(encoding="utf-8"))["human_mode"])

    # ── 沒有 volume ─────────────────────────────────────────────
    def test_no_volume_keeps_memory_only(self):
        out = self.init()
        self.assertIsNone(main._human_state_path)
        self.assertIn("persistence disabled", out)
        self.enable()
        self.assertTrue(main.is_human_mode(UID))
        self.assertEqual(os.listdir(self.tmp), [])   # 沒寫任何檔案
        self.restart()
        self.assertFalse(main.is_human_mode(UID))    # 維持原本只存在記憶體的行為

    # ── 載入與儲存 ──────────────────────────────────────────────
    def test_save_and_reload(self):
        self.use_path()
        main._recent_users[UID] = {"last_msg": "我要訂位", "timestamp": 1700000000.0}
        self.enable(3 * hm.DAY)
        main._recent_users[UID2] = {"last_msg": "有包廂嗎", "timestamp": 1700000100.0}
        self.quiet(main.enable_human_mode, UID2)
        started = main._human_mode[UID2]

        data = self.read_file()
        self.assertEqual(set(data["human_mode"]), {UID, UID2})
        self.assertEqual(data["takeover_users"][UID2]["last_msg"], "有包廂嗎")

        out = self.restart()
        self.assertIn("[human-state] loaded active=2 records=2", out)
        self.assertNotIn("有包廂嗎", out)   # 日誌不印檔案內容
        self.assertNotIn(UID, out)
        self.assertTrue(main.is_human_mode(UID) and main.is_human_mode(UID2))
        self.assertEqual(main._human_mode[UID2], started)
        humans = self.list_humans()
        self.assertEqual(humans[UID2]["display_name"], "第二位顧客")
        self.assertEqual(humans[UID2]["last_msg"], "有包廂嗎")
        self.assertTrue(humans[UID]["human_mode"])
        self.assertEqual(list(humans), [UID2, UID])   # 依時間排序正常

    def test_admin_enable_endpoint_persists(self):
        self.use_path()
        with contextlib.redirect_stdout(io.StringIO()):
            r = self.client().post(f"/admin/humans/{UID}", headers=PW)
        self.assertEqual(r.json(), {"ok": True})
        self.restart()
        self.assertTrue(main.is_human_mode(UID))

    def test_messages_ignored_after_reload(self):
        self.use_path()
        self.enable(5 * hm.DAY)
        self.restart()
        self.send("請問還有位子嗎？")
        self.assertNotIn(UID, main._pending_messages)
        self.assertEqual(self.replies, [])

    def test_startup_log(self):
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = self.tmp
        out = self.startup()
        self.assertIn(f"[human-state] persistence enabled path={self.path} (from RAILWAY_VOLUME_MOUNT_PATH)", out)
        self.assertIn("[human-state] 檔案尚不存在，以空狀態啟動", out)

    def test_loaded_records_missing_fields_still_listable(self):
        self.write_file(json.dumps({
            "human_mode": {UID: 1700000000.0, "": 1, UID2: "bad"},
            "takeover_users": {UID2: {"last_msg": 5}, "Ux": "bad"},
        }))
        os.environ["HUMAN_STATE_PATH"] = self.path
        out = self.init()
        self.assertIn("loaded active=1 records=2 skipped=3", out)
        humans = self.list_humans()
        self.assertTrue(humans[UID]["human_mode"])
        self.assertEqual(humans[UID]["timestamp"], 1700000000.0)
        self.assertFalse(humans[UID2]["human_mode"])
        self.assertEqual(humans[UID2]["last_msg"], "")

    # ── 各種解除方式後重新載入 ─────────────────────────────────
    def test_admin_release_then_reload(self):
        self.use_path()
        self.enable(5 * hm.DAY)
        with contextlib.redirect_stdout(io.StringIO()):
            self.client().delete(f"/admin/humans/{UID}", headers=PW)
        self.restart()
        self.assertFalse(main.is_human_mode(UID))
        self.assertFalse(self.list_humans()[UID]["human_mode"])   # 記錄保留

    def test_customer_done_then_reload(self):
        self.use_path()
        self.enable(5 * hm.DAY)
        self.send(main.DONE_KEYWORD, token="done-token")
        self.restart()
        self.assertFalse(main.is_human_mode(UID))
        self.assertIn(UID, self.list_humans())

    def test_admin_remove_then_reload(self):
        self.use_path()
        self.enable(5 * hm.DAY)
        with contextlib.redirect_stdout(io.StringIO()):
            self.client().delete(f"/admin/humans/{UID}/remove", headers=PW)
        self.assertEqual(self.read_file()["takeover_users"], {})
        self.restart()
        self.assertFalse(main.is_human_mode(UID))
        self.assertNotIn(UID, self.list_humans())

    # ── 原子寫入 ────────────────────────────────────────────────
    def test_atomic_write_no_temp_left(self):
        self.use_path()
        self.enable()
        self.assertEqual(os.listdir(self.tmp), ["human_state.json"])

    def test_replace_failure_keeps_original_and_memory(self):
        self.use_path()
        self.enable()
        before = Path(self.path).read_bytes()
        with mock.patch.object(main.os, "replace", side_effect=OSError("disk full")):
            out = self.quiet(main.disable_human_mode, UID)
        self.assertIn("[human-state] 警告：寫入失敗", out)
        self.assertEqual(Path(self.path).read_bytes(), before)        # 原檔不變
        self.assertEqual(os.listdir(self.tmp), ["human_state.json"])  # 暫存檔已清掉
        self.assertFalse(main.is_human_mode(UID))                     # 記憶體狀態保留

    def test_write_failure_does_not_break_request(self):
        self.use_path()
        with mock.patch.object(main, "_atomic_write_json", side_effect=PermissionError("denied")):
            with contextlib.redirect_stdout(io.StringIO()):
                r = self.client().post(f"/admin/humans/{UID}", headers=PW)
        self.assertEqual(r.json(), {"ok": True})
        self.assertTrue(main.is_human_mode(UID))

    def test_concurrent_saves_keep_all_users(self):
        self.use_path()
        uids = [f"Uconcurrent-{i}" for i in range(20)]
        for u in uids:
            main._user_profiles[u] = ""
        with contextlib.redirect_stdout(io.StringIO()):
            threads = [threading.Thread(target=main.enable_human_mode, args=(u,)) for u in uids]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(set(self.read_file()["human_mode"]), set(uids))
        self.restart()
        self.assertEqual(set(main._human_mode), set(uids))

    # ── 損壞 / 缺檔 / 無法讀取 ──────────────────────────────────
    def test_missing_file(self):
        os.environ["HUMAN_STATE_PATH"] = self.path
        out = self.init()
        self.assertIn("檔案尚不存在", out)
        self.assertEqual(main._human_mode, {})
        self.enable()
        self.assertIn(UID, self.read_file()["human_mode"])

    def test_missing_directory_created_on_save(self):
        self.path = os.path.join(self.tmp, "sub", "dir", "human_state.json")
        self.use_path()
        self.enable()
        self.assertIn(UID, self.read_file()["human_mode"])

    def test_corrupt_json_backed_up(self):
        for bad in ("{not json", "[]", '{"human_mode": []}', '{"takeover_users": "x"}', "null"):
            with self.subTest(bad=bad):
                for f in os.listdir(self.tmp):
                    os.unlink(os.path.join(self.tmp, f))
                self._clear_state()
                self.write_file(bad)
                os.environ["HUMAN_STATE_PATH"] = self.path
                out = self.init()
                self.assertIn("檔案損壞", out)
                self.assertNotIn(bad, out)
                self.assertEqual(main._human_mode, {})
                backups = [f for f in os.listdir(self.tmp) if ".corrupt-" in f]
                self.assertEqual(len(backups), 1)
                self.assertEqual(Path(self.tmp, backups[0]).read_text(encoding="utf-8"), bad)
                # 之後正常寫入覆蓋，備份不會被刪
                self.enable()
                self.assertIn(UID, self.read_file()["human_mode"])
                self.assertTrue(os.path.exists(os.path.join(self.tmp, backups[0])))

    def test_unreadable_file(self):
        os.makedirs(self.path)   # 路徑是資料夾 → 讀取失敗
        os.environ["HUMAN_STATE_PATH"] = self.path
        out = self.init()
        self.assertIn("無法讀取檔案", out)
        out = self.quiet(main.enable_human_mode, UID)
        self.assertIn("寫入失敗", out)
        self.assertTrue(main.is_human_mode(UID))

    def test_backup_failure_does_not_crash(self):
        self.write_file("{broken")
        os.environ["HUMAN_STATE_PATH"] = self.path
        with mock.patch.object(main.shutil, "copy2", side_effect=OSError("ro")):
            out = self.init()
        self.assertIn("無法備份", out)
        self.assertIn("檔案損壞", out)

    # ── 不會寫入 GitHub / repo config.json ─────────────────────
    def test_never_writes_github_or_config(self):
        self.use_path()
        main._recent_users[UID] = {"last_msg": "私人訊息", "timestamp": 1.0}
        self.enable()
        self.send(main.DONE_KEYWORD)
        with contextlib.redirect_stdout(io.StringIO()):
            self.client().post(f"/admin/humans/{UID}", headers=PW)
            self.client().delete(f"/admin/humans/{UID}", headers=PW)
            self.client().delete(f"/admin/humans/{UID}/remove", headers=PW)
        self.assertEqual(self.net.puts, [])
        self.assertFalse([p for p in self.net.posts if "github" in p["url"]])
        self.assertNotIn(UID, json.dumps(main._config, ensure_ascii=False))
        self.assertNotIn(UID, base.LOCAL_CONFIG.read_text(encoding="utf-8"))

    def test_refuses_repo_config_path(self):
        os.environ["HUMAN_STATE_PATH"] = str(base.LOCAL_CONFIG)
        out = self.init()
        self.assertIsNone(main._human_state_path)
        self.assertIn("拒絕使用", out)
        self.enable()   # 不會寫進 config.json（tearDownClass 也會比對 hash）
        self.assertNotIn(UID, base.LOCAL_CONFIG.read_text(encoding="utf-8"))


# 只借用父類別的 helper，父類別的測試已在 test_human_mode 跑過，這裡不重複
for _name in dir(hm.HumanTakeoverTests):
    if _name.startswith("test_") and _name not in HumanStateTests.__dict__:
        setattr(HumanStateTests, _name, None)


if __name__ == "__main__":
    unittest.main()
