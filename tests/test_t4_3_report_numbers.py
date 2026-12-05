# -*- coding: utf-8 -*-
"""
T4-3 · 报告数值修正 回归测试：
1. 短局（tests/fixtures/edge_matches/raw_8924257603.json，11:56，经济曲线只有 12 个点）不再写
   「20分钟时…领先 0 金」「25分钟时…」，只有数据到了那一分钟才写那个时间点。
2. 伤害来源占比以各来源正伤害之和为分母，单项不超过 100%，合计不超过 100%（9049526926 帕吉腐烂曾为 111.4%）。
3. 阶段「推塔/掉塔」只数防御塔，不把兵营、遗迹算进去（9080302651 后期掉塔曾为 9，实际 6 座塔）。
4. 未解析比赛（8646427108）各阶段的击杀、阵亡、推塔、肉山数为 None，不再写 0；前端不显示 null/NaN/undefined。
5. 已解析比赛里个别玩家 stuns / life_state_dead 为 null 时不崩溃，相应对比项显示「无数据」。
"""
import copy
import json
import re
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

import dota_analyst
from tests.helpers import build_all_sample_reports, load_all_raw_matches, render_report_in_node

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = REPO_ROOT / "reports"
EDGE_DIR = REPO_ROOT / "tests" / "fixtures" / "edge_matches"


def _forbid_network(*args, **kwargs):
    raise AssertionError(f"Offline test attempted network call: {args} {kwargs}")


def _build(raw: dict) -> dict:
    roster = dota_analyst.load_roster()
    with patch.object(urllib.request, "urlopen", side_effect=_forbid_network), \
         patch.object(dota_analyst, "load_cached_grok_coaching", return_value=None):
        return dota_analyst.analyze_match_data(
            copy.deepcopy(raw), roster, focus_account_id=roster.get("main_account_id")
        )


def _stage(rep: dict, title_prefix: str) -> str:
    for st in (rep.get("match_narrative") or {}).get("stages") or []:
        if str(st.get("title") or "").startswith(title_prefix):
            return str(st.get("content") or "")
    raise AssertionError(f"找不到阶段 {title_prefix}")


