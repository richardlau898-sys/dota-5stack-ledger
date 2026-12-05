# -*- coding: utf-8 -*-
"""第四轮安全加固：跨站 POST（CSRF）、目标数值 NaN、响应安全头、最近比赛缓存上限。

全部离线运行，所有写操作都换成桩函数，不写 roster.json、Supabase、/tmp/dota_reports 或 reports/。
"""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cloud_store
import draft_and_phase_coach
import server


class _Handler(server.DotaAnalystHandler):
    def __init__(self, method, path, headers=None, body=b""):
        self.command = method
        self.path = path
        self.request_version = "HTTP/1.1"
        self.headers = dict(headers or {})
        if body:
            self.headers.setdefault("Content-Length", str(len(body)))
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.resp_status = None
        self.resp_headers = {}

    def address_string(self):
        return "127.0.0.1"

    def send_response(self, code, message=None):
        self.resp_status = code

    def send_header(self, k, v):
        self.resp_headers[k] = v

    def end_headers(self):
        pass

    def log_message(self, *a):
        pass

    def json(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def _post(path, payload, headers):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    h = _Handler("POST", path, headers=headers, body=body)
    h.do_POST()
    return h


class _LocalServerWithoutToken(unittest.TestCase):
    """本地开发：没有配置 TEAM_TOKEN、也不在 Vercel 上，写操作对本机放开。"""

    def setUp(self):
        self._env = patch.dict(os.environ, {"TEAM_TOKEN": "", "VERCEL": ""})
        self._env.start()
        self.plan_calls = []
        self._p = [
            patch.object(server, "build_pregame_strategy_plan", side_effect=lambda *a, **k: self.plan_calls.append(a) or {"ok": 1}),
            patch.object(server, "load_roster", return_value={"main_account_id": 86080912}),
            patch.object(server, "get_hero_constants_map", return_value=({}, None)),
        ]
        for p in self._p:
            p.start()

    def tearDown(self):
        for p in self._p:
            p.stop()
        self._env.stop()


class TestCrossSitePost(_LocalServerWithoutToken):
    def test_form_post_from_another_site_is_refused(self):
        # 恶意网页里自动提交的 <form enctype="text/plain">，不需要预检，浏览器会直接发到本机
        h = _post("/api/pregame_plan", b'{"own_picks":[],"pad":"="}',
                  {"Content-Type": "text/plain", "Origin": "https://evil.example", "Host": "127.0.0.1:8788"})
        self.assertEqual(h.resp_status, 415, h.json())
        self.assertEqual(self.plan_calls, [])

    def test_urlencoded_form_without_body_is_refused(self):
        h = _post("/api/pregame_plan", b"", {"Content-Type": "application/x-www-form-urlencoded", "Host": "127.0.0.1:8788"})
        self.assertEqual(h.resp_status, 415)
        self.assertEqual(self.plan_calls, [])

    def test_json_post_from_another_origin_is_refused(self):
        h = _post("/api/pregame_plan", {"own_picks": []},
                  {"Content-Type": "application/json", "Origin": "https://evil.example", "Host": "127.0.0.1:8788"})
        self.assertEqual(h.resp_status, 403, h.json())
        self.assertEqual(self.plan_calls, [])

    def test_same_origin_json_post_still_works(self):
        h = _post("/api/pregame_plan", {"own_picks": []},
                  {"Content-Type": "application/json", "Origin": "http://127.0.0.1:8788", "Host": "127.0.0.1:8788"})
        self.assertEqual(h.resp_status, 200, h.json())
        self.assertEqual(len(self.plan_calls), 1)

    def test_post_without_body_or_origin_still_works(self):
        # 前端的 /api/parse/<id> 不带请求体；curl 和测试不带 Origin
        h = _post("/api/pregame_plan", b"", {"Host": "127.0.0.1:8788"})
        self.assertEqual(h.resp_status, 200, h.json())


class TestGoalTargetMustBeFinite(_LocalServerWithoutToken):
    def setUp(self):
        super().setUp()
        self.saved = []
        self._p2 = [
            patch.object(cloud_store, "cloud_upsert_player_goal", side_effect=lambda aid, g: self.saved.append(g)),
            patch.object(draft_and_phase_coach, "refresh_persisted_squad_ledger", return_value={}),
        ]
        for p in self._p2:
            p.start()

    def tearDown(self):
        for p in self._p2:
            p.stop()
        super().tearDown()

    def _save(self, target, **extra):
        payload = dict({"account_id": 86080912, "metric": "support_wards_per_min", "target": target}, **extra)
        return _post("/api/player_goals", payload, {"Content-Type": "application/json", "Host": "127.0.0.1:8788"})

    def test_nan_and_infinity_are_refused(self):
        # 写进 NaN 以后 /api/init 输出 NaN，浏览器的 JSON.parse 失败，所有人的首页都打不开
        for bad in ("nan", "NaN", "inf", "-Infinity", "1e999", "abc"):
            h = self._save(bad)
            self.assertEqual(h.resp_status, 400, (bad, h.json()))
        self.assertEqual(self.saved, [])

    def test_normal_target_is_saved_and_label_is_capped(self):
        h = self._save("0.8", label_zh="很" * 500)
        self.assertEqual(h.resp_status, 200, h.json())
        self.assertEqual(self.saved[0]["target"], 0.8)
        self.assertLessEqual(len(self.saved[0]["label_zh"]), 60)

    def test_stored_non_finite_targets_are_skipped_when_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "player_goals.json").write_text(
                '{"1": {"metric": "m", "target": NaN}, "2": {"metric": "m", "target": 3}}', encoding="utf-8")
            with patch.object(cloud_store, "get_tmp_reports_dir", return_value=Path(tmp)):
                goals = cloud_store.cloud_fetch_player_goals({"supabase_url": "", "supabase_key": ""})
        self.assertEqual(sorted(goals), ["2"])
        json.loads(json.dumps(goals, allow_nan=False))


