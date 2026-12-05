#!/usr/bin/env python3
"""Aggregate cached matches into per-hero build stats for the hero page.

Inputs
  --cache DIR     cache/matches/*.json written by collect.py
  --const DIR     OpenDota constants (ability_ids, hero_abilities, items, item_ids, abilities)
                  + Valve datafeed (df_herolist.json, df_itemlist.json, df_patchnotes.json,
                  herodata/<id>.json), as written by fetch_constants.py
Outputs (at least one)
  --bundle FILE   one gzipped JSON {"index": ..., "heroes": {"<id>": ...}} served by the site
  --out-dir DIR   index.json + heroes/<id>.json, handy for looking at the data locally

Every number is a count from the sampled matches. Nothing is estimated:
roles are inferred from team net-worth rank and are labelled as inferred.
"""
import argparse
import collections
import glob
import gzip
import json
import os
import re
import time

CDN = "https://cdn.cloudflare.steamstatic.com/apps/dota2/images/dota_react"
MAX_POINTS = 25
TALENT_TIER_LEVEL = {1: 10, 2: 15, 3: 20, 4: 25}
MIN_SCOPE_GAMES = 12
# A core/support tab is shown only when it is a real share of the hero's games. Below this, the
# "support" games of a carry are mostly its lost or abandoned games, not a support build.
MIN_ROLE_GAMES = 50
MIN_ROLE_SHARE = 0.10
# Hero levels with fewer finished games than this are ignored when deriving the point schedule.
MIN_LEVEL_SAMPLES = 50
# The highlighted skill path follows real players' upgrade orders and stops once fewer than this
# many players (or this share of the tab's games, whichever is larger) are still on it.
PATH_MIN_PLAYERS = 20
PATH_MIN_SHARE = 0.02
# Pure basic components (no recipe of their own, used in other recipes: Mithril Hammer, Point
# Booster ...) are not shown as "core" items even when a game ended with one in the inventory.
# Blink Dagger and Ghost Scepter are kept: they are components too (of the upgraded blinks and of
# Ethereal Blade) but are bought as finished items. Intermediate items with a recipe of their own
# (Yasha, Kaya, Perseverance ...) are not affected by this rule and are counted.
KEEP_COMPONENTS = {"blink", "ghost"}
SKIP_ITEMS = {
    "tango", "flask", "clarity", "faerie_fire", "enchanted_mango", "ward_observer", "ward_sentry",
    "ward_dispenser", "smoke_of_deceit", "dust", "tpscroll", "blood_grenade", "aegis", "cheese",
    "refresher_shard", "tome_of_knowledge", "famango", "great_famango", "greater_famango",
}
# Abilities leveled together with another row: leveling one levels the other, and
# ability_upgrades_arr records whichever of the two the player clicked. Valve lists some of them as
# ordinary 4-level abilities, so they are looked up here before Valve's list. A one-way entry names the
# row. A two-way pair shares one slot; it merges into whichever of the two Valve's hero data lists
# first (the slot ability).
LINKED_ABILITIES = {
    "tiny_toss_tree": "tiny_tree_grab",
    "life_stealer_consume": "life_stealer_infest",
    "troll_warlord_whirling_axes_melee": "troll_warlord_whirling_axes_ranged",
    "troll_warlord_whirling_axes_ranged": "troll_warlord_whirling_axes_melee",
    "morphling_morph_str": "morphling_morph_agi",
    "morphling_morph_agi": "morphling_morph_str",
    # Replicate's slot while an illusion is out; shares the word "morph" with Attribute Shift.
    "morphling_morph_replicate": "morphling_replicate",
}
# The "+attributes" upgrade some players take instead of an ability; it is not a talent.
ATTRIBUTE_BONUS = "special_bonus_attributes"
# Heroes whose skill points do not follow the shared schedule (Invoker has no ultimate and gets more
# points): their columns show "point i", not a hero level.
NO_LEVEL_LABELS = {"invoker"}
BOOTS = {
    "boots", "power_treads", "phase_boots", "arcane_boots", "tranquil_boots", "travel_boots",
    "travel_boots_2", "guardian_greaves", "boots_of_bearing", "berserkers_sabatons",
}


class ReferenceDataError(Exception):
    """A reference file is valid JSON but unusable (no heroes ...); the build stops instead of crashing."""


