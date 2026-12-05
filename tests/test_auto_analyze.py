# -*- coding: utf-8 -*-
"""
赛后自动复盘（tools/auto_analyze.py）：不联网。

两类替身：
- FakeHttp：直接替换 http 函数，测选比赛、排序、上限、口令错误等逻辑。
- 本机 http.server（127.0.0.1 临时端口）：测真实的 default_http（超时、断连、重定向、Retry-After）
  和 main() 的退出码与汇总输出。

覆盖：
1. 只挑最近 N 天内、同一边 ≥2 名花名册成员的比赛；对面的花名册成员不算一起打。
2. 花名册按网站自己的 iter_roster_accounts 读：小号/merged_into 并入大号按一人算，
   merge_accounts_enabled=false 不合并，只写在 account_aliases 里的小号也会去拉，玩家条目可以是字符串。
3. 线上状态：没分析过 → 版本旧 → 未解析基础报告重试（只重试 24 小时内的比赛），按这个顺序占每轮名额。
4. 网络错误（超时、连不上、断连）按单次请求记录，后面的比赛照常处理，汇总一定打印。
5. 带口令的请求不跟随重定向，口令不会被转发到别的地址，也不出现在日志里。
6. OpenDota：请求之间有停顿；429/5xx 有限次退避重试（按 Retry-After），总等待有上限；拉不到的账号写进汇总。
7. 口令被拒（401/403）立刻停止；线上返回 stale 旧报告不算“已分析”。
8. 退出码：有任何失败就非 0，但汇总先打印。
"""
import contextlib
import email.utils
import http.server
import io
import json
import os
import re
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import dota_analyst
from tools import auto_analyze

NOW = 1_796_000_000
SITE = "https://site.example"
TOKEN = "test-team-token-not-real"
FORBIDDEN_PORT = 8791  # Richard 本机的旧服务，绝不能碰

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


def _rm(mid, hours_ago, slot=1, now=NOW):
    row = {"match_id": mid, "start_time": int(now - hours_ago * 3600), "radiant_win": True}
    if slot is not None:
        row["player_slot"] = slot
    return row


RECENT = {
    1001: [_rm(500, 1), _rm(400, 5), _rm(300, 30), _rm(100, 200)],
    2001: [_rm(500, 1), _rm(300, 30), _rm(100, 200)],
    3001: [_rm(400, 5)],
    3002: [_rm(400, 5), _rm(600, 2)],  # 600 只有小号，和大号是同一人
}


class FakeHttp:
    def __init__(self, site_state, analyze_parsed=True, recent=None, log=None, analyze=None, opendota=None):
        self.calls = []
        self.site_state = site_state
        self.analyze_parsed = analyze_parsed
        self.recent = RECENT if recent is None else recent
        self.log = log
        self.analyze = analyze  # 可选：mid -> (status, body)
        self.opendota = opendota  # 可选：(aid, 第几次请求) -> (status, body) 或 None

    def __call__(self, method, url, headers, timeout):
        self.calls.append((method, url, dict(headers)))
        if self.log is not None:
            self.log.append(("http", url))
        if url.startswith(auto_analyze.OPENDOTA_BASE):
            aid = int(url.rsplit("/players/", 1)[1].split("/")[0])
            if self.opendota is not None:
                n = sum(1 for _, u, _ in self.calls if u == url)
                res = self.opendota(aid, n)
                if res is not None:
                    return res
            return 200, self.recent.get(aid, [])
        assert url.startswith(SITE), url
        mid = int(url.split("/api/match/")[1].split("?")[0])
        if "analyze=1" in url:
            if headers.get("X-Team-Token") != TOKEN:
                return 401, {"ok": False, "error_code": "AUTH_REQUIRED"}
            if self.analyze is not None:
                return self.analyze(mid)
            return 200, {"ok": True, "report": {"match_id": mid, "is_parsed": self.analyze_parsed}}
        return 200, self.site_state[mid]


def _analyze_ids(http):
    return [int(u.split("/api/match/")[1].split("?")[0]) for _, u, _ in http.calls if "analyze=1" in u]


