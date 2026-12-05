# -*- coding: utf-8 -*-
"""第四轮安全加固：跨站 POST / 带副作用的跨站 GET（CSRF）、DNS rebinding、目标数值 NaN、
响应安全头（server.py 和 vercel.json）、最近比赛缓存上限。

全部离线运行，所有写操作都换成桩函数，不写 roster.json、Supabase、/tmp/dota_reports 或 reports/。
"""
import importlib.util
import io
import json
import os
import re
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import cloud_store
import draft_and_phase_coach
import server

REPO_ROOT = Path(__file__).resolve().parent.parent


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
        # true/false 会被 float() 当成 1.0/0.0；400 位的整数转 float 会抛 OverflowError（不能变成 500）
        for bad in ("nan", "NaN", "inf", "-Infinity", "1e999", "abc", True, False, 10 ** 400):
            with self.subTest(target=str(bad)[:20]):
                h = self._save(bad)
                self.assertEqual(h.resp_status, 400, h.json())
        self.assertEqual(self.saved, [])

    def test_normal_target_is_saved_and_label_is_capped(self):
        h = self._save("0.8", label_zh="很" * 500)
        self.assertEqual(h.resp_status, 200, h.json())
        self.assertEqual(self.saved[0]["target"], 0.8)
        self.assertLessEqual(len(self.saved[0]["label_zh"]), 60)

    def test_stored_non_finite_targets_are_skipped_when_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "player_goals.json").write_text(
                # 坏条目放在前面：原来一条转不成浮点数就抛异常，后面所有人的目标都读不到
                '{"3": {"metric": "m", "target": 1' + "0" * 400 + '}, "4": {"metric": "m", "target": true}, '
                '"1": {"metric": "m", "target": NaN}, "2": {"metric": "m", "target": 3}}',
                encoding="utf-8")
            with patch.object(cloud_store, "get_tmp_reports_dir", return_value=Path(tmp)):
                goals = cloud_store.cloud_fetch_player_goals({"supabase_url": "", "supabase_key": ""})
        self.assertEqual(sorted(goals), ["2"])
        json.loads(json.dumps(goals, allow_nan=False))


class TestCrossSiteGetWithSideEffects(_LocalServerWithoutToken):
    """GET /api/match/<id>?refresh=1 / analyze=1 会重新拉数据、重建并写报告。
    别的网站用 <img src> 就能让浏览器发这个 GET，而且不带 Origin。"""

    MID = 9083213997

    def setUp(self):
        super().setUp()
        self.built = []

        def fake_build(mid, **kw):
            self.built.append((mid, kw.get("force_refresh"), kw.get("allow_build")))
            return {"match_id": mid}

        self._p3 = patch.object(server, "get_or_build_match_report", side_effect=fake_build)
        self._p3.start()

    def tearDown(self):
        self._p3.stop()
        super().tearDown()

    def _get(self, path, headers):
        h = _Handler("GET", path, headers=headers)
        h.do_GET()
        return h

    def test_cross_site_rebuild_is_refused(self):
        vercel_style = "/api/index.py?__vercel_path=" + urllib.parse.quote(f"/api/match/{self.MID}?refresh=1&analyze=1")
        paths = [f"/api/match/{self.MID}?refresh=1&analyze=1", f"/api/match/{self.MID}?refresh=1",
                 f"/api/match/{self.MID}?analyze=1", f"/api/match?match_id={self.MID}&analyze=1", vercel_style]
        for site in ("cross-site", "same-site"):
            for path in paths:
                h = self._get(path, {"Host": "127.0.0.1:8788", "Sec-Fetch-Site": site})
                self.assertEqual(h.resp_status, 403, (site, path, h.json()))
                self.assertEqual(h.json()["error_code"], "CROSS_SITE_REQUEST")
                self.assertEqual(h.json()["error"], server._CLIENT_ERROR_WHITELIST["CROSS_SITE_REQUEST"])
        self.assertEqual(self.built, [])

    def test_same_origin_address_bar_and_scripts_can_still_rebuild(self):
        # 本站前端的 fetch 是 same-origin；地址栏直接打开是 none；curl / 脚本不带这个头
        for headers in ({"Host": "127.0.0.1:8788", "Sec-Fetch-Site": "same-origin"},
                        {"Host": "127.0.0.1:8788", "Sec-Fetch-Site": "none"},
                        {"Host": "127.0.0.1:8788"}):
            h = self._get(f"/api/match/{self.MID}?refresh=1&analyze=1", headers)
            self.assertEqual(h.resp_status, 200, (headers, h.json()))
        self.assertEqual(self.built, [(self.MID, True, True)] * 3)

    def test_cross_site_plain_read_is_unchanged(self):
        # 不带 refresh/analyze 的只读 GET 不重建、不写盘，别的网站读也照旧放行
        h = self._get(f"/api/match/{self.MID}", {"Host": "127.0.0.1:8788", "Sec-Fetch-Site": "cross-site"})
        self.assertEqual(h.resp_status, 200, h.json())
        self.assertEqual(self.built, [(self.MID, False, False)])


