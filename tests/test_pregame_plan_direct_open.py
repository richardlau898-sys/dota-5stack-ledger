# -*- coding: utf-8 -*-
"""直接打开 /pregame 时作战室一直空白。

作战方案只跟双方选的英雄有关，跟当前比赛无关；但请求回来时会检查 currentMatchId 有没有变，
而打开页面时后台在读最新一场比赛，currentMatchId 一定会变，两次请求（各约 8 秒）的结果都被丢掉。
另外：读取中没有任何提示；同样的阵容会重复请求；每点一个英雄就发一次；网络错误提示是英文。

前端在 Node 的 vm 里跑 static/app.js（同 test_p8 / test_report_trust_bugs 的做法），不连网络。
"""
import json
import subprocess
import unittest
from pathlib import Path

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
const timers = new Map();
let timerSeq = 0;
function runTimers() { const fns = [...timers.values()]; timers.clear(); fns.forEach((fn) => fn()); }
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
  setTimeout: (fn, ms) => { const id = ++timerSeq; timers.set(id, fn); return id; },
  clearTimeout: (id) => { timers.delete(id); },
  setInterval: () => 1,
  clearInterval: () => {},
  requestAnimationFrame: (fn) => fn(),
};
sandbox.window.document = sandbox.document;
sandbox.globalThis = sandbox;

vm.createContext(sandbox);
vm.runInContext(code, sandbox);



