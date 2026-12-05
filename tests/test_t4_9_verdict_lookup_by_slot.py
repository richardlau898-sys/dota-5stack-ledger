# -*- coding: utf-8 -*-
"""
T4-9 · 其余几处判词查找也要先按 slot 对人 回归测试（T4-1 只修了主查找）：
样本 reports/raw_9061423694.json + reports/coaching-9061423694-radiant.json。引擎把赏金猎人(slot 3)排 4 号位、
米拉娜(slot 1)排 5 号位，判词里正好相反，按位置找会把米拉娜的判词给赏金猎人。
1. 阶段面板：阶段选手用 slot 字段（不是 player_slot），findGrokPlayerEntry 要认 slot；
   player_slot 为 null 时不能当成 slot 0。
2. 关键数字表（renderKeyNumbersFactCheckSection）：赏金猎人一行显示他自己的功劳 15.9%，不是米拉娜的 18.5%。
3. 海报 prompt（build_dota_poster_art_prompt）：赏金猎人的评分取他自己的判词条目。
   两人判词评分都是 81，测试里把米拉娜的评分改成 60 才能区分。
"""
import copy
import json
import re
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

import ai_coach_engine
import dota_analyst
from tests.helpers import eval_app_js_in_node, render_report_in_node

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = REPO_ROOT / "reports"
MID = 9061423694


def _forbid_network(*args, **kwargs):
    raise AssertionError(f"Offline test attempted network call: {args} {kwargs}")


class TestT49VerdictLookupBySlot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = json.loads((REPORTS_DIR / f"raw_{MID}.json").read_text(encoding="utf-8"))
        cls.gc = json.loads((REPORTS_DIR / f"coaching-{MID}-radiant.json").read_text(encoding="utf-8"))
        roster = dota_analyst.load_roster()
        with patch.object(urllib.request, "urlopen", side_effect=_forbid_network):
            cls.rep = dota_analyst.analyze_match_data(copy.deepcopy(raw), roster, focus_account_id=roster.get("main_account_id"))
        cls.rep["grok_coaching"] = copy.deepcopy(cls.gc)

    def test_0_precondition_positions_differ_from_verdict(self):
        eng = {p["player_slot"]: p["pos"] for p in self.rep["radiant_pos_1_to_5"]}
        ver = {g["slot"]: g["pos"] for g in self.gc["players"]}
        self.assertEqual((eng[3], eng[1]), (4, 5))
        self.assertEqual((ver[3], ver[1]), (5, 4))
        self.assertEqual(self.rep["focus_side"], "radiant")
        self.assertTrue(self.rep["radiant_win"])

    def test_1_phase_players_matched_by_slot(self):
        out = eval_app_js_in_node(self.rep, r"""
const lane = rep.phases_data.find((ph) => ph.key === "lane");
const rows = lane.players.filter((pp) => pp.side === "radiant").map((pp) => {
  const g = sandbox.findGrokPlayerEntry(pp, rep);
  return [pp.slot, g ? g.slot : null];
});
const nullSlot = sandbox.findGrokPlayerEntry({ player_slot: null, pos: 1, side: "radiant", hero_short_zh: "敌法师" }, rep);
process.stdout.write(JSON.stringify({ rows, nullSlot: nullSlot ? nullSlot.slot : null }));
""")
        self.assertEqual(len(out["rows"]), 5)
        for pp_slot, g_slot in out["rows"]:
            self.assertEqual(pp_slot, g_slot, f"阶段面板选手 slot {pp_slot} 拿到了 slot {g_slot} 的判词")
        # player_slot 为 null 时按位置找到 1 号位敌法师（slot 2），不能当成 slot 0
        self.assertEqual(out["nullSlot"], 2)

    def test_2_key_numbers_row_uses_own_verdict_entry(self):
        out = render_report_in_node(copy.deepcopy(self.rep))
        self.assertIsNone(out["thrown"], out["thrown"])
        html = "".join(v for v in out["html"].values() if "ws-num-row" in v)
        rows = re.findall(r'<tr class="ws-num-row.*?</tr>', html, flags=re.S)
        bh_rows = [r for r in rows if "<strong>赏金猎人</strong>" in r]
        self.assertEqual(len(bh_rows), 1, "关键数字表里应有一行赏金猎人")
        self.assertIn("功劳 15.9%", bh_rows[0])
        self.assertNotIn("功劳 18.5%", bh_rows[0])

    def test_3_poster_prompt_uses_own_verdict_entry(self):
        rep = copy.deepcopy(self.rep)
        for g in rep["grok_coaching"]["players"]:
            if g["slot"] == 1:
                g["grok_score"] = 60
        bh = next(g for g in rep["grok_coaching"]["players"] if g["slot"] == 3)
        out = ai_coach_engine.build_dota_poster_art_prompt(rep, player_slot=3)
        self.assertEqual(out["score_100"], int(bh["grok_score"]))


if __name__ == "__main__":
    unittest.main()
