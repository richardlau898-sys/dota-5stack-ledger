# -*- coding: utf-8 -*-
"""
T4-2 · 本方阵营判定 回归测试：
1. 主账号不在场、车队成员分在两边时，本方取花名册成员多的一方（不是按 slot 顺序第一个成员所在方）。
2. 只有本方的 party_id 才算「同车队队友」，对面的开黑队伍不能标成同车队。
3. 场上没有任何花名册成员（或成员都隐藏了战绩）时，报告标记 has_team_perspective=False，
   user_team_side / user_won 为 None。
4. 总账与时长/连打统计跳过没有本方视角的比赛（本地报告与 Supabase match_players 两条路径）。
5. 前端渲染没有本方视角的报告不报错（防崩溃守护，main 上也通过，见 test_6 注释）。
样本：reports/raw_9046276667.json（我方 5 人在夜魇）、raw_8774383260.json（无花名册成员）、
raw_8646427108.json（9 名匿名玩家）。分边场景由真实样本改 account_id 得到，走完整的 analyze_match_data。
"""
import copy
import json
import os
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

import cloud_store
import dota_analyst
import draft_and_phase_coach
from tests.helpers import render_report_in_node

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = REPO_ROOT / "reports"

MAIN = 86080912
PAPHETS = 43827844
BRIGHTSIDE = 114933560


def _forbid_network(*args, **kwargs):
    raise AssertionError(f"Offline test attempted network call: {args} {kwargs}")


def _load_raw(mid: int) -> dict:
    return json.loads((REPORTS_DIR / f"raw_{mid}.json").read_text(encoding="utf-8"))


def _build(raw: dict) -> dict:
    roster = dota_analyst.load_roster()
    with patch.object(urllib.request, "urlopen", side_effect=_forbid_network), \
         patch.object(dota_analyst, "load_cached_grok_coaching", return_value=None):
        return dota_analyst.analyze_match_data(
            copy.deepcopy(raw), roster, focus_account_id=roster.get("main_account_id")
        )


def _set_accounts(raw: dict, slot_to_aid: dict) -> dict:
    out = copy.deepcopy(raw)
    for p in out["players"]:
        if p["player_slot"] in slot_to_aid:
            p["account_id"] = slot_to_aid[p["player_slot"]]
    return out


def _roster_ids() -> set:
    return {
        int(a)
        for m in dota_analyst.iter_roster_accounts(dota_analyst.load_roster())
        for a in m["account_ids"]
    }


