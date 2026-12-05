#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
赛后自动复盘：定时检查花名册成员最近的组排比赛，没分析过的就让线上站点分析并存库。

流程（每场比赛）：
1. 从 OpenDota 拉每个花名册成员的 recentMatches，留下最近 N 天内、至少 M 名花名册成员一起打的比赛。
2. 不带口令 GET {SITE}/api/match/<id>?part=summary 看线上状态：
   - 没分析过 / 报告版本旧 / 还只是未解析录像的基础报告 → 需要（重新）分析
   - 已是最新版本的录像级报告 → 跳过
3. 需要分析的，带 X-Team-Token 调 {SITE}/api/match/<id>?analyze=1&part=summary。
   线上会自己向 OpenDota 请求解析录像；录像还没解析好时先存一份基础报告，下一轮再补成录像级报告。

只走线上现有的分析代码路径（skip_llm，不调用大模型、不花钱），本脚本不直接写 Supabase。
需要仓库 Secret TEAM_TOKEN；没配时只打印提示、正常退出，不会让工作流报红。
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
OPENDOTA_BASE = "https://api.opendota.com/api"
DEFAULT_SITE_URL = "https://dota-ai-analyst.vercel.app"
USER_AGENT = "dota-5stack-ledger-auto-analyze/1.0"

# http(method, url, headers, timeout) -> (status, parsed_json_or_None)
HttpFn = Callable[[str, str, Dict[str, str], float], Tuple[int, Any]]


def default_http(method: str, url: str, headers: Dict[str, str], timeout: float) -> Tuple[int, Any]:
    req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            status = int(getattr(resp, "status", 200))
    except urllib.error.HTTPError as exc:
        body = exc.read() if hasattr(exc, "read") else b""
        status = int(exc.code)
    try:
        return status, json.loads(body.decode("utf-8")) if body else None
    except (ValueError, UnicodeDecodeError):
        return status, None


def load_roster_members(roster_path: Path) -> List[Dict[str, Any]]:
    """每个成员一项：{"name", "account_ids"}；小号通过 account_aliases 并入大号。"""
    roster = json.loads(roster_path.read_text(encoding="utf-8"))
    aliases = {int(k): int(v) for k, v in (roster.get("account_aliases") or {}).items()}
    members: Dict[int, Dict[str, Any]] = {}
    for key, info in (roster.get("players") or {}).items():
        if not str(key).isdigit():
            continue
        aid = int(key)
        canonical = aliases.get(aid, aid)
        entry = members.setdefault(canonical, {"canonical_id": canonical, "name": "", "account_ids": []})
        if canonical == aid and isinstance(info, dict) and info.get("name"):
            entry["name"] = str(info["name"])
        ids = [aid] + [int(x) for x in ((info or {}).get("account_ids") or []) if str(x).isdigit()]
        for x in ids:
            if x > 0 and x not in entry["account_ids"]:
                entry["account_ids"].append(x)
    return list(members.values())


def find_squad_matches(
    members: List[Dict[str, Any]],
    http: HttpFn,
    now: float,
    days: float,
    min_members: int,
) -> List[Dict[str, Any]]:
    """返回最近 days 天内至少 min_members 名花名册成员参加的比赛，新的在前。"""
    since = now - days * 86400
    seen: Dict[int, Dict[str, Any]] = {}
    for member in members:
        for aid in member["account_ids"]:
            status, data = http("GET", f"{OPENDOTA_BASE}/players/{aid}/recentMatches", {}, 20)
            if status != 200 or not isinstance(data, list):
                print(f"[auto_analyze] recentMatches {aid}: HTTP {status}，跳过")
                continue
            for m in data:
                mid = int(m.get("match_id") or 0)
                start = int(m.get("start_time") or 0)
                if mid <= 0 or start < since:
                    continue
                row = seen.setdefault(mid, {"match_id": mid, "start_time": start, "members": set()})
                row["members"].add(member["canonical_id"])
    out = [
        {"match_id": r["match_id"], "start_time": r["start_time"], "member_count": len(r["members"])}
        for r in seen.values()
        if len(r["members"]) >= min_members
    ]
    out.sort(key=lambda r: r["start_time"], reverse=True)
    return out


