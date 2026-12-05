# -*- coding: utf-8 -*-
"""直接打开 /pregame 时作战室一直空白。

作战方案只跟双方选的英雄有关，跟当前比赛无关；但请求回来时会检查 currentMatchId 有没有变，
而打开页面时后台在读最新一场比赛，currentMatchId 一定会变，两次请求（各约 8 秒）的结果都被丢掉。
另外：读取中没有任何提示；同样的阵容会重复请求；每点一个英雄就发一次；网络错误提示是英文。

第二轮 review 发现的问题也在这里测：
- 点英雄后 400ms 内点「呼叫 AI 深度推演」，后发的规则请求把 AI 结果丢掉，AI 按钮一直卡在「正在推演」；
  AI 请求被别的阵容取代时按钮也会卡住（main 上就有）。
- 前端画方案时出的错被说成「连不上服务器」。
- 真实打开页面时 /api/init 在两次自动请求之间填了队员名字，去重从来不生效，发了两次请求。
- 防抖请求在用户离开赛前页以后才触发，401 会在别的页面弹口令框。
- 自动请求在跑时用户点了同样的阵容，被去重吞掉，401 不弹口令框。

前端在 Node 的 vm 里跑 static/app.js（同 test_p8 / test_report_trust_bugs 的做法），不连网络。
打开页面用的是真的 initApp()（/api/init 用假数据回应），按钮用 bindEvents() 真绑上的处理函数。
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
      _listeners: {},
      addEventListener(type, fn) { this._listeners[type] = fn; },
      removeEventListener() {},
      querySelector() { return null; },
      querySelectorAll() { return []; },
      scrollTo() {},
    };
  }
  return elements[id];
}

const pendingFetches = [];
const consoleErrors = [];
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
    addEventListener() {},
    removeEventListener() {},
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
  console: { log() {}, warn() {}, error(...args) { consoleErrors.push(args); } },
  URLSearchParams,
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



function planResponse(marker) {
  return { status: 200, ok: true, json: async () => ({ ok: true, plan: { marker: marker || "简报", chat_brief_text: "简报" } }) };
}
function llmResponse(marker) {
  return {
    status: 200,
    ok: true,
    json: async () => ({ ok: true, plan: { marker, chat_brief_text: marker, grok_live_brief: { model: "Grok", headline: marker } } }),
  };
}
const unauthorized = () => ({ status: 401, ok: false, json: async () => ({ ok: false, need_team_token: true }) });
const planFetches = () => pendingFetches.filter((f) => /\/api\/pregame_plan/.test(f.url));
const bodyOf = (f) => JSON.parse(f.opts.body);
const tick = () => new Promise((r) => setImmediate(r));
async function flush() { for (let i = 0; i < 6; i += 1) await tick(); }
const click = (id) => getEl(id)._listeners.click();
const results = {};
function check(name, cond, detail) { results[name] = cond ? "ok" : ("FAIL " + (detail || "")); }

// 和 roster.json 一样，5 个位置都有名字。
const ROSTER = {
  main_name: "Flame = ez mute",
  default_pos_names: { "1": "Flame = ez mute", "2": "Replica", "3": "Make Your Choice", "4": "Paphets", "5": "Mr. Brightside" },
};
const CATALOG = [8, 45, 97, 9, 26, 44, 76, 29, 86, 5, 49, 136, 30, 1, 3, 4, 11, 12].map((id) => ({
  id, short_zh: "英雄" + id, full_zh: "英雄" + id, en_name: "hero" + id, npc: "npc_" + id, img: "",
}));

// 英雄格子：renderPregameHeroGrid 给每个 [data-pick-hero] 按钮绑 click，这里把真的处理函数记下来。
const heroClick = {};
getEl("pregame-hero-grid").querySelectorAll = (sel) => (sel === "[data-pick-hero]"
  ? (sandbox.state.heroesCatalog || []).map((h) => ({
      getAttribute: () => String(h.id),
      addEventListener: (type, fn) => { heroClick[h.id] = fn; },
    }))
  : []);
let modalOpened = 0;
getEl("settings-dialog").showModal = () => { modalOpened += 1; };

async function scenario(names, fn) {
  try {
    await fn();
  } catch (err) {
    names.forEach((n) => { if (!(n in results)) results[n] = "FAIL threw " + String(err && err.stack || err).slice(0, 300); });
  }
  names.forEach((n) => { if (!(n in results)) results[n] = "FAIL not reached"; });
}

(async () => {
  const S = sandbox.state;
  const out = getEl("pregame-plan-output");
  const grok = getEl("btn-pregame-grok");
  const toastEl = getEl("toast-banner");
  const reset = () => { pendingFetches.length = 0; S.pregamePlan = null; toastEl.textContent = ""; consoleErrors.length = 0; };

  // 1) 真实地直接打开 /pregame：initApp → switchWorkspaceMode("pregame") → /api/init（填队员名字）→ initPregameWorkspace()
  //    只发一次作战方案请求，带上队员名字；后台读最新一场（currentMatchId 变了）不影响显示。
  await scenario(["loading_state_is_shown", "identical_request_is_sent_once", "plan_survives_background_match_load", "busy_flag_cleared"], async () => {
    sandbox.window.location.pathname = "/pregame";
    sandbox.initApp();
    await flush();
    check("loading_state_is_shown", /正在生成/.test(out.innerHTML) && out["aria-busy"] === "true",
      "html=" + out.innerHTML.slice(0, 80) + " busy=" + out["aria-busy"]);
    const init = pendingFetches.find((f) => /\/api\/init/.test(f.url));
    init.resolve({ status: 200, json: async () => ({ ok: true, roster: ROSTER, heroes_catalog: CATALOG, recent_matches: [], latest_match_id: null }) });
    await flush();
    const sent = planFetches();
    const names = sent.map((f) => bodyOf(f).own_picks.map((p) => p.player_name).join("|"));
    check("identical_request_is_sent_once",
      sent.length === 1 && names[0] === "Flame = ez mute|Replica|Make Your Choice|Paphets|Mr. Brightside",
      "打开页面发了 " + sent.length + " 次请求，各次的队员名字=" + JSON.stringify(names));
    S.currentMatchId = 9083213997;
    sent.forEach((f) => f.resolve(planResponse("OPEN_PLAN")));
    await flush();
    check("plan_survives_background_match_load", S.pregamePlan && S.pregamePlan.marker === "OPEN_PLAN" && !/正在生成/.test(out.innerHTML),
      "plan=" + JSON.stringify(S.pregamePlan) + " html=" + out.innerHTML.slice(0, 60));
    check("busy_flag_cleared", out["aria-busy"] === "false", "busy=" + out["aria-busy"]);
  });

  // 2) 连点三个英雄格子（真的点击处理函数）：停下来以前不发，停下来以后只发一次，带的是最后的阵容。
  await scenario(["hero_picks_are_debounced", "hero_grid_click_uses_debounce"], async () => {
    reset();
    S.pregameActiveSide = "own";
    S.pregameActivePos = 2;
    heroClick[49]();
    heroClick[136]();
    heroClick[12]();
    const before = planFetches().length;
    runTimers();
    const sent = planFetches();
    check("hero_picks_are_debounced", before === 0 && sent.length === 1, "点击时发了 " + before + " 次，400ms 后共 " + sent.length + " 次");
    const own = sent.length ? bodyOf(sent[sent.length - 1]).own_picks : [];
    const at = (pos) => (own.find((p) => p.pos === pos) || {}).hero_id;
    check("hero_grid_click_uses_debounce", at(2) === 49 && at(3) === 136 && at(4) === 12, "own_picks=" + JSON.stringify(own));
    sent.forEach((f) => f.resolve(planResponse("GRID_PLAN")));
    await flush();
  });

  // 3) 点英雄后 400ms 内点「呼叫 AI 深度推演」：AI 请求取消还没发的防抖请求，AI 结果显示出来，按钮恢复。
  //    a) AI 请求还在跑时 400ms 到了；b) AI 请求很快就回来了（比如 401），之后 400ms 才到。两种都只能发一次 AI 请求。
  await scenario(["llm_click_cancels_pending_hero_debounce", "llm_plan_kept_after_hero_then_grok_click"], async () => {
    reset();
    S.pregameActiveSide = "own";
    S.pregameActivePos = 5;
    heroClick[30]();
    click("btn-pregame-grok");
    runTimers();
    const sentA = planFetches().map((f) => bodyOf(f).use_llm);
    planFetches().forEach((f) => f.resolve(bodyOf(f).use_llm ? llmResponse("LLM_PLAN") : planResponse("RULE_PLAN")));
    await flush();
    check("llm_plan_kept_after_hero_then_grok_click",
      S.pregamePlan && S.pregamePlan.marker === "LLM_PLAN" && grok.disabled === false && /呼叫/.test(grok.textContent),
      "plan=" + (S.pregamePlan && S.pregamePlan.marker) + " grok.disabled=" + grok.disabled + " text=" + grok.textContent);

    reset();
    S.pregameActiveSide = "own";
    S.pregameActivePos = 5;
    heroClick[26]();
    click("btn-pregame-grok");
    planFetches().forEach((f) => f.resolve(llmResponse("LLM_FAST")));
    await flush();
    runTimers();
    const sentB = planFetches().map((f) => bodyOf(f).use_llm);
    planFetches().forEach((f) => f.resolve(bodyOf(f).use_llm ? llmResponse("LLM_FAST") : planResponse("RULE_AFTER")));
    await flush();
    check("llm_click_cancels_pending_hero_debounce",
      sentA.length === 1 && sentA[0] === true && sentB.length === 1 && sentB[0] === true,
      "a) AI 还在跑时 400ms 到：发出的请求 use_llm=" + JSON.stringify(sentA) + "；b) AI 先回来再到 400ms：use_llm=" + JSON.stringify(sentB));
  });

  // 4) AI 请求在跑，用户又点了不改变阵容的按钮（敌方本来就空，点「清空敌方」）：不再发规则请求，AI 结果不被丢掉。
  await scenario(["rule_request_does_not_discard_inflight_llm"], async () => {
    reset();
    S.pregameEnemyPicks = [];
    click("btn-pregame-grok");
    click("btn-pregame-clear");
    const sent = planFetches().map((f) => bodyOf(f).use_llm);
    planFetches().filter((f) => bodyOf(f).use_llm).forEach((f) => f.resolve(llmResponse("LLM_PLAN_2")));
    await flush();
    planFetches().filter((f) => !bodyOf(f).use_llm).forEach((f) => f.resolve(planResponse("RULE_PLAN_2")));
    await flush();
    check("rule_request_does_not_discard_inflight_llm",
      sent.length === 1 && S.pregamePlan && S.pregamePlan.marker === "LLM_PLAN_2" && grok.disabled === false,
      "发出的请求 use_llm=" + JSON.stringify(sent) + " plan=" + (S.pregamePlan && S.pregamePlan.marker) + " grok.disabled=" + grok.disabled);
  });

  // 5) 规则请求先发、AI 后发，AI 先回来：后回来的规则方案不能盖掉同一阵容的 AI 方案。
  await scenario(["late_rule_response_does_not_replace_llm_plan"], async () => {
    reset();
    click("btn-pregame-preset-best");
    click("btn-pregame-grok");
    const rule = planFetches().find((f) => !bodyOf(f).use_llm);
    const llm = planFetches().find((f) => bodyOf(f).use_llm);
    llm.resolve(llmResponse("LLM_FIRST"));
    await flush();
    rule.resolve(planResponse("RULE_LATE"));
    await flush();
    check("late_rule_response_does_not_replace_llm_plan", S.pregamePlan && S.pregamePlan.marker === "LLM_FIRST",
      "plan=" + (S.pregamePlan && S.pregamePlan.marker));
  });

  // 6) AI 请求在跑时阵容变了，结果作废；但按钮在它自己的请求结束后要恢复（main 上也会一直卡在「正在推演」）。
  await scenario(["grok_button_reenabled_when_picks_cleared", "grok_button_reenabled_when_superseded_by_new_picks"], async () => {
    reset();
    S.pregameOwnPicks = [{ pos: 1, hero_id: 9, player_name: "Flame = ez mute" }];
    S.pregameEnemyPicks = [];
    click("btn-pregame-grok");
    S.pregameOwnPicks = [];
    await sandbox.requestAndRenderPregamePlan({ useLlm: false }); // 清掉最后一个本方英雄
    planFetches().forEach((f) => f.resolve(llmResponse("LLM_STALE")));
    await flush();
    check("grok_button_reenabled_when_picks_cleared", grok.disabled === false && /呼叫/.test(grok.textContent),
      "grok.disabled=" + grok.disabled + " text=" + grok.textContent);

    reset();
    S.pregameOwnPicks = [{ pos: 1, hero_id: 9, player_name: "Flame = ez mute" }];
    click("btn-pregame-grok");
    S.pregameActiveSide = "own";
    S.pregameActivePos = 2;
    heroClick[49]();
    runTimers();
    const llm = planFetches().find((f) => bodyOf(f).use_llm);
    const rule = planFetches().find((f) => !bodyOf(f).use_llm);
    llm.resolve(llmResponse("LLM_OLD_PICKS"));
    await flush();
    rule.resolve(planResponse("RULE_NEW_PICKS"));
    await flush();
    check("grok_button_reenabled_when_superseded_by_new_picks",
      grok.disabled === false && /呼叫/.test(grok.textContent) && S.pregamePlan && S.pregamePlan.marker === "RULE_NEW_PICKS",
      "grok.disabled=" + grok.disabled + " text=" + grok.textContent + " plan=" + (S.pregamePlan && S.pregamePlan.marker));
  });

  // 7) 方案回来了但前端画的时候出错（不是网络问题）：不能说「连不上服务器」，要说显示出错，并把真错误打到控制台。
  await scenario(["render_error_is_not_reported_as_network_error"], async () => {
    reset();
    S.pregameOwnPicks = [{ pos: 1, hero_id: 11, player_name: "Flame = ez mute" }];
    S.pregameEnemyPicks = [];
    const p = sandbox.requestAndRenderPregamePlan({ useLlm: false });
    planFetches()[0].resolve({ status: 200, ok: true, json: async () => ({ ok: true, plan: { combos: { not: "an array" } } }) });
    await p;
    const toast = toastEl.textContent;
    const logged = consoleErrors.some((args) => args.some((a) => a && a.name === "TypeError"));
    check("render_error_is_not_reported_as_network_error",
      !/连不上服务器/.test(toast) && /显示/.test(toast) && logged && /显示/.test(out.innerHTML) && !/正在生成/.test(out.innerHTML),
      "toast=" + toast + " console.error 记录到 TypeError=" + logged + " html=" + out.innerHTML.slice(0, 80));
  });

  // 8) 真的网络错误：中文提示，没有方案时输出区写明没生成出来
  await scenario(["network_error_is_chinese", "failure_is_shown_in_output"], async () => {
    reset();
    S.pregameOwnPicks = [{ pos: 1, hero_id: 1 }];
    const p = sandbox.requestAndRenderPregamePlan({ useLlm: false });
    planFetches().forEach((f) => f.reject(new TypeError("Failed to fetch")));
    await p;
    const toast = toastEl.textContent;
    check("network_error_is_chinese", !/Failed to fetch/.test(toast) && /连不上服务器/.test(toast), toast);
    check("failure_is_shown_in_output", /没生成出来/.test(out.innerHTML), out.innerHTML.slice(0, 80));
  });

  // 9) 没有口令：打开页面自动生成时不弹口令框，输出区写明需要口令；用户自己点的才弹
  await scenario(["auto_load_without_token_does_not_pop_dialog", "user_click_without_token_opens_dialog"], async () => {
    reset();
    const m0 = modalOpened;
    S.pregameOwnPicks = [{ pos: 1, hero_id: 3 }];
    const p6 = sandbox.requestAndRenderPregamePlan({ useLlm: false, auto: true });
    planFetches().forEach((f) => f.resolve(unauthorized()));
    await p6;
    check("auto_load_without_token_does_not_pop_dialog", modalOpened === m0 && /口令/.test(out.innerHTML) && !/正在生成/.test(out.innerHTML),
      "modal=" + (modalOpened - m0) + " html=" + out.innerHTML.slice(0, 60));
    S.pregameOwnPicks = [{ pos: 1, hero_id: 4 }];
    pendingFetches.length = 0;
    const p7 = sandbox.requestAndRenderPregamePlan({ useLlm: false });
    planFetches().forEach((f) => f.resolve(unauthorized()));
    await p7;
    check("user_click_without_token_opens_dialog", modalOpened === m0 + 1, "modal=" + (modalOpened - m0));
  });

  // 10) 自动请求还在跑时，用户点了阵容相同的按钮：不重复发请求，但这次是用户点的，401 要弹口令框。
  await scenario(["user_click_upgrades_inflight_auto_request"], async () => {
    reset();
    const m0 = modalOpened;
    S.pregameOwnPicks = [{ pos: 1, hero_id: 8, player_name: "Flame = ez mute" }];
    S.pregameEnemyPicks = [];
    sandbox.switchWorkspaceMode("pregame", { pushUrl: false, animate: false }); // 没有方案 → 自动请求
    click("btn-pregame-clear"); // 敌方本来就空，阵容不变
    const sent = planFetches().length;
    planFetches().forEach((f) => f.resolve(unauthorized()));
    await flush();
    check("user_click_upgrades_inflight_auto_request", sent === 1 && modalOpened === m0 + 1,
      "发了 " + sent + " 次请求，弹框 " + (modalOpened - m0) + " 次");
  });

  // 11) 点英雄后 400ms 内离开赛前页：防抖请求触发时用户已经在别的页面，401 不能在别的页面弹口令框。
  await scenario(["debounced_401_after_leaving_pregame_does_not_pop_dialog"], async () => {
    reset();
    const m0 = modalOpened;
    S.pregameOwnPicks = [{ pos: 1, hero_id: 8, player_name: "Flame = ez mute" }];
    S.pregameActiveSide = "own";
    S.pregameActivePos = 2;
    heroClick[45]();
    sandbox.switchWorkspaceMode("home", { pushUrl: false, animate: false });
    runTimers();
    const sent = planFetches().length;
    planFetches().forEach((f) => f.resolve(unauthorized()));
    await flush();
    check("debounced_401_after_leaving_pregame_does_not_pop_dialog", modalOpened === m0,
      "防抖请求发了 " + sent + " 次，在首页弹框 " + (modalOpened - m0) + " 次");
    S.workspaceMode = "pregame";
  });

  // 12) /api/init 失败时，作战方案照样请求一次（不能因为等 init 而永远空白）。
  await scenario(["direct_open_with_failed_init_still_requests_plan"], async () => {
    reset();
    S.roster = null;
    S.pregameOwnPicks = [{ pos: 1, hero_id: 8, player_name: "" }, { pos: 2, hero_id: 45, player_name: "" }];
    S.pregameEnemyPicks = [];
    sandbox.window.location.pathname = "/pregame";
    sandbox.initApp();
    await flush();
    const init = pendingFetches.find((f) => /\/api\/init/.test(f.url));
    init.reject(new TypeError("Failed to fetch"));
    await flush();
    const sent = planFetches();
    sent.forEach((f) => f.resolve(planResponse("PLAN_WITHOUT_INIT")));
    await flush();
    check("direct_open_with_failed_init_still_requests_plan",
      sent.length === 1 && S.pregamePlan && S.pregamePlan.marker === "PLAN_WITHOUT_INIT",
      "发了 " + sent.length + " 次，plan=" + (S.pregamePlan && S.pregamePlan.marker));
  });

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

    def test_llm_click_cancels_pending_hero_debounce(self):
        self._check("llm_click_cancels_pending_hero_debounce")

    def test_llm_plan_kept_after_hero_then_grok_click(self):
        self._check("llm_plan_kept_after_hero_then_grok_click")

    def test_rule_request_does_not_discard_inflight_llm(self):
        self._check("rule_request_does_not_discard_inflight_llm")

    def test_late_rule_response_does_not_replace_llm_plan(self):
        self._check("late_rule_response_does_not_replace_llm_plan")

    def test_grok_button_reenabled_when_picks_cleared(self):
        self._check("grok_button_reenabled_when_picks_cleared")

    def test_grok_button_reenabled_when_superseded_by_new_picks(self):
        self._check("grok_button_reenabled_when_superseded_by_new_picks")

    def test_render_error_is_not_reported_as_network_error(self):
        self._check("render_error_is_not_reported_as_network_error")

    def test_user_click_upgrades_inflight_auto_request(self):
        self._check("user_click_upgrades_inflight_auto_request")

    def test_debounced_401_after_leaving_pregame_does_not_pop_dialog(self):
        self._check("debounced_401_after_leaving_pregame_does_not_pop_dialog")

    def test_direct_open_with_failed_init_still_requests_plan(self):
        self._check("direct_open_with_failed_init_still_requests_plan")


if __name__ == "__main__":
    unittest.main()