class TestDnsRebindingWithoutToken(_LocalServerWithoutToken):
    """DNS rebinding：攻击者的域名先解析到自己的服务器，再改指向 127.0.0.1。
    这时页面和本机 server.py 同源，Origin 等于 Host，跨站检查拦不住。"""

    def _post_plan(self, host, origin=None):
        headers = {"Content-Type": "application/json", "Host": host}
        if origin:
            headers["Origin"] = origin
        return _post("/api/pregame_plan", {"own_picks": []}, headers)

    def test_post_through_a_rebound_domain_is_refused(self):
        h = self._post_plan("rebind.attacker.test:8788", "http://rebind.attacker.test:8788")
        self.assertEqual(h.resp_status, 403, h.json())
        self.assertEqual(h.json()["error_code"], "HOST_NOT_ALLOWED")
        self.assertIn("TEAM_TOKEN", h.json()["error"])
        self.assertEqual(self.plan_calls, [])

    def test_get_through_a_rebound_domain_is_refused(self):
        built = []
        with patch.object(server, "get_or_build_match_report",
                          side_effect=lambda mid, **kw: built.append(mid) or {"match_id": mid}):
            for path in ("/api/match/9083213997?refresh=1&analyze=1", "/api/match/9083213997", "/api/init", "/"):
                h = _Handler("GET", path, headers={"Host": "rebind.attacker.test:8788", "Sec-Fetch-Site": "same-origin"})
                h.do_GET()
                self.assertEqual(h.resp_status, 403, path)
                self.assertEqual(h.json()["error_code"], "HOST_NOT_ALLOWED")
        self.assertEqual(built, [])

    def test_domain_names_and_lookalikes_are_refused(self):
        for host in ("evil.example", "evil.example:8788", "localhost.evil.example", "127.0.0.1.nip.io:8788",
                     "[::1].evil.example", "::1", "127.0.0.1:80ab", "localhost:8788:1", "[evil.example]:8788",
                     "1.2.3", ".localhost"):
            with self.subTest(host=host):
                h = self._post_plan(host)
                self.assertEqual(h.resp_status, 403)
        self.assertEqual(self.plan_calls, [])

    def test_localhost_and_ip_literals_still_work(self):
        # IP 字面量让手机在局域网里直接用 http://192.168.x.x:8788 访问
        hosts = ("localhost", "localhost:8788", "LocalHost:8788", "dota.localhost:8788", "127.0.0.1", "127.0.0.1:8788",
                 "192.168.1.23:8788", "[::1]", "[::1]:8788", "[fe80::1]:8788")
        for host in hosts:
            h = self._post_plan(host, f"http://{host.lower()}")
            self.assertEqual(h.resp_status, 200, (host, h.json()))
        self.assertEqual(len(self.plan_calls), len(hosts))


