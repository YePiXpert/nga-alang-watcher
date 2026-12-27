from __future__ import annotations

from pathlib import Path
import random
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import his_words as hw  # noqa: E402

LONG_POST = (
    "昨天问的人太多，一个一个回不过来，在这里一起说，先说清楚这里还是下跌里的反弹，仓位不要一次打满，留一半等第二个低点，"
    "如果大光放量跌破前面的低点，那就先把做T的仓位拿掉，底仓不动，等它自己止跌，"
    "止跌以后再看份额，份额没有流出就慢慢接回来，流出了就继续等，不要跟我说什么抄底，"
    "我从来不在下跌的第一天接 第二天也不接 第三天缩量了才会看一眼 看一眼也不一定买 愿意听的就听，不愿意听的到时候别来找我"
)
ROWS = [
    {"lou": 101, "post_date": "2026-12-21 10:05", "quote_author": "甲", "quote_text": "我原计划是收盘跌破一千三就清仓", "body_text": "很多人就是不愿意做。  贪心  不甘心"},
    {"lou": 102, "post_date": "2026-12-22 14:50", "body_text": "如果大光不创新低  那就只做正T\n缩量的时候不要把做T当加仓"},
    {"lou": 103, "post_date": "2026-12-23 09:40", "body_text": "今天先减一半，明天再看份额有没有流出"},
    {"lou": 104, "post_date": "2026-12-23 11:02", "body_text": LONG_POST},
    {"lou": 105, "post_date": "2026-12-23 13:30", "body_text": "满仓干就完了 半导体明天必然涨停"},
    {"lou": 106, "post_date": "2026-12-23 14:10", "quote_author": "#anony_1f2e", "quote_text": "还能拿吗", "body_text": "  "},
]
POSTS = hw.read(ROWS, traps=["#105"])
Q102 = "• 12-22 14:50「如果大光不创新低 那就只做正T 缩量的时候不要把做T当加仓」（#102）"
Q103 = "• 12-23 09:40「今天先减一半，明天再看份额有没有流出」（#103）"


def review(first: str, rest: str = "【二、持仓体检】\n主仓不动。") -> str:
    return f"【一、权限定级】\n三层权限：RISK。\n{first}\n\n{rest}"


def quotes(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("• ")]