class _SleepRecorder:
    """替换 time.sleep：不真睡，只记录。"""

    def __init__(self, log):
        self.log = log
        self.waits = []

    def __call__(self, secs):
        self.waits.append(float(secs))
        self.log.append(("sleep", float(secs)))


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        self.roster_path = self.tmpdir / "roster.json"
        self.roster_path.write_text(json.dumps(ROSTER), encoding="utf-8")
        self.events = []
        self.sleeper = _SleepRecorder(self.events)
        patcher = mock.patch.object(auto_analyze.time, "sleep", self.sleeper)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def _roster(self, data):
        p = self.tmpdir / f"roster_{len(list(self.tmpdir.iterdir()))}.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return p

    def _run(self, http, token=TOKEN, roster_path=None, **kw):
        return auto_analyze.run(
            SITE, token, http=http, roster_path=roster_path or self.roster_path, now=NOW, pause_sec=0, **kw
        )


class TestAutoAnalyze(_Base):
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

    def test_site_status_error_is_failure_not_analyzed(self):
        # 查线上状态出错（HTTP 200 但 ok=false）：不分析，并记成失败（工作流要报红），不是“跳过”
        state = {500: {"ok": False}, 400: {"ok": True, "report": {"is_parsed": True}}, 300: {"ok": True, "report": {"is_parsed": True}}}
        http = FakeHttp(state)
        result = self._run(http)
        self.assertEqual(result["analyzed"], [])
        self.assertEqual([f["match_id"] for f in result["failed"]], [500])
        self.assertIn("HTTP 200", json.dumps(result["failed"][0], ensure_ascii=False))
        self.assertNotIn(500, _analyze_ids(http))

    def test_uses_real_roster_file(self):
        members = auto_analyze.load_roster_members(auto_analyze.REPO_ROOT / "roster.json")
        all_ids = [a for m in members for a in m["account_ids"]]
        self.assertEqual(len(all_ids), len(set(all_ids)), "同一账号不能出现在两个成员下")
        main_id = json.loads((auto_analyze.REPO_ROOT / "roster.json").read_text(encoding="utf-8"))["main_account_id"]
        self.assertIn(int(main_id), all_ids)


class TestSquadSides(_Base):
    def test_opposite_sides_do_not_count_as_together(self):
        roster = self._roster({"players": {"1": {"name": "A"}, "2": {"name": "B"}, "3": {"name": "C"}}})
        recent = {
            1: [_rm(77, 1, 0), _rm(78, 2, 0), _rm(79, 3, 0), _rm(80, 4, 0)],
            2: [_rm(77, 1, 128), _rm(78, 2, 1), _rm(79, 3, 130), _rm(80, 4, None)],
            3: [_rm(78, 2, 128), _rm(79, 3, 131)],
        }
        members = auto_analyze.load_roster_members(roster)
        found = auto_analyze.find_squad_matches(members, FakeHttp({}, recent=recent), NOW, 3, 2)
        # 77：A 天辉、B 夜魇 → 不算；78：A+B 天辉；79：B+C 夜魇；80：B 没有 player_slot，不知道在哪边 → 不算
        self.assertEqual([(m["match_id"], m["member_count"]) for m in found], [(78, 2), (79, 2)])


