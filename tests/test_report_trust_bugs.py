# -*- coding: utf-8 -*-
"""报告页的几处「显示了错误内容」：视角被网址锁死、换比赛后残留上一场的区块、读取失败显示成「尚未复盘」、
摘要里的分阶段数据被拿掉导致叙述全是 0、开始时间空白、比分写得像时间。

前端部分在 Node 的 vm 里跑 static/app.js（同 test_p8_frontend_async_state 的做法），不连网络。
分段加载的部分用 reports/match_*.json 经 dota_analyst.extract_report_part 切出来的真实 summary / timeline / microscope。
"""
import glob
import json
import subprocess
import unittest
from pathlib import Path

import dota_analyst

REPO_ROOT = Path(__file__).resolve().parent.parent

SCRIPT = r"""
const fs = require("fs");
const vm = require("vm");

const SAMPLES = JSON.parse(fs.readFileSync(0, "utf8"));

let code = fs.readFileSync("static/app.js", "utf8");
code = code.replace(/document\.addEventListener\(\s*["']DOMContentLoaded["'][\s\S]*$/, "");
code += "\nglobalThis.state = state;\n";

const elements = {};
const listeners = {};
function getEl(id) {
  if (!elements[id]) {
    elements[id] = {
      id,
      innerHTML: "",
      textContent: "",
      value: "",
      hidden: false,
      disabled: false,
      open: false,
      style: {},
      dataset: {},
      classList: {
        _set: new Set(),
        add(...cls) { cls.forEach((c) => this._set.add(c)); },
        remove(...cls) { cls.forEach((c) => this._set.delete(c)); },
        toggle(c, force) {
          if (force === undefined) {
            if (this._set.has(c)) { this._set.delete(c); return false; }
            this._set.add(c); return true;
          }
          if (force) this._set.add(c); else this._set.delete(c);
          return Boolean(force);
        },
        contains(c) { return this._set.has(c); }
      },
      setAttribute(k, v) { this[k] = v; },
      getAttribute(k) { return this[k] || null; },
      removeAttribute(k) { delete this[k]; },
      addEventListener(ev, fn) { (listeners[id + ":" + ev] = listeners[id + ":" + ev] || []).push(fn); },
      removeEventListener() {},
      querySelector() { return null; },
      querySelectorAll() { return []; },
      scrollTo() {},
    };
  }
  return elements[id];
}

const pendingFetches = [];
function mockFetch(url, opts) {
  return new Promise((resolve, reject) => {
    pendingFetches.push({ url: String(url), opts, resolve, reject });
  });
}
function takeFetch(re) {
  const i = pendingFetches.findIndex((f) => re.test(f.url));
  return i < 0 ? null : pendingFetches.splice(i, 1)[0];
}
const addressBar = [];

const sandbox = {
  window: {
    location: { search: "", pathname: "/", href: "http://localhost/" },
    history: {
      state: null,
      pushState(s, _t, u) { this.state = s; addressBar.push(String(u)); },
      replaceState(s, _t, u) { this.state = s; addressBar.push(String(u)); },
    },
    addEventListener() {},
    removeEventListener() {},
    scrollTo() {},
  },
  document: {
    addEventListener() {},
    removeEventListener() {},
    getElementById: (id) => getEl(id),
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: (tag) => getEl("created_" + tag + "_" + Math.random()),
    body: getEl("body"),
  },
  localStorage: {
    _store: {},
    getItem(k) { return this._store[k] || null; },
    setItem(k, v) { this._store[k] = String(v); },
    removeItem(k) { delete this._store[k]; },
  },
  sessionStorage: {
    _store: {},
    getItem(k) { return this._store[k] || null; },
    setItem(k, v) { this._store[k] = String(v); },
    removeItem(k) { delete this._store[k]; },
  },
  navigator: {},
  Intl,
  Date,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Object,
  Set,
  Map,
  RegExp,
  Error,
  TypeError,
  Promise,
  JSON,
  URIError,
  URLSearchParams,
  encodeURIComponent,
  decodeURIComponent,
  parseInt,
  parseFloat,
  isNaN,
  isFinite,
  console: { log() {}, warn() {}, error() {} },
  fetch: mockFetch,
  setTimeout: (fn) => { sandbox._lastTimerFn = fn; return 1; },
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  requestAnimationFrame: (fn) => fn(),
};
sandbox.window.document = sandbox.document;
sandbox.globalThis = sandbox;

vm.createContext(sandbox);
vm.runInContext(code, sandbox);
sandbox.bindEvents();


function makeReport(matchId, extra = {}) {
  return Object.assign({
    match_id: matchId, is_parsed: false, radiant_win: true, focus_side: "dire", user_team_side: "夜魇",
    duration_str: "35:00", duration_sec: 2100, radiant_score: 30, dire_score: 20,
    grok_coaching: { title: "比赛 " + matchId }, players_all: [], squad_players: [],
  }, extra);
}
function summaryResponse(matchId, extra) {
  return { status: 200, text: async () => JSON.stringify({ ok: true, part: "summary", report: makeReport(matchId, extra) }) };
}
const resp = (obj, status = 200) => ({ status, ok: status < 400, text: async () => JSON.stringify(obj), json: async () => obj });
const rawResp = (text, status) => ({ status, ok: false, text: async () => text, json: async () => JSON.parse(text) });
async function settle() { for (let i = 0; i < 40; i++) await new Promise((r) => setImmediate(r)); }
const partStatus = (id) => getEl(id)["data-part-status"] || "ready";
const clickConfirm = () => (listeners["btn-confirm-analyze-match:click"] || [])[0]();

const TIMELINE_IDS = ["minute-scrubber-box", "adv-chart-container", "nw-chart-container", "minimap-svg-container"];
const MICRO_IDS = ["draft-combo-container", "tactical-microscope-body", "focus-fire-matrix-container",
  "team-three-stage-roadmap", "phase-active-panel", "key-windows-grid", "players-forensics-container"];
const statusMap = (ids) => Object.fromEntries(ids.map((id) => [id, partStatus(id)]));

const results = {};
function check(name, cond, detail) { results[name] = cond ? "ok" : ("FAIL " + (detail || "")); }

// 用真实样本走一遍：摘要 → 点「时间轴」标签页 → 时间轴、显微镜两部分依次到达
async function openTimelineTabWithRealParts(sample) {
  const mid = sample.match_id;
  sandbox.state.wsPostgameTab = "summary";
  const p = sandbox.loadMatchReport(mid);
  takeFetch(new RegExp(`/api/match/${mid}\\?.*part=summary`)).resolve(resp(sample.summary));
  await p;
  await settle();
  const afterSummary = { timeline: statusMap(TIMELINE_IDS), micro: statusMap(MICRO_IDS),
    damage: partStatus("damage-matrix-container"), damageHtml: getEl("damage-matrix-container").innerHTML };
  sandbox.applyPostgameSubTab("timeline", { scrollTop: false });
  const tl = takeFetch(new RegExp(`/api/match/${mid}\\?part=timeline`));
  const mic = takeFetch(new RegExp(`/api/match/${mid}\\?part=microscope`));
  if (tl) tl.resolve(resp(sample.timeline));
  await settle();
  const afterTimeline = { timeline: statusMap(TIMELINE_IDS), micro: statusMap(MICRO_IDS) };
  if (mic) mic.resolve(resp(sample.microscope));
  await settle();
  const afterBoth = { timeline: statusMap(TIMELINE_IDS), micro: statusMap(MICRO_IDS),
    damage: partStatus("damage-matrix-container"), damageHtml: getEl("damage-matrix-container").innerHTML,
    focus: partStatus("focus-fire-matrix-container"), focusHtml: getEl("focus-fire-matrix-container").innerHTML };
  return { requestedTimeline: Boolean(tl), requestedMicro: Boolean(mic), afterSummary, afterTimeline, afterBoth };
}
const allReady = (m) => Object.values(m).every((s) => s === "ready");
const allLoading = (m) => Object.values(m).every((s) => s === "loading");
const brief = (o) => JSON.stringify(o, (k, v) => (typeof v === "string" && v.length > 80 ? v.slice(0, 80) + "…" : v));

(async () => {
  const S = sandbox.state;
  S.accountId = 86080912;

  // 1) 自动视角时，地址栏和分享链接都不写 side=
  S.perspective = "auto";
  S.currentMatchId = 100;
  S.currentReport = makeReport(100);
  const share = sandbox.getPublicShareUrl(100);
  check("share_link_has_no_side_in_auto_view", !/side=/.test(share), share);

  // 2) 从网址带进来的阵营只对那一场生效，换一场回到「按我的车队」
  S.perspective = "radiant";
  S.perspectiveMatchId = 100;
  pendingFetches.length = 0;
  const p2 = sandbox.loadMatchReport(200);
  pendingFetches[0].resolve(summaryResponse(200));
  await p2;
  check("perspective_resets_on_another_match", S.perspective === "auto", "perspective=" + S.perspective);

  // 3) 时间轴、显微镜还没加载到这一场时，旧内容被盖住
  const draft = getEl("draft-combo-container");
  check("part_sections_masked_until_loaded", draft["data-part-status"] === "loading", "status=" + draft["data-part-status"]);
  // 伤害矩阵只用摘要里就有的每人 hero_damage / damage_taken / tower_damage，不该等显微镜；这一场没有选手 → 无数据
  check("damage_matrix_uses_summary_data",
    partStatus("damage-matrix-container") === "ready" && /无数据/.test(getEl("damage-matrix-container").innerHTML),
    brief({ status: partStatus("damage-matrix-container"), html: getEl("damage-matrix-container").innerHTML }));

  // 4) 「全卷同屏」两部分都要读
  pendingFetches.length = 0;
  sandbox.applyPostgameSubTab("all", { scrollTop: false });
  const urls = pendingFetches.map((f) => f.url).join(" ");
  check("all_tab_loads_timeline_and_microscope", /part=timeline/.test(urls) && /part=microscope/.test(urls), urls);
  pendingFetches.length = 0;
  S.wsPostgameTab = "summary";

  // 5) 标题里的比分不再写成「30:20」紧挨着时长
  const title = getEl("ws-location-title").textContent;
  check("score_is_not_written_like_a_clock", title.includes("天辉 30 – 20 夜魇") && !/30:20/.test(title), title);

  // 6) 普通读取失败：不说「尚未复盘」、不留着 pendingMatchId、不给复盘按钮、中文提示
  pendingFetches.length = 0;
  const p6 = sandbox.loadMatchReport(300);
  pendingFetches[0].reject(new TypeError("Failed to fetch"));
  await p6;
  const gate = getEl("gate-title").textContent;
  const toast = getEl("toast-banner").textContent;
  const pendingAfterPlainFail = S.pendingMatchId;
  const btnHiddenAfterPlainFail = getEl("btn-confirm-analyze-match").hidden;
  // 之后再点复盘按钮，也不能拿着残留的编号去复盘 #300
  pendingFetches.length = 0;
  const cp6 = clickConfirm();
  await settle();
  const strayAnalyze = pendingFetches.filter((f) => /analyze=1/.test(f.url)).map((f) => f.url);
  pendingFetches.forEach((f) => f.reject(new TypeError("Failed to fetch")));
  pendingFetches.length = 0;
  await cp6;
  await settle();
  check("load_failure_clears_pending_match",
    pendingAfterPlainFail == null && !strayAnalyze.some((u) => u.includes("/api/match/300?")),
    brief({ pendingMatchId: pendingAfterPlainFail, strayAnalyze }));
  check("load_failure_is_not_shown_as_not_analyzed", gate.includes("没读出来") && !gate.includes("尚未执行"), gate);
  check("load_failure_toast_is_chinese", !/Failed to fetch/.test(toast) && /连不上服务器/.test(toast), toast);
  check("load_failure_hides_analyze_button", btnHiddenAfterPlainFail === true, "hidden=" + btnHiddenAfterPlainFail);

  // 7) 只有 start_time_str 的旧报告也显示开始时间
  check("start_time_falls_back_to_start_time_str",
    sandbox.formatMatchStartTime({ start_time_str: "2026-11-07 22:52" }) === "2026-11-07 22:52",
    sandbox.formatMatchStartTime({ start_time_str: "2026-11-07 22:52" }));

  // 8) 复盘请求失败后重试：还是复盘门上那一场，而不是背后的上一场
  S.currentMatchId = 200;
  S.currentReport = makeReport(200);
  pendingFetches.length = 0;
  let p8 = sandbox.loadMatchReport(600);
  takeFetch(/\/api\/match\/600\?/).resolve(resp({ ok: true, not_analyzed: true, match_id: 600 }));
  await p8;
  let c8 = clickConfirm();
  await settle();
  const first8 = takeFetch(/analyze=1/);
  if (first8) first8.resolve(rawResp("An error occurred with your deployment FUNCTION_INVOCATION_TIMEOUT", 504));
  await c8;
  await settle();
  const btn = getEl("btn-confirm-analyze-match");
  const after8 = { pendingMatchId: S.pendingMatchId, gateTitle: getEl("gate-title").textContent,
    gateHidden: getEl("on-demand-analysis-gate").hidden, btnHidden: btn.hidden, btnDisabled: btn.disabled, btnText: btn.textContent };
  c8 = clickConfirm();
  await settle();
  const retry8 = takeFetch(/analyze=1/);
  if (retry8) retry8.reject(new TypeError("Failed to fetch"));
  await c8;
  await settle();
  check("analyze_failure_shows_retry_on_gate",
    Boolean(first8) && /\/api\/match\/600\?/.test(first8.url) && Number(after8.pendingMatchId) === 600 &&
      after8.gateHidden === false && after8.gateTitle.includes("#600") && !after8.gateTitle.startsWith("⏳") &&
      after8.btnHidden === false && after8.btnDisabled === false && after8.btnText.includes("重试"),
    brief(after8));
  check("analyze_retry_targets_same_match", Boolean(retry8) && /\/api\/match\/600\?.*analyze=1/.test(retry8.url),
    retry8 ? retry8.url : "no request");

  // 页面上还没有任何报告时，失败后重试也要发出去
  S.currentMatchId = null;
  S.currentReport = null;
  pendingFetches.length = 0;
  p8 = sandbox.loadMatchReport(610);
  takeFetch(/\/api\/match\/610\?/).resolve(resp({ ok: true, not_analyzed: true, match_id: 610 }));
  await p8;
  c8 = clickConfirm();
  await settle();
  const first8b = takeFetch(/analyze=1/);
  if (first8b) first8b.resolve(resp({ ok: false, error: "录像解析失败" }, 500));
  await c8;
  await settle();
  c8 = clickConfirm();
  await settle();
  const retry8b = takeFetch(/analyze=1/);
  if (retry8b) retry8b.reject(new TypeError("Failed to fetch"));
  await c8;
  await settle();
  check("analyze_retry_without_loaded_report", Boolean(retry8b) && /\/api\/match\/610\?.*analyze=1/.test(retry8b.url),
    retry8b ? retry8b.url : "no request");

  // 9) 时间轴标签页：真实样本，伤害矩阵、集火矩阵都要揭开并显示数据
  const parsed = await openTimelineTabWithRealParts(SAMPLES.parsed);
  check("part_mask_clears_after_right_part",
    allLoading(parsed.afterSummary.timeline) && allLoading(parsed.afterSummary.micro) &&
      allReady(parsed.afterTimeline.timeline) && allLoading(parsed.afterTimeline.micro) &&
      allReady(parsed.afterBoth.timeline) && allReady(parsed.afterBoth.micro),
    brief({ afterSummary: parsed.afterSummary, afterTimeline: parsed.afterTimeline, afterBoth: parsed.afterBoth }));
  check("timeline_tab_panels_show_data",
    parsed.requestedMicro && parsed.afterBoth.damage === "ready" && parsed.afterBoth.focus === "ready" &&
      (parsed.afterBoth.damageHtml.match(/class="dmg-row/g) || []).length === 10 &&
      /focus-cell-dmg/.test(parsed.afterBoth.focusHtml),
    brief({ requestedMicro: parsed.requestedMicro, damage: parsed.afterBoth.damage, focus: parsed.afterBoth.focus,
      damageRows: (parsed.afterBoth.damageHtml.match(/class="dmg-row/g) || []).length, focusHtml: parsed.afterBoth.focusHtml }));

  // 没解析录像的比赛：集火矩阵揭开后显示「没有数据」的说明，不是一直「正在读取」
  const unparsed = await openTimelineTabWithRealParts(SAMPLES.unparsed);
  check("timeline_tab_panels_show_no_data_message",
    unparsed.requestedMicro && unparsed.afterBoth.focus === "ready" && /empty-state/.test(unparsed.afterBoth.focusHtml) &&
      unparsed.afterBoth.damage === "ready" && (unparsed.afterBoth.damageHtml.match(/class="dmg-row/g) || []).length === 10,
    brief({ requestedMicro: unparsed.requestedMicro, focus: unparsed.afterBoth.focus, focusHtml: unparsed.afterBoth.focusHtml,
      damage: unparsed.afterBoth.damage }));

  // 10) 某一部分返回 JSON 错误（500 / 429）：标成「没读出来」，再点一次标签页能重试
  S.wsPostgameTab = "summary";
  pendingFetches.length = 0;
  let p10 = sandbox.loadMatchReport(700);
  takeFetch(/\/api\/match\/700\?.*part=summary/).resolve(summaryResponse(700, { _loaded_parts: ["summary"] }));
  await p10;
  sandbox.applyPostgameSubTab("microscope", { scrollTop: false });
  takeFetch(/\/api\/match\/700\?part=microscope/).resolve(resp({ ok: false, error: "服务器内部错误" }, 500));
  await settle();
  const after500 = partStatus("tactical-microscope-body");
  sandbox.applyPostgameSubTab("microscope", { scrollTop: false });
  const retry10 = takeFetch(/\/api\/match\/700\?part=microscope/);
  const duringRetry = partStatus("tactical-microscope-body");
  if (retry10) retry10.resolve(resp({ ok: false, error: "请求太频繁，请稍后再试" }, 429));
  await settle();
  const after429 = partStatus("tactical-microscope-body");
  check("part_json_error_marks_error", after500 === "error" && after429 === "error",
    brief({ after500, after429 }));
  check("part_json_error_can_retry", Boolean(retry10) && duringRetry === "loading",
    brief({ retried: Boolean(retry10), duringRetry }));

  // 时间轴标签页上显微镜那部分出错、时间轴那部分随后到达并重新渲染：
  // 集火矩阵要么还是「没读出来」，要么是「正在读取」且确实有显微镜请求在路上，不能停在「正在读取」没人管
  S.wsPostgameTab = "summary";
  pendingFetches.length = 0;
  p10 = sandbox.loadMatchReport(710);
  takeFetch(/\/api\/match\/710\?.*part=summary/).resolve(summaryResponse(710, { _loaded_parts: ["summary"] }));
  await p10;
  sandbox.applyPostgameSubTab("timeline", { scrollTop: false });
  const tl710 = takeFetch(/\/api\/match\/710\?part=timeline/);
  const mic710 = takeFetch(/\/api\/match\/710\?part=microscope/);
  if (mic710) mic710.resolve(resp({ ok: false, error: "服务器内部错误" }, 500));
  await settle();
  const focusAfterMicFail = partStatus("focus-fire-matrix-container");
  if (tl710) tl710.resolve(resp({ ok: true, part: "timeline", report: makeReport(710, { deep_forensics: { minute_snapshots: null } }) }));
  await settle();
  const focusAfterTl = partStatus("focus-fire-matrix-container");
  const micAgain = takeFetch(/\/api\/match\/710\?part=microscope/);
  if (micAgain) micAgain.resolve(resp({ ok: false, error: "请求太频繁，请稍后再试" }, 429));
  await settle();
  const focusFinal = partStatus("focus-fire-matrix-container");
  check("part_error_not_stuck_after_other_part_render",
    Boolean(mic710) && focusAfterMicFail === "error" && partStatus("minute-scrubber-box") === "ready" &&
      (focusAfterTl === "error" || (focusAfterTl === "loading" && Boolean(micAgain))) && focusFinal === "error",
    brief({ requestedMicro: Boolean(mic710), focusAfterMicFail, focusAfterTl, rerequested: Boolean(micAgain), focusFinal,
      scrubber: partStatus("minute-scrubber-box") }));
  S.wsPostgameTab = "summary";

  // 11) 手动选的阵营只属于那一场：别的比赛的分享链接、地址栏都不带 side=
  S.workspaceMode = "postgame";
  S.currentMatchId = 100;
  S.currentReport = makeReport(100);
  sandbox.setPerspective("radiant", 100);
  const shareOwn = sandbox.getPublicShareUrl(100);
  const shareOther = sandbox.getPublicShareUrl(300);
  check("share_link_side_only_for_its_match", /side=radiant/.test(shareOwn) && !/side=/.test(shareOther),
    brief({ shareOwn, shareOther }));
  addressBar.length = 0;
  sandbox.syncMatchUrlInAddressBar(300);
  const barOther = addressBar[addressBar.length - 1] || "";
  sandbox.syncMatchUrlInAddressBar(100);
  const barOwn = addressBar[addressBar.length - 1] || "";
  check("address_bar_side_only_for_its_match", /side=radiant/.test(barOwn) && /match=300/.test(barOther) && !/side=/.test(barOther),
    brief({ barOwn, barOther }));

  // 12) 换到另一场但读取失败：屏幕上还是原来那一场，它的阵营不能被清掉
  S.currentMatchId = 100;
  S.currentReport = makeReport(100);
  sandbox.setPerspective("radiant", 100);
  pendingFetches.length = 0;
  const p12 = sandbox.loadMatchReport(800);
  takeFetch(/\/api\/match\/800\?/).reject(new TypeError("Failed to fetch"));
  await p12;
  await settle();
  check("failed_switch_keeps_side_of_shown_match",
    S.perspective === "radiant" && Number(S.perspectiveMatchId) === 100 && getEl("perspective-select").value === "radiant",
    brief({ perspective: S.perspective, perspectiveMatchId: S.perspectiveMatchId, select: getEl("perspective-select").value }));

  // 13) 比分缺失：两处标题都显示「无数据」，不写 null / undefined，也不补 0
  sandbox.setPerspective("auto");
  const noScore = makeReport(900, { radiant_score: null });
  delete noScore.dire_score;
  S.currentMatchId = 900;
  S.currentReport = noScore;
  S.workspaceMode = "postgame";
  sandbox.renderMatchOverview(noScore);
  const nullTitle1 = getEl("ws-location-title").textContent;
  sandbox.switchWorkspaceMode("postgame", { pushUrl: false, animate: false });
  const nullTitle2 = getEl("ws-location-title").textContent;
  const halfScore = makeReport(901, { radiant_score: 30, dire_score: null });
  S.currentMatchId = 901;
  S.currentReport = halfScore;
  sandbox.renderMatchOverview(halfScore);
  const halfTitle1 = getEl("ws-location-title").textContent;
  sandbox.switchWorkspaceMode("postgame", { pushUrl: false, animate: false });
  const halfTitle2 = getEl("ws-location-title").textContent;
  const scoreOk = (t, mid) => t.includes(`#${mid}`) && t.includes("无数据") && !/null|undefined|NaN/.test(t) && !/天辉 0|0 夜魇/.test(t);
  check("null_score_title_overview", scoreOk(nullTitle1, 900) && scoreOk(halfTitle1, 901), brief({ nullTitle1, halfTitle1 }));
  check("null_score_title_workspace_switch", scoreOk(nullTitle2, 900) && scoreOk(halfTitle2, 901), brief({ nullTitle2, halfTitle2 }));

  console.log("RESULTS " + JSON.stringify(results));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


def _part_response(report, part):
    return {"ok": True, "part": part, "report": dota_analyst.extract_report_part(report, part)}


def _load_samples():
    """最新的一场已解析录像、最新的一场未解析录像，各切出 summary / timeline / microscope。"""
    paths = sorted(glob.glob(str(REPO_ROOT / "reports" / "match_*.json")))
    picked = {}
    for path in reversed(paths):
        report = json.loads(Path(path).read_text(encoding="utf-8"))
        key = "parsed" if report.get("is_parsed") else "unparsed"
        if key in picked:
            continue
        picked[key] = {
            "match_id": report["match_id"],
            "summary": _part_response(report, "summary"),
            "timeline": _part_response(report, "timeline"),
            "microscope": _part_response(report, "microscope"),
        }
        if len(picked) == 2:
            break
    return picked


class TestReportTrustBugsFrontend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.samples = _load_samples()
        proc = subprocess.run(
            ["node", "-e", SCRIPT],
            cwd=str(REPO_ROOT),
            input=json.dumps(cls.samples, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=120,
        )
        cls.proc = proc
        line = next((l for l in proc.stdout.splitlines() if l.startswith("RESULTS ")), None)
        cls.results = json.loads(line[len("RESULTS "):]) if line else {}

    def _check(self, *names):
        self.assertTrue(self.results, f"Node 脚本没有跑完：\n{self.proc.stdout}\n{self.proc.stderr}")
        for name in names:
            self.assertEqual(self.results.get(name), "ok", f"{name}: {self.results.get(name)}")

    def test_samples_cover_parsed_and_unparsed(self):
        self.assertEqual(set(self.samples), {"parsed", "unparsed"})
        ff = self.samples["parsed"]["microscope"]["report"]["deep_forensics"].get("focus_fire_matrix") or {}
        self.assertTrue(any((ff.get(s) or {}).get("rows") for s in ("radiant", "dire")), "已解析样本应当有集火矩阵")

    def test_share_link_has_no_side_in_auto_view(self):
        self._check("share_link_has_no_side_in_auto_view")

    def test_share_link_side_only_for_its_match(self):
        self._check("share_link_side_only_for_its_match", "address_bar_side_only_for_its_match")

    def test_perspective_resets_on_another_match(self):
        self._check("perspective_resets_on_another_match")

    def test_failed_switch_keeps_side_of_shown_match(self):
        self._check("failed_switch_keeps_side_of_shown_match")

    def test_part_sections_masked_until_loaded(self):
        self._check(
            "part_sections_masked_until_loaded",
            "part_mask_clears_after_right_part",
            "timeline_tab_panels_show_data",
            "timeline_tab_panels_show_no_data_message",
            "damage_matrix_uses_summary_data",
        )

    def test_part_json_error_marks_error_and_can_retry(self):
        self._check("part_json_error_marks_error", "part_json_error_can_retry", "part_error_not_stuck_after_other_part_render")

    def test_all_tab_loads_timeline_and_microscope(self):
        self._check("all_tab_loads_timeline_and_microscope")

    def test_score_is_not_written_like_a_clock(self):
        self._check("score_is_not_written_like_a_clock")

    def test_null_score_shows_no_data_in_both_titles(self):
        self._check("null_score_title_overview", "null_score_title_workspace_switch")

    def test_load_failure_clears_pending_match(self):
        self._check("load_failure_clears_pending_match")

    def test_analyze_failure_keeps_target_for_retry(self):
        self._check("analyze_failure_shows_retry_on_gate", "analyze_retry_targets_same_match", "analyze_retry_without_loaded_report")

    def test_load_failure_is_not_shown_as_not_analyzed(self):
        self._check("load_failure_is_not_shown_as_not_analyzed")

    def test_load_failure_toast_is_chinese(self):
        self._check("load_failure_toast_is_chinese")

    def test_load_failure_hides_analyze_button(self):
        self._check("load_failure_hides_analyze_button")

    def test_start_time_falls_back_to_start_time_str(self):
        self._check("start_time_falls_back_to_start_time_str")


class TestSummaryPartKeepsPhaseNumbers(unittest.TestCase):
    def test_summary_part_keeps_phase_telemetry_and_start_time_str(self):
        # 摘要原来把 phase_telemetry 拿掉了，首屏叙述读不到就写「0杀/0死、+0 金」。
        path = sorted(glob.glob(str(REPO_ROOT / "reports" / "match_*.json")))[-1]
        report = json.loads(Path(path).read_text(encoding="utf-8"))
        part = dota_analyst.extract_report_part(report, "summary")
        players = [p for side in ("radiant_pos_1_to_5", "dire_pos_1_to_5") for p in (part.get(side) or [])]
        with_pt = [p for side in ("radiant_pos_1_to_5", "dire_pos_1_to_5") for p in (report.get(side) or []) if p.get("phase_telemetry")]
        self.assertTrue(with_pt, "样本报告里应当有 phase_telemetry")
        self.assertEqual(sum(1 for p in players if p.get("phase_telemetry")), len(with_pt))
        self.assertEqual(part.get("start_time_str"), report.get("start_time_str"))


if __name__ == "__main__":
    unittest.main()
