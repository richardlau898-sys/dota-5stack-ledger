#!/usr/bin/env python3
"""Download the reference data build.py needs. Stdlib only.

OpenDota constants:  patch, heroes, items, item_ids, abilities, ability_ids, hero_abilities
Valve dota2.com datafeed (official Simplified Chinese):
  herolist, itemlist, herodata for every hero, and the patch notes of the latest patch together
  with its lettered follow-ups (7.42, 7.42a, 7.42b ...) in df_patchnotes/<version>.json.

The output folder is cached between workflow runs. A file that can't be downloaded keeps its
previous copy; the step only fails when a file it needs has never been downloaded. Hero data
younger than --herodata-max-age hours is not fetched again (127 calls otherwise).

An outage must not eat the job's 40 minutes: each failing file costs about 3 minutes of retries, so
after HERODATA_BREAKER hero-data failures in a row the remaining heroes keep their cached copies
without being requested, and the whole step stops downloading after --budget-minutes (default 10),
keeping cached copies of whatever is left. Retries never sleep past that budget.

Usage: python3 fetch_constants.py --out DIR
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

OD = "https://api.opendota.com/api/constants/"
DF = "https://www.dota2.com/datafeed/"
UA = "dota-hero-builds-constants/0.2"
TIMEOUT = 40
HERODATA_BREAKER = 3
BUDGET_MINUTES = 10.0


def get(url, tries=4, sleep=time.sleep, deadline=None, clock=time.monotonic):
    """GET with retries. With a deadline (clock() value), never sleeps or waits past it."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    for i in range(tries):
        timeout = TIMEOUT if deadline is None else max(1.0, min(TIMEOUT, deadline - clock()))
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if i == tries - 1 or (400 <= e.code < 500 and e.code != 429):
                raise
            # 429: the per-minute quota is shared with collect.py, so wait for the next minute.
            # 5xx (Cloudflare 520/522 in front of Valve): give the origin time to come back.
            wait = 65 if e.code == 429 else 30 * (i + 1)
            if deadline is not None and clock() + wait > deadline:
                raise
            sleep(wait)
        except Exception:
            wait = 10 * (i + 1)
            if i == tries - 1 or (deadline is not None and clock() + wait > deadline):
                raise
            sleep(wait)


def _feed(doc, key):
    data = ((doc.get("result") or {}).get("data") or {}) if isinstance(doc, dict) else {}
    items = data.get(key) if isinstance(data, dict) else None
    return items if isinstance(items, list) else []


# What a usable copy of each kind of file looks like. Valve sometimes answers 200 with an empty list.
CHECKS = {
    "opendota": lambda d: isinstance(d, (dict, list)) and len(d) > 0,
    "herolist": lambda d: len(_feed(d, "heroes")) > 0,
    "itemlist": lambda d: len(_feed(d, "itemabilities")) > 0,
    "herodata": lambda d: len(_feed(d, "heroes")) > 0 and isinstance(_feed(d, "heroes")[0], dict),
    "patchnoteslist": lambda d: isinstance(d, dict) and isinstance(d.get("patches"), list),
    "patchnotes": lambda d: isinstance(d, dict),
}


def usable(path, check=None):
    """The file exists, is JSON and passes check."""
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return False
    return check is None or bool(check(doc))


def save(path, raw, check=None):
    doc = json.loads(raw)  # refuse to write anything that is not valid JSON
    if check is not None and not check(doc):
        raise ValueError("the downloaded file is valid JSON but not usable (empty or wrong shape)")
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(raw)
    os.replace(tmp, path)


def _warn(msg):
    print(msg, file=sys.stderr)


def fetch(path, url, max_age_hours=None, fetcher=get, log=None, check=None):
    """Download url into path. Returns "new", "fresh" (skipped, young enough) or "kept" (old copy kept).

    A copy only counts as fresh or worth keeping when it is usable (valid JSON that passes check)."""
    if (max_age_hours is not None and os.path.exists(path)
            and time.time() - os.path.getmtime(path) < max_age_hours * 3600 and usable(path, check)):
        return "fresh"
    try:
        save(path, fetcher(url), check)
        return "new"
    except Exception as e:  # noqa: BLE001 - any failure falls back to the previous copy
        if usable(path, check):
            (log or _warn)(f"warning: {url} failed ({e}); keeping the previous copy")
            return "kept"
        raise