class TestRosterSemantics(_Base):
    VARIANTS = {
        "real": None,
        "merge_disabled": {
            "merge_accounts_enabled": False,
            "account_aliases": {"5": 1},
            "players": {"1": {"name": "A"}, "5": {"name": "B"}},
        },
        "alias_only": {"account_aliases": {"9": 1}, "players": {"1": {"name": "A"}, "2": {"name": "B"}}},
        "string_entry": {"players": {"1": "A", "2": {"name": "B"}}},
        "merged_into_without_alias": {
            "players": {"1": {"name": "A", "account_ids": [1, 5]}, "5": {"name": "A smurf", "merged_into": 1}}
        },
        "main_not_in_players": {"main_account_id": 7, "main_name": "我", "players": {"2": {"name": "B"}}},
    }

    def test_members_match_site_roster_function(self):
        for label, data in self.VARIANTS.items():
            with self.subTest(roster=label):
                if data is None:
                    path = auto_analyze.REPO_ROOT / "roster.json"
                    data = json.loads(path.read_text(encoding="utf-8"))
                else:
                    path = self._roster(data)
                try:
                    ours = auto_analyze.load_roster_members(path)
                except Exception as exc:  # noqa: BLE001 - 修之前字符串条目会崩
                    self.fail(f"load_roster_members 崩了：{type(exc).__name__}: {exc}")
                site = dota_analyst.iter_roster_accounts(data)
                self.assertEqual(
                    {m["canonical_id"]: sorted(m["account_ids"]) for m in ours},
                    {m["canonical_id"]: sorted(m["account_ids"]) for m in site},
                )

    def _found(self, label, recent):
        members = auto_analyze.load_roster_members(self._roster(self.VARIANTS[label]))
        http = FakeHttp({}, recent=recent)
        found = auto_analyze.find_squad_matches(members, http, NOW, 3, 2)
        return [(m["match_id"], m["member_count"]) for m in found], http

    def test_alias_only_account_is_fetched_and_counted(self):
        found, http = self._found("alias_only", {9: [_rm(70, 1, 0)], 2: [_rm(70, 1, 1)]})
        self.assertIn(f"{auto_analyze.OPENDOTA_BASE}/players/9/recentMatches", [u for _, u, _ in http.calls])
        self.assertEqual(found, [(70, 2)])

    def test_merged_into_smurf_solo_game_is_one_person(self):
        found, _ = self._found("merged_into_without_alias", {5: [_rm(88, 1, 0)]})
        self.assertEqual(found, [])

    def test_merge_disabled_keeps_accounts_separate(self):
        found, _ = self._found("merge_disabled", {1: [_rm(99, 1, 0)], 5: [_rm(99, 1, 2)]})
        self.assertEqual(found, [(99, 2)])

    def test_string_player_entry_is_supported(self):
        try:
            found, _ = self._found("string_entry", {1: [_rm(55, 1, 0)], 2: [_rm(55, 1, 3)]})
        except Exception as exc:  # noqa: BLE001
            self.fail(f"字符串玩家条目让脚本崩了：{type(exc).__name__}: {exc}")
        self.assertEqual(found, [(55, 2)])


class TestBudgetOrdering(_Base):
    def test_never_analyzed_before_stale_before_unparsed_retries(self):
        roster = self._roster({"players": {"1": {"name": "A"}, "2": {"name": "B"}}})
        hours = {201: 1, 202: 2, 203: 3, 204: 4, 205: 5, 206: 6, 207: 10, 208: 30, 209: 40, 210: 50}
        recent = {aid: [_rm(mid, h, slot) for mid, h in hours.items()] for aid, slot in ((1, 0), (2, 1))}
        unparsed = {"ok": True, "report": {"is_parsed": False}}
        state = {mid: unparsed for mid in (201, 202, 203, 204, 205, 206, 210)}
        state[207] = {"ok": True, "stale": True, "report": {"is_parsed": True, "stale": True}}
        state[208] = {"ok": True, "not_analyzed": True}
        state[209] = {"ok": True, "not_analyzed": True}
        http = FakeHttp(state, analyze_parsed=False, recent=recent)
        result = self._run(http, roster_path=roster, max_analyses=6)
        # 没分析过的（208、209）先上，然后是版本旧的 207，剩下的名额才给未解析重试（新的在前）
        self.assertEqual(_analyze_ids(http), [208, 209, 207, 201, 202, 203])
        self.assertEqual([d["match_id"] for d in result["deferred"]], [204, 205, 206])
        # 210 已经 50 小时还没解析：不再自动重试
        skipped = {s["match_id"]: s["reason"] for s in result["skipped"]}
        self.assertIn(210, skipped)
        self.assertIn("24", skipped[210])
        self.assertEqual(result["failed"], [])


