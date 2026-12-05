#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
赛后自动复盘：定时检查花名册成员最近的组排比赛，没分析过的就让线上站点分析并存库。

流程：
1. 花名册用网站自己的 dota_analyst.iter_roster_accounts 读（小号、account_aliases、merged_into、
   merge_accounts_enabled 的处理和网站完全一致）。每个账号从 OpenDota 拉一次 recentMatches，
   留下最近 N 天内、同一边至少 M 名花名册成员的比赛（按人算：一个人的大号小号只算一次；
   对面的花名册成员不算一起打；没有 player_slot 的不知道在哪边，不计入）。
   - OpenDota 请求之间停 OPENDOTA_PAUSE_SEC 秒；429/5xx 最多请求 OPENDOTA_MAX_ATTEMPTS 次，
     等待时间优先按 Retry-After，没有就 2、4 秒退避；单次等待超过 OPENDOTA_MAX_WAIT_SEC
     或整轮累计超过 OPENDOTA_RETRY_BUDGET_SEC 就放弃这个账号。拉不到的账号写进汇总 opendota_failed。
2. 不带口令 GET {SITE}/api/match/<id>?part=summary 查每场的线上状态：
   - 没分析过 → 最优先
   - 报告版本旧 → 其次
   - 还只是未解析录像的基础报告 → 最后；只重试开赛 RETRY_UNPARSED_HOURS（24）小时内的比赛，
     更早的不再自动重试（OpenDota 一直解析不了的录像不会每轮都占名额）
   - 已是最新版本的录像级报告 → 跳过
   同一类里新的在前。每轮最多分析 max_analyses 场，排不上的顺延到下一轮。
3. 需要分析的，带 X-Team-Token 调 {SITE}/api/match/<id>?analyze=1&part=summary。
   线上会自己向 OpenDota 请求解析录像；录像还没解析好时先存一份基础报告，下一轮再补成录像级报告。
   - 线上返回 401/403（口令不对）：立刻停止，剩下的顺延。
   - 带口令的请求不跟随重定向（否则口令会被转发到重定向目标）：遇到 3xx 记为失败并停止，
     提示把仓库变量 PUBLIC_APP_URL 改成最终地址。
   - 线上返回 stale（重算失败，给的是旧报告）：记为失败，不算已分析。

网络错误（超时、连不上、连接被重置等）按单次请求记录，后面的比赛照常处理。整轮最多用 RUN_BUDGET_SEC
（15 分钟，工作流超时 20 分钟），时间用完时剩下的比赛顺延，汇总照样打印。

退出码：所有比赛都处理完（或顺延）、汇总 JSON 打印之后再决定——
  有任何失败就返回 1，让工作流报红：口令被拒或重定向被拒（stopped）、查线上状态或分析失败（failed）、
  OpenDota 账号拉取失败（opendota_failed）、脚本自身异常（fatal）。
  只是顺延（没配口令、达到每轮上限、时间用完）或跳过，返回 0。

只走线上现有的分析代码路径（skip_llm，不调用大模型、不花钱），本脚本不直接写 Supabase。
需要仓库 Secret TEAM_TOKEN；没配时只检查不分析、打印提示，检查本身没出错就不报红。
口令只放在请求头里，不写进任何日志或汇总。
"""
import argparse
import datetime
import email.utils
import http.client
import json
import os
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dota_analyst import iter_roster_accounts  # noqa: E402  网站自己的花名册读法（纯函数，不联网）

OPENDOTA_BASE = "https://api.opendota.com/api"
DEFAULT_SITE_URL = "https://dota-ai-analyst.vercel.app"
USER_AGENT = "dota-5stack-ledger-auto-analyze/1.0"
TOKEN_HEADER = "X-Team-Token"

OPENDOTA_TIMEOUT = 20
SITE_TIMEOUT = 30
ANALYZE_TIMEOUT = 75
OPENDOTA_PAUSE_SEC = 1.0
OPENDOTA_MAX_ATTEMPTS = 3
OPENDOTA_BACKOFF_SEC = 2.0
OPENDOTA_MAX_WAIT_SEC = 60.0
OPENDOTA_RETRY_BUDGET_SEC = 120.0
RETRY_UNPARSED_HOURS = 24.0
RUN_BUDGET_SEC = 15 * 60

# 线上状态 → 分析顺序（数字小的先分析）
PRIORITY = {"never": 0, "stale": 1, "unparsed": 2}

# http(method, url, headers, timeout) -> (status, parsed_json_or_None[, 小写响应头])
# 第三项可省略，只用来读 Retry-After。拿不到 HTTP 响应时抛 FetchError。
HttpFn = Callable[[str, str, Dict[str, str], float], Tuple[Any, ...]]


class FetchError(Exception):
    """没拿到可用的 HTTP 响应：超时、连不上、连接被重置等。消息里不含口令。"""


class RedirectRefused(FetchError):
    """带口令的请求遇到重定向，没有跟随。"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None  # 不跟随：urllib 会把 3xx 当成 HTTPError 抛出


