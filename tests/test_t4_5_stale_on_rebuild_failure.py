# -*- coding: utf-8 -*-
"""
T4-5 · 重算失败时返回的旧版本报告要带 stale: True 回归测试：
本地没有报告、Supabase 里只有旧 engine_version 的报告、原始录像取不到（OpenDota 请求失败）时，
get_or_build_match_report 返回旧报告，必须标 stale: True（只读路径已经这样做）。
"""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cloud_store
import dota_analyst
import server
from tests.helpers import build_all_sample_reports


class TestT45StaleOnRebuildFailure(unittest.TestCase):
    def test_1_failed_rebuild_returns_old_report_marked_stale(self):
        mid = 9049240640
        stale_rep = copy.deepcopy(build_all_sample_reports()[mid])
        stale_rep["engine_version"] = "2026.04.legacy"
        stale_rep.pop("stale", None)
        self.assertNotEqual(stale_rep["engine_version"], dota_analyst.ENGINE_VERSION)

        def _opendota_down(*args, **kwargs):
            raise RuntimeError("OpenDota 请求失败（测试模拟）")

        with tempfile.TemporaryDirectory() as empty_reports_dir, tempfile.TemporaryDirectory() as tmp_cache_dir:
            empty_path = Path(empty_reports_dir)
            tmp_path = Path(tmp_cache_dir)
            with patch.object(server, "REPORTS_DIR", empty_path), \
                 patch.object(server, "TMP_REPORTS_DIR", tmp_path), \
                 patch.object(cloud_store, "TMP_REPORTS_DIR", tmp_path), \
                 patch.object(server, "cloud_fetch_match_report", side_effect=lambda *a, **k: copy.deepcopy(stale_rep)), \
                 patch.object(server, "cloud_fetch_raw_match", return_value=None), \
                 patch.object(server, "cloud_save_match_report", return_value=True), \
                 patch.object(server, "api_get", side_effect=_opendota_down), \
                 patch.object(server, "api_post", side_effect=_opendota_down):
                rep = server.get_or_build_match_report(mid, allow_build=True)
            self.assertEqual(list(empty_path.iterdir()), [], "重算失败时不应写本地 reports/")
            self.assertEqual(list(tmp_path.iterdir()), [], "重算失败时不应写临时目录")

        self.assertIsNotNone(rep)
        self.assertEqual(rep.get("engine_version"), "2026.04.legacy")
        self.assertIs(rep.get("stale"), True, "返回旧版本报告时必须标 stale: True")


if __name__ == "__main__":
    unittest.main()