class TestOpenDotaPacing(_Base):
    ROSTER2 = {"players": {"1": {"name": "A"}, "2": {"name": "B"}}}

    def test_pause_between_opendota_calls(self):
        roster = self._roster({"players": {str(i): {"name": str(i)} for i in range(1, 5)}})
        http = FakeHttp({}, recent={}, log=self.events)
        auto_analyze.find_squad_matches(auto_analyze.load_roster_members(roster), http, NOW, 3, 2)
        od = [i for i, e in enumerate(self.events) if e[0] == "http"]
        self.assertEqual(len(od), 4)
        for a, b in zip(od, od[1:]):
            gap = [e[1] for e in self.events[a + 1:b] if e[0] == "sleep"]
            self.assertTrue(gap and sum(gap) >= 0.5, f"两次 OpenDota 请求之间没有停顿：{self.events}")

    def test_429_and_5xx_are_retried_with_backoff(self):
        recent = {1: [_rm(300, 1, 0)], 2: [_rm(300, 1, 1)]}

        def od(aid, n):
            if aid == 2 and n == 1:
                return 429, {"error": "rate limit exceeded"}
            if aid == 2 and n == 2:
                return 503, None
            return None

        http = FakeHttp({300: {"ok": True, "not_analyzed": True}}, recent=recent, opendota=od, log=self.events)
        result = self._run(http, roster_path=self._roster(self.ROSTER2))
        self.assertEqual([m["match_id"] for m in result["analyzed"]], [300])
        b_calls = [u for _, u, _ in http.calls if "/players/2/" in u]
        self.assertEqual(len(b_calls), 3)
        self.assertFalse(result.get("opendota_failed"))
        # 两次重试前都等过，而且第二次等得不比第一次短（退避）
        b_idx = [i for i, e in enumerate(self.events) if e[0] == "http" and "/players/2/" in e[1]]
        waits = [sum(e[1] for e in self.events[a + 1:b] if e[0] == "sleep") for a, b in zip(b_idx, b_idx[1:])]
        self.assertEqual(len(waits), 2)
        self.assertGreater(waits[0], 0)
        self.assertGreaterEqual(waits[1], waits[0])

    def test_persistent_5xx_is_bounded_and_reported(self):
        recent = {1: [_rm(300, 1, 0)]}
        http = FakeHttp(
            {300: {"ok": True, "not_analyzed": True}},
            recent=recent,
            opendota=lambda aid, n: (502, None) if aid == 2 else None,
        )
        result = self._run(http, roster_path=self._roster(self.ROSTER2))
        self.assertEqual(sum(1 for _, u, _ in http.calls if "/players/2/" in u), 3)
        failed = result.get("opendota_failed") or []
        self.assertEqual([f["account_id"] for f in failed], [2])
        self.assertIn("502", failed[0]["error"])


class TestSiteResponses(_Base):
    def _state3(self):
        return {mid: {"ok": True, "not_analyzed": True} for mid in (500, 400, 300)}

    def test_403_stops_loop_immediately(self):
        http = FakeHttp(self._state3(), analyze=lambda mid: (403, {"ok": False, "error_code": "FORBIDDEN"}))
        result = self._run(http)
        self.assertEqual(_analyze_ids(http), [500])
        self.assertTrue(result.get("stopped"))
        self.assertEqual(result["analyzed"], [])
        self.assertEqual([d["match_id"] for d in result["deferred"]], [400, 300])

    def test_stale_report_returned_is_not_counted_as_analyzed(self):
        def analyze(mid):
            if mid == 400:
                return 200, {"ok": True, "stale": True, "report": {"match_id": mid, "is_parsed": True}}
            return 200, {"ok": True, "report": {"match_id": mid, "is_parsed": True}}

        http = FakeHttp(self._state3(), analyze=analyze)
        result = self._run(http)
        self.assertEqual([a["match_id"] for a in result["analyzed"]], [500, 300])
        self.assertEqual([f["match_id"] for f in result["failed"]], [400])

    def test_time_budget_defers_rest_and_returns_summary(self):
        clock = [0.0]

        def analyze(mid):
            clock[0] += 400.0  # 每场分析“花了” 400 秒
            return 200, {"ok": True, "report": {"match_id": mid, "is_parsed": True}}

        recent = {aid: [_rm(mid, i + 1, slot) for i, mid in enumerate((501, 502, 503, 504, 505))] for aid, slot in ((1, 0), (2, 1))}
        state = {mid: {"ok": True, "not_analyzed": True} for mid in (501, 502, 503, 504, 505)}
        http = FakeHttp(state, analyze=analyze, recent=recent)
        roster = self._roster({"players": {"1": {"name": "A"}, "2": {"name": "B"}}})
        with mock.patch.object(auto_analyze.time, "monotonic", lambda: clock[0]):
            result = self._run(http, roster_path=roster, max_analyses=6)
        # 整轮 15 分钟预算：第 3 场开始前过了 800 秒，还能做；第 4 场开始前已 1200 秒，剩下的顺延到下一轮
        self.assertEqual(_analyze_ids(http), [501, 502, 503])
        self.assertEqual([d["match_id"] for d in result["deferred"]], [504, 505])
        self.assertTrue(all("时间" in d["reason"] for d in result["deferred"]))