class TestHostCheckOnlyWhenWritesAreOpen(unittest.TestCase):
    """配了 TEAM_TOKEN（线上 Vercel）就靠口令挡，不看 Host；Vercel 上没配口令时写操作本来就是 503。"""

    def setUp(self):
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

    def test_domain_host_is_served_when_team_token_is_configured(self):
        with patch.dict(os.environ, {"TEAM_TOKEN": "s3cret-token", "VERCEL": "1"}):
            h = _post("/api/pregame_plan", {"own_picks": []},
                      {"Content-Type": "application/json", "Host": "dota.example.app",
                       "Origin": "https://dota.example.app", "X-Team-Token": "s3cret-token"})
            self.assertEqual(h.resp_status, 200, h.json())
            g = _Handler("GET", "/api/heroes", headers={"Host": "dota.example.app"})
            g.do_GET()
            self.assertEqual(g.resp_status, 200)
        with patch.dict(os.environ, {"TEAM_TOKEN": "s3cret-token", "VERCEL": ""}):
            h = _post("/api/pregame_plan", {"own_picks": []},
                      {"Content-Type": "application/json", "Host": "dota.lan.example:8788", "X-Team-Token": "s3cret-token"})
            self.assertEqual(h.resp_status, 200, h.json())
        self.assertEqual(len(self.plan_calls), 2)

    def test_vercel_without_token_keeps_reads_and_refuses_writes_with_503(self):
        with patch.dict(os.environ, {"TEAM_TOKEN": "", "VERCEL": "1"}):
            g = _Handler("GET", "/api/heroes", headers={"Host": "dota.example.app"})
            g.do_GET()
            self.assertEqual(g.resp_status, 200)
            h = _post("/api/pregame_plan", {"own_picks": []},
                      {"Content-Type": "application/json", "Host": "dota.example.app"})
            self.assertEqual(h.resp_status, 503, h.json())
        self.assertEqual(self.plan_calls, [])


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


def _load_build_static_hashes():
    spec = importlib.util.spec_from_file_location("build_static_hashes", REPO_ROOT / "tools" / "build_static_hashes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _vercel_headers_for(cfg, path):
    """按 Vercel 的规则算一个路径最终带哪些响应头：所有匹配的条目都生效，同名的以后面的为准。
    source 按正则整串匹配（本文件里的 source 只用到分组和 .*，与 path-to-regexp 写法一致）。"""
    out = {}
    for entry in cfg.get("headers") or []:
        if re.fullmatch(entry["source"], path):
            for h in entry.get("headers") or []:
                out[h["key"].lower()] = h["value"]
    return out


class TestVercelStaticRoutesHeaders(unittest.TestCase):
    """线上 /、JS、CSS 是 Vercel 按 vercel.json 直接给的静态文件，不经过 server.py。
    frame-ancestors 写在 Report-Only 的 CSP 里，浏览器只报告不执行，所以要单独发 X-Frame-Options。"""

    def setUp(self):
        self.cfg = json.loads((REPO_ROOT / "vercel.json").read_text(encoding="utf-8"))

    def _catch_all_headers(self, cfg):
        entries = [e for e in cfg.get("headers") or [] if e.get("source") == "/(.*)"]
        self.assertEqual(len(entries), 1, "vercel.json 应该有一条 /(.*) 的通配 headers")
        return {h["key"]: h["value"] for h in entries[0].get("headers") or []}

    def test_catch_all_entry_sets_nosniff_and_deny(self):
        hdrs = self._catch_all_headers(self.cfg)
        self.assertEqual(hdrs.get("X-Frame-Options"), "DENY")
        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")

    def test_every_route_gets_them_and_hashed_assets_keep_immutable_cache(self):
        js_hash, css_hash = _load_build_static_hashes().compute_asset_hashes(REPO_ROOT)
        hashed = (f"/app.{js_hash}.js", f"/styles.{css_hash}.css")
        for path in ("/", "/match/9083213997", "/pregame", "/heroes", "/app.js", "/styles.css",
                     "/static/heroes.html", "/api/init") + hashed:
            got = _vercel_headers_for(self.cfg, path)
            self.assertEqual(got.get("x-frame-options"), "DENY", path)
            self.assertEqual(got.get("x-content-type-options"), "nosniff", path)
            self.assertEqual(got.get("x-robots-tag"), "noindex", path)
        for path in hashed:
            self.assertEqual(_vercel_headers_for(self.cfg, path).get("cache-control"),
                             "public, max-age=31536000, immutable", path)

    def test_hash_rebuild_keeps_the_new_headers(self):
        # tools/build_static_hashes.py 每次改 app.js 都会重写 vercel.json
        mod = _load_build_static_hashes()
        text = (REPO_ROOT / "vercel.json").read_text(encoding="utf-8")
        rebuilt = json.loads(mod.build_updated_vercel_json(text, "deadbeef", "cafebabe"))
        hdrs = self._catch_all_headers(rebuilt)
        self.assertEqual(hdrs.get("X-Frame-Options"), "DENY")
        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(_vercel_headers_for(rebuilt, "/app.deadbeef.js").get("cache-control"),
                         "public, max-age=31536000, immutable")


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