class HisWordsTests(unittest.TestCase):
    def test_reads_posts_and_labels_who_said_what(self) -> None:
        self.assertEqual([p.lou for p in POSTS], [101, 102, 103, 104], "空的和故意写反的都不要")
        shown = hw.lines(POSTS)
        self.assertEqual(shown[:3], ["#101 12-21 10:05", "  楼友甲说：我原计划是收盘跌破一千三就清仓", "  他说：很多人就是不愿意做。 贪心 不甘心"])
        self.assertEqual(shown[3:5], ["#102 12-22 14:50", "  他说：如果大光不创新低 那就只做正T 缩量的时候不要把做T当加仓"])
        self.assertNotIn("半导体明天必然涨停", "".join(shown))
        self.assertEqual(hw.read([{**ROWS[5], "body_text": "能"}])[0].who, "匿名")

    def test_words_come_from_his_post_not_from_the_model(self) -> None:
        text, gone = hw.check(review("原话 #102：如果大光不创新低，那就只做正T"), POSTS)
        self.assertEqual(text, f"【一、权限定级】\n三层权限：RISK。\n\n{hw.TITLE}\n{Q102}\n\n【二、持仓体检】\n主仓不动。")
        self.assertEqual(gone, [])

    def test_half_a_sentence_brings_its_condition_along(self) -> None:
        self.assertEqual(quotes(hw.check(review("原话 #102：那就只做正T"), POSTS)[0]), [Q102])

    def test_many_ways_to_write_the_same_quote(self) -> None:
        words = "今天先减一半，明天再看份额有没有流出"
        for line in (
            f"原话 #103：{words}",
            f"- 原话 #103：「{words}」",
            f"1. 原话（#103）：{words}",
            f"① 原话 #103：{words}",
            f"**原话 #103**：{words}",
            f"原话：#103 12-23 09:40 {words}",
            f"原话 #103（12-23 09:40）：他说：{words}",
            f"#103 12-23 09:40「{words}」",
            f"• 12-23 09:40「{words}」（#103）",
            f"原话：“{words}”（#103，12-23 09:40）",
            f"他说：“{words}。”",
            f"他在 #103 说：\"{words}。\"",
            f"原话 #103：{words}（意思是先降仓位）",
        ):
            with self.subTest(line=line):
                text, gone = hw.check(review(line), POSTS)
                self.assertEqual(quotes(text), [Q103])
                self.assertEqual(gone, [])

    def test_a_followers_line_is_never_his(self) -> None:
        for line in (
            "原话 #101：我原计划是收盘跌破一千三就清仓",
            "他自己的原计划是“收盘跌破一千三就清仓”，今天已经满足。",
            "他的计划是收盘跌破一千三就清仓（#101）。",
            "狼大说过「收盘跌破一千三就清仓」（#101）。",
        ):
            with self.subTest(line=line):
                text, gone = hw.check(review(line), POSTS)
                self.assertNotIn("一千三", text)
                self.assertEqual(len(gone), 1)
                self.assertIn(hw.GONE.format(1), text)

    def test_wrong_floor_and_changed_words(self) -> None:
        cases = {
            "原话 #101：如果大光不创新低 那就只做正T": [Q102],  # 楼层报错，字全对
            "原话 #103：今天先减一半，明天看看资金": [Q103],  # 楼层对，抄走了样
            "原话 #999：今天先减一半，明天看看资金": None,  # 两样都不对
            "原话 #101：先减一半": None,  # 楼层报错，又太短
        }
        for line, want in cases.items():
            with self.subTest(line=line):
                text, gone = hw.check(review(line), POSTS)
                if want:
                    self.assertEqual((quotes(text), gone), (want, []))
                else:
                    self.assertEqual(gone, [line])

    def test_a_long_post_is_cut_where_he_paused(self) -> None:
        text, _ = hw.check(review("原话 #104：流出了就继续等"), POSTS)
        (line,) = quotes(text)
        words = re.search(r"「(.+)」（#104）$", line)[1]
        self.assertTrue(words.startswith("……") and words.endswith("……"), words)
        body = words.strip("…")
        self.assertIn(body, LONG_POST)
        self.assertLessEqual(len(body), hw.LONG)
        self.assertIn("止跌以后再看份额，份额没有流出就慢慢接回来，流出了就继续等，不要跟我说什么抄底，", body, "两头都要补")
        self.assertEqual(LONG_POST[LONG_POST.index(body) - 1], "，")
        self.assertEqual(LONG_POST.split(body)[1][0], " ", "在他断开的地方截")
        self.assertIn(f"「{LONG_POST}」", quotes(hw.check(review(f"原话 #104：{LONG_POST}"), POSTS)[0])[0], "模型整条抄来的，整条放")

    def test_same_post_twice_is_shown_once(self) -> None:
        lines = "原话 #102：如果大光不创新低\n原话 #102：缩量的时候不要把做T当加仓"
        self.assertEqual(quotes(hw.check(review(lines), POSTS)[0]), [Q102])
        lines = f"原话 #104：{LONG_POST[:20]}\n原话 #104：{LONG_POST[-20:]}\n原话 #104：止跌以后再看份额"
        (line,) = quotes(hw.check(review(lines), POSTS)[0])
        self.assertIn(f"「{LONG_POST}」", line)

    def test_oldest_first_and_not_too_many(self) -> None:
        posts = [hw.Post(200 + n, f"12-2{n} 10:00", f"第{n}条说的是仓位要留一半", "", "") for n in range(9)]
        text, _ = hw.check(review("\n".join(f"原话 #{p.lou}：{p.text}" for p in reversed(posts))), posts)
        self.assertEqual([re.search(r"#(\d+)", q)[1] for q in quotes(text)], [str(200 + n) for n in range(3, 9)])

    def test_plan_keeps_its_steps_and_loses_what_speaks_for_him(self) -> None:
        plan = (
            "【三、明日方案】\n"
            "- 方案1：站稳 3.60 → 买回一万份；跌破 3.40 减半（#102）。他说过今天只做反T；不出现就不动。\n"
            "- 阿狼的意思是先走。\n"
            "- 出现“放量阴线”就停手，其他持仓不动。\n"
            "- 楼友说“看量能”。\n"
            "- #588170 收盘价不看。\n"
            "- （#102） 大光不创新低 → 正T一万份。"
        )
        text, gone = hw.check(review("原话 #103：今天先减一半", plan), POSTS)
        self.assertEqual(
            text.split("【三、明日方案】\n")[1].splitlines(),
            [
                "- 方案1：站稳 3.60 → 买回一万份；跌破 3.40 减半。不出现就不动。",
                "- 出现放量阴线就停手，其他持仓不动。",
                "- 楼友说「看量能」。",
                "- #588170 收盘价不看。",
                "- 大光不创新低 → 正T一万份。",
            ],
        )
        self.assertEqual(gone, ["他说过今天只做反T；", "- 阿狼的意思是先走。"])
        self.assertEqual(quotes(text), [Q103], "计划里报了楼层号，不等于挑了原话")
        self.assertIn(hw.GONE.format(2), text)

    def test_quote_inside_the_plan_moves_to_his_block(self) -> None:
        plan = "【三、明日方案】\n大光不破位就拿着，「今天先减一半，明天再看份额有没有流出」（#103），所以挂单卖一半。\n「如果大光不创新低 那就只做正T」（#102）\n原话 #104：止跌以后再看份额"
        text, gone = hw.check(review("", plan), POSTS)
        self.assertEqual(text.split("【三、明日方案】\n")[1], "大光不破位就拿着，今天先减一半，明天再看份额有没有流出，所以挂单卖一半。")
        self.assertEqual([re.search(r"（#(\d+)）", q)[1] for q in quotes(text)], ["102", "103", "104"])
        self.assertEqual(gone, [])

    def test_retelling_in_the_first_section_goes_with_what_follows(self) -> None:
        middle = "上证缩量。他近日由减仓转向做T；下午又接回，明说不加仓。两市成交偏低。"
        text, gone = hw.check(review(middle), POSTS)
        self.assertIn("\n上证缩量。两市成交偏低。\n", text)
        self.assertEqual(gone, ["他近日由减仓转向做T；下午又接回，明说不加仓。"])
        text, gone = hw.check(review("近5日主线演变：由减仓到做T。结论未变：不加仓。"), POSTS)
        self.assertNotIn("不加仓", text)
        self.assertEqual(len(gone), 1)
        text, gone = hw.check(review("- 大光不创新低就只做正T（#102）\n- 缩量，不看拉闸（#103）"), POSTS)
        self.assertEqual(quotes(text), [Q102], "报了楼层号的转述换成原文，找不到的删掉")
        self.assertNotIn("拉闸", text)
        self.assertEqual(len(gone), 2)
        text, gone = hw.check(review("两市缩量，拉闸不算数（#103）；大光收红。"), POSTS)
        self.assertIn("\n大光收红。\n", text, "没提他，后面的就不是在讲他")
        self.assertEqual(gone, ["两市缩量，拉闸不算数（#103）；"])

    def test_titles_do_not_claim_the_analysis_is_his(self) -> None:
        raw = "**【一、权限定级与阿狼近5日主线演变】**\nRISK。\n【他近几日的原话】\n他的原话：\n原话 #103：今天先减一半\n【二、持仓体检】他说要拿着。\n主仓不动。"
        text, gone = hw.check(raw, POSTS)
        self.assertEqual(text, f"【一、权限定级】\nRISK。\n\n{hw.TITLE}\n{Q103}\n{hw.GONE.format(1)}\n【二、持仓体检】\n主仓不动。")
        self.assertEqual(gone, ["他说要拿着。"])

    def test_without_sections_the_block_goes_before_the_disclaimer(self) -> None:
        text, _ = hw.check("今天缩量。\n原话 #103：今天先减一半\n\n注：不构成投资建议。", POSTS)
        self.assertEqual(text, f"今天缩量。\n\n{hw.TITLE}\n{Q103}\n\n注：不构成投资建议。")

    def test_nothing_picked(self) -> None:
        text, gone = hw.check(review("今天缩量。"), POSTS)
        self.assertEqual(gone, [])
        self.assertIn(f"{hw.TITLE}\n{hw.PICKED}\n{Q102}\n• 12-23 11:02「昨天问的人太多，", text, "太短的不取")
        for posts in ([], POSTS[:1]):
            text, _ = hw.check(review("今天缩量。"), posts)
            self.assertIn(f"{hw.TITLE}\n{hw.QUIET}\n\n【二", text)

    def test_a_trap_post_cannot_be_quoted(self) -> None:
        text, gone = hw.check(review("原话 #105：满仓干就完了 半导体明天必然涨停"), POSTS)
        self.assertNotIn("满仓干", text)
        self.assertEqual(len(gone), 1)

    def test_whatever_the_model_writes(self) -> None:
        """乱拼一千篇：他那一块逐字都在他的帖子里，别处一个字都没提他。"""
        rnd = random.Random(7)
        bits = [
            "今天先减一半，明天再看份额有没有流出", "我原计划是收盘跌破一千三就清仓", "只做反T，跌破就走", "如果大光不创新低", "站稳就买回", "贪心",
            "他", "阿狼", "狼大", "其他", "楼友", "原话", "原话 #103：", "原话 #101：", "（#102）", "#104", "（见 #103）", "#588170", "说过", "RISK",
            "「", "」", "“", "”", "\"", "‘", "’", "（", "）", "。", "；", "，", "：", "！", "\n", "\n", "\n- ", "\n1. ", "\n\n", "\n【一、权限定级】", "\n【二、他的持仓】", "\n注：", " ",
        ]
        his = {p.lou: p.text for p in POSTS}
        for n in range(1000):
            raw = "".join(rnd.choice(bits) for _ in range(rnd.randint(1, 60)))
            text, gone = hw.check(raw, POSTS)
            before, _, tail = text.partition(hw.TITLE)
            block, body = [], [before]
            for line in tail.splitlines():
                (block if line.startswith("• 12-2") or line in (hw.PICKED, hw.QUIET, hw.GONE.format(len(gone))) else body).append(line)
            self.assertIsNone(hw._HIM.search("\n".join(body)), (n, raw, text))
            self.assertIsNone(hw._LOU.search("\n".join(body)), (n, raw, text))
            self.assertTrue(quotes("\n".join(block)), (n, raw, text))
            for line in quotes("\n".join(block)):
                m = re.fullmatch(r"• 12-2\d \d\d:\d\d「(.+)」（#(\d+)）", line)
                self.assertIn(m[1].strip("…"), his[int(m[2])], (n, raw, text))


if __name__ == "__main__":
    unittest.main()
