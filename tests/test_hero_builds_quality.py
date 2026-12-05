# -*- coding: utf-8 -*-
"""英雄攻略页数据质量：加点等级、天赋重复计数、子技能、主流加点路径、补丁日志、参考数据下载与发布保护。

用 tests/fixtures/hero_builds/ 里的离线样本，外加按线上数据形状构造的小例子。全部离线运行，
不写 /tmp/dota_reports 和 reports/。
"""
import collections
import gzip
import json
import os
import pathlib
import shutil
import tempfile
import unittest
import urllib.error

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

    def test_role_tabs_need_enough_games(self):
        for hid, h in self.heroes.items():
            all_n = h["scopes"]["all"]["n"]
            for scope, s in h["scopes"].items():
                if scope != "all":
                    self.assertGreaterEqual(s["n"], hb_build.MIN_ROLE_GAMES, (hid, scope))
                    self.assertGreaterEqual(s["n"], all_n * hb_build.MIN_ROLE_SHARE, (hid, scope))

    def test_pure_components_are_not_core_items(self):
        od_items = json.loads((FIX / "const" / "items.json").read_text(encoding="utf-8"))
        components = {c for it in od_items.values() for c in (it.get("components") or [])}
        pure = {k for k, it in od_items.items() if not it.get("components") and k in components} - hb_build.KEEP_COMPONENTS
        shown = {i["k"] for h in self.heroes.values() for s in h["scopes"].values() for i in s["items"]}
        self.assertEqual(shown & pure, set())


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


def _synthetic_cache(tmp, players, const=CONST, patch=61):
    """Matches made of (hero_id, [ability names in upgrade order], final level) players, ten to a match."""
    ids = _ability_ids(const)
    out = pathlib.Path(tmp) / "synthetic" / "matches"
    out.mkdir(parents=True)
    for mi in range(0, len(players), 10):
        ps = []
        for j, (hid, seq, level) in enumerate(players[mi:mi + 10]):
            ps.append({"player_slot": j if j < 5 else 128 + j - 5, "hero_id": hid,
                       "ability_upgrades_arr": [ids[n] for n in seq], "level": level, "net_worth": 10000 - j})
        m = {"match_id": 9000000000 + mi, "patch": patch, "start_time": 1795280707 + mi, "duration": 2400,
             "radiant_win": mi % 20 == 0, "avg_rank_tier": 75, "players": ps}
        (out / f"{m['match_id']}.json").write_text(json.dumps(m), encoding="utf-8")
    return str(out.parent)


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


class TestPointSchedule(unittest.TestCase):
    def test_abandoned_low_levels_are_filled_and_level_10_gives_two_points(self):
        by_level = {lv: collections.Counter({cnt: 60}) for lv, cnt in PUBLISHED_UPGRADES.items()}
        _, point_level = hb_build.point_schedule(by_level)
        self.assertEqual([point_level[i] for i in range(1, 12)], [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 10])
        self.assertEqual({i: point_level[i] for i in (12, 16, 17, 18, 19, 20, 23, 24)},
                         {12: 11, 16: 15, 17: 18, 18: 20, 19: 25, 20: 27, 23: 30, 24: None})

    def test_missing_low_levels_give_unknown_labels_not_guesses(self):
        # 只有 14 级以上有数据时，不知道多出来的那一点在哪一级，前面的加点标「?」。
        by_level = {lv: collections.Counter({cnt: 60}) for lv, cnt in PUBLISHED_UPGRADES.items() if lv >= 14}
        _, point_level = hb_build.point_schedule(by_level)
        self.assertEqual([point_level[i] for i in range(1, 16)], [None] * 15)
        self.assertEqual((point_level[16], point_level[17]), (15, 18))

    def test_abandons_above_the_first_full_level_are_raised(self):
        by_level = {lv: collections.Counter({cnt: 60}) for lv, cnt in PUBLISHED_UPGRADES.items()}
        by_level[8] = collections.Counter({5: 60})  # 停在 8 级的多半是挂机局
        _, point_level = hb_build.point_schedule(by_level)
        self.assertEqual([point_level[i] for i in range(1, 12)], [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 10])

    def test_levels_with_few_samples_are_ignored(self):
        by_level = {lv: collections.Counter({cnt: 60}) for lv, cnt in PUBLISHED_UPGRADES.items()}
        by_level[3] = collections.Counter({1: 2})  # 两个挂机玩家不能把 3 级改成 1 次加点
        _, point_level = hb_build.point_schedule(by_level)
        self.assertEqual(point_level[3], 3)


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
        self.assertIsNone(hb_build.parent_ability(sf, "nevermore_frenzy"))
        self.assertIsNone(hb_build.parent_ability(sf, ""))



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

    def test_items_come_before_neutral_items(self):
        self.assertLess(self.js.index("<h2>终局出装</h2>"), self.js.index("<h2>中立物品</h2>"))


if __name__ == "__main__":
    unittest.main()