class TestT42TeamSide(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = _load_raw(9046276667)

    def test_0_sample_precondition(self):
        # 原样本：我方 5 人全在夜魇（party 1），天辉是另一支 5 人黑（party 0）
        roster_ids = _roster_ids()
        for p in self.base["players"]:
            is_dire = p["player_slot"] >= 128
            self.assertEqual(p.get("account_id") in roster_ids, is_dire)
            self.assertEqual(p.get("party_id"), 1 if is_dire else 0)
            self.assertEqual(p.get("party_size"), 5)

    def test_1_split_roster_without_main_picks_majority_side(self):
        # 天辉 slot0 换成 Mr. Brightside（1 名成员）；夜魇主账号隐藏战绩，留下 Paphets/Replica/Make Your Choice（3 名成员）
        orig = {p["player_slot"]: p.get("account_id") for p in self.base["players"]}
        raw = _set_accounts(self.base, {0: BRIGHTSIDE, 129: orig[0], 132: None})
        roster_ids = _roster_ids()
        rad_cnt = sum(1 for p in raw["players"] if p["player_slot"] < 128 and p.get("account_id") in roster_ids)
        dire_cnt = sum(1 for p in raw["players"] if p["player_slot"] >= 128 and p.get("account_id") in roster_ids)
        self.assertEqual((rad_cnt, dire_cnt), (1, 3))
        self.assertTrue(raw["radiant_win"])

        rep = _build(raw)
        self.assertEqual(rep["user_team_side"], "dire", "3 名成员在夜魇，本方应为夜魇")
        self.assertEqual(rep["focus_side"], "dire")
        self.assertIs(rep["user_won"], False, "夜魇输了，不能记成赢")
        for p in rep["radiant_pos_1_to_5"]:
            if p.get("account_id") == BRIGHTSIDE:
                continue
            self.assertNotEqual(
                p.get("friend_tag"), "同车队队友", f"天辉 slot {p['player_slot']} 是对面的人，不能标同车队"
            )

    def test_2_only_own_side_party_counts_as_teammates(self):
        # Paphets 换到天辉 slot0（对面 5 人黑的 party 0），主账号仍在夜魇
        orig = {p["player_slot"]: p.get("account_id") for p in self.base["players"]}
        raw = _set_accounts(self.base, {0: PAPHETS, 128: orig[0]})
        rep = _build(raw)
        self.assertEqual(rep["user_team_side"], "dire")
        for p in rep["radiant_pos_1_to_5"]:
            if p.get("account_id") == PAPHETS:
                continue
            self.assertNotEqual(
                p.get("friend_tag"), "同车队队友", f"天辉 slot {p['player_slot']} 属于对面的 party，不能标同车队"
            )
        dire_stranger = next(p for p in rep["dire_pos_1_to_5"] if p["player_slot"] == 128)
        self.assertEqual(dire_stranger.get("friend_tag"), "同车队队友", "夜魇同 party 的路人应标同车队队友")

    def test_3_no_roster_player_report_has_no_team_perspective(self):
        cases = {
            8774383260: _load_raw(8774383260),
            8646427108: _load_raw(8646427108),
            # 我方 5 人全部隐藏战绩
            9046276667: _set_accounts(self.base, {128: None, 129: None, 130: None, 131: None, 132: None}),
        }
        for mid, raw in cases.items():
            with self.subTest(match_id=mid):
                rep = _build(raw)
                self.assertIsNone(rep["user_team_side"])
                self.assertIsNone(rep["user_won"])
                self.assertIs(rep.get("has_team_perspective"), False, "报告应标记没有本方视角")
                summary = dota_analyst.extract_report_part(rep, "summary")
                self.assertIs(summary.get("has_team_perspective"), False, "summary 分段也要带这个标记")
        normal = _build(self.base)
        self.assertIs(normal.get("has_team_perspective"), True)

    def test_4_ledger_and_tilt_skip_matches_without_team_perspective(self):
        roster = dota_analyst.load_roster()
        reps = {mid: _build(_load_raw(mid)) for mid in (8774383260, 8646427108, 9046276667)}
        with tempfile.TemporaryDirectory(dir=os.environ.get("DOTA_TMP_DIR") or None) as tmp:
            for mid, rep in reps.items():
                Path(tmp, f"match_{mid}.json").write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
            with patch.object(urllib.request, "urlopen", side_effect=_forbid_network):
                ledger = draft_and_phase_coach.build_squad_history_ledger(tmp, roster, [])
        ids = sorted(int(m["match_id"]) for m in ledger["analyzed_matches"])
        self.assertEqual(ids, [9046276667], f"没有本方视角的比赛不能进总账：{ids}")
        tilt = ledger["duration_and_session_tilt"]
        dur_games = sum(int(b["games"]) for b in tilt["duration_buckets"])
        self.assertEqual(dur_games, 1, f"时长分桶只应有 1 局，实际 {dur_games}")

    def test_5_ledger_cloud_rows_skip_matches_without_roster(self):
        roster = dota_analyst.load_roster()
        rows = []
        for mid in (8774383260, 9046276667):
            rows.extend(cloud_store.extract_match_players_rows(_build(_load_raw(mid))))
        with tempfile.TemporaryDirectory(dir=os.environ.get("DOTA_TMP_DIR") or None) as tmp, \
             patch.object(cloud_store, "cloud_fetch_match_players", return_value=rows), \
             patch.object(urllib.request, "urlopen", side_effect=_forbid_network):
            ledger = draft_and_phase_coach.build_squad_history_ledger(tmp, roster, [])
        ids = sorted(int(m["match_id"]) for m in ledger["analyzed_matches"])
        self.assertEqual(ids, [9046276667], f"match_players 里没有花名册成员的比赛不能进总账：{ids}")

    def test_6_frontend_renders_report_without_team_perspective(self):
        # 只是防崩溃的守护测试，在 main 上也会通过：前端不读 has_team_perspective，
        # 这份报告在 main 和本分支渲染出的页面只有推塔数（T4-3）不同。
        # 要让它在 main 上失败，需要新增「没有本方视角」的界面提示，不在这次修复范围内。
        rep = _build(_load_raw(8774383260))
        out = render_report_in_node(rep)
        self.assertIsNone(out["thrown"], out["thrown"])
        self.assertEqual(out["errors"], [], out["errors"][:3])
        self.assertTrue(out["html"], "应渲染出页面内容")


if __name__ == "__main__":
    unittest.main()
