"""v1.11.0 後台前端：餐廳資料段落排序、關鍵字規則排序、多張照片編輯的測試。

後台 JavaScript 從 ADMIN_HTML 取出，用 node 的 vm 搭配假的 document / fetch 執行，
不開瀏覽器、不連任何網路。沒有 node 時略過（語法檢查也一樣）。
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

try:
    import test_llm as base
except ImportError:
    from tests import test_llm as base

main = base.main
NODE = shutil.which("node")

HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const scenario = fs.readFileSync(process.argv[3], 'utf8');
function el() {
  const s = new Set();
  return { value: '', textContent: '', innerHTML: '', disabled: false, style: {}, dataset: {}, placeholder: '',
    classList: { add: c => s.add(c), remove: c => s.delete(c), contains: c => s.has(c),
                 toggle: (c, f) => { if (f === undefined) f = !s.has(c); f ? s.add(c) : s.delete(c); return f; } },
    addEventListener() {}, querySelector: () => el(), querySelectorAll: () => [], appendChild() {}, focus() {}, select() {} };
}
const els = {};
const ctx = { console, setTimeout, clearTimeout, Promise, JSON, alerts: [],
  document: { getElementById: id => els[id] || (els[id] = el()), querySelectorAll: () => [], createElement: () => el() },
  FormData: class { append() {} } };
ctx.alert = m => ctx.alerts.push(m);
ctx.confirm = () => true;
ctx.els = els;
vm.createContext(ctx);
vm.runInContext(src, ctx);
vm.runInContext('globalThis.__done = (async () => {\n' + scenario + '\n})();', ctx);
ctx.__done.then(out => { process.stdout.write(JSON.stringify(out)); },
                e => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
"""


def admin_js() -> str:
    html = main.ADMIN_HTML
    return html[html.index("<script>") + len("<script>"):html.rindex("</script>")]


