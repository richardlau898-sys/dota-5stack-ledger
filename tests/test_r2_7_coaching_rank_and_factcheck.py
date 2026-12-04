import json
import os
import random
import re
import statistics
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import ai_coach_engine
from tests.helpers import build_all_sample_reports, load_all_raw_matches

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_item_costs() -> dict:
    p = os.path.join(REPO_ROOT, ".cache", "items_constants.json")
    with open(p, encoding="utf-8") as f:
        raw = json.load(f)
    return {k: int((v or {}).get("cost") or 0) for k, v in raw.items() if isinstance(v, dict)}


def _extract_raw_player_and_team_event_seconds(raw_match: dict, item_costs: dict):
    """直接从原始比赛 JSON 独立提取每位选手自身事件及团队层面事件的真实时间点（秒）。"""
    tfs = raw_match.get("teamfights") or []
    by_slot = {}
    players = raw_match.get("players") or []
    for idx, rp in enumerate(players):
        slot = int(rp.get("player_slot") if rp.get("player_slot") is not None else idx)
        ev = set()
        for k in (rp.get("kills_log") or []):
            t = k.get("time")
            if isinstance(t, (int, float)) and not isinstance(t, bool) and t >= 0:
                ev.add(int(t))
        for d in (rp.get("deaths_log") or []):
            t = d.get("time")
            if isinstance(t, (int, float)) and not isinstance(t, bool) and t >= 0:
                ev.add(int(t))
        for bb in (rp.get("buyback_log") or []):
            t = bb.get("time")
            if isinstance(t, (int, float)) and not isinstance(t, bool) and t >= 0:
                ev.add(int(t))
        for pu in (rp.get("purchase_log") or []):
            t = pu.get("time")
            cost = item_costs.get(str(pu.get("key") or ""), 0)
            if cost >= 1000 and isinstance(t, (int, float)) and not isinstance(t, bool) and t >= 0:
                ev.add(int(t))
        for tf in tfs:
            tf_pls = tf.get("players") or []
            if idx < len(tf_pls):
                tp = tf_pls[idx]
                if (tp.get("damage") or 0) > 0 or (tp.get("deaths") or 0) > 0 or (tp.get("healing") or 0) > 0:
                    if isinstance(tf.get("start"), (int, float)) and tf["start"] >= 0:
                        ev.add(int(tf["start"]))
                    if isinstance(tf.get("end"), (int, float)) and tf["end"] >= 0:
                        ev.add(int(tf["end"]))
        by_slot[slot] = ev

    team_ev = set()
    for tf in tfs:
        if isinstance(tf.get("start"), (int, float)) and tf["start"] >= 0:
            team_ev.add(int(tf["start"]))
        if isinstance(tf.get("end"), (int, float)) and tf["end"] >= 0:
            team_ev.add(int(tf["end"]))
    for obj in (raw_match.get("objectives") or []):
        if obj.get("type") in ("CHAT_MESSAGE_ROSHAN_KILL", "building_kill"):
            t = obj.get("time")
            if isinstance(t, (int, float)) and not isinstance(t, bool) and t >= 0:
                team_ev.add(int(t))
    return by_slot, team_ev


