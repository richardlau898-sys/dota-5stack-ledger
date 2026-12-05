# -*- coding: utf-8 -*-
"""
赛后自动复盘（tools/auto_analyze.py）：不联网，用假的 OpenDota / 线上站点响应。

覆盖：
1. 只挑最近 N 天内、≥2 名花名册成员一起打的比赛；小号并入大号，不会把一个人算成两人。
2. 线上状态：没分析过 / 版本旧 / 只有未解析基础报告 → 分析；最新录像级报告 → 跳过。
3. 口令只发给线上站点，绝不发给 OpenDota。
4. 没配 TEAM_TOKEN：只检查不分析，不报错。
5. 每轮最多分析 max_analyses 场。
"""
import json
import tempfile
import unittest
from pathlib import Path

from tools import auto_analyze

NOW = 1_796_000_000
SITE = "https://site.example"
TOKEN = "test-team-token-not-real"

ROSTER = {
    "main_account_id": 1001,
    "account_aliases": {"3002": 3001},
    "players": {
        "1001": {"name": "主号"},
        "2001": {"name": "队友甲"},
        "3001": {"name": "队友乙", "account_ids": [3001, 3002]},
        "3002": {"name": "队友乙小号"},
    },
}


def _rm(mid, hours_ago):
    return {"match_id": mid, "start_time": NOW - int(hours_ago * 3600), "player_slot": 1, "radiant_win": True}


RECENT = {
    1001: [_rm(500, 1), _rm(400, 5), _rm(300, 30), _rm(100, 200)],
    2001: [_rm(500, 1), _rm(300, 30), _rm(100, 200)],
    3001: [_rm(400, 5)],
    3002: [_rm(400, 5), _rm(600, 2)],  # 600 只有小号，和大号是同一人
}


class FakeHttp:
    def __init__(self, site_state, analyze_parsed=True):
        self.calls = []
        self.site_state = site_state
        self.analyze_parsed = analyze_parsed

    def __call__(self, method, url, headers, timeout):
        self.calls.append((method, url, dict(headers)))
        if url.startswith(auto_analyze.OPENDOTA_BASE):
            aid = int(url.rsplit("/players/", 1)[1].split("/")[0])
            return 200, RECENT.get(aid, [])
        assert url.startswith(SITE), url
        mid = int(url.split("/api/match/")[1].split("?")[0])
        if "analyze=1" in url:
            if headers.get("X-Team-Token") != TOKEN:
                return 401, {"ok": False, "error_code": "AUTH_REQUIRED"}
            return 200, {"ok": True, "report": {"match_id": mid, "is_parsed": self.analyze_parsed}}
        return 200, self.site_state[mid]


class TestAutoAnalyze(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.roster_path = Path(self._tmp.name) / "roster.json"
        self.roster_path.write_text(json.dumps(ROSTER), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, http, token=TOKEN, **kw):
        return auto_analyze.run(SITE, token, http=http, roster_path=self.roster_path, now=NOW, pause_sec=0, **kw)

    def test_selects_recent_squad_matches_and_merges_alt_accounts(self):
        members = auto_analyze.load_roster_members(self.roster_path)
        self.assertEqual(sorted(len(m["account_ids"]) for m in members), [1, 1, 2])
        http = FakeHttp({})
        found = auto_analyze.find_squad_matches(members, http, NOW, days=3, min_members=2)
        # 500: 主号+甲；400: 主号+乙(大号和小号算一人)；300: 30 小时前 主号+甲；100: 超过 3 天；600: 只有乙一个人
        self.assertEqual([m["match_id"] for m in found], [500, 400, 300])
        self.assertEqual([m["member_count"] for m in found], [2, 2, 2])
        self.assertTrue(all("X-Team-Token" not in h for _, _, h in http.calls))

    def test_decides_by_site_state_and_sends_token_only_to_site(self):
        state = {
            500: {"ok": True, "not_analyzed": True},
            400: {"ok": True, "report": {"is_parsed": True, "engine_version": "old"}, "stale": True},
            300: {"ok": True, "report": {"is_parsed": True, "engine_version": "now"}},
        }
        http = FakeHttp(state)
        result = self._run(http)
        self.assertEqual([r["match_id"] for r in result["analyzed"]], [500, 400])
        self.assertEqual([r["match_id"] for r in result["skipped"]], [300])
        self.assertEqual(result["failed"], [])
        for method, url, headers in http.calls:
            if url.startswith(auto_analyze.OPENDOTA_BASE):
                self.assertNotIn("X-Team-Token", headers)
            if "analyze=1" in url:
                self.assertEqual(headers.get("X-Team-Token"), TOKEN)
            elif url.startswith(SITE):
                self.assertNotIn("X-Team-Token", headers)

    def test_unparsed_basic_report_is_retried(self):
        state = {
            500: {"ok": True, "report": {"is_parsed": False}},
            400: {"ok": True, "report": {"is_parsed": True}},
            300: {"ok": True, "report": {"is_parsed": True}},
        }
        http = FakeHttp(state, analyze_parsed=False)
        result = self._run(http)
        self.assertEqual(result["analyzed"], [{"match_id": 500, "reason": "只有未解析录像的基础报告", "is_parsed": False}])

    def test_without_token_only_checks(self):
        state = {mid: {"ok": True, "not_analyzed": True} for mid in (500, 400, 300)}
        http = FakeHttp(state)
        result = self._run(http, token="")
        self.assertEqual(result["analyzed"], [])
        self.assertEqual(len(result["deferred"]), 3)
        self.assertFalse(any("analyze=1" in url for _, url, _ in http.calls))

    def test_respects_max_analyses(self):
        state = {mid: {"ok": True, "not_analyzed": True} for mid in (500, 400, 300)}
        http = FakeHttp(state)
        result = self._run(http, max_analyses=2)
        self.assertEqual(len(result["analyzed"]), 2)
        self.assertEqual([d["match_id"] for d in result["deferred"]], [300])
        self.assertEqual(sum(1 for _, url, _ in http.calls if "analyze=1" in url), 2)

    def test_site_error_is_skipped_not_analyzed(self):
        state = {500: {"ok": False}, 400: {"ok": True, "report": {"is_parsed": True}}, 300: {"ok": True, "report": {"is_parsed": True}}}
        http = FakeHttp(state)
        result = self._run(http)
        self.assertEqual(result["analyzed"], [])
        self.assertIn("HTTP 200", result["skipped"][0]["reason"])

    def test_uses_real_roster_file(self):
        members = auto_analyze.load_roster_members(auto_analyze.REPO_ROOT / "roster.json")
        all_ids = [a for m in members for a in m["account_ids"]]
        self.assertEqual(len(all_ids), len(set(all_ids)), "同一账号不能出现在两个成员下")
        main_id = json.loads((auto_analyze.REPO_ROOT / "roster.json").read_text(encoding="utf-8"))["main_account_id"]
        self.assertIn(int(main_id), all_ids)


if __name__ == "__main__":
    unittest.main()
