# -*- coding: utf-8 -*-
"""
T4-7 · 重算报告时不能把对方阵营的旧判词带回来 回归测试：
1. get_or_build_match_report 重算后，会把旧 match_<id>.json 里的完整判词抄到新报告上。
   本方阵营判定变了（T4-2 改成按花名册人数取本方）时，旧判词属于对方，不能沿用。
   样本：reports/raw_9046276667.json，slot 0 改成 Mr. Brightside、slot 129 改成原 slot 0 的账号、
   slot 132 改成匿名，本方变成夜魇；旧缓存里是一份天辉判词。
   旧判词用 reports/coaching-9061423694-radiant.json（完整判词）改 slot 0-4、改标题得到。
2. _hydrate_grok_from_caches 遇到报告里已有完整判词时会直接返回；判词属于对方阵营时要丢掉、按本方重新找
   （样本 9059800017 只有夜魇判词，本方为天辉时应找不到判词，而不是继续挂着夜魇的）。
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
import server
from ai_coach_engine import coaching_side

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = REPO_ROOT / "reports"
BRIGHTSIDE = 114933560


def _deny(*args, **kwargs):
    raise AssertionError(f"Offline test attempted network call: {args} {kwargs}")


def _scratch_dir():
    return tempfile.TemporaryDirectory(dir=os.environ.get("DOTA_TMP_DIR") or None)


class TestT47RebuildKeepsOwnSideVerdict(unittest.TestCase):
    def test_1_rebuild_does_not_carry_over_other_side_verdict(self):
        mid = 9046276667
        raw = json.loads((REPORTS_DIR / f"raw_{mid}.json").read_text(encoding="utf-8"))
        orig = {p["player_slot"]: p.get("account_id") for p in raw["players"]}
        for p in raw["players"]:
            if p["player_slot"] == 0:
                p["account_id"] = BRIGHTSIDE
            if p["player_slot"] == 129:
                p["account_id"] = orig[0]
            if p["player_slot"] == 132:
                p["account_id"] = None
        old_gc = json.loads((REPORTS_DIR / "coaching-9061423694-radiant.json").read_text(encoding="utf-8"))
        self.assertTrue(server._has_complete_grok_coaching(old_gc))
        old_gc["side"] = "radiant"
        old_gc["title"] = "旧的天辉判词（测试）"
        for i, gp in enumerate(old_gc["players"]):
            gp["slot"] = i
        old_rep = {"match_id": mid, "engine_version": "old", "focus_side": "radiant",
                   "user_team_side": "radiant", "grok_coaching": old_gc}
        own_side_gc = json.loads((REPORTS_DIR / f"coaching-{mid}-dire.json").read_text(encoding="utf-8"))

        with _scratch_dir() as rd, _scratch_dir() as td:
            rd, td = Path(rd), Path(td)
            (rd / f"raw_{mid}.json").write_text(json.dumps(raw), encoding="utf-8")
            (rd / f"match_{mid}.json").write_text(json.dumps(old_rep, ensure_ascii=False), encoding="utf-8")
            with patch.object(server, "REPORTS_DIR", rd), patch.object(server, "TMP_REPORTS_DIR", td), \
                 patch.object(cloud_store, "TMP_REPORTS_DIR", td), \
                 patch.object(server, "cloud_fetch_match_report", return_value=None), \
                 patch.object(server, "cloud_fetch_raw_match", return_value=None), \
                 patch.object(server, "cloud_save_match_report", return_value=True), \
                 patch.object(server, "refresh_persisted_squad_ledger", return_value=None), \
                 patch.object(server, "api_get", side_effect=_deny), patch.object(server, "api_post", side_effect=_deny), \
                 patch.object(urllib.request, "urlopen", side_effect=_deny):
                rep = server.get_or_build_match_report(mid, allow_build=True)
            saved = json.loads((rd / f"match_{mid}.json").read_text(encoding="utf-8"))

        self.assertEqual(rep["focus_side"], "dire", "改账号后本方应为夜魇")
        for label, r in (("返回的报告", rep), ("落盘的报告", saved)):
            with self.subTest(label):
                gc = r.get("grok_coaching") or {}
                self.assertNotEqual(gc.get("title"), "旧的天辉判词（测试）")
                self.assertEqual(coaching_side(gc), "dire")
                self.assertEqual(gc.get("title"), own_side_gc.get("title"))

    def test_2_hydrate_drops_complete_other_side_verdict(self):
        mid = 9059800017
        dire_gc = json.loads((REPORTS_DIR / f"coaching-{mid}-dire.json").read_text(encoding="utf-8"))
        self.assertTrue(server._has_complete_grok_coaching(dire_gc))
        self.assertEqual(coaching_side(dire_gc), "dire")
        # 两个缓存文件都是夜魇判词，本方为天辉时没有可用的判词
        self.assertEqual(
            coaching_side(json.loads((REPORTS_DIR / f"coaching-{mid}-radiant.json").read_text(encoding="utf-8"))), "dire"
        )
        report = {"match_id": mid, "focus_side": "radiant", "grok_coaching": copy.deepcopy(dire_gc)}
        with _scratch_dir() as td:
            with patch.object(server, "TMP_REPORTS_DIR", Path(td)), \
                 patch.object(cloud_store, "TMP_REPORTS_DIR", Path(td)), \
                 patch.object(server, "cloud_fetch_match_report", side_effect=_deny):
                out = server._hydrate_grok_from_caches(report, mid, allow_cloud=False)
        self.assertIsNone(out.get("grok_coaching"), "对方阵营的判词不能留在报告上")

    def test_3_hydrate_keeps_own_side_verdict(self):
        mid = 9059800017
        dire_gc = json.loads((REPORTS_DIR / f"coaching-{mid}-dire.json").read_text(encoding="utf-8"))
        report = {"match_id": mid, "focus_side": "dire", "grok_coaching": copy.deepcopy(dire_gc)}
        with patch.object(server, "cloud_fetch_match_report", side_effect=_deny):
            out = server._hydrate_grok_from_caches(report, mid, allow_cloud=False)
        self.assertEqual(out["grok_coaching"], dire_gc)


if __name__ == "__main__":
    unittest.main()