class TestR27CoachingRankAndFactcheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw_matches = load_all_raw_matches()
        all_reps = build_all_sample_reports()
        cls.parsed_reports = [r for r in all_reps.values() if r.get("is_parsed")]
        cls.sample_report = cls.parsed_reports[1]
        cls.item_costs = _load_item_costs()

    def test_1_uniform_per_player_fabricated_timestamps_and_real_event_retention(self):
        """
        T3-5 验收：
        1. 从整场比赛 [0, dur_sec] 均匀抽样（不排除任何区间），每名玩家 200 个时间点，删除率中位数 >= 75%。
        2. 每名玩家真实事件（击杀、阵亡、买活、>=1000金购买、参与过的团战起止）及团队事件（团战起止、肉山、塔）
           偏移 ±5 秒以内的误删率 <= 1%。
        3. 队友的时间点不得用来放行另一名玩家的个人句子。
        """
        rng = random.Random(20261205)
        all_player_del_rates = []
        total_real_checked = 0
        total_real_false_deleted = 0

        for rep in self.parsed_reports:
            mid = int(rep["match_id"])
            raw_m = self.raw_matches[mid]
            dur_sec = int(raw_m.get("duration") or rep.get("duration_sec") or 0)
            self.assertGreater(dur_sec, 600)

            focus_side = "radiant" if (rep.get("focus_side") or "dire") in ("radiant", "天辉") else "dire"
            own_team = rep.get("radiant_pos_1_to_5") if focus_side == "radiant" else rep.get("dire_pos_1_to_5")
            self.assertEqual(len(own_team), 5)

            raw_by_slot, raw_team_ev = _extract_raw_player_and_team_event_seconds(raw_m, self.item_costs)

            # 1) 均匀抽样：每名玩家从 [0, dur_sec] 均匀抽取 200 个时间点（不排除任何区间）
            report_copy = json.loads(json.dumps(rep))
            players_payload = []
            for p in own_team:
                fab_200 = [rng.randint(0, dur_sec) for _ in range(200)]
                players_payload.append({
                    "slot": p["player_slot"],
                    "pos": int(p["pos"]),
                    "hero": p["hero_short_zh"],
                    "grok_score": 80 - int(p["pos"]),
                    "grok_share_pct": 20.0,
                    "headline": f"{p['pos']}号位摘要",
                    "deep_verdict": "个人复盘稳定。",
                    "bad": [f"随机测试时间 {t // 60:02d}:{t % 60:02d} 出现失误" for t in fab_200],
                })

            structured_fab = {
                "title": "本局复盘总结",
                "summary": "整体节奏复盘。",
                "verdict": "整体职责复盘。",
                "team_practice": "保持沟通。",
                "stage_reviews": {
                    "early_lanes": "前期正常对线。",
                    "mid_tempo": "中期抱团推进。",
                    "late_and_roshan": "后期控盾。",
                    "overall_verdict": "全局总结。",
                },
                "mvp": {"slot": own_team[0]["player_slot"], "reason": "发挥稳定"},
                "players": players_payload,
            }
            ai_coach_engine.fact_check_coaching_output(structured_fab, report_copy)
            for gp in structured_fab["players"]:
                deleted = 200 - len(gp.get("bad") or [])
                all_player_del_rates.append(deleted / 200.0)

            # 2) 真实事件偏移 ±5s 保留率验证（个人 + 团队）
            report_copy_real = json.loads(json.dumps(rep))
            real_players_payload = []
            expected_per_player = []
            for p in own_team:
                pslot = int(p["player_slot"])
                ev_list = sorted(raw_by_slot.get(pslot) or [])
                sents = []
                for idx_e, sec in enumerate(ev_list):
                    delta = [-5, -3, 0, 3, 5][idx_e % 5]
                    shifted = max(0, min(dur_sec, sec + delta))
                    sents.append(f"在 {shifted // 60:02d}:{shifted % 60:02d} 发生真实个人事件")
                expected_per_player.append(len(sents))
                real_players_payload.append({
                    "slot": pslot,
                    "pos": int(p["pos"]),
                    "hero": p["hero_short_zh"],
                    "grok_score": 80 - int(p["pos"]),
                    "grok_share_pct": 20.0,
                    "headline": f"{p['pos']}号位摘要",
                    "deep_verdict": "个人复盘稳定。",
                    "good": sents,
                })

            team_sents = []
            for idx_t, sec in enumerate(sorted(raw_team_ev)):
                delta = [-5, -2, 0, 2, 5][idx_t % 5]
                shifted = max(0, min(dur_sec, sec + delta))
                team_sents.append(f"在 {shifted // 60:02d}:{shifted % 60:02d} 发生真实团队节点")

            structured_real = {
                "title": "本局复盘总结",
                "summary": "。".join(team_sents) + ("。" if team_sents else "团队复盘。"),
                "verdict": "整体职责复盘。",
                "team_practice": "保持沟通。",
                "stage_reviews": {
                    "early_lanes": "前期正常对线。",
                    "mid_tempo": "中期抱团推进。",
                    "late_and_roshan": "后期控盾。",
                    "overall_verdict": "全局总结。",
                },
                "mvp": {"slot": own_team[0]["player_slot"], "reason": "发挥稳定"},
                "players": real_players_payload,
            }
            audit_real = ai_coach_engine.fact_check_coaching_output(structured_real, report_copy_real)
            for exp_n, gp in zip(expected_per_player, structured_real["players"]):
                kept_n = len(gp.get("good") or [])
                total_real_checked += exp_n
                total_real_false_deleted += (exp_n - kept_n)
            team_removed = sum(
                1 for r_item in (audit_real.get("removed_sentences") or [])
                if r_item.get("field") == "summary"
            )
            total_real_checked += len(team_sents)
            total_real_false_deleted += team_removed

        self.assertGreaterEqual(len(all_player_del_rates), 100)
        med_del = statistics.median(all_player_del_rates)
        false_del_rate = total_real_false_deleted / max(1, total_real_checked)
        self.assertGreaterEqual(
            med_del,
            0.75,
            f"均匀抽样每名玩家 200 个时间点的删除率中位数 {med_del*100:.1f}% < 75.0% (min={min(all_player_del_rates)*100:.1f}%)",
        )
        self.assertLessEqual(
            false_del_rate,
            0.01,
            f"真实事件 ±5s 误删率 {false_del_rate*100:.2f}% ({total_real_false_deleted}/{total_real_checked}) > 1.0%",
        )

    def test_1b_cross_player_and_cheap_item_timestamps_not_leaked(self):
        """队友的时间点、未参与的团战起止、以及 <1000 金购买不得放行另一名玩家的个人句子。"""
        checked_cross = 0
        for rep in self.parsed_reports:
            mid = int(rep["match_id"])
            raw_m = self.raw_matches[mid]
            focus_side = "radiant" if (rep.get("focus_side") or "dire") in ("radiant", "天辉") else "dire"
            own_team = rep.get("radiant_pos_1_to_5") if focus_side == "radiant" else rep.get("dire_pos_1_to_5")
            raw_by_slot, _ = _extract_raw_player_and_team_event_seconds(raw_m, self.item_costs)
            for pa in own_team:
                sa = int(pa["player_slot"])
                band_a = {t + d for t in (raw_by_slot.get(sa) or []) for d in range(-5, 6)}
                for pb in own_team:
                    sb = int(pb["player_slot"])
                    if sb == sa:
                        continue
                    only_b = [t for t in sorted(raw_by_slot.get(sb) or []) if t not in band_a]
                    if only_b:
                        t_only_b = only_b[0]
                        s_iso = {
                            "title": "跨人隔离测试",
                            "summary": "团队复盘。",
                            "verdict": "职责复盘。",
                            "team_practice": "沟通。",
                            "stage_reviews": {},
                            "mvp": {"slot": sa, "reason": "稳定"},
                            "players": [
                                {
                                    "slot": sa,
                                    "pos": int(pa["pos"]),
                                    "hero": pa["hero_short_zh"],
                                    "bad": [f"误把队友在 {t_only_b // 60:02d}:{t_only_b % 60:02d} 的事件写到自己头上"],
                                }
                            ],
                        }
                        ai_coach_engine.fact_check_coaching_output(s_iso, json.loads(json.dumps(rep)))
                        self.assertEqual(
                            s_iso["players"][0]["bad"],
                            [],
                            f"玩家 {sa} 的个人句不应被队友 {sb} 在 {t_only_b}s 的事件放行",
                        )
                        checked_cross += 1
                        break
                if checked_cross >= 3:
                    break
            if checked_cross >= 3:
                break
        self.assertGreaterEqual(checked_cross, 3)

    def test_2_mvp_slot_and_reason_mismatch_rejected_and_retried(self):
        """
        MVP 编号和理由不一致（或与最高分不一致）时整条判词判为无效并重试，绝不强行改 mvp.slot 留着错误理由。
        """
        report = json.loads(json.dumps(self.sample_report))
        report["match_id"] = 9999992701
        focus_side = "radiant" if (report.get("focus_side") or "radiant") in ("radiant", "天辉") else "dire"
        own_team = report.get("radiant_pos_1_to_5") if focus_side == "radiant" else report.get("dire_pos_1_to_5")
        p1 = next(p for p in own_team if int(p["pos"]) == 1)
        p2 = next(p for p in own_team if int(p["pos"]) == 2)

        global_calls = {"count": 0}

        def fake_urlopen_retry_succeeds(req, timeout=36):
            body = json.loads(req.data.decode("utf-8"))
            user_msg = body["messages"][1]["content"]
            mock_resp = MagicMock()
            mock_resp.__enter__.return_value = mock_resp

            if "并发分片 Pos " not in user_msg:
                global_calls["count"] += 1
                if global_calls["count"] == 1:
                    # Attempt 1: mvp.slot points to p1 (score 92), while mvp.reason praises p2's hero!
                    mvp_payload = {
                        "slot": p1["player_slot"],
                        "runner_up_slot": p2["player_slot"],
                        "confidence": "高",
                        "reason": f"2号位{p2['hero_short_zh']}全场带节奏表现最佳",
                        "comparison": "输出领先",
                        "evidence": ["参战第一"],
                    }
                else:
                    # Attempt 2: consistent mvp.slot and mvp.reason
                    mvp_payload = {
                        "slot": p1["player_slot"],
                        "runner_up_slot": p2["player_slot"],
                        "confidence": "高",
                        "reason": f"1号位{p1['hero_short_zh']}全场经济转化与输出最高",
                        "comparison": "输出领先",
                        "evidence": ["参战第一"],
                    }
                resp_obj = {
                    "title": "全局标题",
                    "summary": "全局摘要。",
                    "verdict": "全局判词。",
                    "team_practice": "全局建议。",
                    "stage_reviews": {
                        "early_lanes": "前期对线。",
                        "mid_tempo": "中期节奏。",
                        "late_and_roshan": "后期控盾。",
                        "overall_verdict": "整体总结。",
                    },
                    "mvp": mvp_payload,
                    "player_rankings": [
                        {
                            "slot": p["player_slot"],
                            "pos": int(p["pos"]),
                            "hero": p["hero_short_zh"],
                            "lane": "上路",
                            "grok_score": 92 if int(p["pos"]) == 1 else 75,
                            "grok_share_pct": 20.0,
                        }
                        for p in own_team
                    ],
                    "windows": [],
                }
            else:
                m = re.search(r"并发分片 Pos (\d)", user_msg)
                pos_i = int(m.group(1))
                p_orig = next(p for p in own_team if int(p["pos"]) == pos_i)
                resp_obj = {
                    "players": [
                        {
                            "slot": p_orig["player_slot"],
                            "pos": pos_i,
                            "hero": p_orig["hero_short_zh"],
                            "grok_score": 92 if pos_i == 1 else 75,
                            "grok_share_pct": 20.0,
                            "headline": f"{pos_i}号位表现",
                            "deep_verdict": "综合复盘内容。",
                            "good": ["亮点"],
                            "bad": ["不足"],
                            "practice": "建议",
                        }
                    ]
                }

            mock_resp.read.return_value = json.dumps(
                {"choices": [{"message": {"content": json.dumps(resp_obj, ensure_ascii=False)}}]}
            ).encode("utf-8")
            return mock_resp

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(
                ai_coach_engine,
                "load_env_llm_config",
                return_value={
                    "provider": "xai",
                    "api_key": "test-key",
                    "model_name": "grok-4.20-0309-non-reasoning",
                    "base_url": "https://api.x.ai/v1",
                },
            ), patch.dict(ai_coach_engine.__dict__, {"REPORTS_DIR": tmpdir}), patch(
                "urllib.request.urlopen", side_effect=fake_urlopen_retry_succeeds
            ):
                res = ai_coach_engine.call_llm_coach_review(report)

        self.assertEqual(global_calls["count"], 2, "Expected global call to retry when mvp.slot and mvp.reason disagreed")
        self.assertTrue(res.get("ok"), f"Expected retry to succeed, got {res}")
        self.assertEqual(res["structured"]["mvp"]["slot"], p1["player_slot"])
        self.assertIn(p1["hero_short_zh"], res["structured"]["mvp"]["reason"])

        # Subcase B: mvp.slot is not highest grok_score on BOTH attempts -> must fail, NEVER silently overwrite mvp.slot!
        def fake_urlopen_always_bad_mvp_score(req, timeout=36):
            mock_resp = MagicMock()
            mock_resp.__enter__.return_value = mock_resp
            resp_obj = {
                "title": "全局标题",
                "summary": "全局摘要。",
                "verdict": "全局判词。",
                "team_practice": "全局建议。",
                "stage_reviews": {
                    "early_lanes": "前期对线。",
                    "mid_tempo": "中期节奏。",
                    "late_and_roshan": "后期控盾。",
                    "overall_verdict": "整体总结。",
                },
                "mvp": {
                    "slot": p2["player_slot"],
                    "reason": f"2号位{p2['hero_short_zh']}拿MVP",
                },
                "player_rankings": [
                    {
                        "slot": p["player_slot"],
                        "pos": int(p["pos"]),
                        "hero": p["hero_short_zh"],
                        "lane": "上路",
                        "grok_score": 95 if int(p["pos"]) == 1 else 70,
                        "grok_share_pct": 20.0,
                    }
                    for p in own_team
                ],
                "windows": [],
            }
            mock_resp.read.return_value = json.dumps(
                {"choices": [{"message": {"content": json.dumps(resp_obj, ensure_ascii=False)}}]}
            ).encode("utf-8")
            return mock_resp

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(
                ai_coach_engine,
                "load_env_llm_config",
                return_value={
                    "provider": "xai",
                    "api_key": "test-key",
                    "model_name": "grok-4.20-0309-non-reasoning",
                    "base_url": "https://api.x.ai/v1",
                },
            ), patch.dict(ai_coach_engine.__dict__, {"REPORTS_DIR": tmpdir}), patch(
                "urllib.request.urlopen", side_effect=fake_urlopen_always_bad_mvp_score
            ):
                res_bad = ai_coach_engine.call_llm_coach_review(report)
        self.assertFalse(res_bad.get("ok"), "Expected failure when mvp.slot disagrees with top grok_score across retries")

    def test_3_global_ranking_fewer_than_5_entries_fails(self):
        """全局排名不足 5 条时必须算失败，不得悄悄跳过退回分片分数。"""
        incomplete_global = {
            "title": "标题",
            "summary": "摘要",
            "verdict": "判词",
            "team_practice": "建议",
            "stage_reviews": {
                "early_lanes": "前期",
                "mid_tempo": "中期",
                "late_and_roshan": "后期",
                "overall_verdict": "总评",
            },
            "mvp": {"slot": 0, "reason": "原因"},
            "player_rankings": [
                {"slot": 0, "pos": 1, "hero": "主宰", "grok_score": 88, "grok_share_pct": 35.0},
                {"slot": 1, "pos": 2, "hero": "帕克", "grok_score": 76, "grok_share_pct": 25.0},
                {"slot": 2, "pos": 3, "hero": "斧王", "grok_score": 72, "grok_share_pct": 20.0},
            ],
        }
        ok, err = ai_coach_engine.validate_coaching_schema(incomplete_global, partial_mode="global")
        self.assertFalse(ok, f"Expected partial_mode='global' with only 3 rankings to fail, got ok={ok}, err={err}")

        empty_global = dict(incomplete_global, player_rankings=[])
        ok2, err2 = ai_coach_engine.validate_coaching_schema(empty_global, partial_mode="global")
        self.assertFalse(ok2, f"Expected partial_mode='global' with 0 rankings to fail, got ok={ok2}, err={err2}")

    def test_4_frontend_uses_backend_share_pct_directly_without_renormalizing(self):
        """前端直接用后端的占比，不重新归一化，也没有 ?? 20 兜底。"""
        report = json.loads(json.dumps(self.sample_report))
        focus_side = "radiant" if (report.get("focus_side") or "radiant") in ("radiant", "天辉") else "dire"
        own_list = report["radiant_pos_1_to_5"] if focus_side == "radiant" else report["dire_pos_1_to_5"]
        expected_contrib = [31.4, 22.0, 18.5, 14.1, None]
        expected_blame = [38.2, 24.5, 15.0, 12.3, None]
        for idx, p in enumerate(own_list[:5]):
            p["contrib_share_pct"] = expected_contrib[idx]
            p["blame_share_pct"] = expected_blame[idx]
        report["grok_coaching"] = None

        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("static/app.js", "utf8");
