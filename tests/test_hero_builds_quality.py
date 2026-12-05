# -*- coding: utf-8 -*-
"""英雄攻略页数据质量：加点等级、天赋重复计数、子技能、主流加点路径、补丁日志、参考数据下载与发布保护。

用 tests/fixtures/hero_builds/ 里的离线样本，外加按线上数据形状构造的小例子。全部离线运行，
不写 /tmp/dota_reports 和 reports/。
"""
import collections
import contextlib
import gzip
import io
import json
import os
import pathlib
import shutil
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

from tools.hero_builds import build as hb_build
from tools.hero_builds import fetch_constants as hb_fetch
from tools.hero_builds import publish_guard as hb_guard

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures" / "hero_builds"
CACHE = str(FIX / "cache")
CONST = str(FIX / "const")

# 2026-12-05 线上数据包里的 upgrades_at_level（停在每一级的玩家通常加过几次点）。
# 4、5 级是挂机或提前退出的局，点数没加满；7.42 在 10 级给两次加点。
PUBLISHED_UPGRADES = {4: 1, 5: 4, 6: 6, 7: 7, 8: 8, 9: 9, 10: 11, 11: 12, 12: 13, 13: 14, 14: 15, 15: 16,
                      16: 16, 17: 16, 18: 17, 19: 17, 20: 18, 21: 18, 22: 18, 23: 18, 24: 18, 25: 19,
                      26: 19, 27: 20, 28: 21, 29: 22, 30: 23}


class TestHeroBuildsQualityOnFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index, cls.heroes = hb_build.build(CACHE, CONST)

    def test_each_player_counts_once_per_talent_tier(self):
        # 25 级以后会自动学到同一层的另一个天赋，只有先点的那个是玩家的选择。
        over = [(hid, scope, t["tier"], t["taken"], s["n"])
                for hid, h in self.heroes.items() for scope, s in h["scopes"].items()
                for t in s["talents"] if t["taken"] > s["n"]]
        self.assertEqual(over, [], f"{len(over)} 个天赋层的选择次数超过了场数，例如 {over[:3]}")

    def test_heroes_with_too_few_games_keep_their_ability_rows(self):
        for hid in (91, 110):  # 样本里艾欧、凤凰各 1 场，达不到出加点表的门槛
            self.assertTrue(self.heroes[hid]["abilities"], hid)

    def test_pure_components_are_not_core_items(self):
        # 样本里的 items.json 没有 components 字段，这里按 OpenDota 7.42 的配方补上。
        # 没有配方、只用来合成的基础散件（秘银锤、精气之球）不算核心装备；跳刀、幽魂权杖虽然也是散件，
        # 本身就是成品，保留；夜叉、慧光、坚韧球自己有配方，是中间装备，照常统计。
        recipes = {
            "yasha": ["blade_of_alacrity", "boots_of_elves"], "kaya": ["staff_of_wizardry", "robe"],
            "pers": ["ring_of_health", "void_stone"], "maelstrom": ["mithril_hammer", "gloves"],
            "ultimate_scepter": ["point_booster", "staff_of_wizardry", "ogre_axe", "blade_of_alacrity"],
            "ethereal_blade": ["ghost", "kaya"], "overwhelming_blink": ["blink", "reaver"],
            "manta": ["yasha", "ultimate_orb"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            const = pathlib.Path(tmp) / "const"
            shutil.copytree(CONST, const)
            items = json.loads((const / "items.json").read_text(encoding="utf-8"))
            for k, comps in recipes.items():
                items.setdefault(k, {"id": 9000 + len(items), "dname": k, "cost": 3000})["components"] = comps
            (const / "items.json").write_text(json.dumps(items), encoding="utf-8")
            iid = {k: items[k]["id"] for k in ("mithril_hammer", "point_booster", "ghost", "blink", "yasha", "kaya", "pers")}
            cache = _synthetic_cache(tmp, [(8, [J_FURY], 1)] * 20, const=str(const),
                                     item_0=iid["mithril_hammer"], item_1=iid["point_booster"], item_2=iid["ghost"],
                                     item_3=iid["blink"], item_4=iid["yasha"], item_5=iid["kaya"], backpack_0=iid["pers"])
            _, heroes = hb_build.build(cache, str(const))
        core = {i["k"] for i in heroes[8]["scopes"]["all"]["items"]}
        self.assertEqual(core, {"ghost", "blink", "yasha", "kaya", "pers"})


def _repeated_cache(tmp, copies):
    """The fixture matches, each repeated with new match ids, so every hero reaches the skill-table threshold."""
    out = pathlib.Path(tmp) / "cache" / "matches"
    out.mkdir(parents=True)
    for src in sorted((FIX / "cache" / "matches").glob("*.json")):
        m = json.loads(src.read_text(encoding="utf-8"))
        for k in range(copies):
            mid = m["match_id"] + k * 10 ** 11
            (out / f"{mid}.json").write_text(json.dumps(dict(m, match_id=mid)), encoding="utf-8")
    return str(out.parent)


def _ability_ids(const=CONST):
    const = pathlib.Path(const)
    ids = {v: int(k) for k, v in json.loads((const / "ability_ids.json").read_text(encoding="utf-8")).items()}
    for f in (const / "herodata").glob("*.json"):
        hero = json.loads(f.read_text(encoding="utf-8"))["result"]["data"]["heroes"][0]
        for a in (hero.get("abilities") or []) + (hero.get("talents") or []):
            ids[a["name"]] = a["id"]
    return ids


def _synthetic_cache(tmp, players, const=CONST, patch=61, **fields):
    """Matches made of (hero_id, [ability names in upgrade order], final level) players, ten to a match.
    Extra keyword arguments (item_0=..., ...) are set on every player."""
    ids = _ability_ids(const)
    out = pathlib.Path(tmp) / "synthetic" / "matches"
    out.mkdir(parents=True)
    for mi in range(0, len(players), 10):
        ps = []
        for j, (hid, seq, level) in enumerate(players[mi:mi + 10]):
            ps.append(dict({"player_slot": j if j < 5 else 128 + j - 5, "hero_id": hid,
                            "ability_upgrades_arr": [ids[n] for n in seq], "level": level, "net_worth": 10000 - j},
                           **fields))
        m = {"match_id": 9000000000 + mi, "patch": patch, "start_time": 1795280707 + mi, "duration": 2400,
             "radiant_win": mi % 20 == 0, "avg_rank_tier": 75, "players": ps}
        (out / f"{m['match_id']}.json").write_text(json.dumps(m), encoding="utf-8")
    return str(out.parent)


TROLL = 95
TROLL_ROWS = ["troll_warlord_whirling_axes_ranged", "troll_warlord_whirling_axes_melee", "troll_warlord_fervor",
              "troll_warlord_berserkers_rage", "troll_warlord_battle_trance"]


def _const_with_troll_and_consume(tmp, troll_rows=TROLL_ROWS):
    """Fixture constants plus Troll Warlord (not in the 12 sample matches) in Valve's slot order, and an
    id for Lifestealer's Consume (OpenDota and the trimmed Valve data in the fixture do not have it)."""
    const = pathlib.Path(tmp) / "const"
    shutil.copytree(CONST, const)
    herolist = json.loads((const / "df_herolist.json").read_text(encoding="utf-8"))
    herolist["result"]["data"]["heroes"].append({"id": TROLL, "name": "npc_dota_hero_troll_warlord", "name_loc": "巨魔战将",
                                                 "name_english_loc": "Troll Warlord", "primary_attr": 1, "complexity": 1})
    (const / "df_herolist.json").write_text(json.dumps(herolist, ensure_ascii=False), encoding="utf-8")
    ids = {"troll_warlord_whirling_axes_ranged": 5509, "troll_warlord_whirling_axes_melee": 5510,
           "troll_warlord_fervor": 5511, "troll_warlord_berserkers_rage": 5508, "troll_warlord_battle_trance": 5512}
    hero = {"id": TROLL, "name": "npc_dota_hero_troll_warlord", "name_loc": "巨魔战将",
            "abilities": [{"id": ids[n], "name": n, "name_loc": n, "max_level": 3 if n.endswith("trance") else 4,
                           "ability_is_innate": False, "ability_is_granted_by_scepter": False,
                           "ability_is_granted_by_shard": False} for n in troll_rows],
            "talents": []}
    (const / "herodata" / f"{TROLL}.json").write_text(json.dumps({"result": {"data": {"heroes": [hero]}}}), encoding="utf-8")
    ability_ids = json.loads((const / "ability_ids.json").read_text(encoding="utf-8"))
    ability_ids["5253"] = "life_stealer_consume"
    (const / "ability_ids.json").write_text(json.dumps(ability_ids), encoding="utf-8")
    return str(const)


class TestHeroBuildsQualityOnRepeatedFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.cache = _repeated_cache(cls._tmp.name, 6)
        cls.index, cls.heroes = hb_build.build(cls.cache, CONST)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_point_gets_a_level_only_when_the_level_below_is_known(self):
        # 样本里只有 17 级以上有足够的局；第 16 次加点不能因此标成 17 级。
        ups = {int(k): v for k, v in self.index["upgrades_at_level"].items()}
        points = [p for h in self.heroes.values() for s in h["scopes"].values() for p in s["points"]]
        self.assertTrue(points)
        for p in points:
            lv = p["lvl"]
            if lv is None or lv == 1:
                continue
            self.assertIn(lv - 1, ups, f"第 {p['i']} 次加点标成 {lv} 级，但 {lv - 1} 级的加点数不知道")
            self.assertLess(ups[lv - 1], p["i"])
            self.assertGreaterEqual(ups[lv], p["i"])

    def test_every_scope_has_a_path_aligned_with_its_columns(self):
        for hid, h in self.heroes.items():
            for scope, s in h["scopes"].items():
                self.assertIn("path", s, f"{hid}/{scope} 没有主流加点路径")
                self.assertEqual(len(s["path"]), len(s["points"]))
                self.assertNotIn("seqs", s, "只存路径，不存每个玩家的加点序列")

    def test_invoker_columns_have_no_level_labels(self):
        # 卡尔没有大招，加点规则和其他英雄不同，用全体英雄推出来的等级会标错；只写第几点。
        inv = self.heroes[74]
        self.assertTrue(inv["scopes"]["all"]["points"])
        self.assertIs(inv["level_labels"], False)
        self.assertEqual({p["lvl"] for s in inv["scopes"].values() for p in s["points"]}, {None})
        labelled = [hid for hid, h in self.heroes.items() if hid != 74 and h["scopes"]["all"]["points"]]
        self.assertTrue(labelled)
        for hid in labelled:
            self.assertIs(self.heroes[hid]["level_labels"], True, hid)
            self.assertEqual(self.heroes[hid]["scopes"]["all"]["points"][0]["lvl"], 1, hid)

    def test_valve_ability_ids_fill_gaps_in_opendota_ids(self):
        # OpenDota 的 ability_ids 跟不上新版本（7.42 人马天赋 1956 缺失），Valve 英雄数据里有。
        busiest = max(self.heroes.values(), key=lambda h: h["scopes"]["all"]["n"])
        hd = json.loads((FIX / "const" / "herodata" / f"{busiest['id']}.json").read_text(encoding="utf-8"))
        hero = hd["result"]["data"]["heroes"][0] if "result" in hd else hd
        top_keys = {t["k"] for p in busiest["scopes"]["all"]["points"] for t in p["top"]}
        target = next(a for a in hero["abilities"] if a["name"] in top_keys)
        with tempfile.TemporaryDirectory() as tmp:
            const = pathlib.Path(tmp) / "const"
            shutil.copytree(CONST, const)
            ids = json.loads((const / "ability_ids.json").read_text(encoding="utf-8"))
            self.assertEqual(ids.pop(str(target["id"])), target["name"])
            (const / "ability_ids.json").write_text(json.dumps(ids), encoding="utf-8")
            _, heroes = hb_build.build(self.cache, str(const))
        self.assertEqual(heroes[busiest["id"]]["scopes"]["all"]["points"], busiest["scopes"]["all"]["points"])


# 7.42 的真实加点表（停在每一级的满点玩家加过几次点）：10 级给两点，16、17、19、21–24、26 级不给点。
SCHEDULE_742 = {lv: lv for lv in range(1, 10)}
SCHEDULE_742.update({10: 11, 11: 12, 12: 13, 13: 14, 14: 15, 15: 16, 16: 16, 17: 16, 18: 17, 19: 17, 20: 18, 21: 18,
                     22: 18, 23: 18, 24: 18, 25: 19, 26: 19, 27: 20, 28: 21, 29: 22, 30: 23})
LABELS_742 = {1: 1, 2: 2, 3: 3, 4: 4, 5: 5, 6: 6, 7: 7, 8: 8, 9: 9, 10: 10, 11: 10, 12: 11, 13: 12, 14: 13, 15: 14,
              16: 15, 17: 18, 18: 20, 19: 25, 20: 27, 21: 28, 22: 29, 23: 30, 24: None, 25: None}
# 没有 10 级双点的版本（7.41 式）：17、19、21–24 级不给点。
SCHEDULE_741 = {lv: lv for lv in range(1, 17)}
SCHEDULE_741.update({17: 16, 18: 17, 19: 17, 20: 18, 21: 18, 22: 18, 23: 18, 24: 18, 25: 19, 26: 20, 27: 21, 28: 22,
                     29: 23, 30: 24})
LABELS_741 = {**{i: i for i in range(1, 17)}, 17: 18, 18: 20, 19: 25, 20: 26, 21: 27, 22: 28, 23: 29, 24: 30, 25: None}


def _by_level(schedule, n=60, **override):
    by_level = {lv: collections.Counter({cnt: n}) for lv, cnt in schedule.items()}
    by_level.update({int(k[1:]): v for k, v in override.items()})
    return by_level


class TestRoleTabs(unittest.TestCase):
    """核心/辅助标签页至少 50 场且占这个英雄 10% 以上才出现。原来的测试在 12 场样本上空跑（没有英雄到 50 场）。"""

    def test_role_tabs_need_enough_games(self):
        # 样本重复 17 份：天涯墨客(121) 辅助 3×17=51 场、核心 1×17=17 场（不到 50，不出核心页）；亚巴顿(102) 核心 4×17=68 场。
        with tempfile.TemporaryDirectory() as tmp:
            _, heroes = hb_build.build(_repeated_cache(tmp, 17), CONST)
        self.assertEqual({k: s["n"] for k, s in heroes[121]["scopes"].items()}, {"all": 68, "support": 51})
        self.assertEqual({k: s["n"] for k, s in heroes[102]["scopes"].items()}, {"all": 68, "core": 68})
        for hid, h in heroes.items():
            all_n = h["scopes"]["all"]["n"]
            for scope, s in h["scopes"].items():
                if scope != "all":
                    self.assertGreaterEqual(s["n"], hb_build.MIN_ROLE_GAMES, (hid, scope))
                    self.assertGreaterEqual(s["n"], all_n * hb_build.MIN_ROLE_SHARE, (hid, scope))

    def test_role_tab_needs_ten_percent_of_the_games(self):
        # 主宰 600 场核心、56 场辅助：辅助超过 50 场，但只占 8.5%，多半是输掉或挂机的局，不单独成页。
        J, X = (8, [J_FURY], 1), (5, [], 1)
        as_core = [J, J, J, X, X, J, J, J, X, X]  # 每队净值前三是核心
        as_support = [X, X, X, J, J, X, X, X, J, J]
        with tempfile.TemporaryDirectory() as tmp:
            _, heroes = hb_build.build(_synthetic_cache(tmp, as_core * 100 + as_support * 14), CONST)
        self.assertEqual({k: s["n"] for k, s in heroes[8]["scopes"].items()}, {"all": 656, "core": 600})


class TestSubAbilitiesInBuild(unittest.TestCase):
    """子技能在 build() 里并到主技能那一行，没人加的技能行不显示。"""

    @classmethod
    def setUpClass(cls):
        T, S, O, R, BRK = "wisp_tether", "wisp_spirits", "wisp_overcharge", "wisp_relocate", "wisp_tether_break"
        io = [[T, O, O, BRK, O, R, O, T, BRK]] * 30  # 羁绊升级时艾欧正连着人，记成 tether_break
        D, FS, SR, SN, LFS = "phoenix_icarus_dive", "phoenix_fire_spirits", "phoenix_sun_ray", "phoenix_supernova", "phoenix_launch_fire_spirit"
        phx = [[D, LFS, D, FS, D, SN, D, LFS, LFS]] * 30
        with tempfile.TemporaryDirectory() as tmp:
            const = pathlib.Path(tmp) / "const"
            shutil.copytree(CONST, const)
            ids = json.loads((const / "ability_ids.json").read_text(encoding="utf-8"))
            ids["5627"] = LFS  # 样本常量里没有这个编号
            (const / "ability_ids.json").write_text(json.dumps(ids), encoding="utf-8")
            cls.index, cls.heroes = hb_build.build(
                _synthetic_cache(tmp, [(91, s, 9) for s in io] + [(110, s, 9) for s in phx], const=str(const)), str(const))

    def column(self, hid, i):
        return {t["k"]: t["pct"] for t in self.heroes[hid]["scopes"]["all"]["points"][i - 1]["top"]}

    def test_sub_ability_points_count_for_the_main_row(self):
        self.assertEqual(self.column(91, 4), {"wisp_tether": 100.0})
        self.assertEqual(self.column(110, 2), {"phoenix_fire_spirits": 100.0})
        self.assertEqual(self.heroes[110]["scopes"]["all"]["path"][:4],
                         ["phoenix_icarus_dive", "phoenix_fire_spirits", "phoenix_icarus_dive", "phoenix_fire_spirits"])
        self.assertEqual(self.index["unknown_point_names"], [])

    def test_rows_nobody_levels_are_hidden(self):
        # Valve 把灵魂进/出列成 4 级技能，但没人加点；灵魂本身也没人加，同样不显示。
        self.assertEqual([a["key"] for a in self.heroes[91]["abilities"]], ["wisp_tether", "wisp_overcharge", "wisp_relocate"])
        self.assertEqual([a["key"] for a in self.heroes[110]["abilities"]],
                         ["phoenix_icarus_dive", "phoenix_fire_spirits", "phoenix_supernova"])


class TestPointSchedule(unittest.TestCase):
    def labels(self, by_level):
        return hb_build.point_schedule(by_level)[1]

    def test_742_two_points_at_level_10_and_gaps_later(self):
        self.assertEqual(self.labels(_by_level(SCHEDULE_742)), LABELS_742)
        # 线上数据包：4、5 级是挂机局（点数没加满），1–3 级没有样本。
        self.assertEqual(self.labels(_by_level(PUBLISHED_UPGRADES)), LABELS_742)

    def test_741_style_schedule_without_a_double_point(self):
        # 原来没有双点时会把空档等级都抬成每级一点，第 17、19、23 点被标成 17、19、23 级（应为 18、25、29）。
        self.assertEqual(self.labels(_by_level({lv: c for lv, c in SCHEDULE_741.items() if lv >= 4})), LABELS_741)

    def test_afk_players_at_level_10_do_not_hide_the_double_point(self):
        # 停在 10 级的挂机玩家（点数远没加满）比正常玩家多，只看众数会是 7 点。
        diluted = collections.Counter({11: 60, 10: 25, 8: 40, 7: 90, 6: 50, 5: 30})
        self.assertEqual(diluted.most_common(1)[0][0], 7)
        labels = self.labels(_by_level(SCHEDULE_742, L10=diluted))
        self.assertEqual(labels, LABELS_742)

    def test_sparse_levels_give_question_marks_not_guesses(self):
        # 16、17 级样本不够：第 17 点可能在 17 级也可能在 18 级，标「?」。
        sparse = collections.Counter({16: 30})
        labels = self.labels(_by_level(SCHEDULE_742, L16=sparse, L17=sparse))
        self.assertEqual(labels, {**LABELS_742, 17: None})
        # 只有 14 级以上有数据：1–9 级每级一点；10–13 级不知道，第 10–15 点标「?」。
        labels = self.labels({lv: c for lv, c in _by_level(SCHEDULE_742).items() if lv >= 14})
        self.assertEqual([labels[i] for i in range(1, 18)], list(range(1, 10)) + [None] * 6 + [15, 18])

    def test_a_tied_mode_is_unknown(self):
        # 13 级一半玩家 14 点、一半 16 点：没有众数，不猜。原来取大的 16，第 14–16 点被标成 13 级。
        labels = self.labels(_by_level(SCHEDULE_742, L13=collections.Counter({14: 60, 16: 60})))
        self.assertEqual([labels[i] for i in range(12, 18)], [11, 12, None, None, 15, 18])

    def test_invoker_samples_are_not_used_for_the_shared_schedule(self):
        # 卡尔 13 级常有 16 点（其他英雄 14 点）；他的样本不进全体英雄共用的加点表。
        normal = [J_FURY, J_WARD, J_FURY, J_DANCE, J_FURY, J_OMNI, J_FURY, J_DANCE, J_DANCE, J_TALENT, J_DANCE,
                  J_WARD, J_OMNI, J_WARD]
        invoker = ["invoker_quas"] * 8 + ["invoker_exort"] * 8
        with tempfile.TemporaryDirectory() as tmp:
            index, _ = hb_build.build(_synthetic_cache(tmp, [(8, normal, 13)] * 50 + [(74, invoker, 13)] * 60), CONST)
        self.assertEqual(index["upgrades_at_level"]["13"], 14)

    def test_levels_with_few_samples_are_ignored(self):
        # 17 级只有 49 名玩家：不够门槛，第 17 点（18 级）的前一级不知道，标「?」；50 名就够了。
        self.assertIsNone(self.labels(_by_level(SCHEDULE_742, L17=collections.Counter({16: 49})))[17])
        self.assertEqual(self.labels(_by_level(SCHEDULE_742, L17=collections.Counter({16: 50})))[17], 18)
        # 19 级只有 49 名玩家且都少加了一点：不能把第 18 点标到 19 级。
        self.assertEqual(self.labels(_by_level(SCHEDULE_742, L19=collections.Counter({18: 49})))[18], None)


class TestSkillHelpers(unittest.TestCase):
    @staticmethod
    def _meta(short, basic):
        return {"_basic": set(basic), "_prefix": short + "_", "_parent": {}}

    def test_sub_abilities_merge_into_their_row(self):
        sf = self._meta("nevermore", ["nevermore_shadowraze1", "nevermore_necromastery", "nevermore_dark_lord", "nevermore_requiem"])
        io = self._meta("wisp", ["wisp_tether", "wisp_spirits", "wisp_overcharge", "wisp_relocate"])
        phx = self._meta("phoenix", ["phoenix_icarus_dive", "phoenix_fire_spirits", "phoenix_sun_ray", "phoenix_supernova"])
        self.assertEqual(hb_build.parent_ability(sf, "nevermore_shadowraze2"), "nevermore_shadowraze1")
        self.assertEqual(hb_build.parent_ability(sf, "nevermore_shadowraze3"), "nevermore_shadowraze1")
        self.assertEqual(hb_build.parent_ability(io, "wisp_tether_break"), "wisp_tether")
        self.assertEqual(hb_build.parent_ability(phx, "phoenix_launch_fire_spirit"), "phoenix_fire_spirits")
        # 和别的技能共用一个词（ice）也不影响：剩下的词（release）不属于别的技能。
        aa = self._meta("ancient_apparition", ["ancient_apparition_cold_feet", "ancient_apparition_ice_vortex",
                                               "ancient_apparition_chilling_touch", "ancient_apparition_ice_blast"])
        self.assertEqual(hb_build.parent_ability(aa, "ancient_apparition_ice_blast_release"), "ancient_apparition_ice_blast")
        self.assertIsNone(hb_build.parent_ability(sf, "nevermore_frenzy"))
        self.assertIsNone(hb_build.parent_ability(sf, ""))

    def test_linked_abilities_merge_into_their_row(self):
        # 小小抓树时加点记成 tiny_toss_tree；Valve 把它列成一个 4 级技能，不能单独成一行。
        tiny_rows = ["tiny_avalanche", "tiny_toss", "tiny_tree_grab", "tiny_grow", "tiny_toss_tree"]
        tiny = hb_build.skill_meta("tiny", tiny_rows)
        self.assertEqual(hb_build.parent_ability(tiny, "tiny_toss_tree"), "tiny_tree_grab")
        self.assertNotIn("tiny_toss_tree", tiny["_basic"])
        # Valve 没列出时也一样（原来会因为 "tos" 是 "toss_tree" 的子串被并到投掷）。
        tiny = hb_build.skill_meta("tiny", tiny_rows[:-1])
        self.assertEqual(hb_build.parent_ability(tiny, "tiny_toss_tree"), "tiny_tree_grab")
        ls = hb_build.skill_meta("life_stealer", ["life_stealer_rage", "life_stealer_open_wounds", "life_stealer_feast", "life_stealer_infest"])
        self.assertEqual(hb_build.parent_ability(ls, "life_stealer_consume"), "life_stealer_infest")
        # 远程/近战旋风飞斧、敏捷/力量变体共用一个技能位：并到 Valve 先列出的那一个。
        for rows in (TROLL_ROWS, [TROLL_ROWS[1], TROLL_ROWS[0]] + TROLL_ROWS[2:]):
            troll = hb_build.skill_meta("troll_warlord", rows)
            self.assertEqual({hb_build.parent_ability(troll, n) for n in TROLL_ROWS[:2]}, {rows[0]}, rows[:2])
            self.assertEqual(troll["_basic"], set(rows) - {rows[1]})
        morph = hb_build.skill_meta("morphling", ["morphling_waveform", "morphling_adaptive_strike_agi", "morphling_morph_agi",
                                                  "morphling_morph_str", "morphling_replicate"])
        self.assertEqual(hb_build.parent_ability(morph, "morphling_morph_str"), "morphling_morph_agi")
        self.assertEqual(hb_build.parent_ability(morph, "morphling_morph_agi"), "morphling_morph_agi")

    def test_stem_matches_whole_words_not_substrings(self):
        # 没有写进 LINKED_ABILITIES 的同形技能：toss_tree 同时沾到投掷和抓树两行，说不清就不并。
        foo = hb_build.skill_meta("foo", ["foo_toss", "foo_tree_grab", "foo_avalanche", "foo_grow"])
        self.assertIsNone(hb_build.parent_ability(foo, "foo_toss_tree"))
        # rage 只是 outrage 的子串，不是同一个词。
        bar = hb_build.skill_meta("bar", ["bar_rage", "bar_feast", "bar_infest"])
        self.assertIsNone(hb_build.parent_ability(bar, "bar_outrage_burst"))
        self.assertEqual(hb_build.parent_ability(bar, "bar_rage_end"), "bar_rage")



J_FURY, J_WARD, J_DANCE, J_OMNI = ("juggernaut_blade_fury", "juggernaut_healing_ward",
                                   "juggernaut_blade_dance", "juggernaut_omni_slash")
J_TALENT = "special_bonus_unique_juggernaut_5"


def _point_names(seq):
    return ["__talent__" if n.startswith("special_bonus") else n for n in seq]


class TestMainstreamPath(unittest.TestCase):
    """金框必须是真实玩家走过的前缀，而不是每一列各取第一名拼出来的路线。"""

    def _scope(self, seqs, level=11, hero_id=8):
        with tempfile.TemporaryDirectory() as tmp:
            _, heroes = hb_build.build(_synthetic_cache(tmp, [(hero_id, s, level) for s in seqs]), CONST)
        return heroes[hero_id]["scopes"]["all"]

    def test_path_is_a_prefix_real_players_took_when_column_modes_are_unplayable(self):
        F, W, D, R, T = J_FURY, J_WARD, J_DANCE, J_OMNI, J_TALENT
        a1 = [F, W, F, D, F, R, F, W, W, T, W]  # 天赋在第 10 点
        a2 = [F, D, F, W, F, R, F, W, W, W, T]  # 天赋在第 11 点
        b = [W, F, F, D, F, R, F, D, D, W, T]
        seqs = [a1] * 26 + [a2] * 25 + [b] * 49
        s = self._scope(seqs)
        # 每列第一名是第 1、2、3 点都加剑刃风暴（英雄 1–3 级），谁也加不出来；每个玩家自己的顺序都合法。
        self.assertEqual([p["top"][0]["k"] for p in s["points"][:3]], [F, F, F])
        self.assertEqual(len(s["path"]), len(s["points"]))
        path = [k for k in s["path"] if k]
        self.assertEqual(s["path"][:len(path)], path, "金框必须是从第 1 点开始连续的一段")
        followers = sum(1 for seq in seqs if _point_names(seq)[:len(path)] == path)
        self.assertGreaterEqual(followers, hb_build.PATH_MIN_PLAYERS)
        self.assertEqual(path, _point_names(a1))
        self.assertNotIn("seqs", s)

    def test_only_one_talent_at_level_ten(self):
        F, W, D, R, T = J_FURY, J_WARD, J_DANCE, J_OMNI, J_TALENT
        g1 = [F, W, F, D, F, R, F, D, D, T, W]
        g2a = [F, W, F, D, F, R, F, D, W, D, T]
        g2b = [F, W, F, D, F, R, F, D, D, W, T]
        s = self._scope([g1] * 40 + [g2a] * 30 + [g2b] * 30)
        self.assertEqual(s["path"].count("__talent__"), 1)
        self.assertEqual([k for k in s["path"] if k], _point_names(g1))

    def test_path_stops_when_fewer_than_twenty_players_follow(self):
        F, W, D, R = J_FURY, J_WARD, J_DANCE, J_OMNI
        common = [F, W, F, D, F, R, F]
        s = self._scope([common + [W, W]] * 16 + [common + [D, D]] * 14, level=9)
        self.assertEqual(len(s["points"]), 9)
        self.assertEqual(s["path"], common + [None, None])

    def test_ties_go_to_the_higher_win_rate_then_the_name(self):
        seqs = collections.Counter({("b", "y"): 25, ("a", "x"): 25})
        self.assertEqual(hb_build.mainstream_path(seqs, collections.Counter({("a", "x"): 5, ("b", "y"): 20}), 50), ["b", "y"])
        self.assertEqual(hb_build.mainstream_path(seqs, collections.Counter({("a", "x"): 9, ("b", "y"): 9}), 50), ["a", "x"])

    def test_big_scopes_need_two_percent_of_their_games(self):
        seqs = collections.Counter({("a", "x"): 39, ("b", "y"): 30})
        self.assertEqual(hb_build.mainstream_path(seqs, collections.Counter(), 2000), [])  # 需要 40 人
        self.assertEqual(hb_build.mainstream_path(seqs, collections.Counter(), 1000), ["a", "x"])  # 需要 20 人


class TestLinkedAbilitiesInBuild(unittest.TestCase):
    """小小、巨魔、水人、小狗的联动技能在 build() 里并成一行，加点列和金框都按并好的名字算。"""

    @classmethod
    def setUpClass(cls):
        G, A, TO, GR, TT = "tiny_tree_grab", "tiny_avalanche", "tiny_toss", "tiny_grow", "tiny_toss_tree"
        x1 = [G, A, G, A, G, GR, G, A, A, TO, TO, TO]  # 加抓树时手里没树
        x2 = [G, A, G, A, G, GR, G, A, TO, A, TO, TO]
        cls.tiny_y = [A, G, A, TT, A, GR, TT, A, TT, TO, TO, TO]  # 手里有树时加抓树，记成 toss_tree
        RA, MA, FV, BR, BT = TROLL_ROWS
        troll = [[RA, BR, MA, FV, RA, BT, MA, FV, FV, FV]] * 50 + [[MA, FV, RA, BR, MA, BT, RA, FV, FV, FV]] * 50
        W, AS, AGI, STR, REP = ("morphling_waveform", "morphling_adaptive_strike_agi", "morphling_morph_agi",
                                "morphling_morph_str", "morphling_replicate")
        morph = [[W, AGI, W, STR, W, REP, W, AS, AS, AS]] * 50 + [[W, STR, W, AGI, W, REP, W, AS, AS, AS]] * 50
        RG, OW, FE, INF = "life_stealer_rage", "life_stealer_open_wounds", "life_stealer_feast", "life_stealer_infest"
        ls = [[RG, FE, RG, OW, RG, INF, RG, FE, FE, FE, OW, OW, "life_stealer_consume"]] * 100
        players = ([(19, s, 12) for s in [x1] * 20 + [x2] * 20 + [cls.tiny_y] * 60] + [(TROLL, s, 10) for s in troll]
                   + [(10, s, 10) for s in morph] + [(54, s, 13) for s in ls])
        with tempfile.TemporaryDirectory() as tmp:
            const = _const_with_troll_and_consume(tmp)
            cls.index, cls.heroes = hb_build.build(_synthetic_cache(tmp, players, const=const), const)

    def rows(self, hid):
        return [a["key"] for a in self.heroes[hid]["abilities"]]

    def column_keys(self, hid):
        return {t["k"] for p in self.heroes[hid]["scopes"]["all"]["points"] for t in p["top"]}

    def test_tiny_toss_tree_is_tree_grab(self):
        self.assertNotIn("tiny_toss_tree", self.rows(19))
        self.assertNotIn("tiny_toss_tree", self.column_keys(19))
        s = self.heroes[19]["scopes"]["all"]
        point4 = {t["k"]: t["pct"] for t in s["points"][3]["top"]}
        self.assertEqual(point4["tiny_tree_grab"], 60.0)  # 60 个手里有树的玩家
        merged = ["tiny_tree_grab" if k == "tiny_toss_tree" else k for k in self.tiny_y]
        self.assertEqual(s["path"], merged)
        self.assertEqual(s["path"].count("tiny_tree_grab"), 4)

    def test_troll_axes_are_one_row(self):
        self.assertEqual(self.rows(TROLL), [r for r in TROLL_ROWS if r != "troll_warlord_whirling_axes_melee"])
        first = {t["k"]: t["pct"] for t in self.heroes[TROLL]["scopes"]["all"]["points"][0]["top"]}
        self.assertEqual(first, {"troll_warlord_whirling_axes_ranged": 100.0})

    def test_morphling_attribute_shift_is_one_row(self):
        self.assertNotIn("morphling_morph_str", self.rows(10))
        second = {t["k"]: t["pct"] for t in self.heroes[10]["scopes"]["all"]["points"][1]["top"]}
        self.assertEqual(second, {"morphling_morph_agi": 100.0})

    def test_lifestealer_consume_is_infest(self):
        last = {t["k"]: t["pct"] for t in self.heroes[54]["scopes"]["all"]["points"][12]["top"]}
        self.assertEqual(last, {"life_stealer_infest": 100.0})
        self.assertNotIn("life_stealer_consume", self.index["unknown_point_names"])


RUBICK_WITH_ATTRIBUTES = [
    "rubick_fade_bolt", "rubick_telekinesis", "rubick_fade_bolt", "rubick_arcane_supremacy", "rubick_fade_bolt",
    "rubick_spell_steal", "rubick_fade_bolt", "rubick_arcane_supremacy", "rubick_arcane_supremacy",
    "rubick_arcane_supremacy", "special_bonus_hp_200", "special_bonus_attributes", "rubick_spell_steal",
    "special_bonus_attributes", "special_bonus_attributes", "special_bonus_unique_rubick_6", "special_bonus_attributes",
    "rubick_telekinesis", "rubick_telekinesis"]  # 样本比赛 9099862339 里的真实顺序


class TestOddReferenceDataAndPicks(unittest.TestCase):
    def _const(self, tmp, mutate):
        const = pathlib.Path(tmp) / "const"
        shutil.copytree(CONST, const)
        mutate(const)
        return str(const)

    def test_hero_data_with_no_hero_fails_clearly(self):
        # Valve 返回合法 JSON 但 heroes 是空的：原来 build.py 直接 IndexError。
        with tempfile.TemporaryDirectory() as tmp:
            const = self._const(tmp, lambda c: (c / "herodata" / "8.json").write_text('{"result":{"data":{"heroes":[]}}}'))
            with self.assertRaises(hb_build.ReferenceDataError) as cm:
                hb_build.build(CACHE, const)
            self.assertIn("herodata/8.json", str(cm.exception))
            # 命令行：报错退出（工作流到这一步就停了，不会发布），也不写数据包
            bundle = os.path.join(tmp, "out", "hero_builds.json.gz")
            with self.assertRaises(SystemExit) as cm:
                hb_build.main(["--cache", CACHE, "--const", const, "--bundle", bundle])
            self.assertIn("herodata/8.json", str(cm.exception.code))
            self.assertFalse(os.path.exists(bundle))

    def test_hero_list_with_no_heroes_fails_clearly(self):
        with tempfile.TemporaryDirectory() as tmp:
            const = self._const(tmp, lambda c: (c / "df_herolist.json").write_text('{"result":{"data":{"heroes":[]}}}'))
            with self.assertRaises(hb_build.ReferenceDataError) as cm:
                hb_build.build(CACHE, const)
            self.assertIn("df_herolist.json", str(cm.exception))
        # 发布保护也不放行没有英雄的数据包
        self.assertFalse(hb_guard.decide({"patch_id": 61, "matches": 100}, {"patch_id": 61, "matches": 120, "heroes": []})[0])

    def test_null_patch_notes_mean_no_notes(self):
        def null_notes(c):
            (c / "df_patchnotes.json").unlink()
            (c / "df_patchnotes").mkdir()
            (c / "df_patchnotes" / "7.42.json").write_text("null")
        with tempfile.TemporaryDirectory() as tmp:
            index, heroes = hb_build.build(CACHE, self._const(tmp, null_notes))
        self.assertFalse(index["has_patch_notes"])
        self.assertFalse(any(h["patch_notes"] for h in heroes.values()))

    def test_attribute_bonus_picks_are_not_talents(self):
        # special_bonus_attributes（属性加成）不是天赋：不能让第 12、14、15、17 点显示成「天赋」。
        with tempfile.TemporaryDirectory() as tmp:
            _, heroes = hb_build.build(_synthetic_cache(tmp, [(86, RUBICK_WITH_ATTRIBUTES, 17)] * 30), CONST)
        s = heroes[86]["scopes"]["all"]
        tops = {p["i"]: [t["k"] for t in p["top"]] for p in s["points"]}
        for i in (12, 14, 15, 17):
            self.assertEqual(tops[i], ["__attr__"], i)
        self.assertEqual([i for i, k in tops.items() if k == ["__talent__"]], [11, 16])
        self.assertEqual(s["path"].count("__talent__"), 2)
        self.assertEqual(s["path"].count("__attr__"), 4)
        self.assertEqual(sum(t["taken"] for t in s["talents"]), 2 * 30)


class TestReferenceDataValidation(unittest.TestCase):
    """20 小时内的英雄数据不再重新下载；先确认文件能用，能用才算「还新」。"""

    GOOD = json.dumps({"result": {"data": {"heroes": [{"id": 8, "name": "npc_dota_hero_juggernaut", "abilities": []}]}}}).encode()
    EMPTY = b'{"result":{"data":{"heroes":[]}}}'

    def test_young_but_unusable_hero_data_is_downloaded_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "8.json")
            with open(path, "wb") as fh:
                fh.write(self.EMPTY)
            status = hb_fetch.fetch(path, "https://example.invalid/h", max_age_hours=20, fetcher=lambda u: self.GOOD,
                                    check=hb_fetch.CHECKS["herodata"])
            self.assertEqual(status, "new")
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), self.GOOD)

    def test_unusable_download_is_not_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "8.json")
            with open(path, "wb") as fh:
                fh.write(self.GOOD)
            status = hb_fetch.fetch(path, "https://example.invalid/h", fetcher=lambda u: self.EMPTY,
                                    check=hb_fetch.CHECKS["herodata"], log=lambda m: None)
            self.assertEqual(status, "kept")
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), self.GOOD)
            with self.assertRaises(ValueError):
                hb_fetch.fetch(os.path.join(tmp, "new.json"), "https://example.invalid/h", fetcher=lambda u: self.EMPTY,
                               check=hb_fetch.CHECKS["herodata"])
        for kind, doc in (("herolist", {"result": {"data": {"heroes": []}}}), ("itemlist", {"result": {"data": {}}}),
                          ("patchnotes", None), ("patchnoteslist", {"patches": None}), ("opendota", {})):
            self.assertFalse(hb_fetch.CHECKS[kind](doc), kind)