class TestT43ReportNumbers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raws = load_all_raw_matches()
        cls.reports = build_all_sample_reports()

    def test_1_short_match_has_no_20_25_minute_checkpoints(self):
        raw = json.loads((EDGE_DIR / "raw_8924257603.json").read_text(encoding="utf-8"))
        ga = raw["radiant_gold_adv"]
        self.assertEqual(len(ga), 12, "样本经济曲线应只到第 11 分钟")
        rep = _build(raw)
        mid_stage = _stage(rep, "10–25分钟")
        self.assertNotIn("20分钟时", mid_stage, f"比赛 11:56 结束，不能写 20 分钟：{mid_stage[:80]}")
        self.assertNotIn("25分钟时", mid_stage, f"比赛 11:56 结束，不能写 25 分钟：{mid_stage[:80]}")
        lane_stage = _stage(rep, "0–10分钟")
        self.assertIn(f"领先 {abs(ga[10]):,} 金", lane_stage)

        # 对照：长局照常写 20/25 分钟，数值来自对应分钟
        long_raw = self.raws[9046276667]
        long_ga = long_raw["radiant_gold_adv"]
        long_stage = _stage(self.reports[9046276667], "10–25分钟")
        side20 = "天辉" if long_ga[20] >= 0 else "夜魇"
        side25 = "天辉" if long_ga[25] >= 0 else "夜魇"
        self.assertIn(f"20分钟时{side20}经济领先 {abs(long_ga[20]):,} 金", long_stage)
        self.assertIn(f"25分钟时{side25}领先 {abs(long_ga[25]):,} 金", long_stage)

    def test_2_damage_source_shares_never_exceed_100(self):
        checked = 0
        for mid, rep in self.reports.items():
            for p in rep["radiant_pos_1_to_5"] + rep["dire_pos_1_to_5"]:
                rows = p.get("damage_by_source_rich") or []
                if not rows:
                    continue
                checked += 1
                for d in rows:
                    self.assertLessEqual(d["share_pct"], 100.0, f"{mid} {p['hero_short_zh']} {d['zh_name']} {d['share_pct']}%")
                total = sum(float(d["share_pct"]) for d in rows)
                # 每项四舍五入到 0.1，合计最多比 100 多 0.05×项数
                self.assertLessEqual(
                    total, 100.0 + 0.05 * len(rows) + 1e-9, f"{mid} {p['hero_short_zh']} 伤害来源合计 {total:.1f}%"
                )
        self.assertGreater(checked, 100)

        raw = self.raws[9049526926]
        rep = self.reports[9049526926]
        pudge = next(p for p in rep["radiant_pos_1_to_5"] + rep["dire_pos_1_to_5"] if p["hero_short_zh"] == "帕吉")
        raw_p = next(x for x in raw["players"] if x["player_slot"] == pudge["player_slot"])
        di = raw_p["damage_inflictor"]
        denom = sum(int(v) for v in di.values() if int(v or 0) > 0)
        rot = next(d for d in pudge["damage_by_source_rich"] if d["key"] == "pudge_rot")
        self.assertEqual(rot["share_pct"], round(int(di["pudge_rot"]) * 100.0 / denom, 1))

    def test_3_phase_tower_counts_only_count_towers(self):
        checked = 0
        for mid, rep in self.reports.items():
            raw = self.raws[mid]
            if not raw.get("version"):
                continue
            focus = rep["focus_side"]
            dur = int(raw["duration"])
            for ph in rep["phases_data"]:
                s, e = int(ph["start_sec"]), int(ph["end_sec"])
                is_final = e == dur
                taken = lost = 0
                for o in raw.get("objectives") or []:
                    if o.get("type") != "building_kill" or "tower" not in str(o.get("key") or ""):
                        continue
                    t = int(o["time"])
                    if not (s <= t < e or (is_final and t == e)):
                        continue
                    destroyed = "radiant" if "goodguys" in o["key"] else "dire"
                    if destroyed == focus:
                        lost += 1
                    else:
                        taken += 1
                ts = ph["team_summary"]
                self.assertEqual((ts["towers_taken"], ts["towers_lost"]), (taken, lost), f"{mid} {ph['key']}")
                checked += 1
        self.assertGreater(checked, 30)
        late = next(ph for ph in self.reports[9080302651]["phases_data"] if ph["key"] == "late")
        self.assertEqual(late["team_summary"]["towers_lost"], 6)

    def test_4_unparsed_match_phase_counts_are_none(self):
        rep = self.reports[8646427108]
        self.assertFalse(rep["is_parsed"])
        self.assertTrue(rep["phases_data"])
        for ph in rep["phases_data"]:
            ts = ph["team_summary"]
            for k in ("towers_taken", "towers_lost", "roshan_taken", "roshan_lost"):
                self.assertIsNone(ts[k], f"未解析比赛 {ph['key']} {k} 应为 None，实际 {ts[k]}")
            for pp in ph["players"]:
                self.assertIsNone(pp["kills_count"], f"{ph['key']} slot {pp['slot']} kills_count")
                self.assertIsNone(pp["deaths_count"], f"{ph['key']} slot {pp['slot']} deaths_count")
        for p in rep["radiant_pos_1_to_5"] + rep["dire_pos_1_to_5"]:
            pt = p.get("phase_telemetry") or {}
            for k in ("lane_kills", "lane_deaths", "mid_kills", "mid_deaths", "late_kills", "late_deaths"):
                self.assertIsNone(pt.get(k), f"slot {p['player_slot']} phase_telemetry.{k}")

        # 已解析比赛不受影响
        parsed = self.reports[9046276667]
        self.assertTrue(all(isinstance(pp["kills_count"], int) for ph in parsed["phases_data"] for pp in ph["players"]))
        self.assertTrue(all(isinstance(ph["team_summary"]["towers_taken"], int) for ph in parsed["phases_data"]))

        out = render_report_in_node(copy.deepcopy(rep))
        self.assertIsNone(out["thrown"], out["thrown"])
        self.assertEqual(out["errors"], [], out["errors"][:3])
        text = "\n".join(out["html"].values()).replace("this.onerror=null", "")
        for bad in ("NaN", "undefined", "null"):
            m = re.search(bad, text)
            self.assertIsNone(m, f"页面出现 {bad}：{text[max(0, m.start() - 80):m.end() + 40] if m else ''}")

    def test_5_null_stuns_and_dead_time_do_not_crash(self):
        raw = copy.deepcopy(self.raws[9046276667])
        for p in raw["players"]:
            if p["player_slot"] in (0, 1):
                p["stuns"] = None
                p["life_state_dead"] = None
        rep = _build(raw)
        slot0 = next(p for p in rep["radiant_pos_1_to_5"] if p["player_slot"] == 0)
        self.assertIsNone(slot0["stuns_sec"])
        self.assertIsNone(slot0["dead_seconds"])
        stage4 = _stage(rep, "全局五人硬实力")
        self.assertIn("控制时长：无数据", stage4)
        self.assertIn("全队泉水读秒总时长：无数据", stage4)

        full = self.reports[9046276667]
        stage4_full = _stage(full, "全局五人硬实力")
        self.assertRegex(stage4_full, r"控制时长：\d+\.\d秒 vs 敌方 \d+\.\d秒")


if __name__ == "__main__":
    unittest.main()