def needs_analysis(status: int, body: Any) -> Tuple[bool, str]:
    if status != 200 or not isinstance(body, dict) or not body.get("ok"):
        return False, f"线上返回 HTTP {status}，本轮跳过"
    if body.get("not_analyzed"):
        return True, "还没分析过"
    rep = body.get("report") if isinstance(body.get("report"), dict) else {}
    if body.get("stale") or rep.get("stale"):
        return True, "报告版本旧"
    if not rep.get("is_parsed"):
        return True, "只有未解析录像的基础报告"
    return False, "已是最新的录像级报告"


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
) -> Dict[str, Any]:
    site = site_url.rstrip("/")
    now = time.time() if now is None else now
    members = load_roster_members(roster_path)
    matches = find_squad_matches(members, http, now, days, min_members)
    result: Dict[str, Any] = {"candidates": len(matches), "analyzed": [], "skipped": [], "failed": [], "deferred": []}
    print(f"[auto_analyze] 最近 {days:g} 天内 ≥{min_members} 名花名册成员的比赛：{len(matches)} 场")

    for m in matches:
        mid = m["match_id"]
        status, body = http("GET", f"{site}/api/match/{mid}?part=summary", {}, 30)
        todo, why = needs_analysis(status, body)
        if not todo:
            result["skipped"].append({"match_id": mid, "reason": why})
            print(f"[auto_analyze] {mid}: 跳过（{why}）")
            continue
        if not token:
            result["deferred"].append({"match_id": mid, "reason": why})
            continue
        if len(result["analyzed"]) + len(result["failed"]) >= max_analyses:
            result["deferred"].append({"match_id": mid, "reason": f"{why}，本轮已达上限 {max_analyses} 场"})
            continue
        a_status, a_body = http(
            "GET",
            f"{site}/api/match/{mid}?analyze=1&part=summary",
            {"X-Team-Token": token},
            75,
        )
        rep = a_body.get("report") if isinstance(a_body, dict) and isinstance(a_body.get("report"), dict) else {}
        if a_status == 200 and isinstance(a_body, dict) and a_body.get("ok"):
            parsed = bool(rep.get("is_parsed"))
            result["analyzed"].append({"match_id": mid, "reason": why, "is_parsed": parsed})
            print(f"[auto_analyze] {mid}: 已分析（{why}）→ {'录像级报告' if parsed else '录像未解析，先存基础报告，下轮再补'}")
        else:
            code = a_body.get("error_code") if isinstance(a_body, dict) else None
            result["failed"].append({"match_id": mid, "reason": why, "http": a_status, "error_code": code})
            print(f"[auto_analyze] {mid}: 分析失败 HTTP {a_status} {code or ''}")
        if pause_sec > 0:
            time.sleep(pause_sec)

    if not token and result["deferred"]:
        print(
            f"::notice::有 {len(result['deferred'])} 场比赛等待分析，但仓库没有配置 TEAM_TOKEN Secret，本轮只检查不分析。"
        )
    return result


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="自动分析花名册成员最近的组排比赛")
    parser.add_argument("--site-url", default=os.environ.get("SITE_URL") or DEFAULT_SITE_URL)
    parser.add_argument("--days", type=float, default=3.0)
    parser.add_argument("--min-members", type=int, default=2)
    parser.add_argument("--max-analyses", type=int, default=6)
    args = parser.parse_args(argv)
    token = (os.environ.get("TEAM_TOKEN") or "").strip()
    result = run(args.site_url, token, days=args.days, min_members=args.min_members, max_analyses=args.max_analyses)
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result["failed"] and not result["analyzed"] else 0


if __name__ == "__main__":
    sys.exit(main())