class TestPatchNotesFamily(unittest.TestCase):
    def _const_with_notes(self, tmp, versions):
        const = pathlib.Path(tmp) / "const"
        shutil.copytree(CONST, const)
        base = json.loads((const / "df_patchnotes.json").read_text(encoding="utf-8"))
        (const / "df_patchnotes.json").unlink()
        (const / "df_patchnotes").mkdir()
        for v in versions:
            doc = dict(base, patch_name=v, patch_number=v)
            (const / "df_patchnotes" / f"{v}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        return str(const)

    def test_lettered_follow_up_patch_keeps_the_notes(self):
        # 7.42a 发布后 Valve 最新日志叫 7.42a，OpenDota 仍叫 7.42；原来整块改动说明被藏掉。
        with tempfile.TemporaryDirectory() as tmp:
            index, heroes = hb_build.build(CACHE, self._const_with_notes(tmp, ["7.42", "7.42a"]))
        self.assertTrue(index["has_patch_notes"])
        self.assertEqual(index["patch_notes_versions"], ["7.42", "7.42a"])
        secs = {n["sec"].split(" · ")[0] for h in heroes.values() for n in h["patch_notes"]}
        self.assertEqual(secs, {"7.42", "7.42a"})

    def test_notes_of_another_patch_are_not_shown(self):
        with tempfile.TemporaryDirectory() as tmp:
            index, heroes = hb_build.build(CACHE, self._const_with_notes(tmp, ["7.41c", "7.43"]))
        self.assertFalse(index["has_patch_notes"])
        self.assertFalse(any(h["patch_notes"] for h in heroes.values()))


class TestFetchConstants(unittest.TestCase):
    def test_patch_family(self):
        self.assertEqual(hb_fetch.patch_family(["7.41", "7.41a", "7.42", "7.42a"]), ["7.42", "7.42a"])
        self.assertEqual(hb_fetch.patch_family(["7.41c", "7.42"]), ["7.42"])
        self.assertEqual(hb_fetch.patch_family([]), [])

    def test_a_failed_download_keeps_the_previous_copy(self):
        def broken(url):
            raise urllib.error.HTTPError(url, 522, "origin timed out", {}, None)

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "patch.json")
            with open(path, "w") as fh:
                fh.write('[{"id": 61, "name": "7.42"}]')
            self.assertEqual(hb_fetch.fetch(path, "https://example.invalid/patch", fetcher=broken, log=lambda m: None), "kept")
            with open(path) as fh:
                self.assertEqual(json.load(fh)[0]["name"], "7.42")
            with self.assertRaises(urllib.error.HTTPError):
                hb_fetch.fetch(os.path.join(tmp, "never.json"), "https://example.invalid/x", fetcher=broken)

    def test_young_hero_data_is_not_downloaded_again(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "1.json")
            with open(path, "w") as fh:
                fh.write("{}")
            status = hb_fetch.fetch(path, "https://example.invalid/h", max_age_hours=20, fetcher=lambda u: calls.append(u) or b"{}")
        self.assertEqual((status, calls), ("fresh", []))

    def test_server_errors_are_retried_with_backoff_and_client_errors_are_not(self):
        sleeps = []
        attempts = []

        class Fail(Exception):
            pass

        def fake_urlopen(code):
            def _open(req, timeout=None):
                attempts.append(code)
                raise urllib.error.HTTPError(req.full_url, code, "x", {}, None)
            return _open

        orig = hb_fetch.urllib.request.urlopen
        try:
            hb_fetch.urllib.request.urlopen = fake_urlopen(522)
            with self.assertRaises(urllib.error.HTTPError):
                hb_fetch.get("https://example.invalid/a", sleep=sleeps.append)
            self.assertEqual((len(attempts), sleeps), (4, [30, 60, 90]))
            attempts.clear(); sleeps.clear()
            hb_fetch.urllib.request.urlopen = fake_urlopen(404)
            with self.assertRaises(urllib.error.HTTPError):
                hb_fetch.get("https://example.invalid/b", sleep=sleeps.append)
            self.assertEqual((len(attempts), sleeps), (1, []))
        finally:
            hb_fetch.urllib.request.urlopen = orig


