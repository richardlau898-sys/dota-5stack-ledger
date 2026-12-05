# -*- coding: utf-8 -*-
"""
T5-2 · 仓库改私有后，英雄攻略数据要能带只读令牌下载。

英雄攻略页的数据放在本仓库的 Release 里，网站原来只会匿名从公开地址下载。仓库一改私有，
公开地址就是 404，/heroes 没有数据。配了 HERO_BUILDS_TOKEN 时要改走 GitHub API 带令牌下载：
- 令牌只发给这个仓库的 Release 接口；GitHub 跳转到的临时下载地址不带令牌（带了会被拒，也不该外泄）；
- 带令牌下载失败时退回公开地址，日志里写状态码、不写令牌；
- 没配令牌时和原来一样只走公开地址；HERO_BUILDS_BUNDLE_URL（本地调试用）优先。

用本机临时端口上的 http.server 模拟 GitHub API、临时下载地址和公开地址，只绑 127.0.0.1。
"""
import gzip
import io
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import hero_builds_store

TOKEN = "test-hero-builds-token-not-real"
REPO = "richardlau898-sys/dota-5stack-ledger"
BUNDLE = {"index": {"generated_at": 1, "heroes": []}, "heroes": {}}
BUNDLE_GZ = gzip.compress(json.dumps(BUNDLE).encode("utf-8"))