def keep(path, label, reason, check=None):
    """Not requested this run: the cached copy stays. Fails when there is no usable one."""
    if not usable(path, check):
        raise SystemExit(f"{label}: not downloaded ({reason}) and there is no cached copy; "
                         "the build needs it, so this step fails")
    return "kept"


def patch_family(names):
    """Names of the latest patch and its lettered follow-ups, e.g. ['7.42', '7.42a'] from the full list."""
    if not names:
        return []
    base = re.sub(r"[a-z]+$", "", names[-1])
    return [n for n in names if n == base or (n.startswith(base) and n[len(base):].isalpha())]


def main(argv=None, fetcher=None, clock=time.monotonic, sleep=time.sleep):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--herodata-max-age", type=float, default=20.0, help="hours")
    ap.add_argument("--budget-minutes", type=float, default=BUDGET_MINUTES,
                    help="stop downloading after this long and keep cached copies of the rest")
    a = ap.parse_args(argv)
    os.makedirs(os.path.join(a.out, "herodata"), exist_ok=True)
    os.makedirs(os.path.join(a.out, "df_patchnotes"), exist_ok=True)
    status = {"new": 0, "fresh": 0, "kept": 0}
    deadline = clock() + a.budget_minutes * 60
    pace = sleep if fetcher is None else (lambda s: None)
    if fetcher is None:
        def fetcher(url):
            return get(url, sleep=sleep, deadline=deadline, clock=clock)
    over = [False]

    def out_of_time():
        if not over[0] and clock() >= deadline:
            over[0] = True
            _warn(f"warning: time budget of {a.budget_minutes:g} minutes used up; "
                  "keeping the cached copies of everything not downloaded yet")
        return over[0]

    def grab(name, url, kind, max_age=None):
        path = os.path.join(a.out, name)
        if out_of_time():
            result = keep(path, name, f"time budget of {a.budget_minutes:g} minutes used up", CHECKS[kind])
        else:
            try:
                result = fetch(path, url, max_age, fetcher=fetcher, check=CHECKS[kind])
            except Exception as e:  # noqa: BLE001 - say which file, then stop
                raise SystemExit(f"{name}: download failed ({e}) and there is no usable cached copy; "
                                 "the build needs it, so this step fails")
        status[result] += 1
        return result

    for name in ("patch", "heroes", "items", "item_ids", "abilities", "ability_ids", "hero_abilities"):
        grab(f"{name}.json", OD + name, "opendota")
        pace(1.2)
    grab("df_herolist.json", DF + "herolist?language=schinese", "herolist")
    grab("df_itemlist.json", DF + "itemlist?language=schinese", "itemlist")
    with open(os.path.join(a.out, "df_herolist.json"), encoding="utf-8") as fh:
        heroes = json.load(fh)["result"]["data"]["heroes"]
    failed_in_a_row = 0
    for h in heroes:
        name = os.path.join("herodata", f"{h['id']}.json")
        if failed_in_a_row >= HERODATA_BREAKER:
            status[keep(os.path.join(a.out, name), name, f"{HERODATA_BREAKER} hero data downloads failed in a row",
                        CHECKS["herodata"])] += 1
            continue
        result = grab(name, DF + f"herodata?language=schinese&hero_id={h['id']}", "herodata", a.herodata_max_age)
        if result == "new":
            failed_in_a_row = 0
            pace(0.3)
        elif result == "kept" and not over[0]:
            failed_in_a_row += 1
            if failed_in_a_row == HERODATA_BREAKER:
                _warn(f"warning: hero data failed {HERODATA_BREAKER} times in a row; not requesting it again "
                      "this run, the remaining heroes keep their cached copies")
    grab("df_patchnoteslist.json", DF + "patchnoteslist?language=schinese", "patchnoteslist")
    with open(os.path.join(a.out, "df_patchnoteslist.json"), encoding="utf-8") as fh:
        names = [p["patch_name"] for p in json.load(fh).get("patches") or []]
    family = patch_family(names)
    for ver in family:
        # A published patch's notes do not change, so a copy from the last day is good enough.
        grab(os.path.join("df_patchnotes", f"{ver}.json"),
             DF + f"patchnotes?version={ver}&language=schinese", "patchnotes", a.herodata_max_age)
    print(f"constants in {a.out}: {len(heroes)} heroes, patch notes {', '.join(family) or 'none'}; "
          f"downloaded {status['new']}, still fresh {status['fresh']}, kept old copy {status['kept']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