def load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def datafeed_list(doc, key):
    """doc["result"]["data"][key] of a Valve datafeed file, or None when it is not a list."""
    data = ((doc.get("result") or {}).get("data") or {}) if isinstance(doc, dict) else {}
    items = data.get(key) if isinstance(data, dict) else None
    return items if isinstance(items, list) else None


def load_herodata(const_dir, hero_id):
    """Valve's data for one hero; {} when the file is missing, ReferenceDataError when it has no hero."""
    name = os.path.join("herodata", f"{hero_id}.json")
    path = os.path.join(const_dir, name)
    if not os.path.exists(path):
        return {}
    heroes = datafeed_list(load(path), "heroes")
    if not heroes or not isinstance(heroes[0], dict):
        raise ReferenceDataError(f"{name}: Valve hero data without a hero in it; delete the file so "
                                 "fetch_constants.py downloads it again")
    return heroes[0]


def fmt_num(v):
    if isinstance(v, (int, float)):
        return str(int(v)) if float(v).is_integer() else f"{v:g}"
    return str(v)


def resolve_talent_text(text, talent_name, abilities, talent_obj):
    """Fill {s:bonus_X} / {s:X} placeholders from the official ability data."""
    unresolved = False

    def repl(m):
        nonlocal unresolved
        key = m.group(1)
        base = key[6:] if key.startswith("bonus_") else key
        for ab in abilities:
            for sv in ab.get("special_values") or []:
                if sv.get("name") in (base, key):
                    for b in sv.get("bonuses") or []:
                        if b.get("name") == talent_name:
                            return fmt_num(b.get("value"))
        for sv in (talent_obj or {}).get("special_values") or []:
            if sv.get("name") in (key, base) and sv.get("values_float"):
                return fmt_num(sv["values_float"][0])
        unresolved = True
        return "?"

    out = re.sub(r"\{s:([A-Za-z0-9_]+)\}", repl, text or "")
    out = re.sub(r"<[^>]+>", "", out).replace("%%", "%").replace("+-", "-").replace("-+", "-").strip()
    return out, unresolved


def wr(w, n):
    return round(100.0 * w / n, 1) if n else None


def _words(key):
    """Underscore-separated words of an ability name, without level digits or a plural s ("spirits")."""
    out = []
    for w in key.split("_"):
        w = re.sub(r"\d+$", "", w)
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if w:
            out.append(w)
    return tuple(out)


def _contains(words, part):
    n = len(part)
    return n > 0 and any(words[i:i + n] == part for i in range(len(words) - n + 1))


def linked_rows(valve_basic):
    """{ability: row} from LINKED_ABILITIES for one hero, given Valve's basic abilities in slot order."""
    slot = {name: i for i, name in enumerate(valve_basic)}
    out = {}
    for name, other in LINKED_ABILITIES.items():
        if LINKED_ABILITIES.get(other) == name:  # a pair sharing one slot
            listed = [x for x in (name, other) if x in slot]
            if listed:
                out[name] = min(listed, key=slot.get)
        elif other in slot:
            out[name] = other
    return out


def skill_meta(short, valve_basic):
    """Row lookup for one hero: Valve's basic abilities (slot order) minus the ones merged into another row."""
    link = linked_rows(valve_basic)
    return {"_basic": {n for n in valve_basic if link.get(n, n) == n}, "_prefix": short + "_",
            "_parent": {}, "_link": link}


def parent_ability(meta, name):
    """Map an upgraded ability to the row it belongs to.

    LINKED_ABILITIES first (Tiny's toss_tree is Tree Grab, Troll's two Whirling Axes are one slot ...),
    then Valve's own rows. Other sub-abilities belong to the one row whose name they contain as whole
    words: Shadow Fiend's raze is recorded under whichever of shadowraze1/2/3 was used, Io's Tether as
    tether_break, Phoenix's Fire Spirits as launch_fire_spirit, Ancient Apparition's Ice Blast as
    ice_blast_release. Returns None when no single row matches, and when the remaining words belong to
    another row (toss_tree contains Toss, but "tree" is Tree Grab's), rather than guessing.
    """
    link = (meta.get("_link") or {}).get(name)
    if link:
        return link
    if name in meta["_basic"]:
        return name
    cache = meta["_parent"]
    if name not in cache:
        prefix = meta["_prefix"]
        found = None
        if name.startswith(prefix):
            words = _words(name[len(prefix):])
            rows = {b: _words(b[len(prefix):]) for b in meta["_basic"] if b.startswith(prefix)}
            cands = [b for b, w in rows.items() if _contains(words, w)]
            if len(cands) == 1:
                rest = set(words) - set(rows[cands[0]])
                if not any(rest & set(w) for b, w in rows.items() if b != cands[0]):
                    found = cands[0]
        cache[name] = found
    return cache[name]