@unittest.skipUnless(NODE, "需要 node 才能測試後台 JavaScript")
class AdminJsBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="linebot-admin-js-")
        cls.js = os.path.join(cls.tmp, "admin.js")
        cls.harness = os.path.join(cls.tmp, "harness.js")
        with open(cls.js, "w", encoding="utf-8") as f:
            f.write(admin_js())
        with open(cls.harness, "w", encoding="utf-8") as f:
            f.write(HARNESS)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)   # 只清測試自己建立的暫存目錄

    def run_js(self, scenario: str):
        path = os.path.join(self.tmp, "scenario.js")
        with open(path, "w", encoding="utf-8") as f:
            f.write(scenario)
        r = subprocess.run([NODE, self.harness, self.js, path], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def parse(self, text):
        return self.run_js(f"return parseInfoSections({json.dumps(text)});")

    def rebuild(self, text, order=None, edits=None):
        """parse → （依 order 重排、套用 edits）→ buildInfoText。"""
        return self.run_js(f"""
            let s = parseInfoSections({json.dumps(text)});
            const order = {json.dumps(order)};
            if (order) s = order.map(i => s[i]);
            const edits = {json.dumps(edits or {})};
            s = s.map(x => Object.assign({{}}, x, edits[x.origIndex] || {{}}));
            return buildInfoText(s);""")


class JsSyntaxTests(AdminJsBase):
    def test_admin_js_syntax(self):
        r = subprocess.run([NODE, "--check", self.js], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)


# ── 餐廳資料解析與排序 ────────────────────────────────────────────
INFO = "你是象象\n\n## 基本資料\n- 地址\n\n## 價格\n- 12880\n##場地\n- 包廂\n### 小標題\n- 內容\n\n## 回覆規則\n1. 問\n"


class InfoParserTests(AdminJsBase):
    def test_heading_without_space(self):
        titles = [s["title"] for s in self.parse(INFO)]
        self.assertEqual(titles, ["人設與指示", "基本資料", "價格", "場地", "回覆規則"])
        venue = self.parse(INFO)[3]
        self.assertEqual(venue["heading"], "##場地")
        self.assertIn("### 小標題", venue["content"])   # ### 不當作段落

    def test_triple_hash_and_bare_hashes_not_sections(self):
        text = "人設\n###不是段落\n##\n## 真的段落\n內容"
        self.assertEqual([s["title"] for s in self.parse(text)], ["人設與指示", "真的段落"])
        self.assertEqual(self.parse(text)[0]["content"], "人設\n###不是段落\n##")

    def test_unchanged_roundtrip_exact(self):
        for text in (INFO, "", "## 開頭\n內容", "人設\n\n\n## A\n\n\n## B", "## A\n## B\n", "  前面空白\n## A\n  縮排\n\n"):
            self.assertEqual(self.rebuild(text), text, repr(text))

    def test_roundtrip_real_config(self):
        text = base.LOCAL_CONFIG and json.loads(base.LOCAL_CONFIG.read_text(encoding="utf-8"))["restaurant_info"]
        self.assertEqual(self.rebuild(text), text)
        self.assertIn("場地", [s["title"] for s in self.parse(text)])

    def test_reorder_keeps_all_text_and_persona_first(self):
        out = self.rebuild(INFO, order=[0, 3, 1, 4, 2])
        self.assertTrue(out.startswith("你是象象\n"))
        self.assertEqual([s["title"] for s in self.parse(out)], ["人設與指示", "場地", "基本資料", "回覆規則", "價格"])
        self.assertEqual(sorted(out.replace("\n", "")), sorted(INFO.replace("\n", "")), "不可遺失任何文字")
        self.assertIn("##場地\n- 包廂\n### 小標題\n- 內容\n\n## 基本資料", out)   # 原本的標題格式保留
        self.assertIn("1. 問\n\n## 價格", out)   # 原本在最後的段落移上來後補空行
        # 搬回原本順序就跟原文一模一樣
        parsed = self.parse(out)
        back = self.run_js(f"""
            const s = parseInfoSections({json.dumps(out)});
            return buildInfoText([s[0], s[2], s[4], s[1], s[3]]);""")
        self.assertEqual([x["title"] for x in self.parse(back)], ["人設與指示", "基本資料", "價格", "場地", "回覆規則"])
        self.assertEqual(len(parsed), 5)

    def test_unsaved_edits_kept_when_reordering(self):
        out = self.rebuild(INFO, order=[0, 2, 1, 3, 4], edits={2: {"content": "- 12880\n- 14880（新增）"},
                                                                3: {"title": "場地介紹"}})
        self.assertIn("## 價格\n- 12880\n- 14880（新增）\n\n## 基本資料", out)
        self.assertIn("## 場地介紹\n- 包廂", out)   # 改了標題才換成「## 」格式
        self.assertNotIn("##場地\n", out)

    def test_new_section(self):
        out = self.run_js(f"""
            const s = parseInfoSections({json.dumps(INFO)});
            s.splice(2, 0, {{ persona: false, title: '新段落', origTitle: null, heading: null, content: '新內容',
                             origContent: '', trail: '', origRaw: '', origHasBody: false, origIndex: null }});
            return buildInfoText(s);""")
        self.assertIn("- 地址\n\n## 新段落\n新內容\n\n## 價格", out)


# ── 前端行為（假 DOM） ───────────────────────────────────────────
SETUP = """
config = { restaurant_info: 'SERVER_INFO', keyword_replies: [
  { id: 'a', keywords: ['12880'], message_type: 'image', text: '', image_urls: ['https://x/1.jpg'], note: 'keep' },
  { id: 'b', keywords: ['14880'], message_type: 'image', text: '', image_url: 'https://x/old.jpg' },
  { id: 'c', keywords: ['停車'], message_type: 'text', text: '後面' } ] };
const SERVER = JSON.parse(JSON.stringify(config));
const posts = [];
let infoRenders = 0;
renderInfoSections = () => { infoRenders++; };
const flush = () => new Promise(r => setTimeout(r, 0));
"""


class KeywordOrderJsTests(AdminJsBase):
    def test_move_success_keeps_unsaved_info(self):
        out = self.run_js(SETUP + """
            setInfoDirty(true);
            api = (p, m, b) => { if (m === 'POST') { posts.push(JSON.parse(JSON.stringify(b))); return Promise.resolve({ ok: true }); }
                                 return Promise.resolve(SERVER); };
            moveRule(2, -1);
            moveRule(1, -1);   // 儲存中：忽略
            await flush(); await flush();
            return { posts, ids: config.keyword_replies.map(r => r.id), infoRenders, infoDirty };""")
        self.assertEqual(len(out["posts"]), 1)
        self.assertEqual([r["id"] for r in out["posts"][0]["keyword_replies"]], ["a", "c", "b"])
        self.assertEqual(out["posts"][0]["restaurant_info"], "SERVER_INFO")   # 不會帶走畫面上未儲存的餐廳資料
        self.assertEqual(out["ids"], ["a", "c", "b"])
        self.assertEqual(out["infoRenders"], 0)
        self.assertTrue(out["infoDirty"])

    def test_move_failure_reverts_and_syncs(self):
        out = self.run_js(SETUP + """
            setInfoDirty(true);
            let gets = 0;
            api = (p, m, b) => { if (m === 'POST') return Promise.resolve({ ok: false, error: '寫入失敗' });
                                 gets++; return Promise.resolve(SERVER); };
            moveRule(0, 1);
            await flush(); await flush(); await flush();
            return { ids: config.keyword_replies.map(r => r.id), gets, infoRenders, infoDirty, saving: configSaving };""")
        self.assertEqual(out["ids"], ["a", "b", "c"])
        self.assertEqual(out["gets"], 1, "失敗後與伺服器同步")
        self.assertEqual(out["infoRenders"], 0)
        self.assertTrue(out["infoDirty"])
        self.assertFalse(out["saving"])

    def test_move_network_error_reverts(self):
        out = self.run_js(SETUP + """
            api = (p, m) => m === 'POST' ? Promise.reject(new Error('offline')) : Promise.reject(new Error('offline'));
            moveRule(1, 1);
            await flush(); await flush();
            return config.keyword_replies.map(r => r.id);""")
        self.assertEqual(out, ["a", "b", "c"])

    def test_info_save_failure_keeps_screen(self):
        out = self.run_js(SETUP + """
            setInfoDirty(true);
            api = (p, m, b) => { if (m === 'POST') { posts.push(b); return Promise.resolve({ ok: false, error: 'x' }); }
                                 return Promise.resolve(SERVER); };
            saveInfo();
            await flush(); await flush();
            return { infoRenders, infoDirty, note: els.infoUnsaved.textContent, ids: posts[0].keyword_replies.map(r => r.id) };""")
        self.assertEqual(out["infoRenders"], 0)
        self.assertTrue(out["infoDirty"])
        self.assertIn("儲存失敗", out["note"])
        self.assertEqual(out["ids"], ["a", "b", "c"])


class PhotoEditorJsTests(AdminJsBase):
    def test_old_rule_opens_with_one_photo_and_saves_list(self):
        out = self.run_js(SETUP + """
            api = (p, m, b) => { if (m === 'POST') { posts.push(JSON.parse(JSON.stringify(b))); return Promise.resolve({ ok: true }); }
                                 return Promise.resolve(SERVER); };
            editRule(1);
            const opened = modalImages.slice();
            els.fImageUrl.value = 'https://x/new.jpg';   // 貼了網址還沒按「加入網址」
            els.fKeywords.value = '14880';
            els.fType.value = 'image';
            saveRule();
            await flush(); await flush();
            return { opened, rule: posts[0].keyword_replies[1] };""")
        self.assertEqual(out["opened"], ["https://x/old.jpg"])
        self.assertEqual(out["rule"]["image_urls"], ["https://x/old.jpg", "https://x/new.jpg"])
        self.assertEqual(out["rule"]["image_url"], "https://x/old.jpg")
        self.assertEqual(out["rule"]["id"], "b")

    def test_edit_keeps_other_fields_and_order_changes(self):
        out = self.run_js(SETUP + """
            api = (p, m, b) => { if (m === 'POST') { posts.push(JSON.parse(JSON.stringify(b))); return Promise.resolve({ ok: true }); }
                                 return Promise.resolve(SERVER); };
            editRule(0);
            modalImages.push('https://x/2.jpg', 'https://x/3.jpg');
            moveImage(2, -1);
            removeImage(0);
            els.fKeywords.value = '12880';
            els.fType.value = 'image';
            saveRule();
            await flush(); await flush();
            return posts[0].keyword_replies[0];""")
        self.assertEqual(out["image_urls"], ["https://x/3.jpg", "https://x/2.jpg"])
        self.assertEqual(out["note"], "keep")

    def test_url_checks_and_limit(self):
        out = self.run_js(SETUP + """
            editRule(0);
            const res = [];
            for (const u of ['http://x/a.jpg', 'https://x/1.jpg', 'https://x/2.jpg', 'https://x/3.jpg', 'https://x/4.jpg', 'https://x/5.jpg', 'https://x/6.jpg']) {
              els.fImageUrl.value = u; res.push(addImageUrl());
            }
            return { res, n: modalImages.length, full: els.fImageFile.disabled, status: els.uploadStatus.textContent };""")
        self.assertEqual(out["res"], [False, False, True, True, True, True, False])
        self.assertEqual(out["n"], 5)
        self.assertTrue(out["full"])
        self.assertIn("最多 5 張", out["status"])

    def test_multi_upload_respects_limit(self):
        out = self.run_js(SETUP + """
            let k = 0;
            fetch = () => Promise.resolve({ json: () => Promise.resolve({ ok: true, url: 'https://x/u' + (++k) + '.jpg' }) });
            editRule(0);
            modalImages.push('https://x/2.jpg', 'https://x/3.jpg');
            await handleUpload({ target: { files: [{ name: 'a.jpg' }, { name: 'a.jpg' }, { name: 'c.jpg' }, { name: 'd.jpg' }], value: '' } });
            return { imgs: modalImages, status: els.uploadStatus.textContent, uploads: k };""")
        self.assertEqual(out["imgs"], ["https://x/1.jpg", "https://x/2.jpg", "https://x/3.jpg", "https://x/u1.jpg", "https://x/u2.jpg"])
        self.assertEqual(out["uploads"], 2)
        self.assertIn("略過 2 張", out["status"])
        self.assertIn("不會互相覆蓋", out["status"])

    def test_upload_after_cancel_not_added_to_other_rule(self):
        out = self.run_js(SETUP + """
            let resolveUpload;
            fetch = () => new Promise(r => { resolveUpload = r; });
            editRule(0);
            const p = handleUpload({ target: { files: [{ name: 'late.jpg' }], value: '' } });
            await flush();
            closeModal();
            editRule(2);   // 改編輯別條規則
            resolveUpload({ json: () => Promise.resolve({ ok: true, url: 'https://x/late.jpg' }) });
            await p; await flush();
            return { imgs: modalImages, rules: config.keyword_replies };""")
        self.assertEqual(out["imgs"], [])
        self.assertNotIn("late.jpg", json.dumps(out["rules"]))

    def test_upload_failure_adds_nothing(self):
        out = self.run_js(SETUP + """
            let n = 0;
            fetch = () => (++n === 1 ? Promise.reject(new Error('offline'))
                                     : Promise.resolve({ json: () => Promise.resolve({ ok: false, error: '檔案不是圖片' }) }));
            editRule(0);
            await handleUpload({ target: { files: [{ name: 'a.jpg' }, { name: 'b.txt' }], value: '' } });
            return { imgs: modalImages, status: els.uploadStatus.textContent, inflight: uploadsInFlight };""")
        self.assertEqual(out["imgs"], ["https://x/1.jpg"])
        self.assertIn("上傳失敗", out["status"])
        self.assertIn("檔案不是圖片", out["status"])
        self.assertEqual(out["inflight"], 0)

    def test_save_blocked_while_uploading(self):
        out = self.run_js(SETUP + """
            fetch = () => new Promise(() => {});
            api = (p, m, b) => { posts.push(b); return Promise.resolve({ ok: true }); };
            editRule(0);
            handleUpload({ target: { files: [{ name: 'slow.jpg' }], value: '' } });
            await flush();
            els.fKeywords.value = '12880';
            saveRule();
            return { posts: posts.length, alerts };""")
        self.assertEqual(out["posts"], 0)
        self.assertIn("上傳中", out["alerts"][0])


if __name__ == "__main__":
    unittest.main()