const rep = JSON.parse(fs.readFileSync(process.env.REP_PATH, "utf8"));
const elStub = () => ({
  style: {}, classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
  addEventListener(){}, removeEventListener(){}, setAttribute(){}, getAttribute(){ return null; },
  querySelector(){ return null; }, querySelectorAll(){ return []; }, innerHTML: "", textContent: ""
});
const ctx = {
  window: { location: { search: "", pathname: "/", origin: "http://localhost" }, addEventListener(){}, matchMedia(){ return { matches: false, addEventListener(){} }; } },
  document: { getElementById(){ return elStub(); }, querySelector(){ return null; }, querySelectorAll(){ return []; }, createElement(){ return elStub(); }, addEventListener(){}, body: elStub(), documentElement: elStub() },
  localStorage: { getItem(){ return null; }, setItem(){}, removeItem(){} },
  sessionStorage: { getItem(){ return null; }, setItem(){} },
  navigator: { clipboard: {} },
  URLSearchParams, URL, console, Math, Number, String, Boolean, Array, Object, Map, Set, Date, JSON, RegExp, parseInt, parseFloat, isNaN, isFinite, encodeURIComponent, decodeURIComponent,
  fetch: async () => ({ ok: true, json: async () => ({}) }),
  setTimeout: () => 0, clearTimeout(){}, setInterval: () => 0, clearInterval(){}, requestAnimationFrame: () => 0
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);
const rk = ctx.getCanonicalSideRanking(rep, process.env.SIDE);
const out = {
  contrib: Array.from(rk.contribMap.entries()),
  blame: Array.from(rk.blameMap.entries()),
};
process.stdout.write(JSON.stringify(out));
"""
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump(report, tf, ensure_ascii=False)
            rep_path = tf.name
        try:
            proc = subprocess.run(
                ["node", "-e", node_script],
                cwd=REPO_ROOT,
                env={**os.environ, "REP_PATH": rep_path, "SIDE": focus_side},
                capture_output=True,
                text=True,
                check=True,
            )
            parsed = json.loads(proc.stdout)
            contrib_by_slot = dict(parsed["contrib"])
            blame_by_slot = dict(parsed["blame"])
            for idx, p in enumerate(own_list[:5]):
                slot = int(p["player_slot"])
                self.assertEqual(contrib_by_slot[slot], expected_contrib[idx])
                self.assertEqual(blame_by_slot[slot], expected_blame[idx])
        finally:
            if os.path.exists(rep_path):
                os.remove(rep_path)


if __name__ == "__main__":
    unittest.main()