# ---------------------------------------------------------------------------
# 本机 http.server：真实 default_http
# ---------------------------------------------------------------------------


class _LocalServer:
    """127.0.0.1 临时端口上的 HTTP 服务。respond(server, handler) 负责回应每个 GET。"""

    def __init__(self, respond):
        outer = self
        self.requests = []  # [(path, {小写头: 值})]
        self.release = threading.Event()
        self._lock = threading.Lock()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                with outer._lock:
                    outer.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                respond(outer, self)

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        assert self.port != FORBIDDEN_PORT
        self.host = f"127.0.0.1:{self.port}"
        self.url = f"http://{self.host}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def count(self, pattern):
        with self._lock:
            return sum(1 for p, _ in self.requests if re.search(pattern, p))

    def close(self):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def _send_json(handler, status, obj, headers=None):
    body = json.dumps(obj).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    for k, v in (headers or {}).items():
        handler.send_header(k, v)
    handler.end_headers()
    handler.wfile.write(body)


def _hang(server, handler):
    """一直不回应，最多 3 秒后直接断开连接。"""
    server.release.wait(3)


class _RealHttpBase(_Base):
    def _server(self, respond):
        srv = _LocalServer(respond)
        self.addCleanup(srv.close)
        return srv

    def _patch(self, **values):
        for name, value in values.items():
            p = mock.patch.object(auto_analyze, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)


