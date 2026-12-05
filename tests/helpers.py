import json
import pathlib
import urllib.request
from typing import Any, Dict, Iterator, List, Tuple
from unittest.mock import patch

import dota_analyst

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
REPORTS_DIR = ROOT_DIR / "reports"
FIXTURES_DIR = ROOT_DIR / "tests" / "fixtures"

_RAW_CACHE: Dict[int, Dict[str, Any]] = {}
_REPORT_CACHE: Dict[int, Dict[str, Any]] = {}


def _forbid_network(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError(f"Offline test attempted network call: args={args} kwargs={kwargs}")


def load_all_raw_matches() -> Dict[int, Dict[str, Any]]:
    if _RAW_CACHE:
        return _RAW_CACHE
    paths: List[pathlib.Path] = []
    if FIXTURES_DIR.exists():
        paths.extend(sorted(FIXTURES_DIR.glob("raw_*.json")))
    if REPORTS_DIR.exists():
        paths.extend(sorted(REPORTS_DIR.glob("raw_*.json")))
    for p in paths:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict) and data.get("match_id"):
            mid = int(data["match_id"])
            if mid not in _RAW_CACHE:
                _RAW_CACHE[mid] = data
    return _RAW_CACHE


def build_all_sample_reports(force_rebuild: bool = False) -> Dict[int, Dict[str, Any]]:
    if _REPORT_CACHE and not force_rebuild:
        return _REPORT_CACHE
    _REPORT_CACHE.clear()
    raw_matches = load_all_raw_matches()
    roster = dota_analyst.load_roster()
    main_aid = roster.get("main_account_id")
    with patch.object(urllib.request, "urlopen", side_effect=_forbid_network), \
         patch.object(dota_analyst, "load_cached_grok_coaching", return_value=None):
        for mid, raw_data in raw_matches.items():
            report = dota_analyst.analyze_match_data(
                raw_data,
                roster=roster,
                focus_account_id=main_aid,
            )
            _REPORT_CACHE[mid] = report
    return _REPORT_CACHE


def iter_report_strings(obj: Any, path: str = "") -> Iterator[Tuple[str, str]]:
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            sub_path = f"{path}.{k}" if path else str(k)
            yield from iter_report_strings(v, sub_path)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            sub_path = f"{path}[{i}]"
            yield from iter_report_strings(v, sub_path)


_NODE_RENDER_SCRIPT = r"""
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync("static/index.html", "utf8");
const js = fs.readFileSync("static/app.js", "utf8");
const rep = JSON.parse(fs.readFileSync(process.argv[1], "utf8"));

const idRegex = /\bid=["']([^"']+)["']/g;
const elements = new Map();
function makeEl(id = "") {
  const el = {
    id, innerHTML: "", textContent: "", value: "", options: [], files: [],
    hidden: false, disabled: false, open: false, width: 920, height: 620,
    clientWidth: 920, clientHeight: 420,
    style: new Proxy({}, { set: () => true, get: () => "" }),
    dataset: {},
    classList: { add: () => {}, remove: () => {}, toggle: () => {}, contains: () => false },
    setAttribute: () => {}, getAttribute: () => "", removeAttribute: () => {},
    addEventListener: () => {}, removeEventListener: () => {}, appendChild: () => {},
    querySelector: () => makeEl(), querySelectorAll: () => [],
    getBoundingClientRect: () => ({ width: 800, height: 400, top: 0, left: 0 }),
    getContext: () => new Proxy({}, { get: () => () => ({ width: 50, addColorStop: () => {} }), set: () => true }),
    showModal: function() { this.open = true; },
    close: function() { this.open = false; },
    scrollIntoView: () => {}, scrollTo: () => {}, focus: () => {}, click: () => {},
  };
  return new Proxy(el, {
    set(target, prop, val) {
      target[prop] = val;
      if (prop === "innerHTML" && typeof val === "string") {
        let mm;
        const r = /\bid=["']([^"']+)["']/g;
        while ((mm = r.exec(val)) !== null) {
          if (!elements.has(mm[1])) elements.set(mm[1], makeEl(mm[1]));
        }
      }
      return true;
    }
  });
}
let m;
while ((m = idRegex.exec(html)) !== null) elements.set(m[1], makeEl(m[1]));

const errors = [];
const sandbox = {
  console: { ...console, log: () => {}, warn: () => {}, error: (...args) => errors.push(args.map(String).join(" ")) },
  setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 1, clearInterval: () => {},
  requestAnimationFrame: (fn) => fn(), devicePixelRatio: 2, URLSearchParams,
  URL: { createObjectURL: () => "blob:mock", revokeObjectURL: () => {} },
  Blob: class {}, Image: class { set src(v) {} },
  Audio: class { play() { return Promise.resolve(); } pause() {} },
  speechSynthesis: { cancel: () => {}, speak: () => {}, getVoices: () => [] },
  SpeechSynthesisUtterance: class {},
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  indexedDB: { open: () => ({ onupgradeneeded: null, onsuccess: null, onerror: null }) },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  location: { search: "", pathname: "/", href: "http://localhost/", origin: "http://localhost", hash: "" },
  history: { pushState: () => {}, replaceState: () => {}, state: {} },
  scrollTo: () => {}, innerWidth: 1440,
  matchMedia: () => ({ matches: false, addEventListener: () => {} }),
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true }) }),
  document: {
    getElementById: (id) => { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); },
    querySelector: () => makeEl(), querySelectorAll: () => [],
    createElement: (tag) => makeEl(tag), addEventListener: () => {},
    body: makeEl("body"), documentElement: makeEl("html"),
  },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(js.replace(/initApp\(\);/g, "// initApp();") + "\nglobalThis.__state = state;\n", sandbox);

rep._loaded_parts = ["summary", "timeline", "microscope"];
let thrown = null;
try {
  sandbox.hydrateReportData(rep);
  sandbox.__state.currentReport = rep;
  sandbox.__state.currentMatchId = rep.match_id;
  sandbox.renderFullMatchReport(rep);
} catch (e) {
  thrown = String(e && e.stack || e);
}
const htmlOut = {};
for (const [id, el] of elements) {
  if (typeof el.innerHTML === "string" && el.innerHTML) htmlOut[id] = el.innerHTML;
}
process.stdout.write(JSON.stringify({ errors, thrown, html: htmlOut }));
"""


def render_report_in_node(report: Dict[str, Any]) -> Dict[str, Any]:
    """在 node 沙箱里用 static/app.js 渲染整份报告，返回 {errors, thrown, html: {元素 id: innerHTML}}。"""
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as tmp_dir:
        rep_file = pathlib.Path(tmp_dir) / "report.json"
        rep_file.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        proc = subprocess.run(
            ["node", "-e", _NODE_RENDER_SCRIPT, str(rep_file)],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            check=True,
        )
    return json.loads(proc.stdout)


def eval_app_js_in_node(report: Dict[str, Any], snippet: str) -> Any:
    """在同一个 node 沙箱里载入 static/app.js 和报告，执行一段 JS（可用 sandbox、rep），返回它写出的 JSON。
    snippet 需要自己调用 process.stdout.write(JSON.stringify(...))。"""
    import subprocess
    import tempfile

    script = _NODE_RENDER_SCRIPT.split("rep._loaded_parts")[0] + snippet
    with tempfile.TemporaryDirectory() as tmp_dir:
        rep_file = pathlib.Path(tmp_dir) / "report.json"
        rep_file.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        proc = subprocess.run(
            ["node", "-e", script, str(rep_file)],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            check=True,
        )
    return json.loads(proc.stdout)
