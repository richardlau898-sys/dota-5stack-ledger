# -*- coding: utf-8 -*-
"""
T4-4 · 弃赛（玩家放弃比赛）回归测试：
样本 tests/fixtures/edge_matches/ 下两场 OpenDota 真实比赛：
- raw_8924257603.json：已解析，11:56 结束，夜魇 slot 128 leaver_status=3，夜魇遗迹的击毁者是 dota_unknown（弃赛结束）。
- raw_8965632930.json：未解析，天辉 slot 0 leaver_status=3。
1. 结局不再写「推平遗迹」，写成有玩家放弃比赛。
2. 放弃比赛的玩家（leaver_status >= 2）标 abandoned，不参与分锅：blame_share_pct / blame_rank 为 None，
   不会被选为头号战犯，其余队友分锅合计 100%。
3. 总账里放弃比赛的成员不计「头号战犯」（9046276667 把原头号战犯 Paphets 改成 leaver_status=3 验证）。
4. 正常比赛（无人放弃）照旧写「推平遗迹」。
"""
import copy
import json
import os
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

import dota_analyst
import draft_and_phase_coach
from tests.helpers import render_report_in_node

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = REPO_ROOT / "reports"
EDGE_DIR = REPO_ROOT / "tests" / "fixtures" / "edge_matches"
PAPHETS = 43827844


def _forbid_network(*args, **kwargs):
    raise AssertionError(f"Offline test attempted network call: {args} {kwargs}")


def _build(raw: dict) -> dict:
    roster = dota_analyst.load_roster()
    with patch.object(urllib.request, "urlopen", side_effect=_forbid_network), \
         patch.object(dota_analyst, "load_cached_grok_coaching", return_value=None):
        return dota_analyst.analyze_match_data(
            copy.deepcopy(raw), roster, focus_account_id=roster.get("main_account_id")
        )


def _ending_stage(rep: dict) -> str:
    for st in (rep.get("match_narrative") or {}).get("stages") or []:
        if str(st.get("title") or "").startswith("25分钟至终局"):
            return str(st.get("content") or "")
    raise AssertionError("找不到终局阶段")


class TestT44Abandon(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw_forfeit = json.loads((EDGE_DIR / "raw_8924257603.json").read_text(encoding="utf-8"))
        cls.raw_unparsed = json.loads((EDGE_DIR / "raw_8965632930.json").read_text(encoding="utf-8"))
        cls.rep_forfeit = _build(cls.raw_forfeit)
        cls.rep_unparsed = _build(cls.raw_unparsed)

    def test_0_sample_precondition(self):
        leavers = {p["player_slot"]: p.get("leaver_status") for p in self.raw_forfeit["players"]}
        self.assertEqual(leavers[128], 3)
        fort = [o for o in self.raw_forfeit["objectives"] if str(o.get("key", "")).endswith("_fort")]
        self.assertEqual([(o["key"], o.get("unit")) for o in fort], [("npc_dota_badguys_fort", "dota_unknown")])
        self.assertFalse(self.raw_unparsed.get("version"))
        self.assertEqual({p["player_slot"]: p.get("leaver_status") for p in self.raw_unparsed["players"]}[0], 3)

    def test_1_ending_is_worded_as_abandon(self):
        for rep in (self.rep_forfeit, self.rep_unparsed):
            with self.subTest(match_id=rep["match_id"]):
                ending = _ending_stage(rep)
                self.assertNotIn("推平遗迹", ending, ending[-80:])
                self.assertIn("放弃比赛", ending, ending[-80:])
        # 夜魇遗迹由 dota_unknown 击毁：写明夜魇放弃比赛、天辉获胜
        self.assertIn("夜魇放弃比赛", _ending_stage(self.rep_forfeit))
        self.assertIn("天辉有玩家中途放弃比赛", _ending_stage(self.rep_unparsed))

    def test_2_abandoner_is_kept_out_of_blame(self):
        rep = self.rep_forfeit
        dire = rep["dire_pos_1_to_5"]
        leaver = next(p for p in dire if p["player_slot"] == 128)
        self.assertIs(leaver.get("abandoned"), True)
        self.assertIsNone(leaver["blame_share_pct"], "放弃比赛的玩家不分锅")
        self.assertIsNone(leaver.get("blame_rank"))
        others = [p for p in dire if p["player_slot"] != 128]
        self.assertTrue(all(p.get("abandoned") is False for p in others + rep["radiant_pos_1_to_5"]))
        self.assertAlmostEqual(sum(float(p["blame_share_pct"]) for p in others), 100.0, places=1)
        dire_rank = rep["mvp"]["rankings_by_side"]["dire"]
        self.assertNotEqual(dire_rank["culprit_slot"], 128)
        self.assertNotIn(128, dire_rank["blame_order_slots"])

        out = render_report_in_node(copy.deepcopy(rep))
        self.assertIsNone(out["thrown"], out["thrown"])
        self.assertEqual(out["errors"], [], out["errors"][:3])

    def test_3_ledger_does_not_count_abandoner_as_culprit(self):
        raw = json.loads((REPORTS_DIR / "raw_9046276667.json").read_text(encoding="utf-8"))
        base_rep = _build(raw)
        self.assertEqual(base_rep["mvp"]["culprit_player"]["personaname"], "Paphets", "原样本头号战犯应为 Paphets")
        self.assertFalse(base_rep["mvp"]["no_clear_culprit"])

        raw_left = copy.deepcopy(raw)
        for p in raw_left["players"]:
            if p.get("account_id") == PAPHETS:
                p["leaver_status"] = 3
        rep = _build(raw_left)
        self.assertNotEqual(rep["mvp"]["culprit_player"]["personaname"], "Paphets")
        self.assertFalse(rep["mvp"]["no_clear_culprit"], "其余队友仍有明确的主要责任人")

        roster = dota_analyst.load_roster()
        with tempfile.TemporaryDirectory(dir=os.environ.get("DOTA_TMP_DIR") or None) as tmp:
            Path(tmp, "match_9046276667.json").write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
            with patch.object(urllib.request, "urlopen", side_effect=_forbid_network):
                ledger = draft_and_phase_coach.build_squad_history_ledger(tmp, roster, [])
        by_name = {m["personaname"]: m for m in ledger["squad_members_rank"]}
        self.assertEqual(by_name["Paphets"]["culprit_count"], 0, "放弃比赛的成员不能记头号战犯")
        self.assertEqual(sum(int(m["culprit_count"]) for m in ledger["squad_members_rank"]), 1)
        summary = ledger["analyzed_matches"][0]
        self.assertNotEqual(summary["culprit_player"], "Paphets")

    def test_4_normal_match_still_says_ancient_destroyed(self):
        raw = json.loads((REPORTS_DIR / "raw_9046276667.json").read_text(encoding="utf-8"))
        self.assertTrue(all(int(p.get("leaver_status") or 0) < 2 for p in raw["players"]))
        rep = _build(raw)
        self.assertIn("推平遗迹", _ending_stage(rep))
        self.assertTrue(all(p.get("abandoned") is False for p in rep["radiant_pos_1_to_5"] + rep["dire_pos_1_to_5"]))


if __name__ == "__main__":
    unittest.main()
