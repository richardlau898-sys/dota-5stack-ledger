# -*- coding: utf-8 -*-
"""带内容指纹的 app.js / styles.css 要能被浏览器和 Vercel CDN 长期缓存。

线上 2026-12-06：/app.9d2d10dc.js 返回 cache-control: no-cache、x-vercel-cache: MISS，
每次打开页面都要跑一遍 Python 函数（美东机房，等资源再验证一次约 0.8 秒）。
原因是 vercel.json 把 /app.<指纹>.js 改写成 /static/app.js，函数看不到指纹，只能回 no-cache。
"""
import io
import json
import re
import unittest
from pathlib import Path

import server

ROOT = Path(__file__).resolve().parent.parent


class _Handler(server.DotaAnalystHandler):
    def __init__(self, path):
        self.command = "GET"
        self.path = path
        self.request_version = "HTTP/1.1"
        self.headers = {}
        self.rfile = io.BytesIO(b"")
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


class TestHashedAssetsAreCached(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
        html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assets = re.findall(r'(?:src|href)="(/(?:app|styles)\.[0-9a-f]{8}\.(?:js|css))"', html)
        self.assertEqual(len(self.assets), 2, self.assets)

    def _rewrite(self, path):
        for rw in self.cfg["rewrites"]:
            if rw["source"] == path:
                return rw["destination"]
        self.fail(f"vercel.json 里没有 {path} 的改写规则")

    def test_rewritten_hashed_assets_get_a_long_cache_on_vercel(self):
        for asset in self.assets:
            dest = self._rewrite(asset)
            h = _Handler(dest)  # Vercel 把改写后的路径交给函数
            h.do_GET()
            self.assertEqual(h.resp_status, 200, (asset, dest))
            cc = h.resp_headers.get("Cache-Control", "")
            self.assertIn("immutable", cc, f"{asset} → {dest} 返回 {cc!r}")
            self.assertIn("s-maxage=", cc, f"{asset} 没有 s-maxage，Vercel 的 CDN 不会缓存函数的返回")

    def test_html_and_unhashed_assets_stay_revalidated(self):
        for path in ("/", "/static/app.js", "/static/heroes.js"):
            h = _Handler(path)
            h.do_GET()
            self.assertEqual(h.resp_headers.get("Cache-Control"), "no-cache", path)


if __name__ == "__main__":
    unittest.main()
