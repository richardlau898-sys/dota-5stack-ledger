# -*- coding: utf-8 -*-
"""
T4-10 · 10 分钟内结束的已解析比赛、团战后一方放弃比赛 回归测试：
1. 已解析但 10 分钟内结束的比赛没有 10 分钟数据，不能写「三路10分钟对账」（之前 gold10/lh10 按 0 算，判成「均势互刷」）。
   样本：tests/fixtures/edge_matches/raw_8924257603.json（真实已解析短局，11:56 结束）截到第 9 分钟：
   duration=540，每分钟序列只保留 0-9 分钟。
2. 遗迹的击毁者是 dota_unknown（一方放弃比赛）时，团战定案不能写「强拆敌方遗迹获胜」/「基地遗迹告破」。
   样本：reports/raw_9059800017.json，最后一波团战（2040-2082 秒）后 2105 秒遗迹被摧毁；
   把遗迹击毁者改成 dota_unknown，模拟团战后一方放弃比赛。
"""
import copy
import json
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

import dota_analyst

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = REPO_ROOT / "reports"
EDGE_DIR = REPO_ROOT / "tests" / "fixtures" / "edge_matches"
PER_MINUTE_KEYS = ("gold_t", "lh_t", "xp_t", "dn_t", "times")


def _forbid_network(*args, **kwargs):
    raise AssertionError(f"Offline test attempted network call: {args} {kwargs}")


def _build(raw: dict) -> dict:
    roster = dota_analyst.load_roster()
    with patch.object(urllib.request, "urlopen", side_effect=_forbid_network), \
         patch.object(dota_analyst, "load_cached_grok_coaching", return_value=None):
        return dota_analyst.analyze_match_data(copy.deepcopy(raw), roster, focus_account_id=roster.get("main_account_id"))


class TestT410ShortMatchAndForfeitTeamfight(unittest.TestCase):
    def test_1_parsed_match_under_10_minutes_has_no_10min_lane_check(self):
        raw = json.loads((EDGE_DIR / "raw_8924257603.json").read_text(encoding="utf-8"))
        self.assertTrue(raw.get("version"))
        raw["duration"] = 540
        for p in raw["players"]:
            for k in PER_MINUTE_KEYS:
                if isinstance(p.get(k), list):
                    p[k] = p[k][:10]
        for k in ("radiant_gold_adv", "radiant_xp_adv"):
            if isinstance(raw.get(k), list):
                raw[k] = raw[k][:10]
        rep = _build(raw)
        self.assertTrue(all((p.get("laning_10m") or {}).get("gold10") is None
                            for p in rep["radiant_pos_1_to_5"] + rep["dire_pos_1_to_5"]))
        narrative = json.dumps(rep.get("match_narrative") or {}, ensure_ascii=False)
        self.assertNotIn("三路10分钟对账", narrative)
        self.assertNotIn("10m:0刀/0金", narrative)
        self.assertEqual((rep.get("match_narrative") or {}).get("lane_matchups"), [])

        # 正常时长的已解析比赛仍有 10 分钟对账
        full = _build(json.loads((EDGE_DIR / "raw_8924257603.json").read_text(encoding="utf-8")))
        self.assertIn("三路10分钟对账", json.dumps(full.get("match_narrative") or {}, ensure_ascii=False))

    def test_2_forfeit_after_teamfight_is_not_worded_as_ancient_pushed(self):
        raw = json.loads((REPORTS_DIR / "raw_9059800017.json").read_text(encoding="utf-8"))
        base = json.dumps(_build(raw), ensure_ascii=False)
        self.assertTrue("强拆敌方遗迹获胜" in base or "基地遗迹告破" in base, "原样本最后一波团战应写成推掉遗迹")

        forts = [o for o in raw["objectives"] if str(o.get("key", "")).endswith("_fort")]
        self.assertEqual(len(forts), 1)
        forts[0]["unit"] = "dota_unknown"
        rep = _build(raw)
        txt = json.dumps(rep, ensure_ascii=False)
        self.assertNotIn("强拆敌方遗迹获胜", txt)
        self.assertNotIn("基地遗迹告破", txt)
        self.assertNotIn("痛失【遗迹主基地】", txt)
        self.assertIn("放弃比赛【遗迹被判定摧毁】", txt)
        self.assertIn("随后放弃比赛", txt)


if __name__ == "__main__":
    unittest.main()