def mainstream_path(seqs, seq_wins, games):
    """The highlighted skill path: the upgrade order the most players really took, as far as enough follow it.

    seqs counts each player's sequence of point names (the per-point column names, "__talent__" for
    a talent, None for an upgrade that could not be named); seq_wins counts the wins of each sequence.
    At each point take the most common next choice among the players still on the path (ties: higher
    win rate, then name), keep only those players, and stop before fewer than PATH_MIN_PLAYERS (or
    PATH_MIN_SHARE of the tab's games) would be left. Every step is a prefix that many players
    actually played, so the path is legal by construction, with no hero-level, max-level or talent
    rules written down here (Invoker and Meepo included). Taking each column's most common choice
    separately is not: it gave Sand King three levels of Sand Storm at hero levels 1-3.
    """
    need = max(PATH_MIN_PLAYERS, PATH_MIN_SHARE * games)
    cands = list(seqs)
    path = []
    while True:
        i = len(path)
        n, w = collections.Counter(), collections.Counter()
        for s in cands:
            if len(s) > i and s[i] is not None:
                n[s[i]] += seqs[s]
                w[s[i]] += seq_wins.get(s, 0)
        if not n:
            break
        # Equal counts, so more wins means a higher win rate.
        best = min(n, key=lambda k: (-n[k], -w[k], k))
        if n[best] < need:
            break
        path.append(best)
        cands = [s for s in cands if len(s) > i and s[i] == best]
    return path


def abilities_with_points(hero):
    """Drop ability rows nobody ever levels (Io's Spirits In/Out, Ember's Activate Fire Remnant ...)."""
    used = {t["k"] for s in hero["scopes"].values() for p in s["points"] for t in p["top"]}
    if not used:  # too few games to know; keep every row rather than show an empty table
        return hero["abilities"]
    return [a for a in hero["abilities"] if a["key"] in used]


def point_schedule(by_level):
    """(upgrades_at_level, point_level) from {final hero level: Counter(points spent)}.

    Unparsed matches give each player's final (level, points spent) only, so the schedule is inferred:
    (a) levels 1-9 give one point each (true in every recent patch);
    (b) from level 10 on, only players who spent at least as many points as the schedule already has
        for the level below count; fewer means points left unspent (abandons, AFK players);
    (c) a level needs MIN_LEVEL_SAMPLES such players and then gets their most common count, otherwise
        it is unknown (also when two counts tie for most common);
    (d) the known counts are kept non-decreasing;
    (e) the i-th point gets the lowest level whose count reaches i, but only when the level just below
        is known as well (no unknown level between the previous known level and this one). Otherwise
        the point's level is None, shown as "?". Nothing is guessed.
    For 7.42 that is two points at level 10 and none at 16, 17, 19, 21-24 and 26.
    """
    upgrades = {lv: lv for lv in range(1, 10)}
    floor = upgrades[9]
    for lv in sorted(lv for lv in by_level if lv >= 10):
        kept = collections.Counter({cnt: n for cnt, n in by_level[lv].items() if cnt >= floor})
        if sum(kept.values()) < MIN_LEVEL_SAMPLES:
            continue
        top = kept.most_common(2)
        if len(top) > 1 and top[0][1] == top[1][1]:
            continue  # no single most common count: unknown rather than a guess
        upgrades[lv] = floor = max(floor, top[0][0])
    point_level = {}
    for i in range(1, MAX_POINTS + 1):
        lv = min((lv for lv, cnt in upgrades.items() if cnt >= i), default=None)
        if lv is not None and lv > 1 and lv - 1 not in upgrades:
            lv = None
        point_level[i] = lv
    return upgrades, point_level


