#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
英雄攻略页的数据读取 (hero_builds_store.py)

数据由 GitHub Actions 定时生成（.github/workflows/hero_builds.yml），
以单个 gzip JSON 文件发布在本仓库的 Release "hero-builds-data" 下。
网站只读取这个文件：每个服务器实例最多每 30 分钟取一次，取不到时继续用上一次的数据。

仓库改成私有后，Release 的公开下载地址就取不到了。配了环境变量 HERO_BUILDS_TOKEN
（只读这个仓库的 GitHub 令牌）时，先用 GitHub API 带令牌下载；失败了再试公开地址。
令牌只发给 api.github.com 上这个仓库的 Release 接口，跳转到的临时下载地址不带令牌，日志里也不写令牌。
"""
import gzip
import json
import os
import threading
import time
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional, Tuple

RELEASE_REPO = "richardlau898-sys/dota-5stack-ledger"
RELEASE_TAG = "hero-builds-data"
RELEASE_ASSET = "hero_builds.json.gz"
API_ROOT = "https://api.github.com"
DEFAULT_BUNDLE_URL = f"https://github.com/{RELEASE_REPO}/releases/download/{RELEASE_TAG}/{RELEASE_ASSET}"
REFRESH_SECONDS = 30 * 60
FETCH_TIMEOUT = 12
MAX_BUNDLE_BYTES = 20 * 1024 * 1024
MAX_RELEASE_META_BYTES = 2 * 1024 * 1024
USER_AGENT = "dota-ledger-hero-builds/1.0"

_lock = threading.Lock()
_state: Dict[str, Any] = {"bundle": None, "fetched_at": 0.0, "last_attempt": 0.0}


class HeroBuildsUnavailable(Exception):
    """攻略数据还没有生成，或暂时取不到。"""


def bundle_url() -> str:
    return (os.environ.get("HERO_BUILDS_BUNDLE_URL") or DEFAULT_BUNDLE_URL).strip()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不自动跟随跳转：3xx 以 HTTPError 返回，由调用方决定跳转时带哪些请求头。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def _read_bundle_bytes(resp) -> bytes:
    raw = resp.read(MAX_BUNDLE_BYTES + 1)
    if len(raw) > MAX_BUNDLE_BYTES:
        raise ValueError("hero builds bundle too large")
    return raw


def _api_headers(token: str, accept: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
    }


def _download_with_token(token: str) -> bytes:
    releases_api = f"{API_ROOT}/repos/{RELEASE_REPO}/releases"
    req = urllib.request.Request(
        f"{releases_api}/tags/{RELEASE_TAG}", headers=_api_headers(token, "application/vnd.github+json")
    )
    with _NO_REDIRECT_OPENER.open(req, timeout=FETCH_TIMEOUT) as resp:
        meta = json.loads(resp.read(MAX_RELEASE_META_BYTES).decode("utf-8"))
    asset_url = ""
    for asset in (meta.get("assets") or []) if isinstance(meta, dict) else []:
        if isinstance(asset, dict) and asset.get("name") == RELEASE_ASSET:
            asset_url = str(asset.get("url") or "")
            break
    # 只把令牌发给这个仓库的 Release 接口。
    if not asset_url.startswith(f"{releases_api}/assets/"):
        raise ValueError("release asset not found")
    req = urllib.request.Request(asset_url, headers=_api_headers(token, "application/octet-stream"))
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=FETCH_TIMEOUT) as resp:
            return _read_bundle_bytes(resp)
    except urllib.error.HTTPError as exc:
        if exc.code not in (301, 302, 303, 307, 308):
            raise
        location = exc.headers.get("Location") or ""
        exc.close()
    # GitHub 跳转到带签名的临时下载地址：不带令牌去取（带了反而会被拒）。
    if urllib.parse.urlsplit(location).scheme != urllib.parse.urlsplit(API_ROOT).scheme:
        raise ValueError("unexpected release asset redirect")
    req = urllib.request.Request(location, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        return _read_bundle_bytes(resp)


def _fetch_bundle_bytes() -> bytes:
    override = (os.environ.get("HERO_BUILDS_BUNDLE_URL") or "").strip()
    token = (os.environ.get("HERO_BUILDS_TOKEN") or "").strip()
    if token and not override:
        try:
            return _download_with_token(token)
        except Exception as exc:
            code = getattr(exc, "code", None)
            sys.stderr.write(
                f"[hero_builds] token download failed: {type(exc).__name__}"
                f"{f' {code}' if code else ''}; trying the public URL\n"
            )
    req = urllib.request.Request(bundle_url(), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        return _read_bundle_bytes(resp)


def _download() -> Dict[str, Any]:
    raw = _fetch_bundle_bytes()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("index"), dict) or not isinstance(data.get("heroes"), dict):
        raise ValueError("hero builds bundle has an unexpected shape")
    return data


def get_bundle(now: Optional[float] = None) -> Tuple[Dict[str, Any], bool]:
    """返回 (bundle, is_stale)。没有任何可用数据时抛出 HeroBuildsUnavailable。"""
    now = time.time() if now is None else now
    with _lock:
        cached = _state["bundle"]
        fresh = cached is not None and now - _state["fetched_at"] < REFRESH_SECONDS
        # 失败后 60 秒内不重复请求，避免每个访客都触发一次下载。
        recently_failed = now - _state["last_attempt"] < 60 and not fresh
        if fresh:
            return cached, False
        if recently_failed:
            if cached is not None:
                return cached, True
            raise HeroBuildsUnavailable()
        _state["last_attempt"] = now
    try:
        data = _download()
    except Exception as exc:  # 网络或格式问题：有旧数据就用旧数据
        sys.stderr.write(f"[hero_builds] bundle fetch failed: {type(exc).__name__}\n")
        with _lock:
            if _state["bundle"] is not None:
                return _state["bundle"], True
        raise HeroBuildsUnavailable() from None
    with _lock:
        _state["bundle"] = data
        _state["fetched_at"] = now
    return data, False


def reset_cache_for_tests() -> None:
    with _lock:
        _state.update({"bundle": None, "fetched_at": 0.0, "last_attempt": 0.0})
