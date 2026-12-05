#!/usr/bin/env python3
"""Decide whether a freshly built hero-builds bundle may replace the published one. Stdlib only.

Refuses (exit 1, reason on stdout) when
- it is the same patch and the new bundle has less than half the published matches
  (the match cache was lost or evicted, and a 450-match bundle would replace a 16,000-match one);
- it is a new patch and the new bundle has fewer than --min-new-patch matches
  (keep showing the previous patch, clearly labelled, until the new one has enough games).
Exit 0 means publish. A missing or unreadable published bundle (half-downloaded, corrupt, not
gzip, not JSON) always allows publishing; an unreadable new bundle never does.

Usage: python3 publish_guard.py --published OLD.json.gz --candidate NEW.json.gz
"""
import argparse
import gzip
import json
import sys
import zlib

MIN_SAME_PATCH_SHARE = 0.5
MIN_NEW_PATCH_MATCHES = 2000


# Missing file / not gzip (OSError), cut-off download (EOFError), corrupt deflate data (zlib.error),
# bad JSON or text (ValueError, incl. JSONDecodeError and UnicodeDecodeError), wrong shape.
UNREADABLE = (OSError, EOFError, zlib.error, json.JSONDecodeError, ValueError, KeyError, TypeError)


def read_index(path):
    """The bundle's index, or None when the file is missing or can't be read."""
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            index = json.load(fh)["index"]
    except UNREADABLE:
        return None
    return index if isinstance(index, dict) else None


def decide(published, candidate, min_new_patch=MIN_NEW_PATCH_MATCHES):
    """(publish?, reason) from two bundle indexes."""
    if not candidate or not candidate.get("matches"):
        return False, "new bundle is empty or unreadable"
    if "heroes" in candidate and not candidate["heroes"]:
        return False, "new bundle has no heroes"
    if not published:
        return True, "nothing published yet (or the published bundle could not be read)"
    new_n, old_n = candidate["matches"], published.get("matches") or 0
    if candidate.get("patch_id") == published.get("patch_id"):
        if new_n < old_n * MIN_SAME_PATCH_SHARE:
            return False, (f"same patch but only {new_n} matches against {old_n} published; "
                           "the match cache was probably lost, keeping the published bundle")
        return True, f"same patch, {new_n} matches (published {old_n})"
    if new_n < min_new_patch:
        return False, (f"new patch {candidate.get('patch_name')} has {new_n} matches, fewer than {min_new_patch}; "
                       f"keeping {published.get('patch_name')} until there are enough")
    return True, f"new patch {candidate.get('patch_name')} with {new_n} matches"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--published", required=True)
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--min-new-patch", type=int, default=MIN_NEW_PATCH_MATCHES)
    a = ap.parse_args(argv)
    ok, reason = decide(read_index(a.published), read_index(a.candidate), a.min_new_patch)
    print(("publish: " if ok else "skip: ") + reason)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
