# -*- coding: utf-8 -*-
"""
T4-8 · 有 AI 判词时，放弃比赛的玩家仍然不分锅 回归测试（T4-4 只覆盖了没有判词的情况）：
样本 tests/fixtures/edge_matches/raw_8924257603.json：夜魇 slot 128 leaver_status=3，夜魇输。
判词是按这场比赛的 slot/位置构造的夜魇判词，给放弃者 40%、其余四人各 15%（真实判词也会给放弃者分锅）。
1. 引擎：其余四人的 blame_share_pct 按 100% 重新分配（各 25%），放弃者为 None。
2. 前端 getCanonicalSideRanking：放弃者不排在分锅第一（败局卡片的「头号」取 sortedByBlame[0]），
   分锅为空；其余四人合计 100%。关键数字表、选手卡片、海报的分锅都取同一份值（getCanonicalBlameShare），
   放弃者的选手卡片写「中途放弃比赛」，不显示判词给他的 40%。
3. 总账：reports/raw_9046276667.json 把 Paphets 改成 leaver_status=3，带判词（判词给他 40%）和不带判词时，
   他这局都不计入场均分锅（只有这一局，场均分锅为 None），其余队友场均分锅合计 100%。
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
from tests.helpers import eval_app_js_in_node, render_report_in_node

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = REPO_ROOT / "reports"
EDGE_DIR = REPO_ROOT / "tests" / "fixtures" / "edge_matches"
LEAVER_SLOT = 128
PAPHETS = 43827844


def _forbid_network(*args, **kwargs):
    raise AssertionError(f"Offline test attempted network call: {args} {kwargs}")


def _build(raw: dict, gc=None) -> dict:
    roster = dota_analyst.load_roster()
    with patch.object(urllib.request, "urlopen", side_effect=_forbid_network), \
         patch.object(dota_analyst, "load_cached_grok_coaching", return_value=copy.deepcopy(gc)):
        rep = dota_analyst.analyze_match_data(copy.deepcopy(raw), roster, focus_account_id=roster.get("main_account_id"))
    if gc is not None:
        rep["grok_coaching"] = copy.deepcopy(gc)
    return rep


def _verdict_for(team: list, side: str, leaver_slot: int) -> dict:
    players = []
    for p in team:
        players.append({
            "slot": p["player_slot"], "pos": p["pos"], "hero": p.get("hero_short_zh"),
            "grok_score": 50, "grok_share_pct": 40 if p["player_slot"] == leaver_slot else 15,
            "deep_verdict": "测试判词", "headline": f"测试 {p['player_slot']}",
        })
    return {"side": side, "title": "测试判词", "stage_reviews": {"early_lanes": "测试"}, "players": players}


class TestT48AbandonWithVerdict(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = json.loads((EDGE_DIR / "raw_8924257603.json").read_text(encoding="utf-8"))
        base = _build(raw)
        cls.gc = _verdict_for(base["dire_pos_1_to_5"], "dire", LEAVER_SLOT)
        cls.rep = _build(raw, cls.gc)

    def test_0_precondition(self):
        self.assertTrue(self.rep["radiant_win"])
        leaver = next(p for p in self.rep["dire_pos_1_to_5"] if p["player_slot"] == LEAVER_SLOT)
        self.assertIs(leaver["abandoned"], True)

    def test_1_engine_renormalises_blame_over_non_abandoned(self):
        dire = self.rep["dire_pos_1_to_5"]
        leaver = next(p for p in dire if p["player_slot"] == LEAVER_SLOT)
        stayers = [p for p in dire if p["player_slot"] != LEAVER_SLOT]
        self.assertIsNone(leaver["blame_share_pct"])
        self.assertAlmostEqual(sum(float(p["blame_share_pct"]) for p in stayers), 100.0, delta=0.3)
        self.assertEqual(sorted(float(p["blame_share_pct"]) for p in stayers), [25.0] * 4)
        self.assertNotEqual(self.rep["mvp"]["rankings_by_side"]["dire"]["culprit_slot"], LEAVER_SLOT)

    def test_2_frontend_ranking_keeps_abandoner_out_of_blame(self):
        out = eval_app_js_in_node(self.rep, r"""