def build(cache_dir, const_dir):
    """Return (index, heroes) where heroes maps hero id -> full per-hero stats."""
    c = const_dir

    ability_ids = load(os.path.join(c, "ability_ids.json"))
    hero_abilities = load(os.path.join(c, "hero_abilities.json"))
    od_items = load(os.path.join(c, "items.json"))
    item_ids = load(os.path.join(c, "item_ids.json"))
    od_abilities = load(os.path.join(c, "abilities.json"))
    herolist = datafeed_list(load(os.path.join(c, "df_herolist.json")), "heroes")
    if not herolist:
        raise ReferenceDataError("df_herolist.json: Valve hero list has no heroes; delete it so "
                                 "fetch_constants.py downloads it again")
    itemlist = load(os.path.join(c, "df_itemlist.json"))["result"]["data"]["itemabilities"]
    df_item = {it["id"]: it for it in itemlist}
    pn_dir = os.path.join(c, "df_patchnotes")
    pn_path = os.path.join(c, "df_patchnotes.json")
    if os.path.isdir(pn_dir):
        pn_docs = [load(f) for f in sorted(glob.glob(os.path.join(pn_dir, "*.json")))]
    else:
        pn_docs = [load(pn_path)] if os.path.exists(pn_path) else []
    pn_docs = [d for d in pn_docs if isinstance(d, dict)]  # a "null" file means no notes
    patch_names = {p["id"]: p["name"] for p in load(os.path.join(c, "patch.json"))}

    def clean_note(t):
        return re.sub(r"<[^>]+>", "", t or "").strip()

    used_as_component = {c for it in od_items.values() for c in (it.get("components") or [])}

    def is_core_candidate(k):
        if k in SKIP_ITEMS or k.startswith(("recipe_", "enhancement_")):
            return False
        od = od_items.get(k) or {}
        if (od.get("cost") or 0) < 1200:
            return False
        if not od.get("components") and k in used_as_component and k not in KEEP_COMPONENTS:
            return False
        return True

    # OpenDota's ability_ids lags behind patches (7.42: Centaur's talent 1956 is missing), Valve's
    # hero data carries the ids of the current patch, so Valve wins where both exist.
    id_to_name = dict(ability_ids)

    def item_info(iid):
        key = item_ids.get(str(iid))
        if not key:
            return None
        df = df_item.get(int(iid)) or {}
        od = od_items.get(key) or {}
        tier = df.get("neutral_item_tier", -1)
        return {
            "key": key,
            "zh": df.get("name_loc") or od.get("dname") or key,
            "en": df.get("name_english_loc") or od.get("dname") or key,
            "cost": od.get("cost") or 0,
            "neutral_tier": (tier + 1) if isinstance(tier, int) and tier >= 0 else None,
            "img": f"{CDN}/items/{key}.png",
        }

    matches = [load(f) for f in glob.glob(os.path.join(cache_dir, "matches", "*.json"))]
    patch = max((m["patch"] for m in matches), default=None)
    matches = [m for m in matches if m["patch"] == patch]
    patch_name = patch_names.get(patch)
    # Attach the notes of the patch the matches were played on, including its lettered follow-ups
    # (OpenDota calls 7.42 and 7.42a both "7.42"; Valve publishes them separately).
    def pn_version(doc):
        return str(doc.get("patch_name") or doc.get("patch_number") or "")

    def same_patch(ver):
        return bool(patch_name) and (ver == patch_name or (ver.startswith(patch_name) and ver[len(patch_name):].isalpha()))

    notes_docs = sorted((d for d in pn_docs if same_patch(pn_version(d))), key=pn_version)
    notes_match = bool(notes_docs)
    notes_versions = [pn_version(d) for d in notes_docs]
    pn_by_hero = collections.defaultdict(list)
    for d in notes_docs:
        for h in d.get("heroes") or []:
            pn_by_hero[h.get("hero_id")].append((pn_version(d), h))
    rank_tiers = collections.Counter((m.get("avg_rank_tier") or 0) // 10 for m in matches)

    # Per hero, per scope -> accumulators
    acc = collections.defaultdict(lambda: collections.defaultdict(lambda: {
        "n": 0, "w": 0,
        "points": collections.defaultdict(collections.Counter),
        "point_wins": collections.defaultdict(collections.Counter),
        "orders": collections.Counter(), "order_wins": collections.Counter(),
        "max_first": collections.Counter(), "max_first_wins": collections.Counter(),
        "talents": collections.defaultdict(collections.Counter),
        "talent_wins": collections.defaultdict(collections.Counter),
        "neutral": collections.defaultdict(collections.Counter),
        "neutral_wins": collections.defaultdict(collections.Counter),
        "ench": collections.Counter(), "ench_wins": collections.Counter(),
        "items": collections.Counter(), "item_wins": collections.Counter(),
        "boots": collections.Counter(), "boot_wins": collections.Counter(),
        "scepter": 0, "shard": 0,
        # each player's sequence of point names, for the highlighted path; not written to the bundle
        "seqs": collections.Counter(), "seq_wins": collections.Counter(),
    }))

    hero_meta = {}
    for h in herolist:
        hd = load_herodata(c, h["id"])
        npc = h["name"]
        short = npc.replace("npc_dota_hero_", "")
        ha = hero_abilities.get(npc) or {}
        valve_talents = hd.get("talents") or []
        if len(valve_talents) == 8:
            # Valve lists the talents in pairs from the level-10 tier to the level-25 tier.
            talent_tier = {t["name"]: i // 2 + 1 for i, t in enumerate(valve_talents)}
        else:
            talent_tier = {t["name"]: t["level"] for t in ha.get("talents") or []}
        for a in (hd.get("abilities") or []) + valve_talents:
            if a.get("id") and a.get("name"):
                id_to_name[str(a["id"])] = a["name"]
        basic = [a for a in (hd.get("abilities") or [])
                 if not a.get("ability_is_innate") and not a.get("ability_is_granted_by_scepter")
                 and not a.get("ability_is_granted_by_shard") and (a.get("max_level") or 0) > 1]
        skills = skill_meta(short, [a["name"] for a in basic])
        basic = [a for a in basic if a["name"] in skills["_basic"]]
        talents_zh = {}
        unresolved_cnt = 0
        for t in hd.get("talents") or []:
            txt, bad = resolve_talent_text(t.get("name_loc"), t.get("name"), hd.get("abilities") or [], t)
            if bad:
                unresolved_cnt += 1
                en = (od_abilities.get(t.get("name")) or {}).get("dname")
                if en:
                    txt = f"{txt}（{en}）"
            talents_zh[t.get("name")] = txt
        ab_name_by_id = {a.get("id"): a.get("name_loc") for a in hd.get("abilities") or []}
        notes = []
        for ver, pn in pn_by_hero.get(h["id"], []):
            tag = f"{ver} · " if len(notes_versions) > 1 else ""
            for n in pn.get("hero_notes") or []:
                notes.append({"sec": f"{tag}英雄", "t": clean_note(n.get("note")), "info": clean_note(n.get("info"))})
            for ab in pn.get("abilities") or []:
                label = ab_name_by_id.get(ab.get("ability_id")) or "技能"
                for n in ab.get("ability_notes") or []:
                    notes.append({"sec": f"{tag}{label}", "t": clean_note(n.get("note")), "info": clean_note(n.get("info"))})
            for n in pn.get("talent_notes") or []:
                notes.append({"sec": f"{tag}天赋", "t": clean_note(n.get("note")), "info": clean_note(n.get("info"))})
        hero_meta[h["id"]] = {
            "patch_notes": [x for x in notes if x["t"]],
            "id": h["id"], "npc": npc, "short": short,
            "zh": h.get("name_loc"), "en": h.get("name_english_loc"),
            "attr": h.get("primary_attr"),
            "img": f"{CDN}/heroes/{short}.png",
            "abilities": [{
                "key": a["name"], "zh": a.get("name_loc"), "max": a.get("max_level"),
                "img": f"{CDN}/abilities/{a['name']}.png",
            } for a in basic],
            "_talent_tier": talent_tier,
            "_talents_zh": talents_zh,
            "_abil_max": {a["name"]: a.get("max_level") or 4 for a in basic},
            **skills,
            "unresolved_talents": unresolved_cnt,
        }

    unknown_points = collections.Counter()
    known_points = [0]

    for m in matches:
        players = m["players"]
        for side in (0, 1):
            team = [p for p in players if (p["player_slot"] < 128) == (side == 0)]
            ranked = sorted(team, key=lambda p: -(p.get("net_worth") or 0))
            for rank, p in enumerate(ranked, 1):
                p["_role"] = "core" if rank <= 3 else "support"
        for p in players:
            hid = p.get("hero_id")
            meta = hero_meta.get(hid)
            if not meta:
                continue
            won = (p["player_slot"] < 128) == bool(m["radiant_win"])
            for scope in ("all", p["_role"]):
                a = acc[hid][scope]
                a["n"] += 1
                a["w"] += won
                # skills
                seq = [id_to_name.get(str(x), "") for x in (p.get("ability_upgrades_arr") or [])]
                basic_seq = []
                levels = collections.Counter()
                maxed = []
                talent_tiers_taken = set()
                point_names = []
                for i, raw_name in enumerate(seq[:MAX_POINTS]):
                    point_names.append(None)
                    if raw_name == ATTRIBUTE_BONUS:
                        known_points[0] += 1
                        a["points"][i]["__attr__"] += 1
                        if won:
                            a["point_wins"][i]["__attr__"] += 1
                        point_names[i] = "__attr__"
                        continue
                    if raw_name.startswith("special_bonus"):
                        tier = meta["_talent_tier"].get(raw_name)
                        # Past level 25 players also learn the other talent of each tier; only the
                        # first one learned in a tier is the player's choice.
                        if tier and tier not in talent_tiers_taken:
                            talent_tiers_taken.add(tier)
                            a["talents"][tier][raw_name] += 1
                            if won:
                                a["talent_wins"][tier][raw_name] += 1
                        a["points"][i]["__talent__"] += 1
                        if won:
                            a["point_wins"][i]["__talent__"] += 1
                        point_names[i] = "__talent__"
                        continue
                    name = parent_ability(meta, raw_name)
                    if not name:
                        unknown_points[raw_name or "?"] += 1
                        continue
                    known_points[0] += 1
                    point_names[i] = name
                    a["points"][i][name] += 1
                    if won:
                        a["point_wins"][i][name] += 1
                    if name in meta["_basic"]:
                        basic_seq.append(name)
                        levels[name] += 1
                        if levels[name] == meta["_abil_max"].get(name) and name not in maxed:
                            maxed.append(name)
                a["seqs"][tuple(point_names)] += 1
                if won:
                    a["seq_wins"][tuple(point_names)] += 1
                if len(basic_seq) >= 10:
                    key = ",".join(basic_seq[:10])
                    a["orders"][key] += 1
                    if won:
                        a["order_wins"][key] += 1
                non_ult = [x for x in maxed if (meta["_abil_max"].get(x) or 4) > 3]
                if non_ult:
                    a["max_first"][non_ult[0]] += 1
                    if won:
                        a["max_first_wins"][non_ult[0]] += 1
                # neutral item + enchantment (final state at game end)
                ni = item_info(p.get("item_neutral")) if p.get("item_neutral") else None
                if ni and ni["neutral_tier"]:
                    a["neutral"][ni["neutral_tier"]][ni["key"]] += 1
                    if won:
                        a["neutral_wins"][ni["neutral_tier"]][ni["key"]] += 1
                en = item_info(p.get("item_neutral2")) if p.get("item_neutral2") else None
                if en and en["key"].startswith("enhancement_"):
                    a["ench"][en["key"]] += 1
                    if won:
                        a["ench_wins"][en["key"]] += 1
                # final items (inventory + backpack), counted once per game
                keys = set()
                for slot in ("item_0", "item_1", "item_2", "item_3", "item_4", "item_5",
                             "backpack_0", "backpack_1", "backpack_2"):
                    info = item_info(p.get(slot)) if p.get(slot) else None
                    if info:
                        keys.add(info["key"])
                for k in keys:
                    if k in BOOTS:
                        a["boots"][k] += 1
                        if won:
                            a["boot_wins"][k] += 1
                    elif is_core_candidate(k):
                        a["items"][k] += 1
                        if won:
                            a["item_wins"][k] += 1
                # The public-match aghanims_scepter flag is almost always 0 (2 of 2,700 players on
                # 2026-11-22), so count the Scepter only when it is in the final inventory.
                a["scepter"] += 1 if "ultimate_scepter" in keys else 0
                a["shard"] += 1 if p.get("aghanims_shard") else 0

    key_to_info = {}

    def info_by_key(k):
        if k not in key_to_info:
            od = od_items.get(k) or {}
            key_to_info[k] = item_info(od.get("id")) if od.get("id") else {"key": k, "zh": k, "en": k, "img": f"{CDN}/items/{k}.png"}
        return key_to_info[k]

    def ranked(counter, wins, n, limit):
        out = []
        for k, cnt in counter.most_common(limit):
            out.append({"k": k, "n": cnt, "pct": round(100.0 * cnt / n, 1) if n else None, "wr": wr(wins[k], cnt)})
        return out

    # Hero level at which the n-th ability upgrade happens, derived from this patch's data.
    # Invoker's points do not follow the shared schedule (his table has no level labels), so his
    # players are left out of it.
    by_level = collections.defaultdict(collections.Counter)
    for m in matches:
        for p in m["players"]:
            meta = hero_meta.get(p.get("hero_id"))
            if meta and meta["short"] in NO_LEVEL_LABELS:
                continue
            lv, cnt = p.get("level"), len(p.get("ability_upgrades_arr") or [])
            if lv and cnt:
                by_level[lv][cnt] += 1
    upgrades_at_level, point_level = point_schedule(by_level)

    heroes_out = []
    total_slots = sum(len(m["players"]) for m in matches)
    for hid, meta in hero_meta.items():
        scopes = {}
        hero_acc = acc.get(hid, {})
        all_n = hero_acc["all"]["n"] if "all" in hero_acc else 0
        for scope, a in hero_acc.items():
            n = a["n"]
            if scope != "all" and (n < max(MIN_SCOPE_GAMES, MIN_ROLE_GAMES) or n < all_n * MIN_ROLE_SHARE):
                continue
            points = []
            for i in sorted(a["points"]):
                cnt = a["points"][i]
                reached = sum(cnt.values())
                if reached < max(5, n * 0.3):
                    continue
                top = cnt.most_common(4)
                points.append({
                    "i": i + 1, "lvl": None if meta["short"] in NO_LEVEL_LABELS else point_level.get(i + 1),
                    "reached": reached,
                    "top": [{"k": k, "pct": round(100.0 * v / reached, 1)} for k, v in top],
                })
            walk = mainstream_path(a["seqs"], a["seq_wins"], n)
            # One entry per column; columns past the end of the walk are not highlighted.
            path = [walk[p["i"] - 1] if p["i"] <= len(walk) else None for p in points]
            talents = []
            for tier in (1, 2, 3, 4):
                opts = a["talents"].get(tier, collections.Counter())
                taken = sum(opts.values())
                names = [t for t, lv in meta["_talent_tier"].items() if lv == tier]
                talents.append({
                    "tier": tier, "level": TALENT_TIER_LEVEL[tier], "taken": taken,
                    "options": [{
                        "k": t, "zh": meta["_talents_zh"].get(t, t),
                        "n": opts.get(t, 0),
                        "pct": round(100.0 * opts.get(t, 0) / taken, 1) if taken else None,
                        "wr": wr(a["talent_wins"][tier].get(t, 0), opts.get(t, 0)),
                    } for t in names],
                })
            neutral = []
            for tier in sorted(a["neutral"]):
                tot = sum(a["neutral"][tier].values())
                neutral.append({"tier": tier, "n": tot, "items": [
                    dict(r, **{"zh": info_by_key(r["k"])["zh"], "img": info_by_key(r["k"])["img"]})
                    for r in ranked(a["neutral"][tier], a["neutral_wins"][tier], tot, 5)]})
            ench_tot = sum(a["ench"].values())
            scopes[scope] = {
                "n": n, "wr": wr(a["w"], n),
                "points": points,
                "path": path,
                "orders": [dict(o, order=o["k"].split(",")) for o in ranked(a["orders"], a["order_wins"], sum(a["orders"].values()), 3)],
                "max_first": ranked(a["max_first"], a["max_first_wins"], sum(a["max_first"].values()), 3),
                "talents": talents,
                "neutral": neutral,
                "ench": {"n": ench_tot, "items": [
                    dict(r, **{"zh": info_by_key(r["k"])["zh"], "img": info_by_key(r["k"])["img"]})
                    for r in ranked(a["ench"], a["ench_wins"], ench_tot, 6)]},
                "items": [dict(r, **{"zh": info_by_key(r["k"])["zh"], "img": info_by_key(r["k"])["img"]})
                          for r in ranked(a["items"], a["item_wins"], n, 12)],
                "boots": [dict(r, **{"zh": info_by_key(r["k"])["zh"], "img": info_by_key(r["k"])["img"]})
                          for r in ranked(a["boots"], a["boot_wins"], n, 4)],
                "scepter_pct": round(100.0 * a["scepter"] / n, 1) if n else None,
                "shard_pct": round(100.0 * a["shard"] / n, 1) if n else None,
            }
        all_n = scopes.get("all", {}).get("n", 0)
        heroes_out.append({
            "id": hid, "zh": meta["zh"], "en": meta["en"], "short": meta["short"], "attr": meta["attr"],
            "img": meta["img"], "abilities": meta["abilities"],
            "games": all_n, "pick_pct": round(100.0 * all_n / total_slots * 10, 2) if total_slots else None,
            "unresolved_talents": meta["unresolved_talents"],
            "scopes": scopes,
        })
    heroes_out.sort(key=lambda h: -h["games"])
    out = {
        "generated_at": int(time.time()),
        "patch_id": patch,
        "matches": len(matches),
        "rank_tier_mix": {str(k): v for k, v in sorted(rank_tiers.items())},
        "first_match_time": min((m["start_time"] for m in matches), default=None),
        "last_match_time": max((m["start_time"] for m in matches), default=None),
        "upgrades_at_level": {str(k): v for k, v in sorted(upgrades_at_level.items())},
        "patch_name": patch_name,
        "has_patch_notes": notes_match,
        "patch_notes_versions": notes_versions,
        "role_note": "核心/辅助按本队终局净值排名推断：前三为核心，后二为辅助",
        "neutral_note": "中立物品与附魔为比赛结束时携带的那一件",
        "heroes": [{k: v for k, v in h.items() if k not in ("scopes", "abilities")} for h in heroes_out],
    }
    heroes_full = {
        h["id"]: {"id": h["id"], "abilities": abilities_with_points(h), "scopes": h["scopes"],
                  "patch_notes": hero_meta[h["id"]]["patch_notes"],
                  "level_labels": h["short"] not in NO_LEVEL_LABELS}
        for h in heroes_out
    }
    total_points = known_points[0] + sum(unknown_points.values())
    out["unknown_point_share"] = round(100.0 * sum(unknown_points.values()) / total_points, 2) if total_points else 0.0
    out["unknown_point_names"] = [k for k, _ in unknown_points.most_common(10)]
    return out, heroes_full


def write_outputs(index, heroes, bundle=None, out_dir=None):
    if bundle:
        os.makedirs(os.path.dirname(os.path.abspath(bundle)), exist_ok=True)
        payload = json.dumps({"index": index, "heroes": {str(k): v for k, v in heroes.items()}},
                             ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        tmp = bundle + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(gzip.compress(payload, compresslevel=9))
        os.replace(tmp, bundle)
    if out_dir:
        os.makedirs(os.path.join(out_dir, "heroes"), exist_ok=True)
        with open(os.path.join(out_dir, "index.json"), "w", encoding="utf-8") as fh:
            json.dump(index, fh, ensure_ascii=False, separators=(",", ":"))
        for hid, full in heroes.items():
            with open(os.path.join(out_dir, "heroes", f"{hid}.json"), "w", encoding="utf-8") as fh:
                json.dump(full, fh, ensure_ascii=False, separators=(",", ":"))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", required=True)
    ap.add_argument("--const", required=True)
    ap.add_argument("--bundle")
    ap.add_argument("--out-dir")
    args = ap.parse_args(argv)
    if not args.bundle and not args.out_dir:
        ap.error("give --bundle and/or --out-dir")
    try:
        index, heroes = build(args.cache, args.const)
    except ReferenceDataError as e:
        raise SystemExit(f"reference data is not usable, nothing written: {e}")
    if not index["matches"]:
        raise SystemExit("no matches for the current patch in the cache; nothing written")
    write_outputs(index, heroes, bundle=args.bundle, out_dir=args.out_dir)
    biggest = max((len(json.dumps(v, ensure_ascii=False)) for v in heroes.values()), default=0)
    print(f"patch {index['patch_name'] or index['patch_id']}: {index['matches']} matches, "
          f"{len(heroes)} heroes, largest hero {biggest // 1024} KB"
          + (f", bundle {os.path.getsize(args.bundle) // 1024} KB" if args.bundle else ""))


if __name__ == "__main__":
    main()
