# -*- coding: utf-8 -*-
"""
T4-6 · 全量历史「车队人数」分桶 回归测试：
同一场比赛同一阵营只算一局，不能按在场的花名册成员人数重复计数
（之前用 reports/raw_*.json 得到 5 人黑 30 局，实际只有 6 场）。
"""
import json
import unittest
from pathlib import Path

import dota_analyst
from tools.sync_full_match_history import aggregate_full_history_stats, build_rows_from_local_raw_reports

REPO_ROOT = Path(__file__).resolve().parent.parent


def _expected_party_buckets(roster: dict) -> dict:
    """直接从原始样本统计：每个 (比赛, 阵营) 取在场花名册成员的最大 party_size，记一局。"""
    roster_ids = {int(a) for m in dota_analyst.iter_roster_accounts(roster) for a in m["account_ids"]}
    per_side = {}
    for path in sorted((REPO_ROOT / "reports").glob("raw_*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        rad_win = bool(raw.get("radiant_win"))
        for p in raw.get("players") or []:
            aid = p.get("account_id")
            ps = p.get("party_size")
            if not aid or int(aid) not in roster_ids or ps is None or int(ps) < 1:
                continue
            is_rad = int(p["player_slot"]) < 128
            key = (int(raw["match_id"]), is_rad)
            won = rad_win if is_rad else not rad_win
            prev = per_side.get(key)
            if prev is None or int(ps) > prev[0]:
                per_side[key] = (int(ps), won)
    out = {}
    for ps, won in per_side.values():
        b = out.setdefault(ps, {"games": 0, "wins": 0})
        b["games"] += 1
        b["wins"] += int(won)
    return out


class TestT46PartySizeBuckets(unittest.TestCase):
    def test_1_each_match_side_counted_once(self):
        roster = dota_analyst.load_roster()
        rows = build_rows_from_local_raw_reports(roster)
        self.assertTrue(rows)
        stats = aggregate_full_history_stats(rows, roster=roster)
        got = {b["party_size"]: {"games": b["games"], "wins": b["wins"]} for b in stats["party_size_winrates"]}
        expected = _expected_party_buckets(roster)
        self.assertEqual(expected.get(5, {}).get("games"), 6, "样本里应有 6 场 5 人黑")
        self.assertEqual(got, expected)

    def test_2_five_rows_of_one_stack_make_one_game(self):
        rows = [
            {"account_id": aid, "match_id": 91001, "player_slot": 128 + i, "radiant_win": False,
             "hero_id": 1 + i, "party_size": 5}
            for i, aid in enumerate((86080912, 43827844, 114933560, 157118368, 195089244))
        ]
        stats = aggregate_full_history_stats(rows, roster=dota_analyst.load_roster())
        self.assertEqual(
            stats["party_size_winrates"],
            [{"party_size": 5, "games": 1, "wins": 1, "losses": 0, "win_rate": None, "insufficient_sample": True}],
        )


if __name__ == "__main__":
    unittest.main()
