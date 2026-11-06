// /cloneproj compose page. The server is the source of truth: GET composition (graph), POST compose/preview
// (closure, files, borrows, checks) on every change, POST compose to create. This file only renders.
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const S = {
    graph: null, byId: {}, picked: new Set(), own: new Set(), seedOff: new Set(),
    plan: null, sets: null, filter: "", projects: [], timer: null, seq: 0, nameAuto: true, busy: false,
  };

  const LANES = [["binary", "Emulator binary"], ["tool", "Tools"], ["vm", "VM configs"],
                 ["setting", "Container settings"], ["list", "Testlists"]];
  const KIND = { tok: ["uses {token}", ""], boot: ["boots via vm_matrix", "k-boot"], hw: ["adds modifier", "k-hw"],
                 set: ["run group / cascade", "k-set"], bin: ["runs this binary", "k-bin"] };
  const REF = { pin: "BORROWED PIN", src: "SOURCE TREE · KEPT", other: "ANOTHER CONTAINER", sys: "SYSTEM INSTALL", unknown: "UNRESOLVED" };
  const ST = { current: "CURRENT", stale: "STALE", missing: "MISSING", unknown: "UNKNOWN" };
  const ORDER = { missing: 3, stale: 2, unknown: 1, current: 0 };
  const MAX_GHOSTS = 10;

  async function api(url, opts) {
    const r = await fetch(url, opts);
    const b = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error((b.error || {}).message || r.statusText);
    return b.data;
  }
  const post = (url, body) => api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

  // ---------------------------------------------------------------- setup
  async function init() {
    let reg, projs;
    try {
      [reg, projs] = await Promise.all([api("/api/v1/containers/registry"), api("/api/v1/projects")]);
    } catch (e) { $("cmp-tree").innerHTML = `<p class="cmp-empty">Couldn't load containers: ${esc(e.message)}</p>`; return; }
    S.projects = projs.projects;
    const ids = [...new Set(reg.containers.map(r => r.container).filter(Boolean))].sort();
    const want = new URLSearchParams(location.search).get("source");
    $("cmp-src").innerHTML = ids.map(i => `<option>${esc(i)}</option>`).join("");
    $("cmp-src").value = ids.includes(want) ? want : (ids.includes("86box-remote-monitor--i386") ? "86box-remote-monitor--i386" : ids[0]);
    $("cmp-src").addEventListener("change", loadSource);
    $("cmp-name").addEventListener("input", () => { S.nameAuto = false; refresh(); });
    $("cmp-proj").addEventListener("change", () => { projField(); refresh(); });
    $("cmp-projname").addEventListener("input", refresh);
    $("cmp-filter").addEventListener("input", e => { S.filter = e.target.value.toLowerCase(); render(); });
    $("cmp-go").addEventListener("click", create);
    $("cmp-tree").addEventListener("change", onTreeChange);
    $("cmp-tree").addEventListener("click", onTreeClick);
    $("cmp-chart").addEventListener("click", e => { const g = e.target.closest(".node"); if (g) clickNode(g.dataset.id); });
    $("cmp-chart").addEventListener("keydown", e => {
      if (e.key !== "Enter" && e.key !== " ") return;
      const g = e.target.closest && e.target.closest(".node"); if (!g) return;
      e.preventDefault(); const id = g.dataset.id; clickNode(id);
      const again = [...$("cmp-chart").querySelectorAll(".node")].find(x => x.dataset.id === id); if (again) again.focus();
    });
    legend();
    await loadSource();
  }

  function projOptions() {
    const src = $("cmp-src").value;
    const mine = S.projects.filter(p => p.members.includes(src));
    const opts = [`<option value="new">New project…</option>`]
      .concat(S.projects.map(p => `<option value="${p.id}">${esc(p.name)} (${p.members.length})</option>`))
      .concat([`<option value="">None (standalone)</option>`]);
    $("cmp-proj").innerHTML = opts.join("");
    $("cmp-proj").value = mine.length ? String(mine[0].id) : "new";
    if (!$("cmp-projname").value) $("cmp-projname").value = (S.graph ? S.graph.parent.name : src.split("--")[0]) + " project";
    projField();
  }
  function projField() { $("cmp-projname-wrap").hidden = $("cmp-proj").value !== "new"; }

  async function loadSource() {
    S.picked.clear(); S.own.clear(); S.seedOff.clear(); S.plan = null; S.sets = null;
    $("cmp-result").hidden = true;
    $("cmp-tree").innerHTML = `<p class="cmp-empty">Loading…</p>`;
    const src = $("cmp-src").value;
    try { S.graph = await api(`/api/v1/containers/${encodeURIComponent(src)}/composition`); }
    catch (e) { $("cmp-tree").innerHTML = `<p class="cmp-empty">Couldn't read ${esc(src)}: ${esc(e.message)}</p>`; return; }
    S.byId = Object.fromEntries(S.graph.nodes.map(n => [n.id, n]));
    if (S.nameAuto) $("cmp-name").value = (S.graph.parent.name || "container") + "_part";
    $("cmp-treehead").textContent = `In ${src}`;
    projOptions();
    buildTree();
    refresh();
  }

  // ---------------------------------------------------------------- state
  function payload() {
    const v = $("cmp-proj").value;
    return {
      source: $("cmp-src").value, target: { name: $("cmp-name").value.trim() },
      items: [...S.picked], own_tools: [...S.own], seed_off: [...S.seedOff],
      project: v === "" ? null : v === "new" ? { new: $("cmp-projname").value.trim() } : { id: Number(v) },
    };
  }
  function refresh() {
    clearTimeout(S.timer);
    S.timer = setTimeout(preview, 180);
    render();
  }
  async function preview() {
    if (!S.graph) return;
    const seq = ++S.seq;
    try {
      const p = await post("/api/v1/compose/preview", payload());
      if (seq !== S.seq) return;
      S.plan = p;
      S.sets = { copied: new Set(p.copied), borrowed: new Set(p.borrowed_tools), refs: new Set(p.referenced) };
      $("cmp-msg").textContent = "";
    } catch (e) { if (seq === S.seq) $("cmp-msg").textContent = `Preview failed: ${e.message}`; }
    render();
  }
  function stateOf(id) {
    const n = S.byId[id], z = S.sets;
    if (n.kind === "binary") return z && z.refs.has(id) ? "ref" : "refoff";
    if (z && z.borrowed.has(id)) return S.picked.has(id) ? "sel borrow" : "borrow";
    if (S.picked.has(id)) return "sel";
    if (z && z.copied.has(id)) return "pull";
    return "off";
  }
  const isOn = st => st !== "off" && st !== "refoff";
  function toolState(n) {
    const states = (n.outputs || []).map(o => o.state);
    return states.sort((a, b) => ORDER[b] - ORDER[a])[0] || "unknown";
  }
  function clickNode(id) {
    const n = S.byId[id];
    if (n.kind === "binary") {
      $("cmp-msg").textContent = n.ref === "pin"
        ? `${n.label} (${n.sub}) belongs to ${n.owner}. A copy gets a borrowed, read-only pin to it. Status: ${n.state} — ${n.why}.`
        : `${n.path}: ${n.sub}. Never copied; copied testlists keep pointing at it.`;
      return;
    }
    if (S.picked.has(id)) S.picked.delete(id); else S.picked.add(id);
    refresh();
  }

  // ---------------------------------------------------------------- tree
  function family(n) {
    const stem = n.file.replace(/^__testlist__/, "").replace(/\.py$/, "");
    return stem.split("_")[0];
  }
  function groups() {
    const out = [["binary", "Emulator binaries", S.graph.nodes.filter(n => n.kind === "binary")],
                 ["tool", "Tools", S.graph.nodes.filter(n => n.kind === "tool")],
                 ["vm", "VM configs", S.graph.nodes.filter(n => n.kind === "vm")]];
    for (const [g, label] of [["modifiers", "Modifiers"], ["run_groups", "Run groups"], ["cascades", "Cascades"]]) {
      const items = S.graph.nodes.filter(n => n.kind === "setting" && n.group === g);
      if (items.length) out.push(["setting", label, items]);
    }
    const fams = {};
    for (const n of S.graph.nodes.filter(n => n.kind === "list")) (fams[family(n)] = fams[family(n)] || []).push(n);
    for (const f of Object.keys(fams).sort()) out.push(["list", `Testlists: ${f}_*`, fams[f]]);
    return out;
  }
  function buildTree() {
    let h = `<div class="cmp-tree-scroll">`;
    for (const [kind, label, items] of groups()) {
      if (!items.length) continue;
      const ref = kind === "binary";
      const open = kind !== "list" || items.length <= 8 ? " open" : "";
      h += `<details class="grp"${open} data-kind="${kind}"><summary>${ref ? "" : `<input type="checkbox" class="gall" aria-label="Select all ${esc(label)}">`} ${esc(label)}${ref ? ' <span class="chip ref">never copied</span>' : ""}<span class="cnt"></span></summary>`;
      for (const n of items) {
        const chips = [];
        if (n.generated) chips.push(`<span class="chip gen" title="Written by ${esc(n.generated)}">generated</span>`);
        if (n.kind === "binary" && n.state) chips.push(`<span class="chip st-${n.state}" title="${esc(n.why)}">${ST[n.state]}</span>`);
        if (n.kind === "tool") { const s = toolState(n); chips.push(`<span class="chip st-${s}" title="${esc((n.outputs || []).map(o => `{${o.token}} ${o.state}: ${o.why}`).join("\n"))}">${ST[s]}</span>`); }
        if (n.problem) chips.push(`<span class="chip gen" title="${esc(n.problem)}">problem</span>`);
        let tgl = "";
        if (n.kind === "vm" && n.seed_exists) tgl = `<button class="tgl seed" type="button" title="Copy this VM's seed (nvr) directory"></button>`;
        if (n.kind === "tool") tgl = `<button class="tgl own" type="button" title="Borrow the source's outputs, or own the tool: copy it and its sources and build it here"></button>`;
        const sub = n.kind === "binary" ? n.sub : (n.sub || n.label);
        h += `<div class="row${ref ? " ref" : ""}" data-id="${esc(n.id)}" data-text="${esc((n.label + " " + (n.file || "") + " " + (n.tags || []).join(" ") + " " + (n.sub || "")).toLowerCase())}">`
          + (ref ? "" : `<input type="checkbox" aria-label="${esc(n.label)}">`)
          + `<span class="nm">${esc(n.kind === "vm" ? n.vm_id : n.kind === "binary" || n.kind === "setting" ? n.label : n.file.replace(/^__testlist__/, ""))}`
          + `<span class="sub">${esc(n.kind === "list" || n.kind === "tool" ? n.label : sub)} ${chips.join(" ")}</span><span class="need"></span></span>${tgl}</div>`;
      }
      h += `</details>`;
    }
    $("cmp-tree").innerHTML = h + `</div>`;
  }
  function updateTree() {
    const p = S.plan;
    for (const r of $("cmp-tree").querySelectorAll(".row")) {
      const n = S.byId[r.dataset.id], st = stateOf(n.id);
      r.hidden = !!S.filter && !r.dataset.text.includes(S.filter);
      const need = r.querySelector(".need");
      if (n.kind === "binary") {
        need.textContent = isOn(st) ? "used by the selection" : "";
        continue;
      }
      const cb = r.querySelector("input");
      cb.checked = isOn(st);
      cb.disabled = st === "pull" || (st === "borrow" && !S.picked.has(n.id));
      const by = p && p.pulled[n.id];
      need.textContent = !S.picked.has(n.id) && by ? `needed by ${S.byId[by] ? (S.byId[by].file || S.byId[by].label) : by}` : "";
      const seed = r.querySelector(".seed");
      if (seed) { seed.hidden = !isOn(st); seed.textContent = S.seedOff.has(n.id) ? "seed ✗" : "seed ✓"; }
      const own = r.querySelector(".own");
      if (own) { own.hidden = !isOn(st); own.textContent = S.own.has(n.id) ? "own" : "borrow"; own.classList.toggle("borrow", !S.own.has(n.id)); }
    }
    for (const d of $("cmp-tree").querySelectorAll("details.grp")) {
      const rows = [...d.querySelectorAll(".row")];
      const on = rows.filter(r => isOn(stateOf(r.dataset.id))).length;
      d.querySelector(".cnt").textContent = `${on} / ${rows.length}`;
      d.hidden = !!S.filter && rows.every(r => r.hidden);
      if (S.filter && !d.hidden) d.open = true;
      const g = d.querySelector(".gall");
      if (g) { g.checked = rows.length > 0 && on === rows.length; g.indeterminate = on > 0 && on < rows.length; }
    }
  }
  function onTreeChange(e) {
    const t = e.target; if (t.type !== "checkbox") return;
    const row = t.closest(".row");
    if (row) { clickNode(row.dataset.id); return; }
    const rows = [...t.closest("details").querySelectorAll(".row")].filter(r => !r.hidden);
    for (const r of rows) { if (t.checked) S.picked.add(r.dataset.id); else S.picked.delete(r.dataset.id); }
    refresh();
  }
  function onTreeClick(e) {
    const t = e.target;
    if (t.classList.contains("gall")) e.stopPropagation();
    if (!t.classList.contains("tgl")) return;
    const id = t.closest(".row").dataset.id;
    const set = t.classList.contains("seed") ? S.seedOff : S.own;
    if (set.has(id)) set.delete(id); else set.add(id);
    refresh();
  }

  // ---------------------------------------------------------------- chart
  const W = 204, H = 38, HT = 52, GAP = 8, LX = [14, 250, 486, 722, 958], TOP = 58, VW = 1176;
  function visible() {
    const vis = new Set(), active = new Set(S.graph.nodes.filter(n => isOn(stateOf(n.id))).map(n => n.id));
    for (const n of S.graph.nodes) if (n.kind !== "list" || active.has(n.id)) vis.add(n.id);
    // a few not-chosen testlists that use something chosen: what else could come along
    const ghosts = [];
    for (const e of S.graph.edges) {
      const to = S.byId[e.to];
      if (to.kind === "list" && !active.has(e.to) && active.has(e.from) && e.kind !== "bin" && !ghosts.includes(e.to)) ghosts.push(e.to);
    }
    ghosts.slice(0, MAX_GHOSTS).forEach(g => vis.add(g));
    const lists = S.graph.nodes.filter(n => n.kind === "list");
    return { vis, hidden: lists.filter(n => !vis.has(n.id)).length };
  }
  function trunc(s, n) { s = String(s || ""); return s.length > n ? s.slice(0, n - 1) + "…" : s; }
  function drawChart() {
    const { vis, hidden } = visible();
    const pos = {};
    let maxY = TOP + H;
    LANES.forEach(([kind], i) => {
      let y = TOP;
      const items = S.graph.nodes.filter(n => n.kind === kind && vis.has(n.id))
        .sort((a, b) => (isOn(stateOf(b.id)) - isOn(stateOf(a.id))) || a.id.localeCompare(b.id));
      for (const n of items) { const h = kind === "binary" || kind === "tool" ? HT : H; pos[n.id] = { x: LX[i], y, h }; y += h + GAP; }
      if (kind === "list" && hidden) y += 18;
      maxY = Math.max(maxY, y);
    });
    const h = maxY + 8;
    const src = S.graph.container, tgt = $("cmp-name").value.trim() || "the new container";
    let s = `<defs>
      <marker id="cmp-ar-on" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto"><path class="mk-on" d="M0 0L8 4L0 8z"/></marker>
      <marker id="cmp-ar-off" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto"><path class="mk-off" d="M0 0L8 4L0 8z"/></marker>
      <marker id="cmp-ar-x" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto"><path class="mk-x" d="M0 0L8 4L0 8z"/></marker>
      <pattern id="cmp-hatch" width="7" height="7" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect class="hatch-bg" width="7" height="7"/><line class="hatch-ln" x1="0" y1="0" x2="0" y2="7"/></pattern></defs>`;
    LANES.forEach(([, name], i) => {
      s += `<rect class="lane-bg" x="${LX[i] - 8}" y="30" width="${W + 16}" height="${h - 32}" rx="4"/>`;
      s += `<text class="lane-h" x="${LX[i]}" y="50">${name}</text>`;
    });
    const bx = LX[2] - 14;
    s += `<rect class="own-box" x="${bx}" y="4" width="${VW - bx - 2}" height="${h - 6}" rx="6"/>`;
    s += `<text class="own-t" x="${bx + 10}" y="20">Copied into ${esc(tgt)}</text>`;
    s += `<text class="ext-t" x="${LX[0]}" y="20">Stays in ${esc(src)}</text>`;
    for (const e of S.graph.edges) {
      const a = pos[e.from], b = pos[e.to]; if (!a || !b) continue;
      const fs = stateOf(e.from), on = isOn(fs) && isOn(stateOf(e.to));
      if (e.kind === "bin" && !on) continue;
      const x = on && (S.byId[e.from].kind === "binary" || fs.includes("borrow"));
      const x1 = a.x + W, y1 = a.y + a.h / 2, x2 = b.x - 2, y2 = b.y + b.h / 2;
      if (x2 <= x1) continue;
      const dx = Math.max(40, (x2 - x1) * 0.5);
      s += `<path class="edge ${KIND[e.kind][1]}${on ? " on" : ""}${x ? " x" : ""}" d="M${x1} ${y1} C${x1 + dx} ${y1} ${x2 - dx} ${y2} ${x2} ${y2}" marker-end="url(#cmp-ar-${on ? (x ? "x" : "on") : "off"})"><title>${esc(S.byId[e.from].label)} → ${esc(S.byId[e.to].label)}: ${KIND[e.kind][0]} ${esc(e.label)}</title></path>`;
    }
    for (const n of S.graph.nodes) {
      const q = pos[n.id]; if (!q) continue;
      const st = stateOf(n.id), on = isOn(st);
      const name = n.kind === "vm" ? n.vm_id : n.kind === "list" || n.kind === "tool" ? n.file.replace(/^__testlist__/, "").replace(/\.py$/, "") : n.label;
      const desc = n.kind === "binary" ? n.sub : n.kind === "list" || n.kind === "tool" ? n.label : n.sub;
      s += `<g class="node ${st}" data-id="${esc(n.id)}" tabindex="0" role="button" aria-label="${esc(name)}: ${esc(st)}">`
        + `<rect class="box" x="${q.x}" y="${q.y}" width="${W}" height="${q.h}" rx="4"/>`;
      let ty = q.y + 16;
      if (q.h === HT) {
        let tag, stt = null;
        if (n.kind === "binary") { tag = REF[n.ref] || "BINARY"; stt = n.state; }
        else { tag = !on ? "TOOL" : st.includes("borrow") ? "BORROWED OUTPUTS" : "OWNED · COPIED"; if (st.includes("borrow") || !on) stt = toolState(n); }
        s += `<text class="tag" x="${q.x + 9}" y="${q.y + 14}">${tag}</text>`;
        if (stt) s += `<text class="st-${stt}" text-anchor="end" x="${q.x + W - 8}" y="${q.y + 14}">${ST[stt]}</text>`;
        ty = q.y + 31;
      }
      s += `<text x="${q.x + 9}" y="${ty}">${esc(trunc(name, 26))}</text>`
        + `<text class="s" x="${q.x + 9}" y="${ty + 15}">${esc(trunc(desc, 34))}</text>`;
      if ((n.generated || n.problem) && q.h === H) s += `<circle class="wdot" cx="${q.x + W - 9}" cy="${q.y + 9}" r="4"><title>${esc(n.problem || "generated by " + n.generated)}</title></circle>`;
      s += `<title>${esc(n.why || n.problem || n.path || n.sub || n.label)}</title></g>`;
    }
    if (hidden) {
      const y = Math.max(...Object.values(pos).filter((_, i) => true).map(p => p.x === LX[4] ? p.y + p.h : TOP), TOP) + 14;
      s += `<text class="more-t" x="${LX[4]}" y="${y}">+${hidden} more testlists in the list on the left</text>`;
    }
    const svg = $("cmp-chart");
    svg.setAttribute("viewBox", `0 0 ${VW} ${h}`);
    svg.innerHTML = s;
  }
  function legend() {
    let h = "";
    for (const [k, [label, cls]] of Object.entries(KIND)) h += `<span><svg viewBox="0 0 34 8" aria-hidden="true"><path class="edge on ${cls}" d="M1 4H33"/></svg>${esc(label)}</span>`;
    h += `<span><svg viewBox="0 0 34 8" aria-hidden="true"><path class="edge on x" d="M1 4H33"/></svg>borrowed / referenced</span>`;
    h += `<span>solid = chosen · dashed = pulled in · dotted = available · hatched = stays in the source</span>`;
    $("cmp-legend").innerHTML = h;
  }

  // ---------------------------------------------------------------- preview
  const mb = n => n >= 1e6 ? `${(n / 1e6).toFixed(1)} MB` : n >= 1e3 ? `${Math.round(n / 1e3)} kB` : `${n} B`;
  function drawPreview() {
    const p = S.plan;
    if (!p) { $("cmp-files").textContent = "…"; return; }
    const t = p.target, lines = [`<span class="dir">sourcedir/${esc(t.dirname)}/</span>`];
    if (!p.copied.length) lines.push(`  <span class="dim">(nothing chosen yet)</span>`);
    else {
      lines.push(`<span class="add">+ __testparent__.py</span>`);
      for (const f of p.files) {
        const rel = f.dst.startsWith(t.dir) ? f.dst.slice(t.dir.length + 1) : f.dst;
        const tag = f.kind === "seed" ? "  (VM seed)" : f.kind === "input" ? `  (used by ${f.by})` : f.kind === "plan" ? "  (step templates)" : "";
        lines.push(`<span class="add">+ ${esc(rel)}${f.dir ? "/" : ""}</span><span class="dim">  ${mb(f.size)}${esc(tag)}</span>`);
      }
    }
    $("cmp-files").innerHTML = lines.join("\n");
    $("cmp-size").textContent = p.copied.length ? `· ${mb(p.total_bytes)}` : "";

    const R = [];
    for (const x of p.pins) R.push(`<li><span class="st ${x.state}" title="${esc(x.why)}">${ST[x.state] || ""}</span><span class="nm"><code>slot ${esc(x.slot)} · ${esc(x.output_key)} · ${esc(x.platform)} → build #${x.build_id}</code></span><small>Borrowed pin, owned by ${esc(x.owner)}, read-only here.</small>${x.state !== "current" ? `<small>${esc(x.why)}</small>` : ""}</li>`);
    for (const x of p.tool_refs) R.push(`<li><span class="st ${x.state}" title="${esc(x.why)}">${ST[x.state] || ""}</span><code>{${esc(x.token)}} → ${x.tool_id ? "tool #" + x.tool_id : "not built yet"}</code><small>Output of ${esc(S.byId[x.node].file)} in ${esc(x.owner)}, read-only here.</small>${x.state !== "current" ? `<small>${esc(x.why)}</small>` : ""}</li>`);
    for (const x of p.binaries) R.push(`<li><code>${esc(x.path)}</code><small>${esc(S.byId[x.node].sub)}${x.owner ? ` (${esc(x.owner)})` : ""}; copied testlists keep pointing at it.</small></li>`);
    $("cmp-refs").innerHTML = R.join("") || `<li class="cmp-empty" style="border:0;padding:0">Nothing borrowed.</li>`;

    let paths = "";
    if (p.rewrites.length) paths += `<details><summary>${p.rewrites.length} path rewrite(s) in the copies</summary><table>${p.rewrites.map(r => `<tr><td>${esc(r.file.replace(/^__testlist__/, ""))}<br><code>${esc(r.key)}</code></td><td><s>${esc(r.old)}</s><br><code>${esc(r.new)}</code><br>${esc(r.why)}</td></tr>`).join("")}</table></details>`;
    if (p.kept.length) paths += `<details><summary>${p.kept.length} path(s) stay on the source</summary><table>${p.kept.map(k => `<tr><td>${esc(k.file.replace(/^__testlist__/, ""))}<br><code>${esc(k.key)}</code></td><td><code>${esc(k.path)}</code><br>${esc(k.reason)}</td></tr>`).join("")}</table></details>`;
    const par = p.parent, keys = ["modifiers", "run_groups", "cascades"].filter(k => par[k]).map(k => `${k}: ${Object.keys(par[k]).join(", ")}`);
    if (p.copied.length) paths += `<details><summary>New __testparent__.py</summary><table><tr><td><code>name</code></td><td><code>${esc(par.name)}</code> → container <code>${esc(t.container)}</code></td></tr>${keys.map(k => `<tr><td colspan="2"><code>${esc(k)}</code></td></tr>`).join("")}<tr><td colspan="2">${esc(Object.keys(par).filter(k => !["name", "archtype", "platform", "description", "modifiers", "run_groups", "cascades"].includes(k)).join(", "))} copied from the source</td></tr></table></details>`;
    $("cmp-paths").innerHTML = paths;

    $("cmp-checks").innerHTML = p.checks.map(c => `<li class="${c.level}">${esc(c.text)}${c.detail ? `<small>${esc(c.detail)}</small>` : ""}</li>`).join("");
    const errs = p.checks.filter(c => c.level === "error").length, warns = p.checks.filter(c => c.level === "warn").length;
    const nb = p.pins.length + p.tool_refs.length;
    $("cmp-gocount").textContent = `${p.copied.length} item${p.copied.length === 1 ? "" : "s"}${nb ? ` · ${nb} borrowed` : ""}${warns ? ` · ${warns} warning${warns === 1 ? "" : "s"}` : ""}`;
    $("cmp-go").disabled = S.busy || errs > 0;
    $("cmp-go").title = errs ? "Fix the red items under Check before creating" : "";
  }

  function render() {
    if (!S.graph) return;
    updateTree();
    drawChart();
    drawPreview();
  }

  // ---------------------------------------------------------------- create
  async function create() {
    if (S.busy || !S.plan || !S.plan.ok) return;
    S.busy = true; $("cmp-go").disabled = true; $("cmp-go").firstChild.textContent = "Creating… ";
    const box = $("cmp-result");
    try {
      const out = await post("/api/v1/compose", payload());
      const fails = out.failed_loads || [];
      box.className = "cmp-result" + (fails.length ? " bad" : "");
      box.innerHTML = `<b>Created <a href="/test/${encodeURIComponent(out.container)}">${esc(out.container)}</a></b> in <code>${esc(out.dir)}</code>: `
        + `${out.loaded} testlist${out.loaded === 1 ? "" : "s"} loaded, ${out.pins.length} borrowed pin(s), ${out.tool_refs.length} borrowed tool output(s)`
        + (out.project ? `, in project ${esc(out.project.name)}` : "") + "."
        + (fails.length ? `<br>Failed to load: ${fails.map(f => `<code>${esc(f.module)}</code> ${esc(f.error)}`).join("; ")}` : "")
        + ` <a href="/cloneproj?source=${encodeURIComponent($("cmp-src").value)}">Compose another</a>`;
      box.hidden = false;
      box.scrollIntoView({ behavior: "smooth", block: "nearest" });
      $("cmp-go").firstChild.textContent = "Created ";
    } catch (e) {
      box.className = "cmp-result bad";
      box.innerHTML = `<b>Not created.</b> ${esc(e.message)}`;
      box.hidden = false;
      S.busy = false;
      $("cmp-go").firstChild.textContent = "Create ";
      preview();
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
