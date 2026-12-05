# -*- coding: utf-8 -*-
"""报告页的几处「显示了错误内容」：视角被网址锁死、换比赛后残留上一场的区块、读取失败显示成「尚未复盘」、
摘要里的分阶段数据被拿掉导致叙述全是 0、开始时间空白、比分写得像时间。

前端部分在 Node 的 vm 里跑 static/app.js（同 test_p8_frontend_async_state 的做法），不连网络。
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

let code = fs.readFileSync("static/app.js", "utf8");
code = code.replace(/document\.addEventListener\(\s*["']DOMContentLoaded["'][\s\S]*$/, "");
code += "\nglobalThis.state = state;\n";

const elements = {};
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
      addEventListener() {},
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

const sandbox = {
  window: {
    location: { search: "", pathname: "/", href: "http://localhost/" },
    history: { pushState() {}, replaceState() {} },
    addEventListener() {},
    removeEventListener() {},
    scrollTo() {},
  },
  document: {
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
  Promise,
  JSON,
   URIError,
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
const results = {};
function check(name, cond, detail) { results[name] = cond ? "ok" : ("FAIL " + (detail || "")); }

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

  // 4) 「全卷同屏」两部分都要读
  pendingFetches.length = 0;
  sandbox.applyPostgameSubTab("all", { scrollTop: false });
  const urls = pendingFetches.map((f) => f.url).join(" ");
  check("all_tab_loads_timeline_and_microscope", /part=timeline/.test(urls) && /part=microscope/.test(urls), urls);

  // 5) 标题里的比分不再写成「30:20」紧挨着时长
  const title = getEl("ws-location-title").textContent;
  check("score_is_not_written_like_a_clock", title.includes("天辉 30 – 20 夜魇") && !/30:20/.test(title), title);

  // 6) 读取失败：不说「尚未复盘」、不留着 pendingMatchId、中文提示
  pendingFetches.length = 0;
  const p6 = sandbox.loadMatchReport(300);
  pendingFetches[0].reject(new TypeError("Failed to fetch"));
  await p6;
  const gate = getEl("gate-title").textContent;
  const toast = getEl("toast-banner").textContent;
  check("load_failure_clears_pending_match", S.pendingMatchId == null, "pendingMatchId=" + S.pendingMatchId);
  check("load_failure_is_not_shown_as_not_analyzed", gate.includes("没读出来") && !gate.includes("尚未执行"), gate);
  check("load_failure_toast_is_chinese", !/Failed to fetch/.test(toast) && /连不上服务器/.test(toast), toast);
  check("load_failure_hides_analyze_button", getEl("btn-confirm-analyze-match").hidden === true, "hidden=" + getEl("btn-confirm-analyze-match").hidden);

  // 7) 只有 start_time_str 的旧报告也显示开始时间
  check("start_time_falls_back_to_start_time_str",
    sandbox.formatMatchStartTime({ start_time_str: "2026-11-07 22:52" }) === "2026-11-07 22:52",
    sandbox.formatMatchStartTime({ start_time_str: "2026-11-07 22:52" }));

  console.log("RESULTS " + JSON.stringify(results));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


class TestReportTrustBugsFrontend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        proc = subprocess.run(["node", "-e", SCRIPT], cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=30)
        cls.proc = proc
        line = next((l for l in proc.stdout.splitlines() if l.startswith("RESULTS ")), None)
        cls.results = json.loads(line[len("RESULTS "):]) if line else {}

    def _check(self, name):
        self.assertTrue(self.results, f"Node 脚本没有跑完：\\n{self.proc.stdout}\\n{self.proc.stderr}")
        self.assertEqual(self.results.get(name), "ok", self.results.get(name))

    def test_share_link_has_no_side_in_auto_view(self):
        self._check("share_link_has_no_side_in_auto_view")

    def test_perspective_resets_on_another_match(self):
        self._check("perspective_resets_on_another_match")

    def test_part_sections_masked_until_loaded(self):
        self._check("part_sections_masked_until_loaded")

    def test_all_tab_loads_timeline_and_microscope(self):
        self._check("all_tab_loads_timeline_and_microscope")

    def test_score_is_not_written_like_a_clock(self):
        self._check("score_is_not_written_like_a_clock")

    def test_load_failure_clears_pending_match(self):
        self._check("load_failure_clears_pending_match")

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
