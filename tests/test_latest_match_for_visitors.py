# -*- coding: utf-8 -*-
"""不带口令的访客：首页默认打开的「最近一场」和最近比赛列表不再停在部署时的快照上。

访客请求仍然不连 OpenDota（见 test_r1_1_readonly_get、test_t3_1_security_hardening）。
全部离线运行，不写 /tmp/dota_reports 和 reports/。
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server


def _raw(mid, start_time, hero_id=11):
    return {
        "match_id": mid, "player_slot": 1, "radiant_win": True, "start_time": start_time,
        "duration": 2400, "hero_id": hero_id, "kills": 5, "deaths": 3, "assists": 7,
        "party_size": 5, "version": 22,
    }


class TestLatestMatchForVisitors(unittest.TestCase):
    def setUp(self):
        server._RECENT_MATCHES_CACHE.clear()

    def tearDown(self):
        server._RECENT_MATCHES_CACHE.clear()

    def test_offline_read_takes_the_newer_of_repo_snapshot_and_tmp_copy(self):
        with tempfile.TemporaryDirectory() as repo, tempfile.TemporaryDirectory() as tmp:
            repo_dir, tmp_dir = Path(repo), Path(tmp)
            # 仓库快照（11 月 9 日）和带口令的人刷新后写进 /tmp 的新列表
            (repo_dir / "recent_matches_86080912.json").write_text(
                json.dumps([_raw(9080302651, 1794067647)]), encoding="utf-8")
            (tmp_dir / "recent_matches_86080912.json").write_text(
                json.dumps([_raw(9085834639, 1794475000), _raw(9080302651, 1794067647)]), encoding="utf-8")
            with patch.object(server, "REPORTS_DIR", repo_dir), \
                 patch.object(server, "_get_tmp_reports_dir", return_value=tmp_dir), \
                 patch.object(server, "is_match_already_analyzed", return_value=False), \
                 patch.object(server, "api_get", side_effect=AssertionError("访客不应连 OpenDota")):
                items = server.fetch_recent_matches_formatted(86080912, limit=5, allow_network=False)
        self.assertEqual([m["match_id"] for m in items], [9085834639, 9080302651])

    def _offline_read(self, repo_text, tmp_text):
        server._RECENT_MATCHES_CACHE.clear()
        with tempfile.TemporaryDirectory() as repo, tempfile.TemporaryDirectory() as tmp:
            repo_dir, tmp_dir = Path(repo), Path(tmp)
            (repo_dir / "recent_matches_86080912.json").write_text(repo_text, encoding="utf-8")
            (tmp_dir / "recent_matches_86080912.json").write_text(tmp_text, encoding="utf-8")
            with patch.object(server, "REPORTS_DIR", repo_dir), \
                 patch.object(server, "_get_tmp_reports_dir", return_value=tmp_dir), \
                 patch.object(server, "is_match_already_analyzed", return_value=False), \
                 patch.object(server, "api_get", side_effect=AssertionError("访客不应连 OpenDota")):
                items = server.fetch_recent_matches_formatted(86080912, limit=5, allow_network=False)
        return [m["match_id"] for m in items]

    def test_offline_read_keeps_repo_snapshot_when_tmp_copy_is_older_or_broken(self):
        repo_text = json.dumps([_raw(9080302651, 1794067647)])
        tmp_cases = {
            "older": json.dumps([_raw(9079000000, 1793900000), _raw(9078000000, 1793800000)]),
            "broken": "{not json",
            "not a list": json.dumps({"match_id": 9085834639, "start_time": 1794475000}),
            "empty list": "[]",
            # 坏条目：不是字典，或者 start_time 转不成整数。只剩坏条目的文件等于不能用
            "only malformed items": json.dumps([
                "oops", 12, None, [9085834639],
                dict(_raw(9085834639, 0), start_time="2026-11-12"),
                dict(_raw(9085834640, 0), start_time="1794475000.0"),
                dict(_raw(9085834641, 0), start_time=True),
                dict(_raw(9085834642, 0), start_time={"t": 1794475000}),
            ]),
        }
        for label, tmp_text in tmp_cases.items():
            with self.subTest(tmp_copy=label):
                self.assertEqual(self._offline_read(repo_text, tmp_text), [9080302651])

    def test_offline_read_skips_malformed_items_in_the_newer_copy(self):
        # /tmp 里那份更新，但混了坏条目：比较时跳过坏条目，列表里也不出现，不能让 /api/init 变成 500
        tmp_text = json.dumps([
            _raw(9085834639, 1794475000), "oops",
            dict(_raw(9085834640, 0), start_time="2026-11-12"), _raw(9080302651, 1794067647),
        ])
        self.assertEqual(self._offline_read(json.dumps([_raw(9080302651, 1794067647)]), tmp_text),
                         [9085834639, 9080302651])

    def test_offline_read_uses_tmp_copy_when_repo_snapshot_is_unusable(self):
        tmp_text = json.dumps([_raw(9080302651, 1794067647)])
        for label, repo_text in {"broken": "{not json", "only malformed items": json.dumps(["oops", None])}.items():
            with self.subTest(repo_snapshot=label):
                self.assertEqual(self._offline_read(repo_text, tmp_text), [9080302651])

    def test_latest_match_is_the_newest_analyzed_one_in_the_ledger(self):
        # 线上 2026-12-05：最近列表里最新的已复盘比赛是 9080302651，账本里已经有 9083213997（没有开始时间）。
        recent = [{"match_id": 9080302651, "is_analyzed": True}, {"match_id": 9080176578, "is_analyzed": True}]
        ledger = {"analyzed_matches": [{"match_id": 9083213997, "start_time": None}, {"match_id": 9080302651}]}
        self.assertEqual(server._latest_analyzed_match_id(recent, ledger), 9083213997)
        self.assertEqual(server._latest_analyzed_match_id(recent, {}), 9080302651)
        self.assertIsNone(server._latest_analyzed_match_id([{"match_id": 1, "is_analyzed": False}], None))
        # 缓存的总账坏了（条目不是字典）时跳过坏条目，不让 /api/init 报 500
        broken = {"analyzed_matches": ["9083213997", None, 7, {"match_id": 9081000000}]}
        self.assertEqual(server._latest_analyzed_match_id(recent, broken), 9081000000)

    def test_init_returns_the_newest_analyzed_match(self):
        recent = [{"match_id": 9080302651, "is_analyzed": True, "won": True}]
        ledger = {"analyzed_matches": [{"match_id": 9083213997}, {"match_id": 9080302651}]}
        with patch.object(server, "load_roster", return_value={"main_account_id": 86080912}), \
             patch.object(server, "fetch_recent_matches_formatted", return_value=recent), \
             patch.object(server, "load_or_build_squad_ledger", return_value=ledger), \
             patch.object(server, "get_hero_constants_map", return_value=({}, None)), \
             patch.object(server, "get_llm_status_safe", return_value={}), \
             patch.object(server, "get_cloud_db_status_safe", return_value={}):
            h = _Handler("GET", "/api/init")
            h.do_GET()
        body = json.loads(h.wfile.getvalue().decode("utf-8"))
        self.assertEqual(h.resp_status, 200, body)
        self.assertEqual(body["latest_match_id"], 9083213997)


class _Handler(server.DotaAnalystHandler):
    def __init__(self, method, path):
        import io
        self.command = method
        self.path = path
        self.headers = {}
        self.rfile = io.BytesIO(b"")
        self.wfile = io.BytesIO()
        self.resp_status = None
        self.client_address = ("127.0.0.1", 0)
        self.request_version = "HTTP/1.1"
        self.requestline = f"{method} {path} HTTP/1.1"

    def send_response(self, code, message=None):
        self.resp_status = code

    def send_header(self, k, v):
        pass

    def end_headers(self):
        pass

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    unittest.main()
