"""圖文選單訊息在前文與摘要中的呈現（v1.13.1）。

情境：顧客點了圖文選單「預約團體用餐」（官方帳號自動回覆、象象沉默），之後問「請問公休日」。
模型只能把「請問公休日」當成要回答的訊息。沿用 test_rich_menu_skip 的 mock 環境：
Anthropic 連到本機假伺服器、MiniMax / LINE 都是假的，對話記憶放在暫存目錄。
"""
import os
import unittest

try:
    import test_llm as base
    import test_rich_menu_skip as rm
except ImportError:
    from tests import test_llm as base
    from tests import test_rich_menu_skip as rm

main = base.main
UID = rm.UID
REAL_ASK_LLM = main.ask_llm
BUTTON = "預約團體用餐"
QUESTION = "請問公休日"
NOTE = "（顧客點了圖文選單「預約團體用餐」，官方帳號已自動回覆，不需要再回答）"
EXPECTED = [{"role": "user", "content": f"{NOTE}\n【顧客目前的訊息】\n{QUESTION}"}]


def rec(role, content, **flags):
    return {"id": f"{role}-{content}", "role": role, "content": content, **flags}


class BuildMessagesTests(unittest.TestCase):
    def test_exact_scenario(self):
        msgs = main.build_llm_messages([rec("user", BUTTON, rich_menu=True)], QUESTION)
        self.assertEqual(msgs, EXPECTED)
        self.assertNotIn(f"{BUTTON}\n{QUESTION}", msgs[0]["content"])

    def test_after_earlier_conversation(self):
        hist = [rec("user", "你好"), rec("assistant", "您好～"), rec("user", BUTTON, rich_menu=True)]
        self.assertEqual(main.build_llm_messages(hist, QUESTION), [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "您好～"},
            *EXPECTED,
        ])

    def test_rich_menu_first_then_answered(self):
        # 圖文選單後已有一輪問答：上下文照樣呈現為已處理，目前訊息不需要標籤
        hist = [rec("user", BUTTON, rich_menu=True), rec("user", QUESTION), rec("assistant", "週一公休")]
        self.assertEqual(main.build_llm_messages(hist, "謝謝"), [
            {"role": "user", "content": f"{NOTE}\n{QUESTION}"},
            {"role": "assistant", "content": "週一公休"},
            {"role": "user", "content": "謝謝"},
        ])

    def test_muted_or_human_mode_rich_menu_records(self):
        for flags in ({"muted": True}, {"human_mode": True}):
            with self.subTest(flags=flags):
                msgs = main.build_llm_messages([rec("user", BUTTON, rich_menu=True, **flags)], QUESTION)
                self.assertEqual(msgs, EXPECTED)

    def test_without_rich_menu_unchanged(self):
        self.assertEqual(main.build_llm_messages([rec("user", "4"), rec("user", "30 人")], "下週六"),
                         [{"role": "user", "content": "4\n30 人\n下週六"}])

    def test_roles_alternate(self):
        hist = [rec("assistant", "歡迎"), rec("user", BUTTON, rich_menu=True), rec("user", "菜單", rich_menu=True),
                rec("assistant", "好的"), rec("user", BUTTON, rich_menu=True)]
        msgs = main.build_llm_messages(hist, QUESTION)
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles, ["user", "assistant", "user"])
        self.assertTrue(msgs[-1]["content"].endswith(f"\n【顧客目前的訊息】\n{QUESTION}"))
        self.assertTrue(msgs[0]["content"].startswith(NOTE))


class SummaryInputTests(unittest.TestCase):
    def test_rich_menu_marked_as_handled(self):
        text = main._format_for_summary([rec("user", BUTTON, rich_menu=True), rec("user", QUESTION),
                                         rec("assistant", "週一公休")])
        self.assertEqual(text.splitlines(), [
            "顧客點了圖文選單「預約團體用餐」（官方帳號已自動回覆，不需處理）",
            f"顧客：{QUESTION}",
            "客服：週一公休",
        ])
        self.assertNotIn(f"顧客：{BUTTON}", text)

    def test_summary_request_uses_marked_text(self):
        calls = []
        orig = main._summarize_claude
        main._summarize_claude = lambda content: calls.append(content) or "摘要"
        try:
            main.summarize_with_llm("", [rec("user", BUTTON, rich_menu=True, human_mode=True)])
        finally:
            main._summarize_claude = orig
        self.assertIn("顧客點了圖文選單「預約團體用餐」（官方帳號已自動回覆，不需處理）", calls[0])
        self.assertNotIn("人工接管中", calls[0])


class EndToEndTests(rm.RichMenuBase):
    """完整流程：webhook 收到圖文選單文字 → 記錄並沉默 → 問公休日 → Claude / MiniMax 收到的 messages。"""

    def setUp(self):
        super().setUp()
        main.ask_llm = REAL_ASK_LLM     # 用真正的 ask_llm，請求送到假 Anthropic / 假 MiniMax
        os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = self.tmp
        self.quiet(main.init_history)
        self.set_skip(BUTTON)

    def run_scenario(self):
        self.send_as(UID, BUTTON, token="t1")
        self.assertEqual(self.replies, [])
        self.assertEqual(self.flags(), [("user", BUTTON, True, None, None)])   # 記錄方式不變
        self.send_as(UID, QUESTION, token="t2")
        self.flush()

    def test_claude_receives_marked_messages(self):
        self.run_scenario()
        self.assertEqual(base.ANTH["requests"][-1]["body"]["messages"], EXPECTED)
        self.assertEqual([t for t, _ in self.replies], ["t2"])

    def test_minimax_receives_marked_messages(self):
        base.ANTH["script"].append("401")
        self.run_scenario()
        minimax = [p for p in self.net.posts if "minimax" in p["url"]]
        self.assertEqual(minimax[-1]["json"]["messages"][1:], EXPECTED)

    def test_existing_history_file_applies_automatically(self):
        # 升級前就存好的歷史檔（只有 rich_menu 旗標），不需轉換
        main.append_history(UID, "user", BUTTON, rich_menu=True)
        self.restart()
        self.set_skip(BUTTON)
        main.ask_llm = REAL_ASK_LLM
        self.send_as(UID, QUESTION, token="t2")
        self.flush()
        self.assertEqual(base.ANTH["requests"][-1]["body"]["messages"], EXPECTED)
        self.assertEqual(self.history()[0]["content"], BUTTON)   # 原始記錄完全不動


if __name__ == "__main__":
    unittest.main()