def _describe_network_error(exc: BaseException, timeout: float) -> str:
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, TimeoutError):
        return f"请求超时（{timeout:g} 秒）"
    return f"网络错误：{type(reason).__name__}: {reason}"


def default_http(method: str, url: str, headers: Dict[str, str], timeout: float) -> Tuple[int, Any, Dict[str, str]]:
    carries_token = any(k.lower() == TOKEN_HEADER.lower() for k in headers)
    opener = urllib.request.build_opener(_NoRedirect) if carries_token else urllib.request.build_opener()
    try:
        req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **headers})
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read()
            status = int(getattr(resp, "status", 200))
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        if carries_token and 300 <= status < 400:
            exc.close()
            target = urllib.parse.urljoin(url, resp_headers.get("location", ""))
            parts = urllib.parse.urlsplit(target)
            raise RedirectRefused(
                f"线上站点对带口令的请求返回 HTTP {status}，重定向到 {parts.netloc or '（没有给出地址）'}。"
                f"为防止口令被转发，没有跟随；请把仓库变量 PUBLIC_APP_URL 改成最终地址"
                f"（{parts.scheme}://{parts.netloc}）后重跑。"
            ) from None
        try:
            body = exc.read()
        except (OSError, http.client.HTTPException):
            body = b""
        finally:
            exc.close()
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
        raise FetchError(_describe_network_error(exc, timeout)) from None
    try:
        return status, (json.loads(body.decode("utf-8")) if body else None), resp_headers
    except (ValueError, UnicodeDecodeError):
        return status, None, resp_headers


def _call(http: HttpFn, method: str, url: str, headers: Dict[str, str], timeout: float):
    """调一次 http，网络层失败不抛出：返回 (status, body, 小写响应头, FetchError 或 None)。"""
    try:
        res = http(method, url, headers, timeout)
    except FetchError as exc:
        return 0, None, {}, exc
    extra = res[2] if len(res) > 2 and isinstance(res[2], dict) else {}
    return int(res[0]), res[1], {str(k).lower(): str(v) for k, v in extra.items()}, None


def _retry_after_seconds(value: Optional[str]) -> Optional[float]:
    """Retry-After：秒数或 HTTP 日期；解析不了返回 None。"""
    if not value:
        return None
    v = value.strip()
    if v.isdigit():
        return float(v)
    try:
        when = email.utils.parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return max(0.0, when.timestamp() - time.time())


class _OpenDota:
    """顺序请求 OpenDota：请求之间停顿；429/5xx 有限次退避重试，整轮等待有上限。"""

    def __init__(self, http: HttpFn, deadline: Optional[float] = None):
        self.http = http
        self.deadline = deadline
        self.calls = 0
        self.wait_left = OPENDOTA_RETRY_BUDGET_SEC

    def get(self, path: str) -> Tuple[Any, Optional[str]]:
        """返回 (数据, None) 或 (None, 失败说明)。"""
        url = f"{OPENDOTA_BASE}{path}"
        attempt = 0
        wait = 0.0
        while True:
            if self.deadline is not None and time.monotonic() > self.deadline:
                return None, "本轮时间用完，没有请求"
            attempt += 1
            pause = max(wait, OPENDOTA_PAUSE_SEC if self.calls else 0.0)
            if pause > 0:
                time.sleep(pause)
            self.calls += 1
            status, data, headers, err = _call(self.http, "GET", url, {}, OPENDOTA_TIMEOUT)
            if err is not None:
                return None, str(err)
            if status == 200:
                return data, None
            if status != 429 and status < 500:
                return None, f"HTTP {status}"
            if attempt >= OPENDOTA_MAX_ATTEMPTS:
                return None, f"HTTP {status}，共请求 {attempt} 次仍失败"
            retry_after = _retry_after_seconds(headers.get("retry-after"))
            wait = retry_after if retry_after is not None else OPENDOTA_BACKOFF_SEC * (2 ** (attempt - 1))
            if wait > min(OPENDOTA_MAX_WAIT_SEC, self.wait_left):
                return None, f"HTTP {status}，要等 {wait:g} 秒才能重试，超过本轮等待上限，放弃"
            self.wait_left -= wait


def load_roster_members(roster_path: Path) -> List[Dict[str, Any]]:
    """每个成员一项（含 canonical_id、name、account_ids），直接用网站的 iter_roster_accounts。"""
    roster = json.loads(roster_path.read_text(encoding="utf-8"))
    return iter_roster_accounts(roster)


