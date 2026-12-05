# -*- coding: utf-8 -*-
"""
T5-1 · 没有 .cache 常量文件时，英雄表仍要有图片地址和英文名。

线上用 Vercel CLI 部署，`.cache/` 在 Vercel 默认不上传的列表里，所以函数里从来没有
`.cache/heroes_constants.json`。不带口令的访客不能联网拉 OpenDota，`get_hero_constants_map`
只能走本地兜底，原来兜底的 slug、img、icon 全是空字符串：/api/heroes 返回的 127 个英雄都没有图片，
赛前作战室的英雄选择区全是破图。带口令时联网失败也会走同一个兜底。
另外英雄表从来不带 en_name，赛前作战室按英文名搜英雄搜不到，英雄按钮的提示写成「敌法师 ()」。
"""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dota_analyst
import dota_constants_zh
import server
from dota_constants_zh import HEROES_ZH

# 用 getattr：main 上还没有这张表时，各用例照样跑完并报出具体哪里不对。
HERO_NPC_EN = getattr(dota_constants_zh, "HERO_NPC_EN", {})

REPO_ROOT = Path(__file__).resolve().parent.parent
IMG_PREFIX = f"{dota_analyst.VALVE_CDN}/apps/dota2/images/dota_react/heroes/"


def _no_network(*args, **kwargs):
    raise RuntimeError("测试里不允许联网")


def _invoke_get(path_str: str):
    status_holder = {"code": 200}
    handler = server.DotaAnalystHandler.__new__(server.DotaAnalystHandler)
    handler.path = path_str
    handler.headers = {}
    handler.wfile = io.BytesIO()
    handler.send_response = lambda code: status_holder.__setitem__("code", int(code))
    handler.send_header = lambda k, v: None
    handler.end_headers = lambda: None
    handler.address_string = lambda: "127.0.0.1"
    handler.do_GET()
    return status_holder["code"], json.loads(handler.wfile.getvalue().decode("utf-8"))


class TestT51HeroMapWithoutCache(unittest.TestCase):
    def _assert_offline_hero(self, hid, h):
        slug = h["slug"]
        self.assertTrue(slug, f"英雄 {hid} 没有 slug")
        self.assertEqual(h["npc"], f"npc_dota_hero_{slug}")
        self.assertEqual(h["img"], f"{IMG_PREFIX}{slug}.png")
        self.assertEqual(h["icon"], f"{IMG_PREFIX}icons/{slug}.png")
        self.assertTrue(h["en_name"], f"英雄 {hid} 没有英文名")

    def _run_without_cache(self, allow_network):
        with tempfile.TemporaryDirectory() as empty_cache, tempfile.TemporaryDirectory() as empty_tmp, \
             patch.object(dota_analyst, "CACHE_DIR", Path(empty_cache)), \
             patch.object(dota_analyst, "TMP_CACHE_DIR", Path(empty_tmp)), \
             patch.object(dota_analyst, "api_get", _no_network):
            return dota_analyst.get_hero_constants_map(allow_network=allow_network)

    def test_1_no_cache_no_network_still_has_images_and_english_names(self):
        by_id, npc_to_id = self._run_without_cache(allow_network=False)
        self.assertEqual(set(by_id), set(HEROES_ZH))
        for hid, h in by_id.items():
            self._assert_offline_hero(hid, h)
        self.assertEqual(by_id[1]["slug"], "antimage")
        self.assertEqual(by_id[1]["en_name"], "Anti-Mage")
        self.assertEqual(by_id[11]["slug"], "nevermore")
        self.assertEqual(by_id[11]["en_name"], "Shadow Fiend")
        # 兜底也要能按 npc 名反查英雄编号（分析时用 npc 名对英雄）。
        self.assertEqual(npc_to_id.get("npc_dota_hero_antimage"), 1)

    def test_2_network_failure_falls_back_to_the_same_table(self):
        by_id, _ = self._run_without_cache(allow_network=True)
        self.assertEqual(set(by_id), set(HEROES_ZH))
        for hid, h in by_id.items():
            self._assert_offline_hero(hid, h)

    def test_3_committed_cache_path_adds_en_name_and_keeps_images(self):
        cache = json.loads((REPO_ROOT / ".cache" / "heroes_constants.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as empty_tmp, \
             patch.object(dota_analyst, "CACHE_DIR", REPO_ROOT / ".cache"), \
             patch.object(dota_analyst, "TMP_CACHE_DIR", Path(empty_tmp)), \
             patch.object(dota_analyst, "api_get", _no_network):
            by_id, _ = dota_analyst.get_hero_constants_map(allow_network=False)
        for val in cache.values():
            h = by_id[int(val["id"])]
            self.assertEqual(h["en_name"], val["localized_name"])
            self.assertEqual(h["img"], dota_analyst.VALVE_CDN + val["img"].split("?")[0])

    def test_4_offline_table_matches_committed_cache(self):
        # 新英雄上线后刷新了 .cache 却没补 HERO_NPC_EN，这里会失败。
        self.assertEqual(set(HERO_NPC_EN), set(HEROES_ZH))
        cache = json.loads((REPO_ROOT / ".cache" / "heroes_constants.json").read_text(encoding="utf-8"))
        self.assertEqual(len(cache), len(HERO_NPC_EN))
        for val in cache.values():
            self.assertEqual(HERO_NPC_EN[int(val["id"])], (val["name"], val["localized_name"]))

    def test_5_api_heroes_without_cache_returns_images(self):
        with tempfile.TemporaryDirectory() as empty_cache, tempfile.TemporaryDirectory() as empty_tmp, \
             patch.object(dota_analyst, "CACHE_DIR", Path(empty_cache)), \
             patch.object(dota_analyst, "TMP_CACHE_DIR", Path(empty_tmp)), \
             patch.object(dota_analyst, "api_get", _no_network), \
             patch.object(server, "api_get", _no_network):
            code, data = _invoke_get("/api/heroes")
        self.assertEqual(code, 200)
        heroes = data["heroes"]
        self.assertEqual(len(heroes), len(HEROES_ZH))
        self.assertEqual([h for h in heroes if not h.get("img")], [])
        self.assertEqual([h["id"] for h in heroes if not h.get("en_name")], [])


if __name__ == "__main__":
    unittest.main()
