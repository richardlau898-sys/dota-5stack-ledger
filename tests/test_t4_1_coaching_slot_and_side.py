# -*- coding: utf-8 -*-
"""
T4-1 · AI 判词按 slot 对人、判词文件校验阵营 回归测试：
1. 引擎：9061423694 重新生成报告时，引擎把赏金猎人排在 4 号位，判词文件里 4 号位是米拉娜。
   每名玩家必须拿到自己 slot 那一条判词的分数和占比，本方贡献占比合计不超过 100%。
2. 总账：同一场比赛的判词摘录（grok_quotes）必须按 slot 对到本人，不能按位置串到别人头上。
3. 前端 findGrokPlayerEntry 先按 slot 找，找不到才按位置/英雄找。
4. 读取判词文件时检查阵营：文件里的 side（旧文件没有 side 时按 slot 判断）和本方不一致就不用。
5. 服务端 _hydrate_grok_from_caches 同样不用对方阵营的判词文件。
"""
import copy
import json
import os
import subprocess
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

import dota_analyst
import draft_and_phase_coach
import server

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = REPO_ROOT / "reports"


def _forbid_network(*args, **kwargs):
    raise AssertionError(f"Offline test attempted network call: {args} {kwargs}")


def _load_raw(mid: int) -> dict:
    return json.loads((REPORTS_DIR / f"raw_{mid}.json").read_text(encoding="utf-8"))


def _load_coaching(name: str) -> dict:
    return json.loads((REPORTS_DIR / name).read_text(encoding="utf-8"))


def _build_report_with_real_coaching(mid: int) -> dict:
    roster = dota_analyst.load_roster()
    with patch.object(urllib.request, "urlopen", side_effect=_forbid_network):
        return dota_analyst.analyze_match_data(
            copy.deepcopy(_load_raw(mid)), roster, focus_account_id=roster.get("main_account_id")
        )