class _FakeResp:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestFetchDuringValveOutage(unittest.TestCase):
    """Valve 出故障时：每个过期英雄文件原来要退避约 3 分钟，127 个英雄要 6 个多小时，远超任务的 40 分钟。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = pathlib.Path(self._tmp.name) / "const"
        shutil.copytree(CONST, self.out)
        heroes = json.loads((self.out / "df_herolist.json").read_text(encoding="utf-8"))["result"]["data"]["heroes"]
        self.hero_ids = [h["id"] for h in heroes]
        old = time.time() - 48 * 3600  # 上一份英雄数据是两天前的，超过 20 小时，这一轮要重新下载
        for f in (self.out / "herodata").glob("*.json"):
            os.utime(f, (old, old))
        (self.out / "df_patchnoteslist.json").write_text(json.dumps({"patches": [{"patch_name": "7.42"}]}), encoding="utf-8")
        (self.out / "df_patchnotes").mkdir()
        shutil.copy(self.out / "df_patchnotes.json", self.out / "df_patchnotes" / "7.42.json")
        self.now = 0.0
        self.requests = collections.Counter()

    def tearDown(self):
        self._tmp.cleanup()

    def clock(self):
        return self.now

    def sleep(self, s):
        self.now += s

    def opener(self, herodata_down=True, seconds=1.0):
        files = {"herolist": "df_herolist.json", "itemlist": "df_itemlist.json", "patchnoteslist": "df_patchnoteslist.json"}
        snapshot = {f.name: f.read_bytes() for f in self.out.glob("*.json")}
        snapshot["7.42"] = (self.out / "df_patchnotes" / "7.42.json").read_bytes()
        snapshot["hero"] = (self.out / "herodata" / "8.json").read_bytes()

        def urlopen(req, timeout=None):
            url = req.full_url
            kind = "herodata" if "herodata" in url else "other"
            self.requests[kind] += 1
            if kind == "herodata" and herodata_down:
                self.now += 20  # Cloudflare 522 本身也要等一会儿
                raise urllib.error.HTTPError(url, 522, "origin timed out", {}, None)
            self.now += seconds
            if kind == "herodata":
                return _FakeResp(snapshot["hero"])
            for key, name in files.items():
                if f"datafeed/{key}?" in url:
                    return _FakeResp(snapshot[name])
            if "patchnotes?" in url:
                return _FakeResp(snapshot["7.42"])
            # OpenDota 常量；样本里没有 heroes.json，给一个最小的
            return _FakeResp(snapshot.get(url.rsplit("/", 1)[1] + ".json", b'{"1": {"id": 1}}'))
        return urlopen

    def run_main(self, opener, *args):
        err = io.StringIO()
        with mock.patch.object(hb_fetch.urllib.request, "urlopen", opener), contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            code = hb_fetch.main(["--out", str(self.out), *args], clock=self.clock, sleep=self.sleep)
        return code, err.getvalue()

    def test_three_herodata_failures_stop_herodata_requests(self):
        code, err = self.run_main(self.opener(), "--budget-minutes", "120")
        self.assertEqual(code, 0)
        # 连续 3 个英雄失败（每个 4 次请求）后不再请求英雄数据，其余英雄沿用缓存。
        self.assertEqual(self.requests["herodata"], hb_fetch.HERODATA_BREAKER * 4)
        self.assertLess(self.now, 15 * 60, f"用了 {self.now / 60:.0f} 分钟")
        self.assertIn("in a row", err)
        self.assertEqual(sorted(int(f.stem) for f in (self.out / "herodata").glob("*.json")), sorted(self.hero_ids))

    def test_whole_step_stops_at_the_time_budget(self):
        # 默认 10 分钟：到时间后没下载的文件沿用缓存，整步不超过预算加一次请求的超时。
        code, err = self.run_main(self.opener(herodata_down=False, seconds=30))
        self.assertEqual(code, 0)
        self.assertLessEqual(self.now, 10 * 60 + 40)
        self.assertLess(self.requests["herodata"], len(self.hero_ids))
        self.assertIn("time budget", err)

    def test_retries_do_not_sleep_past_the_budget(self):
        code, err = self.run_main(self.opener(), "--budget-minutes", "4")
        self.assertEqual(code, 0)
        self.assertLessEqual(self.now, 4 * 60 + 40)

    def test_a_file_never_downloaded_fails_clearly_after_the_budget(self):
        (self.out / "herodata" / f"{self.hero_ids[-1]}.json").unlink()
        with self.assertRaises(SystemExit) as cm:
            self.run_main(self.opener(herodata_down=False, seconds=30))
        self.assertIn(f"herodata/{self.hero_ids[-1]}.json", str(cm.exception))
        self.assertIn("no cached copy", str(cm.exception))


class TestPublishGuard(unittest.TestCase):
    def test_decisions(self):
        old = {"patch_id": 61, "patch_name": "7.42", "matches": 16200}
        self.assertEqual(hb_guard.decide(old, {"patch_id": 61, "matches": 16650})[0], True)
        self.assertEqual(hb_guard.decide(old, {"patch_id": 61, "matches": 450})[0], False)
        self.assertEqual(hb_guard.decide(old, {"patch_id": 62, "patch_name": "7.43", "matches": 450})[0], False)
        self.assertEqual(hb_guard.decide(old, {"patch_id": 62, "patch_name": "7.43", "matches": 2400})[0], True)
        self.assertEqual(hb_guard.decide(None, {"patch_id": 61, "matches": 12})[0], True)
        self.assertEqual(hb_guard.decide(old, {"patch_id": 61, "matches": 0})[0], False)

    def test_cli_reads_bundles(self):
        with tempfile.TemporaryDirectory() as tmp:
            def bundle(name, idx):
                p = os.path.join(tmp, name)
                with gzip.open(p, "wt", encoding="utf-8") as fh:
                    json.dump({"index": idx, "heroes": {}}, fh)
                return p
            old = bundle("old.json.gz", {"patch_id": 61, "matches": 16200})
            small = bundle("new.json.gz", {"patch_id": 61, "matches": 450})
            self.assertEqual(hb_guard.main(["--published", old, "--candidate", small]), 1)
            self.assertEqual(hb_guard.main(["--published", os.path.join(tmp, "missing.gz"), "--candidate", small]), 0)

    def test_truncated_or_corrupt_published_bundle_means_publish(self):
        # 下载到一半（EOFError）或内容损坏（zlib.error）的已发布数据包按「读不了」处理，按规则照常发布；
        # 原来直接抛异常、退出码 1，工作流把它当成「不发布」。
        with tempfile.TemporaryDirectory() as tmp:
            def write(name, data):
                p = os.path.join(tmp, name)
                with open(p, "wb") as fh:
                    fh.write(data)
                return p
            raw = gzip.compress(json.dumps({"index": {"patch_id": 61, "matches": 16200},
                                            "heroes": {"1": {"x": "y" * 50000}}}).encode("utf-8"))
            new = write("new.json.gz", gzip.compress(json.dumps({"index": {"patch_id": 61, "matches": 16650}, "heroes": {}}).encode("utf-8")))
            cases = {
                "truncated": raw[: len(raw) // 2],          # EOFError
                "corrupt": raw[:10] + b"\xff" * 64,         # zlib.error: invalid block type
                "not gzip": b"<html>rate limited</html>",   # OSError (BadGzipFile)
                "bad json": gzip.compress(b"{\"index\": "), # ValueError (JSONDecodeError)
                "not utf-8": gzip.compress(b"\xff\xfe"),    # ValueError (UnicodeDecodeError)
                "no index": gzip.compress(b"[1, 2]"),       # TypeError
                "empty": b"",                                # EOFError
            }
            for name, data in cases.items():
                published = write("published.json.gz", data)
                self.assertIsNone(hb_guard.read_index(published), name)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = hb_guard.main(["--published", published, "--candidate", new])
                self.assertEqual(code, 0, name)
                self.assertTrue(out.getvalue().startswith("publish: nothing published yet"), (name, out.getvalue()))
            # 新数据包本身读不了时不发布
            self.assertEqual(hb_guard.main(["--published", new, "--candidate", write("bad.json.gz", raw[:40])]), 1)


class TestHeroesPageScript(unittest.TestCase):
    def setUp(self):
        self.js = (ROOT / "static" / "heroes.js").read_text(encoding="utf-8")

    def test_highlight_follows_the_built_path(self):
        self.assertIn("s.path", self.js)
        self.assertTrue("最多人真实走过的加点路线，跟到少于 20 人为止" in self.js, "图例要说明金框是真实路线")
        self.assertFalse("p.top[0].k" in self.js, "没有路径时不能退回到每列第一名")

    def test_no_hard_coded_patch_or_wrong_rank_names(self):
        self.assertNotIn("7.42 刚更新", self.js)
        self.assertIn("超凡入圣", self.js)
        self.assertIn("万古流芳", self.js)

    def test_invoker_header_and_attribute_row(self):
        self.assertTrue("level_labels === false" in self.js and "第 ${p.i} 点" in self.js, "卡尔只写第几点")
        self.assertTrue('"__attr__"' in self.js and "属性加成" in self.js, "属性加成单独一行，不算天赋")

    def test_items_come_before_neutral_items(self):
        self.assertLess(self.js.index("<h2>终局出装</h2>"), self.js.index("<h2>中立物品</h2>"))


if __name__ == "__main__":
    unittest.main()