class TestDefaultHttpReal(_RealHttpBase):
    def test_timeout_becomes_fetch_error(self):
        srv = self._server(_hang)
        start = time.monotonic()
        with self.assertRaises(Exception) as ctx:
            auto_analyze.default_http("GET", srv.url + "/slow", {}, 0.3)
        self.assertEqual(type(ctx.exception).__name__, "FetchError", repr(ctx.exception))
        self.assertIn("超时", str(ctx.exception))
        self.assertLess(time.monotonic() - start, 2.5)

    def test_refused_and_dropped_connections_become_fetch_error(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
        s.close()
        self.assertNotEqual(free_port, FORBIDDEN_PORT)

        def drop(server, handler):
            handler.close_connection = True  # 不写任何响应就断开

        dropper = self._server(drop)
        for label, url in (("refused", f"http://127.0.0.1:{free_port}/x"), ("dropped", dropper.url + "/x")):
            with self.subTest(label):
                with self.assertRaises(Exception) as ctx:
                    auto_analyze.default_http("GET", url, {}, 2)
                self.assertEqual(type(ctx.exception).__name__, "FetchError", repr(ctx.exception))

    def test_token_request_is_not_redirected(self):
        target = self._server(lambda s, h: _send_json(h, 200, {"ok": True, "report": {"is_parsed": True}}))

        def redirect(server, handler):
            handler.send_response(308)
            handler.send_header("Location", f"{target.url}/steal{handler.path}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        site = self._server(redirect)
        err = None
        try:
            auto_analyze.default_http("GET", site.url + "/api/match/1?analyze=1&part=summary", {"X-Team-Token": TOKEN}, 5)
        except Exception as exc:  # noqa: BLE001
            err = exc
        self.assertEqual([h.get("x-team-token") for _, h in target.requests], [], "口令被转发到了重定向目标")
        self.assertIsNotNone(err, "带口令的请求跟随了重定向")
        self.assertEqual(type(err).__name__, "RedirectRefused")
        self.assertIn(target.host, str(err))
        self.assertIn("PUBLIC_APP_URL", str(err))
        self.assertNotIn(TOKEN, str(err))

        # 不带口令的请求（OpenDota、查线上状态）照常跟随重定向
        status, body = auto_analyze.default_http("GET", site.url + "/api/match/1?part=summary", {}, 5)[:2]
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True, "report": {"is_parsed": True}})

    def test_retry_after_is_honored(self):
        retry_date = email.utils.formatdate(time.time() + 5, usegmt=True)

        def od(server, handler):
            m = re.match(r"/players/(\d+)/recentMatches", handler.path)
            aid = int(m.group(1))
            n = server.count(rf"^/players/{aid}/")
            if aid == 2 and n == 1:
                return _send_json(handler, 429, {"error": "rate limit"}, {"Retry-After": "7"})
            if aid == 3 and n == 1:
                return _send_json(handler, 429, {"error": "rate limit"}, {"Retry-After": retry_date})
            slot = {1: 0, 2: 1, 3: 2}[aid]
            return _send_json(handler, 200, [_rm(300, 1, slot)])

        srv = self._server(od)
        self._patch(OPENDOTA_BASE=srv.url)
        roster = self._roster({"players": {"1": {"name": "A"}, "2": {"name": "B"}, "3": {"name": "C"}}})
        members = auto_analyze.load_roster_members(roster)
        found = auto_analyze.find_squad_matches(members, auto_analyze.default_http, NOW, 3, 2)
        self.assertEqual([(m["match_id"], m["member_count"]) for m in found], [(300, 3)])
        self.assertIn(7.0, self.sleeper.waits)
        self.assertTrue(any(3.0 <= w <= 6.0 for w in self.sleeper.waits), self.sleeper.waits)

    def test_total_retry_wait_is_capped(self):
        def od(server, handler):
            aid = int(re.match(r"/players/(\d+)/", handler.path).group(1))
            ra = "3600" if aid == 11 else "50"
            return _send_json(handler, 429, {"error": "rate limit"}, {"Retry-After": ra})

        od_srv = self._server(od)
        site = self._server(lambda s, h: _send_json(h, 500, {"ok": False}))
        self._patch(OPENDOTA_BASE=od_srv.url)
        roster = self._roster({"players": {str(i): {"name": str(i)} for i in range(1, 12)}})
        result = auto_analyze.run(site.url, TOKEN, roster_path=roster, now=NOW, pause_sec=0)
        failed = result.get("opendota_failed") or []
        self.assertEqual(sorted(f["account_id"] for f in failed), list(range(1, 12)))
        # 每次等待不超过 60 秒，整轮等待（含请求间停顿）远低于 20 分钟的工作流超时
        self.assertLessEqual(max(self.sleeper.waits), 60)
        self.assertLessEqual(sum(self.sleeper.waits), 180)
        self.assertEqual(site.requests, [])


