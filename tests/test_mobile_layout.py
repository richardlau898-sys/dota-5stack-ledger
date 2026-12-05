# -*- coding: utf-8 -*-
"""手机端报告页不再横向超出屏幕。

390 px 宽的手机上，线上摘要区宽 538 px、跨局总账的排名表 1153 px，右边被截掉。原因是单列网格写成
grid-template-columns: 1fr：1fr 的最小宽度是内容本身的最小宽度，里面一张宽表格就把整列撑开。
minmax(0, 1fr) 让列宽跟着屏幕走，宽表格在自己的容器里横向滚动。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")


def _rule_body(selector):
    m = re.search(r"(?:^|\})\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
    return m.group(1) if m else ""


class TestMobileLayout(unittest.TestCase):
    def test_single_column_grids_can_shrink_below_their_content(self):
        bad = [m.start() for m in re.finditer(r"grid-template-columns:\s*1fr\s*;", CSS)]
        lines = [CSS.count("\n", 0, i) + 1 for i in bad]
        self.assertEqual(lines, [], f"styles.css 第 {lines} 行还是 1fr，宽内容会把整页撑出屏幕")

    def test_long_coaching_tags_wrap_instead_of_widening_the_page(self):
        body = _rule_body(".grok-tag")
        self.assertTrue(body, "找不到 .grok-tag 规则")
        self.assertNotIn("nowrap", body)
        self.assertIn("overflow-wrap", body)


if __name__ == "__main__":
    unittest.main()