def _side(player_slot: Any) -> Optional[str]:
    """OpenDota player_slot：0-127 天辉，128 起夜魇；没有这个字段返回 None。"""
    if isinstance(player_slot, bool) or not isinstance(player_slot, int):
        return None
    return "radiant" if player_slot < 128 else "dire"


def find_squad_matches(
    members: List[Dict[str, Any]],
    http: HttpFn,
    now: float,
    days: float,
    min_members: int,
    failures: Optional[List[Dict[str, Any]]] = None,
    deadline: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """返回最近 days 天内、同一边至少 min_members 名花名册成员的比赛，新的在前。
    拉不到的账号追加到 failures：{"account_id", "error"}。"""
    since = now - days * 86400
    person_of: Dict[int, int] = {}
    for member in members:
        for aid in member["account_ids"]:
            person_of.setdefault(int(aid), int(member["canonical_id"]))
    client = _OpenDota(http, deadline)
    seen: Dict[int, Dict[str, Any]] = {}
    for aid, person in person_of.items():
        data, err = client.get(f"/players/{aid}/recentMatches")
        if err is None and not isinstance(data, list):
            err = "返回的不是比赛列表"
        if err is not None:
            print(f"[auto_analyze] recentMatches {aid} 失败：{err}")
            if failures is not None:
                failures.append({"account_id": aid, "error": err})
            continue
        for m in data:
            if not isinstance(m, dict):
                continue
            mid = int(m.get("match_id") or 0)
            start = int(m.get("start_time") or 0)
            if mid <= 0 or start < since:
                continue
            row = seen.setdefault(mid, {"match_id": mid, "start_time": start, "radiant": set(), "dire": set()})
            side = _side(m.get("player_slot"))
            if side:
                row[side].add(person)
    out = []
    for r in seen.values():
        count = max(len(r["radiant"]), len(r["dire"]))
        if count >= min_members:
            out.append({"match_id": r["match_id"], "start_time": r["start_time"], "member_count": count})
    out.sort(key=lambda r: r["start_time"], reverse=True)
    return out


def site_state(status: int, body: Any) -> Tuple[str, str]:
    """线上状态 → (类别, 说明)。类别：error / never / stale / unparsed / fresh。"""
    if status != 200 or not isinstance(body, dict) or not body.get("ok"):
        return "error", f"线上返回 HTTP {status}"
    if body.get("not_analyzed"):
        return "never", "还没分析过"
    rep = body.get("report") if isinstance(body.get("report"), dict) else {}
    if body.get("stale") or rep.get("stale"):
        return "stale", "报告版本旧"
    if not rep.get("is_parsed"):
        return "unparsed", "只有未解析录像的基础报告"
    return "fresh", "已是最新的录像级报告"


def run(
    site_url: str,
    token: str,
    http: HttpFn = default_http,
    roster_path: Path = REPO_ROOT / "roster.json",
    now: Optional[float] = None,
    days: float = 3.0,
    min_members: int = 2,
    max_analyses: int = 6,
    pause_sec: float = 3.0,
    retry_unparsed_hours: float = RETRY_UNPARSED_HOURS,
) -> Dict[str, Any]:
    site = site_url.rstrip("/")
    now = time.time() if now is None else now
    deadline = time.monotonic() + RUN_BUDGET_SEC
    result: Dict[str, Any] = {
        "candidates": 0,
        "analyzed": [],
        "skipped": [],
        "failed": [],
        "deferred": [],
        "opendota_failed": [],
        "stopped": None,
    }
    members = load_roster_members(roster_path)
    matches = find_squad_matches(members, http, now, days, min_members, result["opendota_failed"], deadline)
    result["candidates"] = len(matches)
    print(f"[auto_analyze] 最近 {days:g} 天内同一边 ≥{min_members} 名花名册成员的比赛：{len(matches)} 场")

    # 1) 先查全部比赛的线上状态，再按优先级排队
    todo: List[Tuple[int, int, int, str]] = []  # (优先级, -开赛时间, match_id, 说明)
    for m in matches:
        mid = m["match_id"]
        if time.monotonic() > deadline:
            result["deferred"].append({"match_id": mid, "reason": "本轮时间用完，没查线上状态"})
            continue
        status, body, _, err = _call(http, "GET", f"{site}/api/match/{mid}?part=summary", {}, SITE_TIMEOUT)
        kind, why = ("error", str(err)) if err is not None else site_state(status, body)
        if kind == "error":
            result["failed"].append({"match_id": mid, "stage": "status", "http": status or None, "error": why})
            print(f"[auto_analyze] {mid}: 查线上状态失败（{why}）")
            continue
        if kind == "fresh":
            result["skipped"].append({"match_id": mid, "reason": why})
            print(f"[auto_analyze] {mid}: 跳过（{why}）")
            continue
        if kind == "unparsed" and now - m["start_time"] > retry_unparsed_hours * 3600:
            why = f"开赛超过 {retry_unparsed_hours:g} 小时录像仍未解析，不再自动重试"
            result["skipped"].append({"match_id": mid, "reason": why})
            print(f"[auto_analyze] {mid}: 跳过（{why}）")
            continue
        todo.append((PRIORITY[kind], -m["start_time"], mid, why))
    todo.sort()

    # 2) 按顺序分析
    attempts = 0
    for _, _, mid, why in todo:
        if not token:
            result["deferred"].append({"match_id": mid, "reason": why})
            continue
        if result["stopped"]:
            result["deferred"].append({"match_id": mid, "reason": f"{why}，本轮已停止"})
            continue
        if attempts >= max_analyses:
            result["deferred"].append({"match_id": mid, "reason": f"{why}，本轮已达上限 {max_analyses} 场"})
            continue
        if time.monotonic() > deadline:
            result["deferred"].append({"match_id": mid, "reason": f"{why}，本轮时间用完"})
            continue
        attempts += 1
        a_status, a_body, _, err = _call(
            http,
            "GET",
            f"{site}/api/match/{mid}?analyze=1&part=summary",
            {TOKEN_HEADER: token},
            ANALYZE_TIMEOUT,
        )
        a_body = a_body if isinstance(a_body, dict) else {}
        rep = a_body.get("report") if isinstance(a_body.get("report"), dict) else {}
        if err is not None:
            result["failed"].append({"match_id": mid, "stage": "analyze", "reason": why, "http": None, "error": str(err)})
            print(f"[auto_analyze] {mid}: 分析失败（{err}）")
            if isinstance(err, RedirectRefused):
                result["stopped"] = str(err)
                print(f"::error::{err}")
        elif a_status in (401, 403):
            msg = f"线上拒绝了口令（HTTP {a_status}），请检查仓库 Secret TEAM_TOKEN 是否和网站上的车队口令一致；本轮停止分析"
            result["failed"].append({"match_id": mid, "stage": "analyze", "reason": why, "http": a_status, "error": msg})
            result["stopped"] = msg
            print(f"::error::{msg}")
        elif a_status == 200 and a_body.get("ok") and (a_body.get("stale") or rep.get("stale")):
            msg = "线上重算失败，返回的仍是旧版本报告"
            result["failed"].append({"match_id": mid, "stage": "analyze", "reason": why, "http": a_status, "error": msg})
            print(f"[auto_analyze] {mid}: 未分析（{msg}）")
        elif a_status == 200 and a_body.get("ok"):
            parsed = bool(rep.get("is_parsed"))
            result["analyzed"].append({"match_id": mid, "reason": why, "is_parsed": parsed})
            print(f"[auto_analyze] {mid}: 已分析（{why}）→ {'录像级报告' if parsed else '录像未解析，先存基础报告，下轮再补'}")
        else:
            code = a_body.get("error_code")
            result["failed"].append(
                {"match_id": mid, "stage": "analyze", "reason": why, "http": a_status, "error": f"HTTP {a_status} {code or ''}".strip()}
            )
            print(f"[auto_analyze] {mid}: 分析失败 HTTP {a_status} {code or ''}")
        if pause_sec > 0 and not result["stopped"]:
            time.sleep(pause_sec)

    if not token and result["deferred"]:
        print(
            f"::notice::有 {len(result['deferred'])} 场比赛等待分析，但仓库没有配置 TEAM_TOKEN Secret，本轮只检查不分析。"
        )
    return result


def exit_code(result: Dict[str, Any]) -> int:
    """规则见模块说明：有任何失败返回 1，只是顺延或跳过返回 0。"""
    failed = result.get("fatal") or result.get("stopped") or result.get("failed") or result.get("opendota_failed")
    return 1 if failed else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="自动分析花名册成员最近的组排比赛")
    parser.add_argument("--site-url", default=os.environ.get("SITE_URL") or DEFAULT_SITE_URL)
    parser.add_argument("--days", type=float, default=3.0)
    parser.add_argument("--min-members", type=int, default=2)
    parser.add_argument("--max-analyses", type=int, default=6)
    args = parser.parse_args(argv)
    token = (os.environ.get("TEAM_TOKEN") or "").strip()
    try:
        result = run(args.site_url, token, days=args.days, min_members=args.min_members, max_analyses=args.max_analyses)
    except Exception as exc:  # noqa: BLE001 - 花名册读不了之类：也要打印汇总并报红
        traceback.print_exc()
        result = {"fatal": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(result, ensure_ascii=False))
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