const r = sandbox.getCanonicalSideRanking(rep, "dire");
process.stdout.write(JSON.stringify({
  sortedByBlame: r.sortedByBlame.map((x) => [x.player.player_slot, x.blameShare]),
  culprit: r.culpritPlayer && r.culpritPlayer.player_slot,
  blameMap: [...r.blameMap.entries()],
}));
""")
        first_slot, _ = out["sortedByBlame"][0]
        self.assertNotEqual(first_slot, LEAVER_SLOT, f"败局头号不能是放弃比赛的玩家: {out['sortedByBlame']}")
        self.assertNotEqual(out["culprit"], LEAVER_SLOT)
        blame_map = {int(k): v for k, v in out["blameMap"]}
        self.assertIsNone(blame_map[LEAVER_SLOT])
        self.assertAlmostEqual(sum(v for k, v in blame_map.items() if k != LEAVER_SLOT), 100.0, delta=0.3)
        # 放弃者仍有复盘卡片，排在最后
        self.assertEqual([s for s, _ in out["sortedByBlame"]][-1], LEAVER_SLOT)

        # 选手卡片、海报等其它显示分锅的地方取同一份值
        cards = eval_app_js_in_node(self.rep, r"""
sandbox.__state.currentReport = rep;
const dire = rep.dire_pos_1_to_5;
process.stdout.write(JSON.stringify(dire.map((p) => [
  p.player_slot,
  sandbox.getCanonicalBlameShare(p, rep),
  sandbox.renderSingleForensicCard(p, { grokPlayer: null, isTopCulprit: false, isMvp: false }),
])));
""")
        for slot, share, card_html in cards:
            with self.subTest(slot=slot):
                if slot == LEAVER_SLOT:
                    self.assertIsNone(share)
                    self.assertIn("中途放弃比赛", card_html)
                    self.assertNotIn("40.0%", card_html)
                else:
                    self.assertEqual(share, 25)
                    self.assertIn("25.0%", card_html)

        rendered = render_report_in_node(copy.deepcopy(self.rep))
        self.assertIsNone(rendered["thrown"], rendered["thrown"])
        self.assertEqual(rendered["errors"], [], rendered["errors"][:3])

    def test_3_ledger_excludes_abandoner_blame_with_and_without_verdict(self):
        raw = json.loads((REPORTS_DIR / "raw_9046276667.json").read_text(encoding="utf-8"))
        for p in raw["players"]:
            if p.get("account_id") == PAPHETS:
                p["leaver_status"] = 3
        base = _build(raw)
        self.assertEqual(base["focus_side"], "dire")
        pa = next(p for p in base["dire_pos_1_to_5"] if p.get("account_id") == PAPHETS)
        gc = _verdict_for(base["dire_pos_1_to_5"], "dire", pa["player_slot"])
        roster = dota_analyst.load_roster()
        for with_gc in (False, True):
            with self.subTest(with_verdict=with_gc):
                rep = copy.deepcopy(base)
                if with_gc:
                    rep["grok_coaching"] = copy.deepcopy(gc)
                with tempfile.TemporaryDirectory(dir=os.environ.get("DOTA_TMP_DIR") or None) as tmp:
                    Path(tmp, "match_9046276667.json").write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
                    with patch.object(urllib.request, "urlopen", side_effect=_forbid_network):
                        ledger = draft_and_phase_coach.build_squad_history_ledger(tmp, roster, [])
                by_name = {m["personaname"]: m for m in ledger["squad_members_rank"]}
                self.assertIsNone(by_name["Paphets"]["avg_blame_pct"], "放弃比赛这局不计入场均分锅")
                self.assertEqual(by_name["Paphets"]["culprit_count"], 0)
                others = [m for n, m in by_name.items() if n != "Paphets" and m.get("is_roster_friend")]
                self.assertEqual(len(others), 4)
                self.assertAlmostEqual(sum(float(m["avg_blame_pct"]) for m in others), 100.0, delta=0.3)


if __name__ == "__main__":
    unittest.main()