class TestResponseHeaders(unittest.TestCase):
    def test_json_responses_forbid_sniffing_and_framing(self):
        with patch.object(server, "get_hero_constants_map", return_value=({}, None)):
            h = _Handler("GET", "/api/heroes")
            h.do_GET()
        self.assertEqual(h.resp_status, 200)
        self.assertEqual(h.resp_headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(h.resp_headers.get("X-Frame-Options"), "DENY")

    def test_pages_forbid_framing(self):
        h = _Handler("GET", "/")
        h.do_GET()
        self.assertEqual(h.resp_status, 200)
        self.assertEqual(h.resp_headers.get("X-Frame-Options"), "DENY")


class TestRecentMatchesCacheIsBounded(unittest.TestCase):
    def tearDown(self):
        server._RECENT_MATCHES_CACHE.clear()

    def test_cache_keeps_at_most_256_accounts(self):
        # 不带口令也能用任意数字 account_id 调 /api/recent，每个都会在内存里留一条
        server._RECENT_MATCHES_CACHE.clear()
        for i in range(300):
            server._RECENT_MATCHES_CACHE[10_000 + i] = {"ts": float(i), "items": [{"match_id": 1}], "from_network": False}
        raw = [{"match_id": 9080302651, "player_slot": 1, "radiant_win": True, "start_time": 1794067647,
                "duration": 2234, "hero_id": 11, "kills": 1, "deaths": 1, "assists": 1, "party_size": 1}]
        with patch.object(server, "api_get", return_value=raw), \
             patch.object(server, "is_match_already_analyzed", return_value=False), \
             patch.object(server, "get_hero_constants_map", return_value=({}, None)), \
             tempfile.TemporaryDirectory() as tmp, \
             patch.object(server, "REPORTS_DIR", Path(tmp) / "nope" / "reports"), \
             patch.object(server, "_get_tmp_reports_dir", return_value=Path(tmp)):
            server.fetch_recent_matches_formatted(86080912, limit=5, allow_network=True)
        self.assertLessEqual(len(server._RECENT_MATCHES_CACHE), 256)
        self.assertIn(86080912, server._RECENT_MATCHES_CACHE)
        self.assertNotIn(10_000, server._RECENT_MATCHES_CACHE)


if __name__ == "__main__":
    unittest.main()
