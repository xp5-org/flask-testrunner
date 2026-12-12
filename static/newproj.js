// /newproj page. The server counts and decides: patterns, patterns/options and patterns/targets fill the choices,
// newproj/preview checks every change, newproj creates, then the launch testlist runs once. This file only renders.
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  // backend: "" any emulator that fits, "host" none, else one emulator. target: {test, machine} | {template, values} | null
  const S = { overview: null, options: null, targets: null, role: "none", backend: "", needs: new Set(), target: null,
              starter: "", src: "", gitToken: "", extras: new Set(), timer: null, seq: 0, tseq: 0, busy: false };

  async function api(url, opts) {
    const r = await fetch(url, opts);
    const b = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error((b.error || {}).message || r.statusText);
    return b.data;
  }
  const post = (url, body) => api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const later = fn => { clearTimeout(S.timer); S.timer = setTimeout(fn, 250); };
  const arch = () => $("np-arch").value.trim();
  const roleKind = () => (S.overview.roles.find(r => r.id === S.role) || {}).kind;

  async function init() {
    let projs;
    try {
      [S.overview, projs] = await Promise.all([api("/api/v1/patterns"), api("/api/v1/projects")]);
    } catch (e) { $("np-roles").innerHTML = `<p class="cmp-empty">Couldn't load patterns: ${esc(e.message)}</p>`; return; }
    const o = S.overview;
    $("np-archs").innerHTML = Object.keys(o.archs).sort((a, b) => o.archs[b].tests - o.archs[a].tests)
      .map(a => `<option value="${esc(a)}">`).join("");
    $("np-proj").innerHTML = `<option value="">none</option>`
      + projs.projects.map(p => `<option value="${p.id}">${esc(p.name)}</option>`).join("") + `<option value="new">New…</option>`;
    $("np-roles").innerHTML = o.roles.map(r => `<label class="np-opt"><input type="radio" name="np-role" value="${esc(r.id)}"${r.id === S.role ? " checked" : ""}>
      <span>${esc(r.label)}<small>${esc(r.say)}</small></span>
      <span class="cnt">${r.kind ? `${r.tests} testlists in ${r.containers} containers` : ""}</span></label>`).join("");
    $("np-needs").innerHTML = Object.entries(o.needs).map(([k, label]) =>
      `<label><input type="checkbox" value="${esc(k)}"> ${esc(label)}</label>`).join("");
    $("np-patterns").innerHTML = o.patterns.map(g => `<div class="row ref"><span class="nm">${esc((g.says || g.parts).join(" + "))}
      <span class="sub">${g.size}, ${g.containers} containers: ${g.examples.map(c => `<a href="/test/${esc(c)}">${esc(c)}</a>`).join(", ")}</span></span></div>`).join("");

    $("np-roles").addEventListener("change", e => { S.role = e.target.value; loadOptions(); });
    $("np-needs").addEventListener("change", e => { e.target.checked ? S.needs.add(e.target.value) : S.needs.delete(e.target.value); loadOptions(); });
    $("np-arch").addEventListener("input", () => { fillSections(); later(loadOptions); });
    $("np-platform").addEventListener("input", () => later(loadOptions));
    for (const id of ["np-name", "np-desc", "np-projname", "np-src-path"]) $(id).addEventListener("input", () => later(preview));
    $("np-proj").addEventListener("change", () => { $("np-projname-wrap").hidden = $("np-proj").value !== "new"; preview(); });
    $("np-backends").addEventListener("change", e => { if (e.target.name === "np-backend") { S.backend = e.target.value; S.target = null; loadOptions(); } });
    $("np-backends").addEventListener("click", e => { const a = e.target.closest("a.np-count"); if (a) { e.preventDefault(); loadUses(a.dataset.b, a.dataset.n); } });
    $("np-targets").addEventListener("change", onTarget);
    $("np-targets").addEventListener("input", e => { if (e.target.dataset.key && S.target && S.target.template) { S.target.values[e.target.dataset.key] = e.target.value; later(preview); } });
    $("np-starters").addEventListener("change", e => { S.starter = e.target.value; preview(); });
    $("np-source").addEventListener("change", e => { if (e.target.name === "np-src") { S.src = e.target.value; preview(); } });
    $("np-git-inspect").addEventListener("click", inspectGit);
    $("np-examples").addEventListener("change", e => { e.target.checked ? S.extras.add(e.target.value) : S.extras.delete(e.target.value); preview(); });
    $("np-go").addEventListener("click", create);
    preview();
  }

  function fillSections() {
    const a = S.overview.archs[arch().toLowerCase()];
    $("np-platforms").innerHTML = a ? a.sections.map(p => `<option value="${esc(p)}">`).join("") : "";
  }

  async function loadOptions() {
    const renderRole = () => { $("np-starter-wrap").hidden = !roleKind(); };
    if (!arch()) { renderRole(); preview(); return; }
    const q = new URLSearchParams({ arch: arch(), platform: $("np-platform").value.trim(), need: [...S.needs].join(","),
                                    role: S.role, backend: S.backend === "host" ? "" : S.backend,
                                    near: (S.target && S.target.test) || "" });
    const seq = ++S.seq;
    let o;
    try { o = await api("/api/v1/patterns/options?" + q); } catch (e) { $("np-backends").innerHTML = `<p class="cmp-empty">${esc(e.message)}</p>`; return; }
    if (seq !== S.seq) return;
    S.options = o;
    $("np-scope").textContent = `${o.tests_in_scope} ${o.asked.arch} testlists, ${o.host_only_tests} with no emulator`;
    const needs = o.asked.need;
    const count = (b, n, text) => `<a class="np-count" href="#" data-b="${esc(b)}" data-n="${esc(n)}">${text}</a>`;
    const cell = (b, n) => { const x = b.needs[n];
      return `<span class="np-by-${x.by}">${x.by === "none" ? "none" : `${count(b.backend, n, `${x.tests} use it`)}, ${x.passing} pass`}${x.by === "rule" ? ", rule" : ""}</span>`; };
    const radio = (v, label) => `<input type="radio" name="np-backend" value="${esc(v)}"${S.backend === v ? " checked" : ""} aria-label="${esc(label)}">`;
    $("np-backends").innerHTML = `<table class="np-table"><tr><th></th><th>Emulator</th><th>Testlists</th>${needs.map(n => `<th>${esc(n)}</th>`).join("")}<th></th></tr>`
      + `<tr><td>${radio("", "any")}</td><td>any that fits</td><td></td>${needs.map(() => "<td></td>").join("")}<td></td></tr>`
      + o.backends.map(b => `<tr class="${b.fits ? "" : "nofit"}"><td>${radio(b.backend, b.backend)}</td>
          <td><b>${esc(b.backend)}</b></td><td>${count(b.backend, "", `${b.tests} in ${b.containers} containers`)}, ${b.passing} pass</td>
          ${needs.map(n => `<td>${cell(b, n)}</td>`).join("")}<td>${b.fits ? "fits" : esc(b.why.join("; "))}</td></tr>`).join("")
      + `<tr><td>${radio("host", "none")}</td><td>none, host only</td><td>${count("host", "", String(o.host_only_tests))}</td>${needs.map(() => "<td></td>").join("")}<td></td></tr></table>`;
    $("np-rules").innerHTML = o.rules.map(r => `<div class="np-rule">${esc(r.say)}</div>`).join("")
      + o.rule_vs_count.map(t => `<div class="np-note">${esc(t)}</div>`).join("");
    renderRole();
    renderStarters();
    renderExtras();
    await loadTargets();
    preview();
  }

  async function loadUses(b, n) {
    const q = new URLSearchParams({ arch: arch(), backend: b, need: n || "" });
    let u;
    try { u = await api("/api/v1/patterns/uses?" + q); } catch (e) { $("np-uses").innerHTML = `<p class="cmp-empty">${esc(e.message)}</p>`; return; }
    $("np-uses").innerHTML = `<details class="grp" open><summary>${u.count} ${esc(arch())} testlists on ${esc(b)}${n ? ` using ${esc(n)}` : ""}</summary>`
      + u.tests.map(t => `<div class="row"><span class="nm"><a href="/testbuilder/${esc(t.test)}" target="_blank">${esc(t.test)}</a>
          <span class="chip ${t.status === "PASS" ? "st-current" : ""}">${esc(t.status || "no result")}</span>
          <span class="sub">${esc(t.function)}</span></span></div>`).join("") + "</details>";
  }

  async function loadTargets() {
    if (S.backend === "host") {
      S.target = null;
      $("np-targets").innerHTML = `<p class="cmp-empty">No emulator: the starter testlist of step 3 is what the check run runs.</p>`;
      return;
    }
    const fitting = S.backend ? [S.backend] : S.options.backends.filter(b => b.fits).map(b => b.backend);
    const q = new URLSearchParams({ arch: arch(), need: [...S.needs].join(","), backend: fitting.join(",") });
    const seq = ++S.tseq;
    let t;
    try { t = await api("/api/v1/patterns/targets?" + q); } catch (e) { $("np-targets").innerHTML = `<p class="cmp-empty">${esc(e.message)}</p>`; return; }
    if (seq !== S.tseq) return;
    S.targets = t;
    if (S.target && S.target.test && !t.units.some(u => u.test === S.target.test)) S.target = null;
    const on = v => S.target && (S.target.test === v || S.target.template === v) ? " checked" : "";
    const units = t.units.map(u => `<label class="np-opt"><input type="radio" name="np-target" value="u:${esc(u.test)}"${on(u.test)}>
        <span><b>${esc(u.machine || u.function)}</b> <span class="chip ${u.status === "PASS" ? "st-current" : ""}">${esc(u.status || "no result")}</span>
        ${u.health !== "ok" ? `<span class="chip">${esc(u.health)}</span>` : ""} ${u.needs.map(n => `<span class="chip ref">${esc(n)}</span>`).join(" ")}
        <small>${esc(u.backend)} ${esc(u.kind)}, ${esc(u.test)}, ${u.steps} steps
          <a href="/testbuilder/${esc(u.test)}" target="_blank">open</a></small></span></label>`).join("");
    const tpls = t.templates.map(x => `<label class="np-opt"><input type="radio" name="np-target" value="t:${esc(x.backend)}"${on(x.backend)}>
        <span>New ${esc(x.label)} VM config from its template<small>${esc(x.description || `${x.module}.VM_TEMPLATE, started by ${x.start_action}`)}</small></span></label>`
      + (S.target && S.target.template === x.backend ? `<div class="np-tpl-fields">${x.fields.map(f =>
          `<label class="cmp-field">${esc(f.label)} <input data-key="${esc(f.key)}" size="22" value="${esc(f.key in S.target.values ? S.target.values[f.key] : f.default)}"
            placeholder="${esc(f.placeholder || "")}"></label>`).join("")}</div>` : "")).join("");
    $("np-targets").innerHTML = (units || `<p class="cmp-empty">Nothing of this archtype starts ${esc(fitting.join(" or ") || "an emulator that fits")} yet.</p>`)
      + (tpls ? `<div class="np-sub">Or a new machine</div>${tpls}` : "");
  }

  function onTarget(e) {
    if (e.target.name !== "np-target") return;
    const v = e.target.value;
    if (v.startsWith("u:")) {
      const u = S.targets.units.find(x => x.test === v.slice(2));
      S.target = { test: u.test, machine: u.machine };
      if (roleKind()) { S.starter = ""; loadOptions(); return; }     // starters from this unit's container come first
    } else {
      S.target = { template: v.slice(2), values: {} };
      loadTargets();
    }
    preview();
  }

  function renderStarters() {
    const rows = (S.options && S.options.role_examples) || [];
    if (!roleKind()) { S.starter = ""; return; }
    if (!rows.some(e => e.test === S.starter)) S.starter = rows.length ? rows[0].test : "";
    $("np-starters").innerHTML = rows.map(e => `<label class="np-opt"><input type="radio" name="np-starter" value="${esc(e.test)}"${e.test === S.starter ? " checked" : ""}>
        <span>${esc(e.test)} <span class="chip ${e.status === "PASS" ? "st-current" : ""}">${esc(e.status || "no result")}</span>
        <small>${esc(e.function)}, ${e.steps} steps${S.target && S.target.test === e.test ? ", the launch is cut from a copy of it" : ""}
          <a href="/testbuilder/${esc(e.test)}" target="_blank">open</a></small></span></label>`).join("")
      || `<p class="cmp-empty">No testlist of this role exists yet.</p>`;
  }

  function renderExtras() {
    const seen = new Set(), rows = [];
    for (const b of S.options.backends) for (const e of b.examples) if (!seen.has(e.test)) { seen.add(e.test); rows.push(e); }
    for (const t of S.extras) if (!seen.has(t)) rows.push({ test: t, function: "picked earlier", status: "", needs: [] });
    $("np-examples").innerHTML = rows.map(e => `<label class="row"><input type="checkbox" value="${esc(e.test)}"${S.extras.has(e.test) ? " checked" : ""}>
        <span class="nm">${esc(e.test)} <span class="chip ${e.status === "PASS" ? "st-current" : ""}">${esc(e.status || "no result")}</span>
        ${e.needs.map(n => `<span class="chip ref">${esc(n)}</span>`).join(" ")}<span class="sub">${esc(e.function)}</span></span></label>`).join("")
      || `<p class="cmp-empty">Pick an emulator first.</p>`;
  }

  async function inspectGit() {
    const url = $("np-git-url").value.trim();
    $("np-git-info").textContent = "inspecting…";
    try {
      const g = await post("/api/v1/git/inspect", { url });
      S.gitToken = g.token; S.src = "git";
      document.querySelector('input[name="np-src"][value="git"]').checked = true;
      $("np-git-info").textContent = `${g.branch} ${g.commit}, ${g.file_count} files, ${(g.tree_bytes / 1e6).toFixed(1)} MB`;
    } catch (e) { S.gitToken = ""; $("np-git-info").textContent = e.message; }
    preview();
  }

  function source() {
    if (!roleKind() || !S.src) return null;
    if (S.src === "git") return { git: S.gitToken };
    if (S.src === "empty") return { empty: true };
    return { path: $("np-src-path").value.trim() };
  }

  function body() {
    const proj = $("np-proj").value;
    return { name: $("np-name").value.trim(), archtype: arch(), platform: $("np-platform").value.trim(),
             description: $("np-desc").value.trim(), role: S.role, target: S.backend === "host" ? null : S.target,
             starter: roleKind() ? S.starter : "", source: source(), examples: [...S.extras],
             project: proj === "new" ? { new: $("np-projname").value.trim() } : proj ? { id: Number(proj) } : null };
  }

  async function preview() {
    let p;
    try { p = await post("/api/v1/newproj/preview", body()); } catch (e) { $("np-checks").innerHTML = `<li class="error">${esc(e.message)}</li>`; return; }
    $("np-checks").innerHTML = p.checks.map(c => `<li class="${c.level}">${esc(c.text)}${c.detail ? `<small>${esc(c.detail)}</small>` : ""}</li>`).join("");
    const l = p.launch;
    $("np-launch-id").textContent = l ? `${l.test}, from ${l.from}${l.cell ? `, cell ${l.cell}` : ""}` : "";
    $("np-launch").innerHTML = l ? (l.steps.length ? l.steps.map(s => `<li>${esc(s.action)} <small>${esc(s.title)}</small></li>`).join("")
                                   : `<li>the starter testlist as it is</li>`) : `<li>nothing picked</li>`;
    $("np-parent").textContent = JSON.stringify(p.parent, null, 1);
    $("np-size").textContent = p.total_bytes ? `${(p.total_bytes / 1e6).toFixed(1)} MB` : "";
    $("np-files").textContent = [`sourcedir/${p.target.dirname}/__testparent__.py`]
      .concat(p.files.map(f => f.dst.replace(p.target.dir, `sourcedir/${p.target.dirname}`) + (f.dir || f.mkdir || f.git ? "/" : "")
        + (f.git ? "  checked out from git" : ""))).join("\n");
    $("np-refs").innerHTML = p.pins.map(x => `<li>Pin ${esc(x.slot)}, build ${esc(x.build_id)}<small>from ${esc(x.owner)}</small></li>`)
      .concat(p.tool_refs.map(x => `<li>{${esc(x.token)}} <span class="st ${esc(x.state)}">${esc(x.state)}</span><small>from ${esc(x.owner)}</small></li>`)).join("")
      || `<li>nothing borrowed</li>`;
    $("np-go").disabled = !p.ok || S.busy;
  }

  async function create() {
    S.busy = true; $("np-go").disabled = true;
    const box = $("np-result");
    try {
      const out = await post("/api/v1/newproj", body());
      box.className = "cmp-result"; box.hidden = false;
      box.innerHTML = `Created <a href="/test/${esc(out.container)}"><b>${esc(out.container)}</b></a> in ${esc(out.dir)}. `
        + `Testlists: ${out.tests.map(t => `<a href="/testbuilder/${esc(t)}">${esc(t)}</a>`).join(", ") || "none loaded"}.`
        + (out.failed_loads.length ? ` ${out.failed_loads.length} failed to load.` : "");
      S.extras.clear(); S.gitToken = "";
      if (out.check_run) {
        const r = await post("/api/v1/runs", out.check_run);
        follow(r.run_id, out);
      }
    } catch (e) {
      box.className = "cmp-result bad"; box.hidden = false; box.textContent = e.message;
    }
    S.busy = false;
    preview();
  }

  async function follow(runId, out) {
    $("np-run-panel").hidden = false;
    const el = $("np-run"), test = out.check_run.test;
    let row;
    try { row = await api(`/api/v1/runs/${encodeURIComponent(runId)}`); } catch (e) { el.textContent = e.message; return; }
    const step = row.progress ? ` at step ${row.progress.step || ""} ${esc(row.progress.step_name || "")}` : "";
    const report = row.report_path ? ` <a href="/reports/${esc(row.report_path)}" target="_blank">report</a>` : "";
    if (row.status === "running") {
      el.innerHTML = `<b>${esc(test)}</b> ${esc(row.queue_state || "running")}${row.host ? ` on ${esc(row.host)}` : ""}${step}…`;
      setTimeout(() => follow(runId, out), 3000);
      return;
    }
    if (row.queue_state === "pass") {
      el.innerHTML = `<div class="np-ready">The launch passed: the machine came up.${report}
        Hand over <a href="/test/${esc(out.container)}">${esc(out.container)}</a>; add the project's own steps after the wait in
        <a href="/testbuilder/${esc(test)}">${esc(test)}</a>.</div>`;
    } else {
      el.innerHTML = `<div class="np-failed">The launch ended ${esc(row.queue_state || row.status)}.${report}
        Fix it in <a href="/testbuilder/${esc(test)}">${esc(test)}</a> before handing the project over.</div>`
        + (row.failure ? `<pre>${esc(JSON.stringify(row.failure, null, 1).slice(0, 4000))}</pre>` : "")
        + (row.error ? `<pre>${esc(row.error)}</pre>` : "");
    }
  }

  init();
})();