class TestT41CoachingSlotAndSide(unittest.TestCase):
    MID = 9061423694

    @classmethod
    def setUpClass(cls):
        cls.coaching = _load_coaching(f"coaching-{cls.MID}-radiant.json")
        cls.entry_by_slot = {int(gp["slot"]): gp for gp in cls.coaching["players"]}
        cls.report = _build_report_with_real_coaching(cls.MID)

    def test_1_engine_uses_each_players_own_slot_entry(self):
        rep = self.report
        self.assertEqual(rep["user_team_side"], "radiant")
        self.assertTrue(rep["radiant_win"])
        own = rep["radiant_pos_1_to_5"]
        # 前提：引擎位置和判词文件位置确实不一致（否则测不到这个 bug）
        mismatched = [
            p for p in own
            if int(self.entry_by_slot[int(p["player_slot"])]["pos"]) != int(p["pos"])
        ]
        self.assertTrue(mismatched, "样本里引擎位置与判词位置应至少有一处不同")
        for p in own:
            gp = self.entry_by_slot[int(p["player_slot"])]
            self.assertEqual(
                p["contrib_share_pct"],
                round(float(gp["grok_share_pct"]), 1),
                f"slot {p['player_slot']} {p['hero_short_zh']}(引擎 {p['pos']} 号位) 应拿自己那条判词的占比 "
                f"{gp['grok_share_pct']}（判词 {gp['pos']} 号位 {gp['hero']}），实际 {p['contrib_share_pct']}",
            )
            self.assertEqual(p["score_100"], int(round(float(gp["grok_score"]))))
        total = round(sum(float(p["contrib_share_pct"]) for p in own), 1)
        self.assertLessEqual(total, 100.05, f"本方贡献占比合计 {total}% 超过 100%")

    def test_2_ledger_quotes_follow_slot_not_pos(self):
        roster = dota_analyst.load_roster()
        with tempfile.TemporaryDirectory(dir=os.environ.get("DOTA_TMP_DIR") or None) as tmp:
            Path(tmp, f"match_{self.MID}.json").write_text(
                json.dumps(self.report, ensure_ascii=False), encoding="utf-8"
            )
            with patch.object(urllib.request, "urlopen", side_effect=_forbid_network):
                ledger = draft_and_phase_coach.build_squad_history_ledger(tmp, roster, [])
        own_by_name = {p["personaname"]: p for p in self.report["radiant_pos_1_to_5"]}
        checked = 0
        for m in ledger["squad_members_rank"]:
            for q in (m.get("habit_diagnosis") or {}).get("grok_quotes") or []:
                if int(q["match_id"]) != self.MID:
                    continue
                p = own_by_name.get(m["personaname"])
                self.assertIsNotNone(p, m["personaname"])
                gp = self.entry_by_slot[int(p["player_slot"])]
                self.assertEqual(
                    q["headline"],
                    gp["headline"],
                    f"{m['personaname']}（{p['hero_short_zh']}）拿到的判词不是自己的：{q['headline'][:30]}",
                )
                self.assertEqual(q["score"], int(round(float(gp["grok_score"]))))
                checked += 1
        self.assertGreaterEqual(checked, 4, "应至少核对 4 名本方队员的判词摘录")

    def test_3_frontend_find_grok_entry_prefers_slot(self):
        js = (REPO_ROOT / "static" / "app.js").read_text(encoding="utf-8")
        start = js.index("function findGrokPlayerEntry(")
        end = js.index("\n}\n", start) + 3
        fn_src = js[start:end]
        own = self.report["radiant_pos_1_to_5"]
        payload = {
            "report": {"grok_coaching": self.coaching},
            "players": [
                {
                    "player_slot": p["player_slot"],
                    "pos": p["pos"],
                    "side": p["side"],
                    "hero_short_zh": p["hero_short_zh"],
                }
                for p in own
            ],
        }
        script = (
            "const state = {};\n"
            + fn_src
            + "\nconst data = JSON.parse(process.argv[1]);\n"
            + "const out = data.players.map((p) => { const g = findGrokPlayerEntry(p, data.report); "
            + "return [p.player_slot, g ? g.slot : null]; });\n"
            + "process.stdout.write(JSON.stringify(out));\n"
        )
        proc = subprocess.run(
            ["node", "-e", script, json.dumps(payload, ensure_ascii=False)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        pairs = json.loads(proc.stdout)
        for slot, found_slot in pairs:
            self.assertEqual(found_slot, slot, f"前端给 slot {slot} 找到的是 slot {found_slot} 的判词")

    def test_4_load_cached_coaching_rejects_other_side(self):
        # coaching-9061341080-dire.json 文件名是 dire，内容 side=radiant
        self.assertEqual(_load_coaching("coaching-9061341080-dire.json").get("side"), "radiant")
        self.assertFalse((REPORTS_DIR / "coaching-9046276667-radiant.json").exists())
        self.assertIsNone(_load_coaching("coaching-9046276667-dire.json").get("side"))

        got = dota_analyst.load_cached_grok_coaching(9061341080, "dire")
        self.assertIsNone(got, f"本方是夜魇时不能用天辉的判词，实际拿到 side={(got or {}).get('side')}")

        # 旧文件没有 side 字段，按 slot（128 以上为夜魇）判断
        got_old = dota_analyst.load_cached_grok_coaching(9046276667, "radiant")
        self.assertIsNone(got_old, "旧判词文件 slot 全是夜魇，本方是天辉时不能用")

        # 阵营一致时照常读取
        ok = dota_analyst.load_cached_grok_coaching(9061341080, "radiant")
        self.assertIsInstance(ok, dict)
        self.assertEqual(ok.get("side"), "radiant")
        ok_old = dota_analyst.load_cached_grok_coaching(9046276667, "dire")
        self.assertIsInstance(ok_old, dict)

    def test_5_server_hydrate_rejects_other_side(self):
        rep = {"match_id": 9061341080, "focus_side": "dire"}
        out = server._hydrate_grok_from_caches(rep, 9061341080, allow_cloud=False)
        gc = out.get("grok_coaching")
        self.assertIsNone(gc, f"本方是夜魇时不能挂天辉的判词，实际 side={(gc or {}).get('side')}")

        rep_ok = {"match_id": 9061341080, "focus_side": "radiant"}
        out_ok = server._hydrate_grok_from_caches(rep_ok, 9061341080, allow_cloud=False)
        self.assertEqual((out_ok.get("grok_coaching") or {}).get("side"), "radiant")


if __name__ == "__main__":
    unittest.main()
