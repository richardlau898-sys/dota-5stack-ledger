# -*- coding: utf-8 -*-
"""手机端报告页不再横向超出屏幕。

375 px 宽的手机上（线上，比赛 9080302651），「本局核心数字」和录像核查两块面板宽 526 px，右边被截掉。
原因是单列网格写成 grid-template-columns: 1fr：1fr 的最小宽度是内容本身的最小宽度，里面一张宽表格就把
整列撑开。minmax(0, 1fr) 让列宽跟着屏幕走，宽表格在自己的容器里横向滚动。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")
APP = (ROOT / "static" / "app.js").read_text(encoding="utf-8")


def _rule_body(selector):
    m = re.search(r"(?:^|\})\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
    return m.group(1) if m else ""


class TestMobileLayout(unittest.TestCase):
    def test_single_column_grids_can_shrink_below_their_content(self):
        bad = [m.start() for m in re.finditer(r"grid-template-columns:\s*1fr\s*(?:!important\s*)?;", CSS)]
        lines = [CSS.count("\n", 0, i) + 1 for i in bad]
        self.assertEqual(lines, [], f"styles.css 第 {lines} 行还是 1fr，宽内容会把整页撑出屏幕")

    def test_long_coaching_tags_wrap_instead_of_widening_the_page(self):
        body = _rule_body(".grok-tag")
        self.assertTrue(body, "找不到 .grok-tag 规则")
        self.assertNotIn("nowrap", body)
        self.assertIn("overflow-wrap", body)

    def test_duo_lane_names_can_shrink_inside_the_card(self):
        # 跨局总账「双排搭档」行：名字那一列是 flex 子项，默认 min-width:auto 等于整行名字的宽度，
        # 「劣势路 3+4 · 两个人名」在手机上比卡片宽 60px 以上，被挤出屏幕。
        self.assertIn("min-width: 0", _rule_body(".hero-pool-left > div"))

    def test_trend_sparkline_rows_fit_a_phone_width_card(self):
        # 跨局总账「个人趋势」每行 = 名称 + 128px 折线 + 「近局 X」。原来名称 min-width 118px、折线不许收缩，
        # 合计 336px，手机上卡片只有 257px，「近局 X」被挤出屏幕右边约 20px。
        line = next((l for l in APP.splitlines() if 'class="f4-sparkline"' in l), "")
        self.assertTrue(line, "找不到折线行模板")
        self.assertNotIn("flex-shrink:0", line, "折线不能收缩，窄卡片放不下")
        self.assertIn("min-width:0", line, "名称列要允许收缩")


if __name__ == "__main__":
    unittest.main()