class _FakeGitHub(BaseHTTPRequestHandler):
    scenario: dict = {}
    seen: list = []

    def log_message(self, *args):
        pass

    def _send(self, code, body=b"", headers=None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        sc = self.scenario
        self.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        base = sc["base"]
        if self.path == f"/repos/{REPO}/releases/tags/hero-builds-data":
            if sc.get("api_status", 200) != 200:
                return self._send(sc["api_status"], b'{"message":"Bad credentials"}')
            asset_url = sc.get("asset_url") or f"{base}/repos/{REPO}/releases/assets/7"
            meta = {"assets": [{"name": "other.txt", "url": f"{base}/repos/{REPO}/releases/assets/6"},
                               {"name": "hero_builds.json.gz", "url": asset_url}]}
            return self._send(200, json.dumps(meta).encode("utf-8"), {"Content-Type": "application/json"})
        if self.path == f"/repos/{REPO}/releases/assets/7":
            if "authorization" not in {k.lower() for k in self.headers.keys()}:
                return self._send(404)
            return self._send(302, b"", {"Location": sc.get("redirect_to") or f"{base}/signed/bundle?sig=abc"})
        if self.path.startswith("/signed/bundle"):
            # 和真实的临时下载地址一样：请求里带了别的认证就拒绝。
            if "authorization" in {k.lower() for k in self.headers.keys()}:
                return self._send(400, b"Only one auth mechanism allowed")
            return self._send(200, BUNDLE_GZ)
        if self.path == "/public/hero_builds.json.gz":
            if sc.get("public_ok"):
                return self._send(200, BUNDLE_GZ)
            return self._send(404, b"Not Found")
        if self.path == "/override/hero_builds.json.gz":
            return self._send(200, BUNDLE_GZ)
        return self._send(404)


class TestT52HeroBuildsPrivateRepo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeGitHub)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        hero_builds_store.reset_cache_for_tests()
        _FakeGitHub.seen = []
        _FakeGitHub.scenario = {"base": self.base}

    def tearDown(self):
        hero_builds_store.reset_cache_for_tests()

    def _run(self, env, **scenario):
        _FakeGitHub.scenario.update(scenario)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("HERO_BUILDS_")}
        clean.update(env)
        err = io.StringIO()
        # create=True：main 上还没有 API_ROOT，用例照样跑完并报出具体哪里不对。
        with patch.dict(os.environ, clean, clear=True), \
             patch.object(hero_builds_store, "API_ROOT", self.base, create=True), \
             patch.object(hero_builds_store, "DEFAULT_BUNDLE_URL", f"{self.base}/public/hero_builds.json.gz"), \
             patch.object(sys, "stderr", err):
            try:
                bundle, stale = hero_builds_store.get_bundle(now=1000.0)
            except hero_builds_store.HeroBuildsUnavailable:
                bundle, stale = None, None
        return bundle, err.getvalue()

    def _paths(self):
        return [p for p, _ in _FakeGitHub.seen]

    def _headers_for(self, prefix):
        return [h for p, h in _FakeGitHub.seen if p.startswith(prefix)]

    def test_1_private_repo_downloads_with_token_and_signed_url_gets_no_token(self):
        bundle, _ = self._run({"HERO_BUILDS_TOKEN": TOKEN})
        self.assertEqual(bundle, BUNDLE, "仓库私有（公开地址 404）时带令牌也没取到数据")
        api = self._headers_for(f"/repos/{REPO}/releases/tags/")
        self.assertEqual(len(api), 1)
        self.assertEqual(api[0].get("authorization"), f"Bearer {TOKEN}")
        self.assertTrue(api[0].get("user-agent"))
        asset = self._headers_for(f"/repos/{REPO}/releases/assets/7")
        self.assertEqual(len(asset), 1)
        self.assertEqual(asset[0].get("accept"), "application/octet-stream")
        signed = self._headers_for("/signed/bundle")
        self.assertEqual(len(signed), 1)
        self.assertNotIn("authorization", signed[0], "令牌被带到了临时下载地址")
        self.assertNotIn("/public/hero_builds.json.gz", self._paths())

    def test_2_token_is_not_sent_to_an_asset_url_outside_the_release_api(self):
        bundle, _ = self._run({"HERO_BUILDS_TOKEN": TOKEN}, asset_url=f"{self.base}/elsewhere/assets/7", public_ok=True)
        self.assertEqual(bundle, BUNDLE)
        self.assertIn(f"/repos/{REPO}/releases/tags/hero-builds-data", self._paths(), "没有走带令牌的接口")
        self.assertNotIn("/elsewhere/assets/7", self._paths(), "令牌被发到了 Release 接口以外的地址")

    def test_3_bad_token_falls_back_to_public_url_and_log_shows_status_not_token(self):
        bundle, log = self._run({"HERO_BUILDS_TOKEN": TOKEN}, api_status=401, public_ok=True)
        self.assertEqual(bundle, BUNDLE)
        self.assertIn("401", log, "带令牌下载失败的状态码没进日志")
        self.assertNotIn(TOKEN, log)
        self.assertEqual(self._paths()[-1], "/public/hero_builds.json.gz")

    def test_4_without_token_only_the_public_url_is_used(self):
        bundle, _ = self._run({}, public_ok=True)
        self.assertEqual(bundle, BUNDLE)
        self.assertEqual(self._paths(), ["/public/hero_builds.json.gz"])

    def test_5_bundle_url_override_wins_over_token(self):
        bundle, _ = self._run({"HERO_BUILDS_TOKEN": TOKEN,
                               "HERO_BUILDS_BUNDLE_URL": f"{self.base}/override/hero_builds.json.gz"})
        self.assertEqual(bundle, BUNDLE)
        self.assertEqual(self._paths(), ["/override/hero_builds.json.gz"])

    def test_6_redirect_to_a_non_http_url_is_refused(self):
        # urllib 能打开 file:// 地址；跳转目标的协议必须和 API 一样。
        bundle, log = self._run({"HERO_BUILDS_TOKEN": TOKEN}, redirect_to="file:///etc/hosts", public_ok=True)
        self.assertEqual(bundle, BUNDLE)
        self.assertIn(f"/repos/{REPO}/releases/assets/7", self._paths(), "没有走带令牌的接口")
        self.assertIn("ValueError", log)
        self.assertEqual(self._paths()[-1], "/public/hero_builds.json.gz")


if __name__ == "__main__":
    unittest.main()