function planResponse() {
  return { status: 200, ok: true, json: async () => ({ ok: true, plan: { chat_brief_text: "简报" } }) };
}
const planFetches = () => pendingFetches.filter((f) => /\/api\/pregame_plan/.test(f.url));
const results = {};
function check(name, cond, detail) { results[name] = cond ? "ok" : ("FAIL " + (detail || "")); }
(async () => {
  const S = sandbox.state;
  const out = getEl("pregame-plan-output");
  S.pregameOwnPicks = [{ pos: 1, hero_id: 8 }];
  S.pregameEnemyPicks = [];
  S.pregamePlan = null;
  S.currentMatchId = 0;

  // 1) 打开时两处各调一次：同样的阵容只发一次请求
  pendingFetches.length = 0;
  const p1 = sandbox.requestAndRenderPregamePlan({ useLlm: false });
  const p1b = sandbox.requestAndRenderPregamePlan({ useLlm: false });
  check("identical_request_is_sent_once", planFetches().length === 1, "sent " + planFetches().length);

  // 2) 读取中有提示
  check("loading_state_is_shown", /正在生成/.test(out.innerHTML) && out["aria-busy"] === "true",
    "html=" + out.innerHTML.slice(0, 80) + " busy=" + out["aria-busy"]);

  // 3) 请求期间后台读完最新一场（currentMatchId 变了），方案照样显示
  S.currentMatchId = 9083213997;
  planFetches().forEach((f) => f.resolve(planResponse()));
  await p1; await p1b;
  check("plan_survives_background_match_load", S.pregamePlan && S.pregamePlan.chat_brief_text === "简报",
    "plan=" + JSON.stringify(S.pregamePlan));
  check("busy_flag_cleared", out["aria-busy"] === "false", "busy=" + out["aria-busy"]);

  // 4) 连点三个英雄只在停下来以后发一次
  pendingFetches.length = 0;
  const hasSchedule = typeof sandbox.schedulePregamePlan === "function";
  if (hasSchedule) {
    S.pregameOwnPicks = [{ pos: 1, hero_id: 8 }, { pos: 2, hero_id: 49 }];
    sandbox.schedulePregamePlan();
    S.pregameOwnPicks = [{ pos: 1, hero_id: 8 }, { pos: 2, hero_id: 49 }, { pos: 3, hero_id: 29 }];
    sandbox.schedulePregamePlan();
    sandbox.schedulePregamePlan();
    const before = planFetches().length;
    runTimers();
    check("hero_picks_are_debounced", before === 0 && planFetches().length === 1, "before=" + before + " after=" + planFetches().length);
    planFetches().forEach((f) => f.resolve(planResponse()));
    await new Promise((r) => setImmediate(r));
  } else {
    check("hero_picks_are_debounced", false, "schedulePregamePlan 不存在");
  }
  const src = fs.readFileSync("static/app.js", "utf8");
  const grid = src.slice(src.indexOf("function renderPregameHeroGrid"), src.indexOf("async function requestAndRenderPregamePlan"));
  check("hero_grid_click_uses_debounce", /schedulePregamePlan\(\)/.test(grid), "renderPregameHeroGrid 里没有调用 schedulePregamePlan()");

  // 5) 网络错误：中文提示，没有方案时输出区写明没生成出来
  S.pregamePlan = null;
  S.pregameOwnPicks = [{ pos: 1, hero_id: 1 }];
  pendingFetches.length = 0;
  const p5 = sandbox.requestAndRenderPregamePlan({ useLlm: false });
  planFetches().forEach((f) => f.reject(new TypeError("Failed to fetch")));
  await p5;
  const toast = getEl("toast-banner").textContent;
  check("network_error_is_chinese", !/Failed to fetch/.test(toast) && /连不上服务器/.test(toast), toast);
  check("failure_is_shown_in_output", /没生成出来/.test(out.innerHTML), out.innerHTML.slice(0, 80));

  // 6) 没有口令：打开页面自动生成时不弹口令框，输出区写明需要口令；用户自己点的才弹
  let modalOpened = 0;
  getEl("settings-dialog").showModal = () => { modalOpened += 1; };
  S.pregamePlan = null;
  S.pregameOwnPicks = [{ pos: 1, hero_id: 3 }];
  pendingFetches.length = 0;
  const p6 = sandbox.requestAndRenderPregamePlan({ useLlm: false, auto: true });
  planFetches().forEach((f) => f.resolve({ status: 401, ok: false, json: async () => ({ ok: false, need_team_token: true }) }));
  await p6;
  check("auto_load_without_token_does_not_pop_dialog", modalOpened === 0 && /口令/.test(out.innerHTML) && !/正在生成/.test(out.innerHTML),
    "modal=" + modalOpened + " html=" + out.innerHTML.slice(0, 60));
  S.pregameOwnPicks = [{ pos: 1, hero_id: 4 }];
  pendingFetches.length = 0;
  const p7 = sandbox.requestAndRenderPregamePlan({ useLlm: false });
  planFetches().forEach((f) => f.resolve({ status: 401, ok: false, json: async () => ({ ok: false, need_team_token: true }) }));
  await p7;
  check("user_click_without_token_opens_dialog", modalOpened === 1, "modal=" + modalOpened);

  console.log("RESULTS " + JSON.stringify(results));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


class TestPregamePlanDirectOpen(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        proc = subprocess.run(["node", "-e", SCRIPT], cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=30)
        cls.proc = proc
        line = next((l for l in proc.stdout.splitlines() if l.startswith("RESULTS ")), None)
        cls.results = json.loads(line[len("RESULTS "):]) if line else {}

    def _check(self, name):
        self.assertTrue(self.results, f"Node 脚本没有跑完：\\n{self.proc.stdout}\\n{self.proc.stderr}")
        self.assertEqual(self.results.get(name), "ok", self.results.get(name))

    def test_identical_request_is_sent_once(self):
        self._check("identical_request_is_sent_once")

    def test_loading_state_is_shown(self):
        self._check("loading_state_is_shown")

    def test_plan_survives_background_match_load(self):
        self._check("plan_survives_background_match_load")

    def test_busy_flag_cleared(self):
        self._check("busy_flag_cleared")

    def test_hero_picks_are_debounced(self):
        self._check("hero_picks_are_debounced")

    def test_hero_grid_click_uses_debounce(self):
        self._check("hero_grid_click_uses_debounce")

    def test_auto_load_without_token_does_not_pop_dialog(self):
        self._check("auto_load_without_token_does_not_pop_dialog")

    def test_user_click_without_token_opens_dialog(self):
        self._check("user_click_without_token_opens_dialog")

    def test_network_error_is_chinese(self):
        self._check("network_error_is_chinese")

    def test_failure_is_shown_in_output(self):
        self._check("failure_is_shown_in_output")


if __name__ == "__main__":
    unittest.main()