class TestMainEndToEnd(_RealHttpBase):
    """main()：真实 default_http + 本机假 OpenDota / 假线上站点 + 仓库里的 roster.json。"""

    def setUp(self):
        super().setUp()
        roster = json.loads((auto_analyze.REPO_ROOT / "roster.json").read_text(encoding="utf-8"))
        self.a = int(roster["main_account_id"])
        self.b = next(int(k) for k in roster["players"] if int(k) != self.a)
        self.now = time.time()
        self._patch(OPENDOTA_TIMEOUT=2, SITE_TIMEOUT=2, ANALYZE_TIMEOUT=0.5)

    def _od(self, fail_account=None):
        a, b, now = self.a, self.b, self.now

        def respond(server, handler):
            aid = int(re.match(r"/players/(\d+)/", handler.path).group(1))
            if aid == fail_account:
                return _send_json(handler, 500, {"error": "boom"})
            if aid == a:
                return _send_json(handler, 200, [_rm(9003, 1, 0, now), _rm(9002, 2, 1, now), _rm(9001, 3, 2, now)])
            if aid == b:
                return _send_json(handler, 200, [_rm(9003, 1, 3, now), _rm(9002, 2, 4, now), _rm(9001, 3, 1, now)])
            return _send_json(handler, 200, [])

        return respond

    def _site(self, analyze):
        def respond(server, handler):
            mid = int(re.match(r"/api/match/(\d+)", handler.path).group(1))
            if "analyze=1" in handler.path:
                return analyze(server, handler, mid)
            return _send_json(handler, 200, {"ok": True, "not_analyzed": True, "match_id": mid})

        return respond

    def _main(self, analyze, fail_account=None):
        od = self._server(self._od(fail_account))
        site = self._server(self._site(analyze))
        self._patch(OPENDOTA_BASE=od.url)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"TEAM_TOKEN": TOKEN}), contextlib.redirect_stdout(out):
            try:
                code = auto_analyze.main(["--site-url", site.url])
            except BaseException as exc:  # noqa: BLE001 - 修之前网络错误会直接把 main 打断
                self.fail(f"main() 抛出 {type(exc).__name__}: {exc}，没有打印汇总")
        text = out.getvalue()
        self.assertNotIn(TOKEN, text, "口令出现在日志里")
        summary = json.loads(text.strip().splitlines()[-1])
        return code, summary, site

    @staticmethod
    def _ok(server, handler, mid):
        _send_json(handler, 200, {"ok": True, "report": {"match_id": mid, "is_parsed": True}})

    def test_all_ok_exits_zero(self):
        code, summary, _ = self._main(self._ok)
        self.assertEqual([a["match_id"] for a in summary["analyzed"]], [9003, 9002, 9001])
        self.assertEqual(code, 0)

    def test_network_error_is_recorded_and_run_continues(self):
        def analyze(server, handler, mid):
            if mid == 9002:
                return _hang(server, handler)
            return self._ok(server, handler, mid)

        code, summary, _ = self._main(analyze)
        self.assertEqual([a["match_id"] for a in summary["analyzed"]], [9003, 9001])
        self.assertEqual([f["match_id"] for f in summary["failed"]], [9002])
        self.assertIn("超时", json.dumps(summary["failed"], ensure_ascii=False))
        self.assertEqual(code, 1)

    def test_auth_error_stops_and_fails(self):
        code, summary, site = self._main(lambda s, h, mid: _send_json(h, 401, {"ok": False, "error_code": "AUTH_REQUIRED"}))
        self.assertEqual(site.count(r"analyze=1"), 1)
        self.assertTrue(summary.get("stopped"))
        self.assertEqual(summary["analyzed"], [])
        self.assertEqual(code, 1)

    def test_redirected_token_request_is_refused(self):
        target = self._server(lambda s, h: _send_json(h, 200, {"ok": True, "report": {"is_parsed": True}}))

        def analyze(server, handler, mid):
            handler.send_response(307)
            handler.send_header("Location", f"{target.url}{handler.path}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        code, summary, site = self._main(analyze)
        self.assertEqual([h.get("x-team-token") for _, h in target.requests], [])
        self.assertIn("PUBLIC_APP_URL", summary.get("stopped") or "")
        self.assertIn(target.host, summary.get("stopped") or "")
        self.assertEqual(site.count(r"analyze=1"), 1)
        self.assertEqual(summary["analyzed"], [])
        self.assertEqual(code, 1)

    def test_opendota_account_failure_is_reported_and_fails(self):
        roster = json.loads((auto_analyze.REPO_ROOT / "roster.json").read_text(encoding="utf-8"))
        other = next(int(k) for k in roster["players"] if int(k) not in (self.a, self.b))
        code, summary, _ = self._main(self._ok, fail_account=other)
        self.assertEqual([a["match_id"] for a in summary["analyzed"]], [9003, 9002, 9001])
        self.assertEqual([f["account_id"] for f in summary.get("opendota_failed") or []], [other])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
