# -*- coding: utf-8 -*-
"""
T3-12 · 单场分析变慢 回归测试
验收要求：
1. 分析单场比赛时不读其他比赛的 match_*.json 报告文件。
2. 车队英雄池与敌方交手统计从 Supabase match_players 汇总一次并缓存，不再重复扫描磁盘报告。
3. build_draft_and_combo_analysis 一次单场分析中最多加载一次英雄池（而非天辉/夜魇各调用一次）。
4. 单场分析耗时回到 0.4 秒以内。
"""
import json
import pathlib
import statistics
import time
import unittest
from unittest.mock import patch

import cloud_store
import dota_analyst
import draft_and_phase_coach

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestT312AnalysisSpeed(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.roster = dota_analyst.load_roster()
        raw_paths = sorted((REPO_ROOT / "reports").glob("raw_*.json"))
        cls.sample_raws = [
            json.loads(p.read_text(encoding="utf-8"))
            for p in raw_paths[-5:]
        ]

    def setUp(self) -> None:
        if hasattr(draft_and_phase_coach, "clear_squad_hero_pool_cache"):
            draft_and_phase_coach.clear_squad_hero_pool_cache()

    def test_1_single_match_analysis_reads_zero_other_match_reports(self) -> None:
        """分析单场比赛时，不得读取 reports/ 或临时目录中的任何 match_*.json 文件。"""
        raw = self.sample_raws[-1]
        read_paths = []
        orig_read_text = pathlib.Path.read_text
        orig_read_bytes = pathlib.Path.read_bytes

        def spy_read_text(self_p: pathlib.Path, *args, **kwargs):
            read_paths.append(str(self_p))
            return orig_read_text(self_p, *args, **kwargs)

        def spy_read_bytes(self_p: pathlib.Path, *args, **kwargs):
            read_paths.append(str(self_p))
            return orig_read_bytes(self_p, *args, **kwargs)

        with patch.object(cloud_store, "cloud_fetch_player_matches", return_value=[]), \
             patch.object(cloud_store, "cloud_fetch_match_players", return_value=[]), \
             patch.object(pathlib.Path, "read_text", spy_read_text), \
             patch.object(pathlib.Path, "read_bytes", spy_read_bytes):
            rep = dota_analyst.analyze_match_data(raw, roster=self.roster)

        self.assertEqual(rep.get("match_id"), raw.get("match_id"))
        match_json_reads = [
            p for p in read_paths
            if pathlib.Path(p).name.startswith("match_") and p.endswith(".json")
        ]
        self.assertEqual(
            match_json_reads,
            [],
            f"单场分析不应读取其他比赛的报告文件，但读取了 {len(match_json_reads)} 次: {match_json_reads[:5]}",
        )

    def test_2_squad_hero_pool_aggregates_from_supabase_match_players_and_caches(self) -> None:
        """车队英雄池从 Supabase match_players 汇总一次并缓存。"""
        main_aid = int(self.roster["main_account_id"])
        fake_mp_rows = [
            # Match 990001: roster on dire, dire won
            {"match_id": 990001, "account_id": main_aid, "side": "dire", "hero_id": 17, "hero_short_zh": "风暴之灵", "won": True},
            {"match_id": 990001, "account_id": 111, "side": "dire", "hero_id": 8, "hero_short_zh": "主宰", "won": True},
            {"match_id": 990001, "account_id": 222, "side": "radiant", "hero_id": 76, "hero_short_zh": "殁境神蚀者", "won": False},
            # Match 990002: roster on radiant, radiant lost
            {"match_id": 990002, "account_id": main_aid, "side": "radiant", "hero_id": 17, "hero_short_zh": "风暴之灵", "won": False},
            {"match_id": 990002, "account_id": 333, "side": "dire", "hero_id": 76, "hero_short_zh": "殁境神蚀者", "won": True},
            {"match_id": 990002, "account_id": 444, "side": "dire", "hero_id": 93, "hero_short_zh": "斯拉克", "won": True},
        ]

        with patch.object(cloud_store, "cloud_fetch_player_matches", return_value=[]) as m_pm, \
             patch.object(cloud_store, "cloud_fetch_match_players", return_value=fake_mp_rows) as m_mp:
            pool1, against1 = draft_and_phase_coach.load_squad_hero_pool_and_against_stats()
            pool2, against2 = draft_and_phase_coach.load_squad_hero_pool_and_against_stats()
            pool3, against3 = draft_and_phase_coach.load_squad_hero_pool_and_against_stats()

        self.assertEqual(m_mp.call_count, 1, f"match_players 应仅汇总一次并缓存，实际调用 {m_mp.call_count} 次")
        self.assertEqual(m_pm.call_count, 1, f"player_matches 命中缓存前应仅调用一次，实际调用 {m_pm.call_count} 次")

        self.assertIn(17, pool1)
        self.assertEqual(pool1[17]["games"], 2)
        self.assertEqual(pool1[17]["wins"], 1)
        self.assertEqual(pool1[17]["source_zh"], "已复盘对局")
        self.assertEqual(pool1[8]["games"], 1)
        self.assertEqual(pool1[8]["wins"], 1)

        ag_map = {r["hero_id"]: r for r in against1}
        self.assertIn(76, ag_map)
        self.assertEqual(ag_map[76]["against_games"], 2)
        self.assertEqual(ag_map[76]["against_win"], 1)
        self.assertEqual(ag_map[93]["against_games"], 1)
        self.assertEqual(ag_map[93]["against_win"], 0)
        self.assertEqual(pool1, pool2)
        self.assertEqual(pool2, pool3)
        self.assertEqual(against1, against3)

    def test_3_single_match_calls_pool_loader_at_most_once(self) -> None:
        """一次 analyze_match_data 中，build_draft_and_combo_analysis 最多调用一次英雄池加载函数。"""
        raw = self.sample_raws[-1]
        with patch.object(
            draft_and_phase_coach,
            "load_squad_hero_pool_and_against_stats",
            wraps=draft_and_phase_coach.load_squad_hero_pool_and_against_stats,
        ) as spy_loader, \
             patch.object(cloud_store, "cloud_fetch_player_matches", return_value=[]), \
             patch.object(cloud_store, "cloud_fetch_match_players", return_value=[]):
            dota_analyst.analyze_match_data(raw, roster=self.roster)

        self.assertLessEqual(
            spy_loader.call_count,
            1,
            f"单场分析不应调用 load_squad_hero_pool_and_against_stats 两次，实际调用 {spy_loader.call_count} 次",
        )

    def test_4_single_match_analysis_under_0_4_seconds(self) -> None:
        """单场分析计时必须回到 0.4 秒以内。"""
        # 预热一次（排除模块常量首次加载）
        with patch.object(cloud_store, "cloud_fetch_player_matches", return_value=[]), \
             patch.object(cloud_store, "cloud_fetch_match_players", return_value=[]):
            dota_analyst.analyze_match_data(self.sample_raws[0], roster=self.roster)

            timings = []
            for raw in self.sample_raws:
                t0 = time.perf_counter()
                dota_analyst.analyze_match_data(raw, roster=self.roster)
                timings.append(time.perf_counter() - t0)

        med = statistics.median(timings)
        mx = max(timings)
        self.assertLess(
            med,
            0.4,
            f"单场分析中位耗时 {med:.4f}s 超出 0.4s 阈值 (timings={[round(t, 4) for t in timings]})",
        )
        self.assertLess(
            mx,
            0.4,
            f"单场分析最大耗时 {mx:.4f}s 超出 0.4s 阈值 (timings={[round(t, 4) for t in timings]})",
        )


if __name__ == "__main__":
    unittest.main()
