#!/usr/bin/env python3
"""Download the reference data build.py needs. Stdlib only.

OpenDota constants:  patch, heroes, items, item_ids, abilities, ability_ids, hero_abilities
Valve dota2.com datafeed (official Simplified Chinese):
  herolist, itemlist, herodata for every hero, and the patch notes of the latest patch together
  with its lettered follow-ups (7.42, 7.42a, 7.42b ...) in df_patchnotes/<version>.json.

The output folder is cached between workflow runs. A file that can't be downloaded keeps its
previous copy, so a Valve or OpenDota outage does not stop the run; the run only fails when a
file has never been downloaded. Hero data younger than --herodata-max-age hours is not fetched
again (127 calls otherwise).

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


def get(url, tries=4, sleep=time.sleep):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if i == tries - 1 or (400 <= e.code < 500 and e.code != 429):
                raise
            # 429: the per-minute quota is shared with collect.py, so wait for the next minute.
            # 5xx (Cloudflare 520/522 in front of Valve): give the origin time to come back.
            sleep(65 if e.code == 429 else 30 * (i + 1))
        except Exception:
            if i == tries - 1:
                raise
            sleep(10 * (i + 1))


def save(path, raw):
    json.loads(raw)  # refuse to write anything that is not valid JSON
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(raw)
    os.replace(tmp, path)


def fetch(path, url, max_age_hours=None, fetcher=get, log=None):
    """Download url into path. Returns "new", "fresh" (skipped, young enough) or "kept" (old copy kept)."""
    if max_age_hours is not None and os.path.exists(path) and time.time() - os.path.getmtime(path) < max_age_hours * 3600:
        return "fresh"
    try:
        save(path, fetcher(url))
        return "new"
    except Exception as e:  # noqa: BLE001 - any failure falls back to the previous copy
        if os.path.exists(path):
            (log or (lambda m: print(m, file=sys.stderr)))(f"warning: {url} failed ({e}); keeping the previous copy")
            return "kept"
        raise


def patch_family(names):
    """Names of the latest patch and its lettered follow-ups, e.g. ['7.42', '7.42a'] from the full list."""
    if not names:
        return []
    base = re.sub(r"[a-z]+$", "", names[-1])
    return [n for n in names if n == base or (n.startswith(base) and n[len(base):].isalpha())]


def main(argv=None, fetcher=get):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--herodata-max-age", type=float, default=20.0, help="hours")
    a = ap.parse_args(argv)
    os.makedirs(os.path.join(a.out, "herodata"), exist_ok=True)
    os.makedirs(os.path.join(a.out, "df_patchnotes"), exist_ok=True)
    status = {"new": 0, "fresh": 0, "kept": 0}

    def grab(name, url, max_age=None):
        status[fetch(os.path.join(a.out, name), url, max_age, fetcher=fetcher)] += 1

    for name in ("patch", "heroes", "items", "item_ids", "abilities", "ability_ids", "hero_abilities"):
        grab(f"{name}.json", OD + name)
        time.sleep(1.2 if fetcher is get else 0)
    grab("df_herolist.json", DF + "herolist?language=schinese")
    grab("df_itemlist.json", DF + "itemlist?language=schinese")
    with open(os.path.join(a.out, "df_herolist.json"), encoding="utf-8") as fh:
        heroes = json.load(fh)["result"]["data"]["heroes"]
    for h in heroes:
        grab(os.path.join("herodata", f"{h['id']}.json"),
             DF + f"herodata?language=schinese&hero_id={h['id']}", a.herodata_max_age)
        time.sleep(0.3 if fetcher is get else 0)
    grab("df_patchnoteslist.json", DF + "patchnoteslist?language=schinese")
    with open(os.path.join(a.out, "df_patchnoteslist.json"), encoding="utf-8") as fh:
        names = [p["patch_name"] for p in json.load(fh).get("patches") or []]
    family = patch_family(names)
    for ver in family:
        # A published patch's notes do not change, so a copy from the last day is good enough.
        grab(os.path.join("df_patchnotes", f"{ver}.json"),
             DF + f"patchnotes?version={ver}&language=schinese", a.herodata_max_age)
    print(f"constants in {a.out}: {len(heroes)} heroes, patch notes {', '.join(family) or 'none'}; "
          f"downloaded {status['new']}, still fresh {status['fresh']}, kept old copy {status['kept']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
