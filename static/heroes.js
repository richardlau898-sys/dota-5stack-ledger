(function () {
  "use strict";
  const ATTR = { 0: "力量", 1: "敏捷", 2: "智力", 3: "全才" };
  const MIN_WR_N = 20;
  const LOW_N = 30;
  // 数据每天更新一次。换版本时新版本攒够 2,000 场（每天最多 450 场，约 5 天）才发布，
  // 这期间旧数据照常显示，不算「没更新」，所以阈值放到 5.5 天。
  const STALE_HOURS = 132;
  // 常用外号和英文缩写 → 英雄 short 名。只收录约定俗成、不会指错的叫法。
  const ALIASES = {
    "剑圣": "juggernaut", "屠夫": "pudge", "小牛": "earthshaker", "蓝猫": "storm_spirit", "火猫": "ember_spirit",
    "土猫": "earth_spirit", "紫猫": "void_spirit", "船长": "kunkka", "白牛": "spirit_breaker", "小黑": "drow_ranger",
    "猴子": "monkey_king", "大圣": "monkey_king", "冰女": "crystal_maiden", "sf": "nevermore", "影魔": "nevermore",
    "cm": "crystal_maiden", "np": "furion", "先知": "furion", "am": "antimage", "敌法": "antimage",
    "pa": "phantom_assassin", "幻刺": "phantom_assassin", "卡尔": "invoker", "wk": "skeleton_king", "骷髅王": "skeleton_king",
    "od": "obsidian_destroyer", "黑鸟": "obsidian_destroyer", "qop": "queenofpain", "痛苦女王": "queenofpain",
    "ta": "templar_assassin", "圣堂": "templar_assassin", "dk": "dragon_knight", "龙骑": "dragon_knight",
    "bh": "bounty_hunter", "赏金": "bounty_hunter", "ck": "chaos_knight", "混沌": "chaos_knight",
    "lc": "legion_commander", "军团": "legion_commander", "ns": "night_stalker", "夜魔": "night_stalker",
    "tb": "terrorblade", "魂守": "terrorblade", "ww": "winter_wyvern", "冰龙": "winter_wyvern",
    "wd": "witch_doctor", "巫医": "witch_doctor", "kotl": "keeper_of_the_light", "光法": "keeper_of_the_light",
    "sk": "sand_king", "沙王": "sand_king", "bb": "bristleback", "钢背": "bristleback", "es": "earthshaker",
    "ss": "shadow_shaman", "小y": "shadow_shaman", "猛犸": "magnataur", "潮汐": "tidehunter", "谜团": "enigma",
    "虚空": "faceless_void", "fv": "faceless_void", "斧王": "axe", "小小": "tiny", "小鱼": "slark", "小鹿": "enchantress",
    "冰魂": "ancient_apparition", "aa": "ancient_apparition", "拍拍": "ursa", "蓝胖": "ogre_magi", "宙斯": "zuus",
    "发条": "rattletrap", "伐木机": "shredder", "电锯": "shredder", "风行": "windrunner", "小精灵": "wisp", "io": "wisp",
    "大树": "treant", "末日": "doom_bringer", "死灵法": "necrolyte", "大屁股": "abyssal_underlord", "人马": "centaur",
  };
  let DATA = null, attr = "all", sel = null, scope = "all";
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const pct = (v) => (v == null ? "—" : `${v}%`);
  const wrText = (wr, n) => (n >= MIN_WR_N && wr != null ? `胜率 <b>${wr}%</b>` : `<span class="low-n">胜率样本不足</span>`);
  const fmtDate = (t) => (t ? new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(new Date(t * 1000)) : "—");

  // 搜索排序：外号/缩写完全命中 > 名字开头命中 > 名字里包含。避免「am」先排出暗影萨满。
  function matchRank(h, q) {
    if (!q) return 3;
    if (ALIASES[q] === h.short) return 0;
    const zh = h.zh.toLowerCase(), en = h.en.toLowerCase();
    if (zh === q || en === q || h.short === q) return 0;
    if (zh.startsWith(q) || en.startsWith(q) || h.short.startsWith(q)) return 1;
    if (en.split(/[\s-]+/).some((w) => w.startsWith(q))) return 1;
    if (zh.includes(q) || en.includes(q) || h.short.includes(q)) return 2;
    return -1;
  }

  function renderGrid() {
    const q = $("q").value.trim().toLowerCase();
    const list = DATA.heroes
      .filter((h) => attr === "all" || String(h.attr) === attr)
      .map((h, idx) => ({ h, idx, r: matchRank(h, q) }))
      .filter((x) => x.r >= 0)
      .sort((a, b) => a.r - b.r || a.idx - b.idx)
      .map((x) => x.h);
    $("grid").innerHTML = list.map((h) => `
      <button class="tile${h.games < 12 ? " low" : ""}${sel && sel.id === h.id ? " sel" : ""}" data-id="${h.id}" title="${esc(h.zh)}（${h.games} 场）">
        <img src="${esc(h.img)}" alt="" loading="lazy"><em class="num">${h.games}</em><span>${esc(h.zh)}</span>
      </button>`).join("") || `<div class="empty">没有匹配的英雄</div>`;
  }

  function abilityMap(h) {
    const m = {};
    h.abilities.forEach((a, i) => { m[a.key] = Object.assign({ row: i }, a); });
    return m;
  }

  function skillsBlock(h, s) {
    const am = abilityMap(h);
    const pts = s.points;
    if (!pts.length) return `<p class="sub">样本不足，无法给出加点。</p>`;
    // 卡尔的加点规则和其他英雄不同（没有大招，点数更多），共用的等级推算会标错，只写第几点。
    const head = pts.map((p) => `<th title="第 ${p.i} 次加点">${h.level_labels === false ? `第 ${p.i} 点` : (p.lvl == null ? "?" : p.lvl)}</th>`).join("");
    // 金框是最多人真实走过的加点路线（数据里的 s.path），跟到少于 20 人为止；后面的列不画金框。
    // 不是每列各取第一名：那样拼出来的路线可能谁也加不出来。
    const path = s.path || [];
    const share = (p, k) => (p.top.find((t) => t.k === k) || {}).pct;
    // 「属性加成」（special_bonus_attributes）不是天赋，有人点过时单独一行。
    const hasAttr = pts.some((p, idx) => path[idx] === "__attr__" || p.top.some((t) => t.k === "__attr__"));
    const rowAbilities = h.abilities.concat(hasAttr ? [{ key: "__attr__", zh: "属性加成" }] : []);
    const rows = rowAbilities.map((a) => {
      const cells = pts.map((p, idx) => {
        if (path[idx] === a.key) {
          const v = share(p, a.key);
          return v == null ? `<td class="on" title="${esc(a.zh)}"></td>` : `<td class="on" title="${esc(a.zh)} · ${v}% 的玩家在这一点加它">${Math.round(v)}</td>`;
        }
        const v = share(p, a.key);
        if (v != null && v >= 25) return `<td class="weak" title="${esc(a.zh)} · ${v}%">${Math.round(v)}</td>`;
        return `<td></td>`;
      }).join("");
      return `<tr><td class="rowh">${a.img ? `<img src="${esc(a.img)}" alt="">` : ""}${esc(a.zh)}</td>${cells}</tr>`;
    }).join("");
    const talRow = `<tr><td class="rowh">天赋</td>${pts.map((p, idx) => (path[idx] === "__talent__" ? `<td class="tal" title="${share(p, "__talent__") == null ? "" : `${share(p, "__talent__")}% 的玩家在这一点点天赋`}">天</td>` : `<td></td>`)).join("")}</tr>`;
    const orders = (s.orders || []).map((o, idx) => `
      <div class="order"><span class="pill">常见顺序 ${idx + 1}</span>
        <span class="seq">${o.order.map((k) => (am[k] ? `<img src="${esc(am[k].img)}" alt="${esc(am[k].zh)}" title="${esc(am[k].zh)}">` : "")).join("")}</span>
        <span class="num">${o.pct}% · ${o.n} 场 · ${wrText(o.wr, o.n)}</span></div>`).join("");
    const maxFirst = (s.max_first || []).map((m) => `${esc((am[m.k] || {}).zh || m.k)} <span class="num">${m.pct}%</span>`).join("　");
    return `
      <div class="skills"><table class="sk"><thead><tr><th></th>${head}</tr></thead><tbody>${rows}${talRow}</tbody></table></div>
      <div class="orders">${maxFirst ? `<div class="order"><span class="pill">先主</span>${maxFirst}</div>` : ""}${orders}</div>`;
  }

  function talentsBlock(s) {
    const tiers = s.talents.slice().reverse();
    return `<div class="talents">${tiers.map((t) => {
      const [a, b] = t.options;
      const best = a && b && (a.n || 0) !== (b.n || 0) ? ((a.n || 0) > (b.n || 0) ? 0 : 1) : -1;
      const low = t.taken < LOW_N;
      const opt = (o, i) => !o ? `<div class="topt"></div>` : `
        <div class="topt${best === i && !low ? " best" : ""}${low ? " low" : ""}">${esc(o.zh)}
          <div class="bar"><i style="width:${o.pct || 0}%"></i></div>
          <div class="nums num">${t.taken ? `${low ? `样本少（${t.taken} 场）· ` : ""}选择率 ${pct(o.pct)} · ${o.n} 场 · ${wrText(o.wr, o.n)}` : "暂无样本"}</div></div>`;
      return `<div class="trow">${opt(a, 0)}<div class="tlv">${t.level}</div>${opt(b, 1)}</div>`;
    }).join("")}</div>`;
  }

  function itemList(items, showPctLabel) {
    if (!items || !items.length) return `<div class="low-n">暂无样本</div>`;
    return items.map((i) => `
      <div class="it"><img src="${esc(i.img)}" alt="" loading="lazy"><span>${esc(i.zh)}</span>
        <span class="r num">${showPctLabel} <b>${pct(i.pct)}</b> · ${i.n} 场<br>${wrText(i.wr, i.n)}</span></div>`).join("");
  }

  function notesBlock(h) {
    const notes = h.patch_notes || [];
    if (!DATA.has_patch_notes) return "";
    const versions = esc((DATA.patch_notes_versions && DATA.patch_notes_versions.length ? DATA.patch_notes_versions : [DATA.patch_name || ""]).join("、"));
    if (!notes.length) return `<section class="panel block"><h2>本版本改动</h2><p class="sub">${versions} 官方更新日志里没有这个英雄的改动。</p></section>`;
    const groups = [];
    notes.forEach((n) => { const g = groups.find((x) => x.sec === n.sec); if (g) g.items.push(n); else groups.push({ sec: n.sec, items: [n] }); });
    return `<section class="panel block"><h2>本版本改动</h2>
      <p class="sub">来自 Valve 官方 ${versions} 中文更新日志，共 ${notes.length} 条。</p>
      <div class="notes">${groups.map((g) => `<div class="ng"><h3>${esc(g.sec)}</h3><ul>${g.items.map((n) => `<li>${esc(n.t)}${n.info ? `<span class="info">${esc(n.info)}</span>` : ""}</li>`).join("")}</ul></div>`).join("")}</div></section>`;
  }

  function renderDetail() {
    const h = sel;
    if (!h || !h.scopes) return;
    const scopes = h.scopes || {};
    if (!scopes[scope]) scope = "all";
    const s = scopes[scope];
    if (!s || !s.n) {
      $("detail").innerHTML = `<div class="panel empty">${esc(h.zh)} 在当前样本里还没有对局。</div>`;
      return;
    }
    const tabs = [["all", "全部"], ["core", "核心（推断）"], ["support", "辅助（推断）"]]
      .filter(([k]) => scopes[k]).map(([k, label]) => `<button class="chip${scope === k ? " on" : ""}" data-scope="${k}">${label} · ${scopes[k].n} 场</button>`).join("");
    const lowWarn = s.n < LOW_N ? `<div class="warn">样本只有 ${s.n} 场，下面的比例仅供参考，样本每天都会增加。</div>` : "";
    $("detail").innerHTML = `
      <div class="panel hero-head">
        <img src="${esc(h.img)}" alt="">
        <div>
          <h1>${esc(h.zh)}<small>${esc(h.en)} · ${ATTR[h.attr] || ""}</small></h1>
          <div class="stats">
            <div class="stat"><b class="num">${s.n}</b><span>样本场数</span></div>
            <div class="stat"><b class="num">${s.n >= MIN_WR_N ? pct(s.wr) : "—"}</b><span>胜率</span></div>
            <div class="stat"><b class="num">${pct(h.pick_pct)}</b><span>出场率</span></div>
            <div class="stat"><b class="num">${pct(s.scepter_pct)}</b><span>终局身上有 A 杖</span></div>
            <div class="stat"><b class="num">${pct(s.shard_pct)}</b><span>终局有魔晶</span></div>
          </div>
          <div class="tabs">${tabs}</div>${lowWarn}
        </div>
      </div>
      ${notesBlock(h)}
      <section class="panel block"><h2>技能加点</h2>
        <p class="sub">${h.level_labels === false ? "表头是第几次加点（卡尔的加点规则和其他英雄不同，不标英雄等级）" : "表头是英雄等级"}；格子里的数字是在这一次加点选这个技能的玩家比例。金框为最多人真实走过的加点路线，跟到少于 20 人为止（场数多的标签页按 2%）；淡框为其他 ≥25% 的选择。</p>
        ${skillsBlock(h, s)}</section>
      <section class="panel block"><h2>天赋</h2>
        <p class="sub">金框为选择更多的一侧。比例只统计点了这一级天赋的对局。</p>
        ${talentsBlock(s)}</section>
      <section class="panel block"><h2>终局出装</h2>
        <p class="sub">比赛结束时身上和背包里的装备（不含消耗品、便宜的小件和只用来合成的散件）；比例为该英雄样本里出了这件的场数占比。装备胜率普遍高于英雄胜率：赢的局通常打得更久、钱更多，所以不能直接读成「出这件更容易赢」。</p>
        <div class="cols">
          <div class="col"><h3>核心装备</h3>${itemList(s.items, "出装率")}</div>
          <div class="col"><h3>鞋子</h3>${itemList(s.boots, "")}</div>
        </div></section>
      <section class="panel block"><h2>中立物品</h2>
        <p class="sub">比赛结束时携带的那一件，按等级分开统计；比例为同等级内的占比。</p>
        <div class="cols">${(s.neutral || []).map((t) => `<div class="col${t.n < LOW_N ? " low" : ""}"><h3>${t.tier} 级<span>${t.n} 场${t.n < LOW_N ? " · 样本少" : ""}</span></h3>${itemList(t.items, "")}</div>`).join("") || `<div class="low-n">暂无样本</div>`}</div></section>
      <section class="panel block"><h2>附魔</h2>
        <p class="sub">比赛结束时的附魔，${s.ench.n} 场有记录。</p>
        <div class="cols"><div class="col">${itemList(s.ench.items, "")}</div></div></section>`;
    $("detail").querySelectorAll("[data-scope]").forEach((b) => b.addEventListener("click", () => { scope = b.dataset.scope; renderDetail(); }));
  }

  const heroCache = {};
  function pick(id) {
    const base = DATA.heroes.find((h) => h.id === id) || null;
    if (!base) return;
    sel = base;
    scope = "all";
    renderGrid();
    const show = (full) => { if (sel && sel.id === id) { sel = Object.assign({}, base, full); renderDetail(); } };
    if (heroCache[id]) show(heroCache[id]);
    else {
      $("detail").innerHTML = `<div class="panel empty">正在加载 ${esc(base.zh)}…</div>`;
      fetch(`/api/hero_builds/${id}`)
        .then((r) => r.json().then((body) => { if (!r.ok || !body.ok) throw new Error(body.error || r.status); return body.hero; }))
        .then((full) => { heroCache[id] = full; show(full); })
        .catch(() => { if (sel && sel.id === id) $("detail").innerHTML = `<div class="panel empty">${esc(base.zh)} 的数据加载失败，请重试。</div>`; });
    }
    try { history.replaceState(null, "", `#${sel.short}`); } catch (e) { /* ignore */ }
    if (window.innerWidth < 860) $("detail").scrollIntoView({ behavior: "smooth" });
  }

  function init(d) {
    DATA = d;
    const tiers = Object.entries(d.rank_tier_mix || {}).map(([k, v]) => `${{ 5: "传奇", 6: "万古流芳", 7: "超凡入圣", 8: "冠绝一世" }[k] || k} ${v}`).join(" / ");
    $("meta").innerHTML = `版本 <b>${esc(d.patch_name || "未知")}</b>（OpenDota 补丁编号 ${d.patch_id}）· 天梯全英雄选择 · ${tiers} · 共 <b>${d.matches}</b> 场 · 对局时间 ${fmtDate(d.first_match_time)} 至 ${fmtDate(d.last_match_time)} · 生成于 ${fmtDate(d.generated_at)}`;
    const ageHours = d.generated_at ? (Date.now() / 1000 - d.generated_at) / 3600 : 0;
    if (ageHours > STALE_HOURS) $("meta").insertAdjacentHTML("beforeend", ` · <span class="stale">数据已经 ${Math.floor(ageHours / 24)} 天没有更新</span>`);
    $("attrs").innerHTML = [["all", "全部"], ["0", "力量"], ["1", "敏捷"], ["2", "智力"], ["3", "全才"]]
      .map(([k, l]) => `<button class="chip${attr === k ? " on" : ""}" data-attr="${k}">${l}</button>`).join("");
    $("attrs").addEventListener("click", (e) => {
      const b = e.target.closest("[data-attr]"); if (!b) return;
      attr = b.dataset.attr; $("attrs").querySelectorAll(".chip").forEach((c) => c.classList.toggle("on", c === b)); renderGrid();
    });
    $("q").addEventListener("input", renderGrid);
    $("grid").addEventListener("click", (e) => { const t = e.target.closest("[data-id]"); if (t) pick(Number(t.dataset.id)); });
    $("foot").innerHTML = `数据来源：OpenDota 公开天梯比赛（加点、终局装备、中立物品、附魔）；中文名、中立物品等级和版本改动来自 Valve 官方数据。${esc(d.role_note)}。${esc(d.neutral_note)}。胜率在样本少于 ${MIN_WR_N} 场时不显示。Dota 2 是 Valve 公司的商标，本站为玩家自用工具，与 Valve 无关。`;
    renderGrid();
    const openFromHash = () => {
      const hash = decodeURIComponent(location.hash.slice(1));
      const target = d.heroes.find((h) => h.short === hash) || null;
      if (target && (!sel || sel.id !== target.id)) pick(target.id);
    };
    window.addEventListener("hashchange", openFromHash);
    openFromHash();
  }

  fetch("/api/hero_builds")
    .then((r) => r.json().then((body) => ({ ok: r.ok && body.ok, body })))
    .then(({ ok, body }) => {
      if (!ok) { $("meta").textContent = body.error || "攻略数据加载失败，请稍后刷新。"; return; }
      init(body.index);
      if (body.stale) $("meta").insertAdjacentHTML("beforeend", ` · <span class="stale">数据更新暂时失败，显示的是上一次的数据</span>`);
    })
    .catch(() => { $("meta").textContent = "攻略数据加载失败，请稍后刷新。"; });
})();
