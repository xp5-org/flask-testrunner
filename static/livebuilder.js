/* livebuilder.js -- the testbuilder's dual mode.

   OFFLINE EDIT  the editor edits whichever version of the test is ACTIVE:
                 the .py (last-known-good) or its draft. Switching the active
                 version is refused while that test is running.
   LIVE RUN      shown when a run of the selected test is live. The step list
                 comes from the run's session (what ran, what is next, the
                 pending draft queue); every edit is written to the draft and
                 the run picks it up at its next step boundary. The lower
                 right pane shows the run's instances, OCR previews and a
                 send-keys box that runs real steps inside the suspended run.

   SNAPSHOTS     QEMU tests only. Offline: a per-step "snap" checkbox beside
                 the pause one, plus the testlist's global switch
                 (CONFIG snapshots / snapshot_every_step). Live: a strip under
                 the control bar showing every snapshot the run has taken
                 against the plan; while suspended, clicking one (or ◀ / ▶)
                 rolls the guest -- and, per the mode picker, the step cursor
                 -- back or forward to it (control goto_snap, runsession.py
                 SNAPSHOT TIMELINE). ⏮/⏭ on a step moves the steps only.

   Loaded after testbuilder.html's own script; it wraps a few of that
   script's functions (render, selectStep, saveAndSync, addStep, sendSteps,
   updateFields) rather than forking them, so offline editing keeps working
   exactly as before when no draft/live run is involved.
*/
(function () {
"use strict";

const API = "/api/v1";
const POLL_MS = 1500;
const RUN_REFRESH_MS = 3000;       // viewer refresh while a step is executing
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;")
                                    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");

async function api(path, opts = {}) {
    const init = {headers: {"Content-Type": "application/json"}, ...opts};
    if (init.body && typeof init.body !== "string") init.body = JSON.stringify(init.body);
    const r = await fetch(API + path, init);
    let j = {};
    try { j = await r.json(); } catch (e) {}
    if (!r.ok || j.error) {
        const msg = (j.error && j.error.message) || `${r.status} ${r.statusText}`;
        const err = new Error(msg); err.status = r.status; err.code = j.error && j.error.code;
        err.detail = j.error || {}; throw err;
    }
    return j.data;
}

const Live = {
    on: false,              // showing the live view
    userOffline: null,      // run_id the user explicitly left live view for
    session: null,          // latest session snapshot for the SELECTED test
    draft: null,            // draft summary (null = no draft)
    draftDoc: null,         // full draft payload (steps) when loaded
    running: false,         // a run of the selected test is live
    selUid: null,           // selected step in the live view
    instances: [],          // run instances (liveview entries)
    instSel: null,          // selected instance id ("run:box86_1")
    keys: [],               // queued special keys
    shotKey: null,          // what the viewer last captured for (hold policy)
    lastShotAt: 0,
    ocr: null,              // last OCR preview result shown in the viewer
    reportView: false,      // offline: show the selected step's shot from the latest report (default OFF)
    reportSeq: 0,           // drops out-of-order report-shot responses
    ab: null,               // GET /tests/<id>/ab for the selected test (kind null = no A/B)
    slot: "",               // A/B toggle: one of the container's build_slots -- what Run launches / report view shows
    cropDrag: null,
};
window.Live = Live;

const mod = () => DOM.testListSel.value;

/* ── wrapping the editor ─────────────────────────────────────────────── */

const orig = {
    render: window.render, selectStep: window.selectStep, saveAndSync: window.saveAndSync,
    addStep: window.addStep, sendSteps: window.sendSteps, updateFields: window.updateFields,
    selectAction: window.selectAction, renderConfigEditor: window.renderConfigEditor,
};

window.render = function () {
    if (Live.on && Live.session) return renderLiveTimeline();
    orig.render();
    decorateOfflineTimeline();
};
window.selectStep = function (i) {
    if (Live.on && Live.session) return;          // live rows use their own handler
    const r = orig.selectStep(i);
    Live.showReportShot();
    return r;
};
window.saveAndSync = function () {
    if (Live.on && Live.session) return saveLiveStep();
    return orig.saveAndSync();
};
window.addStep = function () {
    if (Live.on && Live.session) return addLiveStep();
    return orig.addStep();
};
window.sendSteps = function () {
    if (!Live.on && Live.draft && Live.draft.active) return saveDraftOffline();
    return orig.sendSteps();
};
window.updateFields = function () {
    Live.selUid = null; Live.ocr = null; Live.session = null; Live.on = false;
    $("lv-ctl").style.display = "none";
    $("lv-snapbar").style.display = "none";
    $("lv-rightcol").classList.remove("live");
    $("lv-ocr-bar").style.display = "none";
    $("lv-faultline").style.display = "none";
    $("lv-warnline").style.display = "none";
    $("lv-btn-live").classList.remove("on");
    $("lv-btn-offline").classList.add("on");
    $("lv-edit-note").textContent = "";
    const p = orig.updateFields();
    Promise.resolve(p).then(() => Promise.all([loadDraft(), loadAb().then(loadRepArches)]))
        .then(() => { poll(true); Live.showReportShot(); });
    return p;
};
window.selectAction = function (name, el) {
    orig.selectAction(name, el);
    // OCR preview needs the live instance, so it only exists in live mode
    $("lv-ocr-bar").style.display = (Live.on && canonAction(name) === "screen.find_text") ? "" : "none";
};
window.renderConfigEditor = function (config) {
    orig.renderConfigEditor(config);
    lockConfigIfDraft();
};

/* ── draft / version (offline) ───────────────────────────────────────── */

async function loadDraft() {
    Live.draft = null; Live.draftDoc = null;
    if (!mod()) return renderVersionBar();
    try {
        const d = await api(`/tests/${encodeURIComponent(mod())}/draft`);
        Live.draft = d.draft; Live.draftDoc = d.draft ? d : null;
    } catch (e) { /* no config / not found: leave null */ }
    renderVersionBar();
    if (Live.draft && Live.draft.active && !Live.on) useDraftSteps();
}

function useDraftSteps() {
    if (!Live.draftDoc) return;
    State.steps = JSON.parse(JSON.stringify(Live.draftDoc.steps || []));
    State.expanded = Live.draftDoc.steps_expanded || State.steps;
    State.hasReferences = State.steps.some(s => isPlanRef(s));
    State.selectedIndex = null;
    orig.render(); decorateOfflineTimeline();
    lockConfigIfDraft();
}

function renderVersionBar() {
    const sel = $("lv-version"), revs = $("lv-revisions"), badge = $("lv-draft-badge");
    const d = Live.draft;
    sel.innerHTML = `<option value="lkg">Last-known-good (.py)</option>`
        + (d ? `<option value="draft">Draft r${d.revision}</option>` : "");
    sel.value = (d && d.active) ? "draft" : "lkg";
    sel.disabled = !d || Live.running;
    sel.title = Live.running ? "can't switch while this test is running" : "";
    revs.innerHTML = `<option value="">Revisions</option>`
        + (d ? (d.revisions || []).slice().reverse().map(r => `<option value="${r}">revert to r${r}</option>`).join("") : "");
    revs.disabled = !d || !(d.revisions || []).length;
    $("lv-compare").disabled = !d;
    $("lv-promote").disabled = !d || Live.running;
    $("lv-discard").disabled = !d || Live.running;
    if (d) {
        const bits = [d.active ? "draft ACTIVE" : "draft inactive", `r${d.revision}`];
        if (d.matches_lkg) bits.push("same as .py");
        if (d.lkg_changed) bits.push(".py changed since draft forked!");
        badge.textContent = bits.join(" · ");
        badge.className = "lv-badge" + (d.lkg_changed ? " warn" : "");
        badge.style.display = "";
    } else badge.style.display = "none";
    renderRunButton();
}

/* What a plain Run will execute: the active draft (live edits on), the .py
   (no draft), or the .py while an INACTIVE draft exists -- the case where the
   live editor is read-only, so the label says so instead of just "Run". */
function renderRunButton() {
    const b = $("lv-run"), d = Live.draft;
    if (!b) return;
    if (!d) { b.innerHTML = "&#9654; Run"; b.title = "run the .py"; return; }
    if (d.active) {
        b.innerHTML = `&#9654; Run draft r${d.revision}`;
        b.title = "runs the active draft; live edits go to the draft";
    } else {
        b.innerHTML = `&#9654; Run .py (read-only)`;
        b.title = `runs the .py, NOT draft r${d.revision}; live edits are disabled for this run. `
            + "Switch the version selector to the draft (or discard it) to edit live.";
    }
}

Live.chooseVersion = async function (v) {
    if (!Live.draft) return;
    try {
        await api(`/tests/${encodeURIComponent(mod())}/draft/activate`,
                  {method: "POST", body: {active: v === "draft"}});
    } catch (e) { alert(e.message); }
    await reloadTest();
};
Live.revertTo = async function (rev) {
    $("lv-revisions").value = "";
    if (!rev || !confirm(`Save revision ${rev}'s steps as a new draft revision?`)) return;
    try {
        await api(`/tests/${encodeURIComponent(mod())}/draft/revert`,
                  {method: "POST", body: {revision: Number(rev), expected_revision: Live.draft.revision}});
    } catch (e) { return alert(e.message); }
    await reloadTest();
};
Live.promote = async function () {
    if (!confirm("Write the draft's steps into the .py (the new last-known-good) and remove the draft?")) return;
    const url = `/tests/${encodeURIComponent(mod())}/draft/promote`;
    // Each refusal the user overrides adds its flag and re-sends.
    const asks = {lkg_changed: ["force", "Overwrite the .py's changes with the draft anyway?"],
                  refs_dropped: ["allow_flatten", "Promote anyway and stop following the template?"]};
    const body = {expected_revision: Live.draft.revision};
    for (;;) {
        try { await api(url, {method: "POST", body}); break; }
        catch (e) {
            const ask = asks[e.code];
            if (!ask || body[ask[0]]) return alert(e.message);
            if (!confirm(e.message + "\n\n" + ask[1])) return;
            body[ask[0]] = true;
        }
    }
    await reloadTest();
};
Live.discard = async function () {
    if (!confirm("Delete the draft and all its revisions?")) return;
    try { await api(`/tests/${encodeURIComponent(mod())}/draft`, {method: "DELETE"}); }
    catch (e) { return alert(e.message); }
    await reloadTest();
};
async function reloadTest() { await window.updateFields(); }

async function saveDraftOffline() {
    try {
        const d = await api(`/tests/${encodeURIComponent(mod())}/draft`, {method: "PUT",
            body: {steps: State.steps, expected_revision: Live.draft.revision, note: "offline edit"}});
        Live.draft = d.draft; Live.draftDoc = d;
        renderVersionBar();
        const v = d.validation || {};
        alert(`Saved to draft r${d.draft.revision}` + (v.has_errors ? `\n\nValidator:\n${v.summary}` : ""));
    } catch (e) { alert("Draft save failed: " + e.message); }
}

function lockConfigIfDraft() {
    const box = DOM.configContainer;
    if (!box) return;
    const old = document.getElementById("lv-cfg-lock");
    if (old) old.remove();
    const locked = (Live.draft && Live.draft.active && !Live.on) || (Live.on && Live.session);
    box.querySelectorAll("input").forEach(i => { i.disabled = !!locked; });
    if (locked) {
        const n = document.createElement("div");
        n.id = "lv-cfg-lock"; n.className = "lv-cfg-lock";
        n.textContent = Live.on
            ? "Build configuration is frozen for the live run (it was set before the emulator started)."
            : "Build configuration lives in the .py — switch Active version to Last-known-good to edit it. The draft holds steps only.";
        box.prepend(n);
    }
}

function decorateOfflineTimeline() {
    // pause checkbox wording: it is THE breakpoint now
    DOM.stepsContainer.querySelectorAll('.step input[type=checkbox]').forEach(cb => {
        cb.title = "Breakpoint: the run suspends before this step";
    });
    decorateOfflineSnaps();
    decorateReportCols();
}

/* ── snapshots (QEMU only) ───────────────────────────────────────────── */

const snapFlag = (v) => typeof v === "boolean" ? v : ["1", "true", "yes", "on"].includes(String(v ?? "").trim().toLowerCase());
const isQemuSteps = (steps) => (steps || []).some(s => s && canonAction(s.action) === "qemu.start_emu");

function decorateOfflineSnaps() {
    const cfgBox = $("snap-cfg"), head = $("steps-colhead");
    const qemu = isQemuSteps(State.steps) || isQemuSteps(State.expanded);
    cfgBox.style.display = qemu ? "" : "none";
    head.textContent = qemu ? "Pause on · 📷 snap after" : "Pause on";
    if (!qemu) return;
    const cfg = State.currentConfig || {};
    const on = snapFlag(cfg.snapshots), every = snapFlag(cfg.snapshot_every_step);
    const reset = snapFlag(cfg.reset_snaps_on_start);
    // the switch is CONFIG, which lives in the .py -- a draft holds steps only
    const locked = !!(Live.draft && Live.draft.active);
    cfgBox.className = "snap-cfg" + (on ? " on" : "");
    cfgBox.innerHTML = `<b>Snapshots</b>
        <label title="CONFIG snapshots: the global switch. Off = every snap point is skipped"><input type="checkbox" id="snap-on" ${on ? "checked" : ""} ${locked ? "disabled" : ""}> on</label>
        <label title="CONFIG snapshot_every_step: snap after every passing step, not just ticked ones"><input type="checkbox" id="snap-every" ${every ? "checked" : ""} ${locked || !on ? "disabled" : ""}> every step</label>
        <label title="CONFIG reset_snaps_on_start: Play normally RESUMES at the last saved snapshot. Ticked: the saved snapshots are moved to <testlist>_snapsarchive/<run_id>/ and the run starts from step 1"><input type="checkbox" id="snap-reset" ${reset ? "checked" : ""} ${locked || !on ? "disabled" : ""}> reset snaps on start</label>
        <span class="snap-cfg-note">${locked ? "in the .py — switch to Last-known-good to change" : "saved with Save &amp; Sync"}</span>
        <span id="snap-store" class="snap-store"></span>`;
    if (on) showSnapStore(reset);
    const setCfg = (key, val) => {
        State.currentConfig = {...(State.currentConfig || {}), [key]: val};
        window.renderConfigEditor(State.currentConfig);
        decorateOfflineSnaps();
    };
    $("snap-on").onchange = (e) => setCfg("snapshots", e.target.checked);
    $("snap-every").onchange = (e) => setCfg("snapshot_every_step", e.target.checked);
    $("snap-reset").onchange = (e) => setCfg("reset_snaps_on_start", e.target.checked);

    // one .step row per non-reference entry, in order (plan bands are .plan-band)
    // redrawn from scratch: the switch above changes every row's look
    DOM.stepsContainer.querySelectorAll(":scope > .step > .snapbox").forEach(el => el.remove());
    const rows = DOM.stepsContainer.querySelectorAll(":scope > .step");
    const plain = State.steps.filter(st => !isPlanRef(st));
    rows.forEach((row, k) => {
        const st = plain[k];
        if (!st) return;
        const lab = document.createElement("label");
        lab.className = "snapbox" + (on ? "" : " off");
        lab.title = on ? "Snapshot the guest after this step (rollback point on the live timeline)"
                       : "Snapshot after this step -- snapshots are OFF for this testlist, so this is ignored until switched on";
        lab.innerHTML = `<input type="checkbox" ${snapFlag(st.snap) || (on && every) ? "checked" : ""} ${on && every ? "disabled" : ""}>📷`;
        lab.onclick = (e) => e.stopPropagation();
        lab.querySelector("input").onchange = (e) => {
            if (e.target.checked) st.snap = true; else delete st.snap;
        };
        const pause = row.querySelector("input[type=checkbox]");
        row.insertBefore(lab, pause ? pause.nextSibling : row.firstChild);
    });
}

// What Play will do with the saved snapshot store (GET /tests/<id>/snaps),
// cached per test for a few seconds -- decorateOfflineSnaps redraws often.
const SnapStoreCache = {mod: null, at: 0, data: null};
async function showSnapStore(reset) {
    const el = $("snap-store");
    if (!el) return;
    const m = mod();
    const render = (d) => {
        if (!$("snap-store") || mod() !== m) return;
        const n = d ? d.count : 0;
        if (!n) { $("snap-store").innerHTML = `<span class="snap-cfg-note">no saved snapshots — Play starts fresh</span>`; return; }
        const last = d.snaps[n - 1];
        const what = reset
            ? `Play will archive them to <code>${esc(d.testlist)}_snapsarchive/</code> and start fresh`
            : d.resumable ? `Play resumes at <b>#${esc(last.id)} ${esc(last.tag)}</b> (${esc(last.step_title || last.label)})`
                          : `last one can't be resumed (disk missing) — Play archives and starts fresh`;
        $("snap-store").innerHTML = `📦 ${n} saved snapshot${n > 1 ? "s" : ""}: ${what}
            <a href="/store#snaps=${encodeURIComponent(m)}" target="_blank" title="snapshot registry and archive">table</a>`;
    };
    if (SnapStoreCache.mod === m && Date.now() - SnapStoreCache.at < 5000) { render(SnapStoreCache.data); return; }
    try {
        const d = await api(`/tests/${encodeURIComponent(m)}/snaps`);
        Object.assign(SnapStoreCache, {mod: m, at: Date.now(), data: d});
        render(d);
    } catch (e) { el.textContent = ""; }
}

function sessionIsQemu(s) {
    return !!s && (isQemuSteps(s.executed) || isQemuSteps(s.pending));
}

function snapsOf(s) {
    const sn = (s && s.snapshots) || {};
    const all = (sn.timeline || []).filter(e => e.pos != null);
    return {on: !!sn.enabled, every: !!sn.every_step, head: sn.head,
            tl: all.filter(e => e.on_track !== false),         // the current track
            off: all.filter(e => e.on_track === false),        // other branches
            branch: sn.branch || 1, branches: sn.branches || [], view: !!sn.view_only,
            choice: sn.choice || {}};
}

function snapNeighbours(s) {
    const {tl, head} = snapsOf(s);
    const h = tl.find(e => e.id === head);
    const atHead = !!h && h.pos === s.cursor;
    let prev = null, next = null;
    tl.forEach(e => {
        if ((atHead ? e.pos < s.cursor : e.pos <= s.cursor) && (!prev || e.pos >= prev.pos)) prev = e;
        if (e.pos > s.cursor && (!next || e.pos < next.pos)) next = e;
    });
    return {prev, next};
}

/* What a click on a snapshot does (remembered per browser):
     auto   guest + steps; lands ON a check step (it re-runs next), after an action
     on     guest + steps; the step that took it always runs again next
     after  guest + steps; the step after it runs next
     guest  guest only; the step cursor stays where it is */
const SNAP_MODES = {auto: "guest + steps (auto)", on: "guest + steps, re-run that step",
                    after: "guest + steps, step after", guest: "guest only"};
Live.snapMode = (() => { try { return localStorage.getItem("lv-snap-mode") || "auto"; } catch (e) { return "auto"; } })();
if (!SNAP_MODES[Live.snapMode]) Live.snapMode = "auto";

function renderSnapBar() {
    const s = Live.session, bar = $("lv-snapbar");
    if (!Live.on || !s || !sessionIsQemu(s)) { bar.style.display = "none"; return; }
    const {on, every, head, tl, off, branch, branches, view} = snapsOf(s);
    const total = Math.max(1, s.cursor + s.pending.length);
    const can = s.state === "suspended" && (s.allowed_commands || []).includes("goto_snap");
    const {prev, next} = snapNeighbours(s);
    const pct = (pos) => (100 * pos / total).toFixed(2) + "%";
    const dots = tl.map(e => {
        const cls = ["snap-dot", e.id === head ? "head" : "", e.ahead ? "ahead" : ""].join(" ");
        const tip = `#${e.id} after step ${e.ordinal}: ${e.title || e.label}\n${e.source} · ${e.seconds}s · ${(e.instances || []).join(", ")}`
            + (can ? "\nclick: roll the guest " + (e.ahead ? "forward" : "back") + " to here" : "\n(suspend the run to roll back)");
        return `<button class="${cls}" data-snap="${e.id}" style="left:${pct(e.pos)}" title="${esc(tip)}" ${can ? "" : "disabled"}>`
             + `<span class="snap-cap">${esc(e.title || ("#" + e.id))}</span></button>`;
    }).join("");
    // other branches: one faint row each, under the main track
    const bname = (id) => (branches.find(b => b.id === id) || {}).name || `pass ${id}`;
    const offRows = [...new Set(off.map(e => e.branch))].map(bid => {
        const b = branches.find(x => x.id === bid) || {};
        const fork = b.forked_at != null ? `<div class="snap-forkmark" style="left:${pct(b.forked_at)}" title="${esc(bname(bid))} forked here"></div>` : "";
        return `<div class="snap-branchrow" title="branch ${esc(bname(bid))} -- click a snapshot to switch to it"><span class="snap-bname">${esc(bname(bid))}</span>${fork}`
            + off.filter(e => e.branch === bid).map(e =>
                `<button class="snap-dot small" data-snap="${e.id}" style="left:${pct(e.pos)}" ${can ? "" : "disabled"}
                   title="${esc(`#${e.id} on ${bname(bid)}, after step ${e.ordinal}: ${e.title || e.label}` + (can ? "\nclick: switch to this branch, guest + steps" : ""))}"></button>`).join("")
            + `</div>`;
    }).join("");
    const hEntry = tl.find(e => e.id === head) || off.find(e => e.id === head);
    const where = !tl.length ? (on ? "no snapshots yet — tick 📷 on a step, or turn on every step" : "snapshots are off for this run")
        : hEntry ? `guest at #${hEntry.id} (${esc(hEntry.title || hEntry.label)})` + (hEntry.pos !== s.cursor ? ` + ${s.cursor - hEntry.pos} step(s)` : "")
        : "";
    const html = `<span class="snap-lbl">📷 Snapshots</span>
        <label title="the run's global snapshot switch (control-only, so it can change mid-run)"><input type="checkbox" id="lv-snap-on" ${on ? "checked" : ""}> on</label>
        <label title="snap after every passing step"><input type="checkbox" id="lv-snap-every" ${every ? "checked" : ""} ${on ? "" : "disabled"}> every step</label>
        <select id="lv-snap-mode" title="what clicking a snapshot rolls back: auto lands ON a check step so it re-evaluates against the restored screen (edit it first if you like), AFTER an action step so e.g. a keypress isn't sent twice">${
            Object.entries(SNAP_MODES).map(([k, v]) => `<option value="${k}" ${k === Live.snapMode ? "selected" : ""}>${v}</option>`).join("")}</select>
        <button id="lv-snap-prev" ${can && prev ? "" : "disabled"} title="${prev ? esc("roll back to #" + prev.id + " " + (prev.title || "")) : "no earlier snapshot"}">◀</button>
        <div class="snap-tracks"><div class="snap-track"><div class="snap-line"></div>
            <div class="snap-cursor" style="left:${pct(s.cursor)}" title="step cursor: ${s.cursor} of ${total} steps run"></div>${dots}</div>${offRows}</div>
        <button id="lv-snap-next" ${can && next ? "" : "disabled"} title="${next ? esc("roll forward to #" + next.id + " " + (next.title || "")) : "no later snapshot"}">▶</button>
        <span class="snap-where">${branches.length > 1 ? `<b>${esc(bname(branch))}</b> · ` : ""}${where}</span>
        ${view ? `<span class="snap-viewbadge" title="nothing runs until you pick reform or fork">👁 VIEW ONLY</span>
                  <button class="snap-choice" data-mode="reform" ${s.state === "suspended" ? "" : "disabled"} title="drop the snapshots ahead of here; new ones form as it runs">Reform here</button>
                  <button class="snap-choice" data-mode="fork" ${s.state === "suspended" ? "" : "disabled"} title="keep the snapshots ahead as their own branch; new ones form on a new branch">Fork here</button>`
               : tl.length ? `<button class="snap-choice" data-mode="view" ${s.state === "suspended" ? "" : "disabled"} title="look around without running anything: jump between snapshots and wind the steps freely">👁 View only</button>` : ""}`;
    bar.style.display = "";
    // renderControlBar runs on every poll: only redraw when something changed,
    // or the redraw eats hover tooltips and clicks in flight
    if (html === Live.snapBarHtml && bar.firstChild) return;
    Live.snapBarHtml = html;
    bar.innerHTML = html;
    bar.querySelectorAll(".snap-dot").forEach(b => b.onclick = () => gotoSnap(Number(b.dataset.snap)));
    $("lv-snap-prev").onclick = () => prev && gotoSnap(prev.id);
    $("lv-snap-next").onclick = () => next && gotoSnap(next.id);
    bar.querySelectorAll(".snap-choice").forEach(b => b.onclick = () => timelineMode(b.dataset.mode));
    $("lv-snap-on").onchange = (e) => snapControl({enabled: e.target.checked});
    $("lv-snap-every").onchange = (e) => snapControl({every_step: e.target.checked});
    $("lv-snap-mode").onchange = (e) => {
        Live.snapMode = e.target.value;
        try { localStorage.setItem("lv-snap-mode", Live.snapMode); } catch (err) {}
        Live.snapBarHtml = null; renderSnapBar();
    };
}

async function timelineMode(mode) {
    const s = Live.session;
    if (!s) return;
    try { Live.session = await api(`/runs/${s.run_id}/control`, {method: "POST", body: {command: "timeline", mode}}); }
    catch (e) { alert(e.message); }
    setTimeout(() => poll(true), 500);
}

/* The run-time choice: a Step/Resume/Run to/Retry the server refused with
   timeline_choice. Resolves to extra body fields, or null (cancel / view). */
function askTimelineChoice(s, command, why) {
    return new Promise(resolve => {
        const {choice, tl} = snapsOf(s);
        const ahead = tl.filter(e => (choice.ahead || []).includes(e.id));
        const sync = choice.sync_snap != null ? tl.find(e => e.id === choice.sync_snap) : null;
        let m = $("lv-tlchoice");
        if (!m) { m = document.createElement("div"); m.id = "lv-tlchoice"; document.body.appendChild(m); }
        const pos = (s.next && s.next.pos) || s.cursor + 1;
        m.innerHTML = `<div class="tlc-box">
            <h3>Run from step ${pos}?</h3>
            <p>${ahead.length ? `${ahead.length} snapshot(s) on this timeline come after it: `
                + ahead.map(e => `<b>#${e.id}</b> step ${e.pos} <i>${esc(e.title || "")}</i>`).join(", ")
                + ". Running changes the guest, so decide what happens to them."
                : esc(why)}</p>
            ${sync ? `<label class="tlc-sync"><input type="checkbox" id="tlc-sync" ${choice.guest_in_sync ? "" : "checked"}>
                First restore the guest to snapshot <b>#${sync.id}</b> (after step ${sync.pos}: ${esc(sync.title || "")}) and run from step ${sync.pos + 1}
                ${choice.guest_in_sync ? "" : `<br><span class="tlc-warn">The guest is NOT at step ${pos}'s state right now -- the steps were wound back without it.</span>`}</label>` : ""}
            <div class="tlc-opts">${ahead.length ? `
                <button data-c="reform"><b>Reform</b><span>drop the snapshots ahead; a new timeline forms from here</span></button>
                <button data-c="fork"><b>Fork</b><span>keep them as their own branch; new snapshots go on a new branch</span></button>` : `
                <button data-c="reform"><b>Run</b><span>nothing ahead on the timeline -- just run (restoring the guest first if ticked above)</span></button>`}
                <button data-c="view"><b>View only</b><span>don't run -- jump between snapshots and look around first</span></button>
            </div>
            <div class="tlc-foot"><button data-c="cancel">Cancel</button></div></div>`;
        m.style.display = "";
        m.onclick = (e) => {
            const b = e.target.closest("button[data-c]");
            if (!b) return;
            const c = b.dataset.c;
            const syncOn = !!(document.getElementById("tlc-sync") || {}).checked;
            m.style.display = "none";
            if (c === "cancel") return resolve(null);
            if (c === "view") { timelineMode("view"); return resolve(null); }
            resolve({timeline: c, ...(syncOn ? {sync_guest: true} : {})});
        };
    });
}

async function snapControl(args) {
    try { Live.session = await api(`/runs/${Live.session.run_id}/control`, {method: "POST", body: {command: "snapshots", ...args}}); }
    catch (e) { alert(e.message); }
    renderSnapBar();
}

async function gotoSnap(id) {
    const s = Live.session;
    if (!s) return;
    $("lv-snapbar").classList.add("busy");
    const mode = Live.snapMode || "auto";
    const body = mode === "guest" ? {command: "goto_snap", snap: id, steps: false}
                                  : {command: "goto_snap", snap: id, land: mode};
    try { Live.session = await api(`/runs/${s.run_id}/control`, {method: "POST", body}); }
    catch (e) { alert("Rollback refused: " + e.message); }
    // the loadvm runs on the session thread; the next poll shows the moved cursor
    setTimeout(() => { $("lv-snapbar").classList.remove("busy"); poll(true); }, 700);
}
Live.gotoSnap = gotoSnap;

/* Steps only: this step runs next, the guest is left as it is. */
async function seekTo(uid) {
    const s = Live.session;
    if (!s) return;
    try { Live.session = await api(`/runs/${s.run_id}/control`, {method: "POST", body: {command: "seek", uid}}); }
    catch (e) { alert("Can't move the steps there: " + e.message); }
    setTimeout(() => poll(true), 700);
}

function seekButton(uid, label) {
    const s = Live.session;
    const b = document.createElement("button");
    b.className = "lv-seekbtn";
    b.textContent = "⏮";
    b.title = `${label}: this step runs next -- the guest is NOT rolled back (use a 📷 snapshot for that)`;
    b.disabled = !(s && s.state === "suspended" && (s.allowed_commands || []).includes("seek"));
    b.onclick = (e) => { e.stopPropagation(); seekTo(uid); };
    return b;
}

Live.compare = function () {
    if (!Live.draftDoc) return;
    fetch(`${API}/tests/${encodeURIComponent(mod())}/steps`).then(r => r.json()).then(j => {
        const lkg = (j.data && j.data.steps) || [];
        const dft = Live.draftDoc.steps || [];
        const label = (s) => s ? esc((s.use ? `use ${s.use}` : s.matrix ? `matrix ${s.matrix}` : s.action)
                           + (s.title ? ` — ${s.title}` : "") + (s.pause_on ? "  ⏸" : "")) : "";
        const key = (s) => s ? JSON.stringify({...s, _uid: undefined}) : "";
        // Align by step id, not position: a draft entry "e<N>" came from the
        // .py's entry N (drafthelper seeds them that way); "n..." ids are new.
        const used = new Set(); let rows = "", nchg = 0;
        const row = (cls, i, a, b) => { if (cls) nchg++;
            return `<tr class="${cls}"><td>${i}</td><td class="l">${label(a)}</td><td class="r">${label(b)}</td></tr>`; };
        const emitDeletedUpTo = (n) => { for (let j = 1; j <= n; j++) if (!used.has(j)) {
            used.add(j); rows += row("del", j, lkg[j - 1], null); } };
        dft.forEach(b => {
            const m = /^e(\d+)$/.exec(b._uid || "");
            const j = m ? Number(m[1]) : 0;
            if (j && j <= lkg.length && !used.has(j)) {
                emitDeletedUpTo(j - 1); used.add(j);
                rows += row(key(lkg[j - 1]) !== key(b) ? "diff" : "", j, lkg[j - 1], b);
            } else rows += row("add", "+", null, b);
        });
        emitDeletedUpTo(lkg.length);
        let m = $("lv-cmp");
        if (!m) { m = document.createElement("div"); m.id = "lv-cmp"; document.body.appendChild(m); }
        m.innerHTML = `<div id="lv-cmp-head"><b style="flex:1">Last-known-good vs draft r${Live.draft.revision}</b>
            <span style="font-size:12px;color:var(--muted, #777)">${nchg} change(s) — yellow: changed · green: only on that side</span>
            <button onclick="document.getElementById('lv-cmp').remove()">Close</button></div>
            <div id="lv-cmp-body"><table><tr><th>#</th><th>.py (${lkg.length})</th><th>draft (${dft.length})</th></tr>${rows}</table></div>`;
    });
};

/* ── Build A/B toggle ────────────────────────────────────────────────── */
/* Shown only when the container's A/B pins apply to this testlist: a variant
   that consumes a tracked build lane (Run A / Run B swaps in that slot's
   build) or a build_tool (Build A / Build B builds into that slot). Only up
   in every view: it picks which slot's latest report the report view shows,
   and Run launches that slot, resolved for THIS host's platform. Plain = the
   testlist's own CONFIG binary, which may not exist on this host. Remembered
   per test. Exactly the container's build_slots (A / A|B / A|B|C ...): no
   HOST, no plain. */

const slotKey = () => "tb-ab-slot:" + mod();
const abKind = () => (Live.ab && Live.ab.mod === mod()) ? Live.ab.kind : null;
// a build tool with one Build button, CONFIG build_buttons: the slot it launches, "" = plain; null = toggle
const abSingle = () => (abKind() === "build_tool" && Live.ab.single_slot != null) ? Live.ab.single_slot : null;
const abShown = () => !!abKind() && abSingle() === null;
const curSlot = () => abShown() ? Live.slot : (abSingle() || "");

async function loadAb() {
    const m = mod();
    Live.ab = null;
    if (m) {
        try { Live.ab = {...await api(`/tests/${encodeURIComponent(m)}/ab`), mod: m}; }
        catch (e) { Live.ab = null; }
    }
    if (m !== mod()) return;                       // test changed while fetching
    let s = null;
    try { s = localStorage.getItem(slotKey()); } catch (e) {}
    const known = Object.keys((Live.ab && Live.ab.slots) || {});
    // remembered slot if the container still has it, else its first one
    Live.slot = known.includes(s) ? s : (known[0] || "");
    renderAb();
}

function abBuildText(b) {
    const name = b.label || (b.source === "system" ? b.filename || "system" : null)
        || [b.git_branch, b.git_sha && b.git_sha.slice(0, 8)].filter(Boolean).join("@")
        || b.filename || "";
    return `#${b.id} ${name}${b.git_dirty ? " (dirty)" : ""}${b.pinned ? " 📌" : ""}`;
}

function renderAb() {
    const kind = abKind(), box = $("lv-ab");
    box.style.display = abShown() ? "" : "none";
    const run = $("lv-run");
    const slot = curSlot();
    run.innerHTML = "&#9654; " + (!slot ? "Run" : kind === "build_tool" ? `Build ${slot}` : `Run ${slot}`);
    run.title = !slot ? "" : kind === "build_tool"
        ? `build into slot ${slot} with slot ${slot}'s build input (container page)`
        : `run against the container's slot ${slot} build`;
    if (abSingle() !== null) {
        run.innerHTML = "&#9654; Build";
        run.title = slot ? `every build of this testlist goes to slot ${slot}` : "";
    }
    if (!abShown()) { $("lv-btn-report").title = REPORT_TITLE; return; }
    const slots = Live.ab.slots || {};
    // one button per slot the container declares (PARENT build_slots)
    const seg = box.querySelector(".lv-ab-seg");
    const have = [...seg.querySelectorAll("button[data-slot]")].map(b => b.dataset.slot).join(",");
    if (have !== Object.keys(slots).join(",")) {
        seg.innerHTML = "";
        Object.keys(slots).forEach(sl => {
            const b = document.createElement("button");
            b.dataset.slot = sl;
            b.textContent = sl;
            b.onclick = () => Live.setSlot(sl);
            seg.appendChild(b);
        });
    }
    box.querySelectorAll("button[data-slot]").forEach(b => {
        const s = b.dataset.slot, st = slots[s];
        b.classList.toggle("on", s === slot);
        b.classList.toggle("bad", !!(st && !st.ok));
        b.title = !st ? "" : !st.ok ? `slot ${s}: ${st.error}`
            : kind === "build_tool" ? `Build ${s}: build this tool into slot ${s}`
            : `slot ${s}: ` + (st.builds.map(abBuildText).join(" + ") || "?");
    });
    const info = $("lv-ab-info"), st = slots[slot];
    info.classList.toggle("bad", !!(st && !st.ok));
    info.textContent = !st ? "" : !st.ok ? st.error
        : kind === "build_tool" ? `builds into slot ${slot}`
        : st.builds.map(b => (Object.keys(Live.ab.lanes || {}).length > 1 ? b.lane + " " : "") + abBuildText(b)).join(" · ");
    info.title = info.textContent;
    $("lv-btn-report").title = REPORT_TITLE + ` -- the latest slot ${slot} run`;
}

Live.setSlot = function (slot) {
    if (!abShown()) return;
    Live.slot = slot;
    try { localStorage.setItem(slotKey(), slot); } catch (e) {}
    renderAb();
    Live.reportSteps = null;                        // the report view follows the toggle
    loadRepArches().then(() => { if (reportViewActive()) Live.showReportShot(); });
};

/* ── starting a run ──────────────────────────────────────────────────── */

Live.startRun = async function () {
    if (!mod()) return alert("Select a test first");
    if (Live.draft && !Live.draft.active && !confirm(
            `Draft r${Live.draft.revision} is not active, so this run uses the .py and the live editor will be READ-ONLY.\n\n`
            + "OK = run the .py read-only.\nCancel = stop, then pick \"Draft\" in the version selector (or discard the draft) to edit live."))
        return;
    const body = {test: mod(), mode: $("lv-run-mode").value};
    if ($("lv-run-fault").value) body.on_fault = $("lv-run-fault").value;
    if ($("lv-run-timeout").value !== "") body.suspend_timeout = Number($("lv-run-timeout").value);
    if (curSlot()) body.build = curSlot();           // Run A/B, or Build A/B for a build tool
    // a vm_matrix test: which VM config this run boots (renderVmBar)
    const vmSel = $("tb-vm-cell");
    if (vmSel && vmSel.style.display !== "none" && vmSel.value) body.cell = vmSel.value;
    try {
        // Pinned to this host: the builder follows the run through this
        // host's /runs/current. It still queues through the queue manager,
        // so it starts once this host is free (a tick or two when idle).
        body.host = (await api("/runs/current")).host;
        const started = await api("/runs", {method: "POST", body});
        if (started && started.dispatched)
            $("lv-btn-live").title = `queued on ${started.host}` + (started.manager ? "" : " -- waiting for a queue manager");
        Live.userOffline = null;
        setTimeout(() => poll(true), 800);
    } catch (e) { alert(`Run ${curSlot() ? curSlot() + " " : ""}not started: ` + e.message); }
};

/* ── polling the session ─────────────────────────────────────────────── */

let pollTimer = null, polling = false;
async function poll(force) {
    if (polling) return;
    polling = true;
    let snap = null;
    try {
        const cur = await api("/runs/current");
        if (cur.session && cur.session.module === mod() && cur.session.state !== "finished")
            snap = await api(`/runs/${cur.session.run_id}/session`);
    } catch (e) { snap = null; }
    polling = false;

    const mine = snap && snap.module === mod() && snap.state !== "finished" ? snap : null;
    const was = Live.session;
    Live.session = mine;
    Live.running = !!mine;
    $("lv-btn-live").disabled = !mine;
    $("lv-btn-live").title = mine ? "" : "no run of this test is live";

    if (mine && !Live.on && Live.userOffline !== mine.run_id) setMode(true, true);
    if (!mine && Live.on) {
        // the run ended: back to offline, showing whatever version is active
        setMode(false, true);
        await loadDraft();
    }
    if (Live.on && mine) {
        const changed = !was || was.cursor !== mine.cursor || was.state !== mine.state
            || was.executed.length !== mine.executed.length
            || was.draft_revision !== mine.draft_revision || force
            || JSON.stringify(was.snapshots) !== JSON.stringify(mine.snapshots);
        renderControlBar();
        if (changed) { renderLiveTimeline(); loadInstances(); }
        viewerTick(changed);
    } else if (force) {
        loadInstances();
    }
    renderVersionBar();
    clearTimeout(pollTimer);
    pollTimer = setTimeout(poll, POLL_MS);
}

function setMode(live, auto) {
    if (live && !Live.session) return;
    Live.on = !!live;
    $("lv-rightcol").classList.toggle("live", Live.on);
    if (!Live.on) Live.ocr = null;
    if (!auto) Live.userOffline = live ? null : (Live.session && Live.session.run_id);
    $("lv-btn-live").classList.toggle("on", Live.on);
    $("lv-btn-offline").classList.toggle("on", !Live.on);
    $("lv-ctl").style.display = Live.on ? "" : "none";
    renderAb();                                    // the A/B toggle is report-view only
    if (!Live.on) $("lv-snapbar").style.display = "none";
    $("lv-faultline").style.display = "none";
    $("lv-warnline").style.display = "none";
    document.querySelectorAll("#plan-bar, #plan-edit-bar").forEach(e => { if (Live.on) e.style.display = "none"; });
    DOM.moveTarget.disabled = Live.on;
    document.querySelector('[data-testid="move-step-btn"]').disabled = Live.on;
    document.querySelector('[data-testid="save-sync-btn"]').textContent = Live.on ? "Save to draft" : "Save & Sync";
    if (!Live.on) stashLiveEdit();   // leaving live view: keep the open form for later
    Live.selUid = null;
    lockConfigIfDraft();
    if (Live.on) { renderControlBar(); renderLiveTimeline(); loadInstances(); viewerTick(true);
                   requestAnimationFrame(fitImage); }
    else {
        if (Live.draft && Live.draft.active) useDraftSteps();
        else if (!auto) window.updateFields();
        else { orig.render(); decorateOfflineTimeline(); }
        renderParamTable({}, {}); renderStepDescription("");
        $("lv-edit-note").textContent = "";
        Live.showReportShot();
    }
}
Live.setMode = (live) => setMode(live, false);

/* ── control bar ─────────────────────────────────────────────────────── */

const REASONS = {breakpoint: "BREAKPOINT", step: "SINGLE-STEP", fault: "FAULT", run_to: "RUN-TO reached",
                 user: "PAUSED", draft_invalid: "DRAFT INVALID"};

function renderControlBar() {
    const s = Live.session; if (!s) return;
    renderSnapBar();
    const ctl = $("lv-ctl");
    ctl.classList.toggle("running", s.state === "running");
    // numbered the way the report will number it: after everything executed
    // the testlist's own step number: execution ordinals keep climbing
    // through step-backs and rollbacks, which reads as moving forward
    const total = s.cursor + s.pending.length;
    const next = s.next ? `step ${s.next.pos}/${total}: ${s.next.title || s.next.action}` : "end of test";
    $("lv-state").textContent = s.state === "suspended"
        ? `SUSPENDED · ${REASONS[s.reason] || s.reason} · before ${next}`
        : s.running_step
          ? `RUNNING step ${s.running_step.ordinal}: ${s.running_step.title} · ${Math.floor(s.running_step.elapsed)}s`
            + ` · ${s.mode === "step" ? "single-step: suspends after this step" : "auto"}`
          : `RUNNING · ${s.mode === "step" ? "single-step" : "auto"}`;
    const allowed = new Set(s.allowed_commands || []);
    renderStepBack(s, allowed);
    ctl.querySelectorAll("button[data-cmd]").forEach(b => {
        b.disabled = !allowed.has(b.dataset.cmd);
        if (b.dataset.cmd === "run_to") b.disabled = b.disabled || !pendingSelected();
    });
    const t = s.suspend_seconds_left;
    $("lv-timer").textContent = s.state !== "suspended" ? `timeout ${s.suspend_timeout_min ? s.suspend_timeout_min + "m" : "∞"}`
        : (t == null ? "timeout ∞" : `timeout ${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")} → ${s.suspend_timeout_action}`);

    const fl = $("lv-faultline");
    if (s.state === "suspended" && s.detail) {
        // headline + the verdict line; the full log is in the step's Step log
        const lines = s.detail.split("\n").map(x => x.trim()).filter(Boolean);
        const tail = lines.slice(1).filter(x => !/^\[?'?(Crop|OCR|Total) /.test(x) && !x.startsWith("['")).slice(-2);
        fl.textContent = [lines[0], ...tail].join("\n") + "   (click the failed step for its full log)";
        fl.style.display = "";
    } else fl.style.display = "none";
    const wl = $("lv-warnline");
    const w = (s.warnings || []).slice(-1)[0];
    if (!s.follows_draft) {
        wl.textContent = "This run uses the .py while an inactive draft exists — live edits are off "
            + "(they would go to a draft this run isn't using). Make the draft active, or discard it, and re-run.";
        wl.style.display = "";
    } else if (w) { wl.textContent = `draft r${w.revision}: ${w.ignored.join(", ")} — ${w.message}`; wl.style.display = ""; }
    else if (s.retry_edited) { wl.textContent = "the step that just ran was edited in the draft — Retry runs the edited version"; wl.style.display = ""; }
    else wl.style.display = "none";
}

/* ⏪ Step back. Plain: steps only (seek the cursor back one step, guest
   untouched). With 🔒 snap: guest and steps together, aiming for exactly one
   step back -- the newest track snapshot at or before that point, landing
   AFTER it (so without a snapshot right there it goes back further, to the
   nearest one). */
function stepBackTarget(s, allowed) {
    const lock = $("lv-stepback-snap").checked && sessionIsQemu(s);
    if (lock) {
        const want = s.cursor - 1;
        let best = null;
        snapsOf(s).tl.forEach(e => { if (e.pos <= want && e.pos >= s.boot_line && (!best || e.pos > best.pos)) best = e; });
        return best && allowed.has("goto_snap") ? {snap: best} : null;
    }
    return s.cursor > s.boot_line && allowed.has("seek") ? {pos: s.cursor} : null;
}

function renderStepBack(s, allowed) {
    const b = $("lv-stepback"), lock = $("lv-stepback-lock");
    lock.style.display = sessionIsQemu(s) ? "" : "none";
    const t = s.state === "suspended" ? stepBackTarget(s, allowed) : null;
    b.disabled = !t;
    b.title = !t ? (s.state !== "suspended" ? "suspend the run first (Pause / breakpoint / single-step)"
                    : $("lv-stepback-snap").checked ? "no earlier snapshot to wind back to"
                    : "already at the first step after the emulator start")
        : t.snap ? `wind back to snapshot #${t.snap.id} (after step ${t.snap.pos}: ${t.snap.title || t.snap.label}) -- guest and steps together; step ${t.snap.pos + 1} runs next`
            + (t.snap.pos < s.cursor - 1 ? ` (no snapshot at step ${s.cursor - 1}, so this goes back ${s.cursor - t.snap.pos} steps)` : "")
        : "wind the testlist back one step: the last step that ran runs next (guest NOT rolled back)";
}

document.addEventListener("click", async (e) => {
    if (!e.target.closest("#lv-stepback")) return;
    const s = Live.session;
    if (!s) return;
    const t = stepBackTarget(s, new Set(s.allowed_commands || []));
    if (!t) return;
    if (t.snap) {
        try { Live.session = await api(`/runs/${s.run_id}/control`, {method: "POST",
                  body: {command: "goto_snap", snap: t.snap.id, land: "after"}}); }
        catch (err) { alert("Step back refused: " + err.message); }
    } else {
        try { Live.session = await api(`/runs/${s.run_id}/control`, {method: "POST",
                  body: {command: "seek", pos: t.pos}}); }
        catch (err) { alert("Step back refused: " + err.message); }
    }
    setTimeout(() => poll(true), 700);
});
document.addEventListener("change", (e) => {
    if (e.target.id === "lv-stepback-snap" && Live.session)
        renderStepBack(Live.session, new Set(Live.session.allowed_commands || []));
});

function pendingSelected() {
    const s = Live.session;
    return s && Live.selUid && s.pending.some(p => p.uid === Live.selUid);
}

document.addEventListener("click", async (e) => {
    const b = e.target.closest("#lv-ctl button");
    if (!b || !Live.session) return;
    const body = {};
    if (b.dataset.cmd) {
        body.command = b.dataset.cmd;
        if (body.command === "run_to") body.uid = Live.selUid;
        if (body.command === "stop" && !confirm("Stop: skip the remaining steps and run teardown steps?")) return;
        if (body.command === "abandon" && !confirm("Abandon: skip everything left, including teardown, and leave instances running?")) return;
    } else if (b.dataset.timeout !== undefined) {
        const s = Live.session;
        const add = Number(b.dataset.timeout);
        const left = s.suspend_seconds_left != null ? s.suspend_seconds_left / 60 : (s.suspend_timeout_min || 0);
        body.command = "set_timeout";
        body.minutes = add === 0 ? 0 : Math.ceil(left + add);
    } else return;
    try { Live.session = await api(`/runs/${Live.session.run_id}/control`, {method: "POST", body}); }
    catch (err) {
        if (err.code !== "timeline_choice") alert(err.message);
        else {
            const extra = await askTimelineChoice(Live.session, body.command, err.message);
            if (extra) {
                try { Live.session = await api(`/runs/${Live.session.run_id}/control`, {method: "POST", body: {...body, ...extra}}); }
                catch (err2) { alert(err2.message); }
            }
        }
    }
    renderControlBar(); setTimeout(() => poll(true), 300);
});

/* ── live timeline ───────────────────────────────────────────────────── */

function renderLiveTimeline() {
    const s = Live.session; if (!s) return;
    const box = DOM.stepsContainer;
    box.innerHTML = "";
    const retryUid = s.retry_uid;
    const planExec = s.executed;
    // A run step is "rewound" once the cursor has been wound back past it
    // (step back / seek / rollback), or it has been run again since.
    const lastRun = {};
    planExec.forEach(r => { if (!r.manual) lastRun[r.uid] = r.ordinal; });
    const rewound = (r) => !r.manual && r.plan_pos != null
        && (r.plan_pos > s.cursor || lastRun[r.uid] !== r.ordinal);
    planExec.forEach(r => {
        const d = document.createElement("div");
        const isRetry = r.uid === retryUid && !r.superseded_by && r === lastPlanRecord(planExec);
        d.className = `step lv-done ${["FAIL", "ERROR"].includes(r.status) ? "lv-fail" : ""} ${isRetry ? "lv-retry" : ""}`
            + (["snapshot_rollback", "seek"].includes(r.action) ? " lv-rollback" : "")
            + (rewound(r) ? " lv-rewound" : "")
            + (Live.selUid === r.uid && Live.selRecord === r.ordinal ? " selected" : "");
        const frozen = r.manual || !isRetry || !s.follows_draft;
        // "#n" is the order it ran in; "step p" is where it sits in the testlist
        const where = !r.manual && r.plan_pos != null ? ` <span class="lv-pos">step ${r.plan_pos}</span>` : "";
        d.innerHTML = `<div class="dot"></div><span class="lv-title">#${r.ordinal}${where} ${esc(r.title || r.action)}${rewound(r) ? " <i>(rewound)</i>" : r.manual ? " <i>(manual)</i>" : r.recorded ? " <i>(recorded)</i>" : ""}</span>`
            + `<span class="lv-st ${esc(r.status)}">${esc(r.status)}${r.superseded_by ? "↺" : ""}</span>`
            + (frozen ? `<span class="lv-lock" title="already ran — frozen for this run">ran</span>`
                      : `<span class="lv-lock edit" title="editable: Retry re-runs it with your edits">retry</span>`);
        const snapEntry = r.snap_id != null && snapsOf(s).tl.find(e => e.id === r.snap_id);
        if (snapEntry) {
            const chip = document.createElement("button");
            chip.className = "lv-snapchip" + (snapEntry.id === snapsOf(s).head ? " head" : "");
            chip.textContent = `📷#${snapEntry.id}`;
            chip.title = s.state === "suspended" ? "roll the guest back to the snapshot taken after this step" : "snapshot taken after this step";
            chip.disabled = s.state !== "suspended";
            chip.onclick = (e) => { e.stopPropagation(); gotoSnap(snapEntry.id); };
            d.querySelector(".lv-st").before(chip);
        }
        // plan steps since boot (plan_pos is the cursor after it ran); the
        // server refuses a uid that's gone from the plan since
        if (!r.manual && r.plan_pos != null && r.plan_pos > s.boot_line && !r.teardown)
            d.querySelector(".lv-st").before(seekButton(r.uid, "Steps only: rewind to this step"));
        d.onclick = () => selectLive(r.uid, r, !frozen);
        box.appendChild(d);
    });
    const div = document.createElement("div");
    div.className = "lv-divider";
    div.textContent = s.pending.length ? `▼ next · ${s.pending.length} pending (draft queue${s.source === "draft" ? " r" + s.draft_revision : ""})` : "▼ end of test";
    box.appendChild(div);
    const lockAll = !s.follows_draft;
    s.pending.forEach((p, i) => {
        p = lockAll ? {...p, frozen: true} : p;
        const d = document.createElement("div");
        d.className = `step ${i === 0 ? "lv-next" : ""} ${p.uid.startsWith("n") ? "lv-new" : ""}`
            + (Live.selUid === p.uid ? " selected" : "") + (Live.edits[p.uid] ? " unsaved" : "");
        d.innerHTML = `<input type="checkbox" ${p.pause_on ? "checked" : ""} ${lockAll ? "disabled" : ""} title="Breakpoint: suspend before this step" style="margin-right:6px">`
            + `<div class="dot"></div><span class="lv-title"><span class="lv-pos">step ${p.pos}</span> ${esc(p.title || p.action)}</span>`
            + (p.frozen ? `<span class="lv-lock" title="at/before the emulator start — frozen for this run">boot</span>`
                        : `<button class="btn-delete" title="delete from the draft">✖</button>`);
        const cb = d.querySelector("input");
        cb.onclick = (e) => { e.stopPropagation(); draftOps([{op: "set_pause", uid: p.uid, pause_on: cb.checked}]); };
        if (sessionIsQemu(s) && !p.teardown) {
            const sn = snapsOf(s);
            const lab = document.createElement("label");
            lab.className = "snapbox" + (sn.on ? "" : " off");
            lab.title = sn.on ? "Snapshot the guest after this step" : "Snapshot after this step (snapshots are off for this run)";
            lab.innerHTML = `<input type="checkbox" ${p.snap || (sn.on && sn.every) ? "checked" : ""} ${lockAll || (sn.on && sn.every) ? "disabled" : ""}>📷`;
            lab.onclick = (e) => e.stopPropagation();
            lab.querySelector("input").onchange = (e) => draftOps([{op: "set_snap", uid: p.uid, snap: e.target.checked}]);
            cb.after(lab);
            // a snapshot further along the old path (you rolled back past it)
            const ahead = sn.tl.find(e => e.ahead && e.uid === p.uid);
            if (ahead) {
                const chip = document.createElement("button");
                chip.className = "lv-snapchip ahead";
                chip.textContent = `📷#${ahead.id}`;
                chip.title = "snapshot from before the rollback -- roll forward to it (lost once a step runs from here)";
                chip.disabled = s.state !== "suspended";
                chip.onclick = (e) => { e.stopPropagation(); gotoSnap(ahead.id); };
                d.querySelector(".lv-title").after(chip);
            }
        }
        const del = d.querySelector("button");
        if (del) del.onclick = (e) => {
            e.stopPropagation();
            if (confirm(`Delete "${p.title || p.action}" from the draft?`)) draftOps([{op: "delete", uid: p.uid}]);
        };
        if (i > 0 && !p.frozen && !p.teardown) {
            const b = seekButton(p.uid, "Steps only: skip ahead to this step");
            b.textContent = "⏭";
            d.querySelector(".lv-title").after(b);
        }
        d.onclick = () => selectLive(p.uid, p, !p.frozen);
        box.appendChild(d);
    });
    const tools = document.createElement("div");
    tools.className = "lv-tools";
    tools.innerHTML = `<button id="lv-trunc" ${pendingSelected() ? "" : "disabled"} title="delete the selected step and everything after it (teardown steps kept)">Delete from selected</button>`;
    tools.querySelector("button").onclick = () => {
        const p = Live.session.pending.find(x => x.uid === Live.selUid);
        if (p && confirm(`Delete "${p.title || p.action}" and everything after it from the draft? Teardown steps are kept.`))
            draftOps([{op: "truncate", uid: p.uid, keep_teardown: true}]);
    };
    box.appendChild(tools);
    DOM.insertLabel.textContent = Live.selUid ? "Add Step inserts after the selected step"
                                              : "Add Step inserts before the next step";
}

function lastPlanRecord(recs) {
    for (let i = recs.length - 1; i >= 0; i--) if (!recs[i].manual) return recs[i];
    return null;
}

/* Unsaved form edits, per step uid. selectLive re-renders the form from the
   server's copy of a step, so without this, typing into one card, clicking
   another and coming back lost the typing (the builder's commitSelected does
   the same job offline). Cleared when that step is saved to the draft. */
Live.edits = {};
Live.editsMod = null;

function stashLiveEdit() {
    if (Live.editsMod !== mod()) { Live.edits = {}; Live.editsMod = mod(); }  // uids are per test
    const uid = Live.selUid;
    if (!uid || !Live.selEditable || !State.formTouched) return;
    Live.edits[uid] = {action: State.currentSelectedAction || (Live.selStep || {}).action,
                       param: getParams(), description: getStepDescription(),
                       title: getStepTitle()};
    State.formTouched = false;
}

function selectLive(uid, step, editable) {
    stashLiveEdit();
    const ed = editable ? Live.edits[uid] : null;
    Live.selUid = uid;
    Live.selRecord = step.ordinal;
    Live.selEditable = editable;
    Live.selStep = step;
    const view = ed ? {...step, ...ed} : step;
    orig.selectAction(view.action);
    $("lv-ocr-bar").style.display = (canonAction(view.action) === "screen.find_text") ? "" : "none";
    renderParamTable(State.schema[view.action] || {}, view.param || {});
    renderStepDescription(view.description || "", view.title || "");
    // a restored edit is still unsaved: leaving again must stash it again
    State.formTouched = !!ed;
    const log = $("lv-steplog");
    if (step.ordinal) {
        $("lv-steplog-name").textContent = `#${step.ordinal} ${step.status}`;
        $("lv-steplog-text").textContent = step.output || "(no output)";
        log.style.display = "";
    } else log.style.display = "none";
    DOM.paramTableBody.querySelectorAll("input").forEach(i => { i.disabled = !editable; });
    $("lv-edit-note").textContent = editable
        ? (ed ? "unsaved edits restored — Save to draft to keep them; " : "")
          + (step.ordinal ? "edits apply when you Retry this step" : "edits go to the draft queue")
        : "read-only: this step is frozen for the live run";
    renderLiveTimeline(); renderControlBar();
    showCropFromParams();
}

async function draftOps(ops, note) {
    try {
        await api(`/tests/${encodeURIComponent(mod())}/draft/ops`, {method: "POST", body: {ops, note}});
    } catch (e) { alert(e.message); }
    // the session reconciles the draft within ~1s while suspended
    setTimeout(() => poll(true), 1200);
    loadDraft();
}

function saveLiveStep() {
    if (!Live.selUid || !Live.selEditable) return alert("Select a pending step (or the step that just ran, to Retry it) to save.");
    const prev = Live.selStep || {};
    const step = {action: State.currentSelectedAction || prev.action, param: getParams(),
                  description: getStepDescription()};
    const title = getStepTitle();
    if (title) step.title = title;
    if (prev.pause_on) step.pause_on = true;
    if (prev.teardown) step.teardown = true;
    delete Live.edits[Live.selUid];
    State.formTouched = false;
    draftOps([{op: "replace", uid: Live.selUid, step}]);
}

function addLiveStep() {
    if (!State.currentSelectedAction) return alert("Select an action first");
    const s = Live.session;
    const step = {action: State.currentSelectedAction, param: getParams(), description: getStepDescription()};
    const title = getStepTitle();
    if (title) step.title = title;
    let op;
    if (Live.selUid && (s.pending.some(p => p.uid === Live.selUid && !p.frozen) || Live.selUid === s.retry_uid)) {
        op = {op: "insert", after: Live.selUid, steps: [step]};
    } else {
        const last = lastPlanRecord(s.executed);
        if (last) op = {op: "insert", after: last.uid, steps: [step]};
        else if (s.pending.length) {
            const firstFree = s.pending.find(p => !p.frozen);
            if (!firstFree) return alert("Nothing after the emulator start yet — add steps once it has booted.");
            op = {op: "insert", before: firstFree.uid, steps: [step]};
        } else op = {op: "insert", at: "end", steps: [step]};
    }
    draftOps([op]);
}

/* ── instances viewer ────────────────────────────────────────────────── */

async function loadInstances() {
    let list = [];
    try { list = (await api("/instances")).instances || []; } catch (e) {}
    // only this run's instances (the ones in its context)
    Live.instances = list.filter(i => i.source === "run");
    if (!Live.instances.some(i => i.id === Live.instSel))
        Live.instSel = (Live.instances.find(i => (i.capabilities || []).includes("screenshot")) || Live.instances[0] || {}).id || null;
    const tabs = $("lv-tabs");
    tabs.innerHTML = Live.instances.map(i =>
        `<button class="${i.id === Live.instSel ? "on" : ""}" data-iid="${esc(i.id)}" title="${esc(i.kind)} pid ${esc(i.pid)}">${esc(i.label)}</button>`).join("");
    tabs.querySelectorAll("button").forEach(b => b.onclick = () => {
        Live.instSel = b.dataset.iid; Live.ocr = null; loadInstances(); Live.refreshShot(true);
    });
    const inst = currentInstance();
    const caps = (inst && inst.capabilities) || [];
    $("lv-noimg").style.display = inst ? "none" : "";
    $("lv-imgwrap").style.display = inst && caps.includes("screenshot") ? "" : "none";
    $("lv-tty").style.display = inst && caps.includes("tty") && !caps.includes("screenshot") ? "" : "none";
    renderKeysBox();
    Live.showReportShot();
}

function currentInstance() { return Live.instances.find(i => i.id === Live.instSel) || null; }

function viewerTick(changed) {
    // Running: refresh on an interval. Suspended/single-step: ONE capture when
    // the run parks (or moves on), then hold until the step changes again --
    // same rule the GIF recorder follows. Manual refresh always works.
    const s = Live.session;
    if (!s) return;
    const key = `${s.run_id}:${s.cursor}:${s.executed.length}:${s.state}`;
    if (s.state === "running") {
        if (Date.now() - Live.lastShotAt > RUN_REFRESH_MS) Live.refreshShot(false);
        $("lv-view-status").textContent = "live · refreshing while the step runs";
    } else {
        if (key !== Live.shotKey) { Live.shotKey = key; Live.ocr = null; Live.refreshShot(false); }
        $("lv-view-status").textContent = "held · suspended (refreshes when the step moves)";
    }
}

Live.refreshShot = async function (manual) {
    const inst = currentInstance();
    Live.lastShotAt = Date.now();
    if (!inst) return;
    const caps = inst.capabilities || [];
    if (caps.includes("screenshot")) {
        if (manual) Live.ocr = null;
        if (Live.ocr) return;                      // an OCR preview is on screen
        const img = $("lv-img");
        const url = `${API}/instances/${encodeURIComponent(inst.id)}/screenshot?_=${Date.now()}`;
        await new Promise(res => {
            const tmp = new Image();
            tmp.onload = () => { img.src = tmp.src; fitImage(); res(); };
            tmp.onerror = () => res();
            tmp.src = url;
        });
        $("lv-ocr").style.display = "none";
        showCropFromParams();
    } else if (caps.includes("tty")) {
        try {
            const d = await api(`/instances/${encodeURIComponent(inst.id)}/tty?tail=200`);
            $("lv-tty").textContent = d.text || "";
        } catch (e) { $("lv-tty").textContent = e.message; }
    }
};

/* ── report view (offline): the selected step's shot from the latest report ── */

const reportViewActive = () => Live.reportView && !Live.on;
const REPORT_TITLE = "when no run is live, show the selected step's screenshot from the latest report";
// With the A/B toggle up, the report view shows the latest report of that slot
// rather than the latest of any kind.
const reportSlot = () => curSlot();
const repArchKey = () => "tb-rep-arch:" + mod();
const repArch = () => Live.repArch || "";
// A report picked by id in the report picker, for this test ("" = the newest)
const repPick = () => (Live.repPick && Live.repPick.mod === mod() && Live.repPick.slot === reportSlot()
                       && Live.repPick.arch === repArch()) ? Live.repPick.id : "";
const slotQ = (sep) => {
    const q = [];
    if (reportSlot()) q.push(`slot=${reportSlot()}`);
    if (repArch()) q.push(`arch=${repArch()}`);
    if (repPick()) q.push(`report=${repPick()}`);
    return q.length ? sep + q.join("&") : "";
};
// "slot A" / "" -- how the UI names a report slot
const slotName = sl => !sl ? "" : sl === "plain" ? "plain run" : sl === "HOST" ? "host build" : "slot " + sl;
// "report #2884 · slot A · APPLE_SILICON · FAIL · qemusvilmachine.col · 2026-10-07 16:58" for whatever the view shows
const reportLabel = d => [`report #${d.report_id}`, slotName(d.report_slot), d.arch, d.status,
                          d.host, d.when].filter(Boolean).join(" · ");

Live.toggleReportView = function () {
    Live.reportView = !Live.reportView;
    const b = $("lv-btn-report");
    b.textContent = `Report view: ${Live.reportView ? "ON" : "OFF"}`;
    b.classList.toggle("on", Live.reportView);
    b.setAttribute("aria-pressed", Live.reportView);
    $("lv-rightcol").classList.toggle("report", Live.reportView);
    renderAb();
    requestAnimationFrame(fitImage);
    syncReportColBoxes();
    if (Live.reportView) { loadRepArches().then(() => loadReportSteps(true)).then(() => Live.showReportShot()); }
    else { $("lv-view-status").textContent = ""; $("lv-ocr").style.display = "none"; decorateReportCols(); if (!Live.on) loadInstances(); }
};

/* per-step verdict / time columns on the left cards, and the step's own
   output (the OCR text) in the side panel */

const colsKey = () => "tb-report-cols:" + mod();
function loadReportCols() {
    let c = {pf: true, time: true};
    try { const v = JSON.parse(localStorage.getItem(colsKey()) || "null"); if (v) c = {...c, ...v}; } catch (e) {}
    return c;
}
Live.setReportCols = function () {
    const c = {pf: $("tb-col-pf").checked, time: $("tb-col-time").checked};
    try { localStorage.setItem(colsKey(), JSON.stringify(c)); } catch (e) {}
    decorateReportCols();
};
// Host arches (APPLE_SILICON, LINUX_VIRT, WIN_PHY, ...) the selected slot has
// reports from, for the report-view filter: each one's newest report stays
// reachable even when a newer run on another arch would be "the latest". The
// choice is remembered per test; one the slot has no report from falls back
// to "newest". The dropdown is up whenever the slot has a report with an arch.
async function loadRepArches() {
    const m = mod(), sel = $("tb-rep-arch");
    if (!m || !sel) return;
    const slot = reportSlot();
    let d = null;
    try { d = await api(`/tests/${encodeURIComponent(m)}/reports/arches${slot ? "?slot=" + slot : ""}`); }
    catch (e) {}
    if (m !== mod() || slot !== reportSlot()) return;     // test / slot changed while fetching
    const list = (d && d.arches) || [];
    Live.repArches = {mod: m, slot, list, latest: d && d.latest, slots: (d && d.slots) || {}};
    let saved = "";
    try { saved = localStorage.getItem(repArchKey()) || ""; } catch (e) {}
    Live.repArch = list.some(a => a.arch === saved) ? saved : "";
    const latest = Live.repArches.latest;
    const opt = (v, txt, st) => `<option value="${v}" class="st-${(st || "").toLowerCase()}">${escapeHtml(txt)}</option>`;
    sel.innerHTML = opt("", `newest${latest && latest.arch ? " (" + latest.arch + ")" : ""}`, latest && latest.status)
        + list.map(a => opt(a.arch, [a.arch, a.status, "#" + a.report_id, a.when && a.when.slice(5, 16)]
                                    .filter(Boolean).join(" · "), a.status)).join("");
    sel.value = Live.repArch;
    await loadRepPicks();
    syncReportColBoxes();
}
Live.setRepArch = function (a) {
    Live.repArch = a || "";
    try { localStorage.setItem(repArchKey(), Live.repArch); } catch (e) {}
    Live.reportSteps = null;
    loadRepPicks().then(() => { syncReportColBoxes(); if (reportViewActive()) Live.showReportShot(); });
};
// The report picker: the newest reports of the slot/arch, so the view can work
// through an older run than the newest -- the newest one often stopped at a
// pause before the steps being looked at ever ran. Not remembered: a pick is
// for this look, and the next visit should show the newest run again.
async function loadRepPicks() {
    const m = mod(), sel = $("tb-rep-pick");
    if (!m || !sel) return;
    const slot = reportSlot(), arch = repArch();
    const q = [slot && "slot=" + slot, arch && "arch=" + arch, "limit=40"].filter(Boolean).join("&");
    let d = null;
    try { d = await api(`/tests/${encodeURIComponent(m)}/reports/recent?${q}`); } catch (e) {}
    if (m !== mod() || slot !== reportSlot() || arch !== repArch()) return;
    const list = (d && d.reports) || [];
    const keep = repPick();
    if (!list.some(r => String(r.report_id) === String(keep))) Live.repPick = null;
    const opt = (v, txt, st) => `<option value="${v}" class="st-${(st || "").toLowerCase()}">${escapeHtml(txt)}</option>`;
    sel.innerHTML = opt("", "newest")
        + list.map(r => opt(r.report_id, ["#" + r.report_id, r.status, r.when && r.when.slice(5, 16), r.host]
                                         .filter(Boolean).join(" · "), r.status)).join("");
    sel.value = repPick() ? String(repPick()) : "";
    Live.repPickCount = {mod: m, n: list.length};
}
Live.setRepPick = function (id) {
    Live.repPick = id ? {mod: mod(), slot: reportSlot(), arch: repArch(), id: String(id)} : null;
    const sel = $("tb-rep-pick");
    if (sel) sel.value = id ? String(id) : "";
    Live.reportSteps = null;
    if (reportViewActive()) Live.showReportShot();
};

function syncReportColBoxes() {
    const c = loadReportCols();
    $("tb-col-pf").checked = c.pf; $("tb-col-time").checked = c.time;
    $("tb-repcols").style.display = Live.reportView ? "" : "none";
    const ra = Live.repArches, fresh = ra && ra.mod === mod() && ra.slot === reportSlot();
    $("tb-reparch").style.display = Live.reportView && fresh && ra.list.length ? "" : "none";
    const rp = Live.repPickCount;
    $("tb-reppick").style.display = Live.reportView && rp && rp.mod === mod() && rp.n > 1 ? "" : "none";
    if (!reportViewActive()) showReportWhich(null);       // off, or a run is live
}
// The "viewing ..." line next to the report-view controls: which report the
// cards / screenshot / OCR text come from, linked to its HTML report.
function showReportWhich(rs) {
    const w = $("tb-repwhich");
    if (!w) return;
    w.style.display = reportViewActive() ? "" : "none";
    w.classList.toggle("none", !!(rs && rs.none));
    if (!rs) { w.textContent = ""; return; }
    if (rs.none) {
        w.textContent = ["no", slotName(rs.slot), repArch(), "report yet"].filter(Boolean).join(" ");
        return;
    }
    w.innerHTML = "viewing " + (rs.report_url ? `<a href="${rs.report_url}" target="_blank" title="open the HTML report">` : "")
        + escapeHtml(reportLabel(rs)) + (rs.report_url ? "</a>" : "");
}
const escapeHtml = t => String(t).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
// Fetch the latest report's per-step results (cached per test; refetched when
// the test changes or report view is toggled on).
async function loadReportSteps(force) {
    const m = mod();
    if (!m) { Live.reportSteps = null; return null; }
    const slot = reportSlot();
    if (!force && Live.reportSteps && Live.reportSteps.mod === m && Live.reportSteps.slot === slot
        && Live.reportSteps.arch_f === repArch() && Live.reportSteps.pick === repPick())
        return Live.reportSteps;
    const pick = repPick();
    try {
        const d = await api(`/tests/${encodeURIComponent(m)}/reports/latest/steps${slotQ("?")}`);
        Live.reportSteps = {...d, report_slot: d.slot, mod: m, slot, arch_f: repArch(), pick, steps: d.steps || {}};
    } catch (e) { Live.reportSteps = {mod: m, slot, arch_f: repArch(), pick, steps: {}, none: true}; }
    return Live.reportSteps;
}
// The plan uid of card i as a run records it (session.json "executed"): a
// template step is "e<entry>:<step id>", a plain entry "e<entry>". null when
// the card has no stable one (a template step without an id, a band).
const reportUid = i => {
    const pe = State.planEdit, s = State.steps[i];
    if (pe) return pe.reportMap && pe.reportMap.entryNo && s && s.id
        ? `e${pe.reportMap.entryNo}:${s.id}` : null;
    return s && !isPlanRef(s) ? `e${i + 1}` : null;
};
// The report step a plan uid ran as: the exact uid, else (the band moved, or
// its entry carries a drafted uid) the first one with the same template step id.
function uidOrdinal(byUid, uid) {
    if (!byUid || !uid) return null;
    if (byUid[uid] != null) return byUid[uid];
    if (!uid.includes(":")) return null;
    const tail = ":" + uid.split(":").pop();
    const k = Object.keys(byUid).find(u => u.endsWith(tail));
    return k ? byUid[k] : null;
}
// report step number of card i. Reports number steps in the order they
// EXECUTED, which a retry or a Pause-interrupted step shifts off the plan
// position, so a report whose run left session.json is looked up through its
// own plan uid / plan position map; an older one by plan position.
// While a template's own steps are being edited, card i is template step i:
// look up the report step the test's band ran it as (null = not in the test's
// expansion, e.g. a step added since).
const reportStepNo = i => {
    const rs = Live.reportSteps || {};
    const byUid = rs.by_uid && Object.keys(rs.by_uid).length ? rs.by_uid : null;
    const byPos = rs.by_pos && Object.keys(rs.by_pos).length ? rs.by_pos : null;
    const viaPos = p => p == null ? null : byPos ? (byPos[p] != null ? byPos[p] : null) : p;
    const pe = State.planEdit;
    if (pe) {
        const rm = pe.reportMap, s = State.steps[i];
        if (!rm) return null;
        if (byUid && s && s.id) {
            const o = uidOrdinal(byUid, reportUid(i));
            if (o != null) return o;
        }
        if (s && s.id) return viaPos(rm.byId[s.id] != null ? rm.byId[s.id] : null);
        return viaPos(rm.offset + i + 1);
    }
    const r = expandedRanges()[i]; return viaPos(r ? r[0] : i + 1);
};

function decorateReportCols() {
    const cards = DOM.stepsContainer.querySelectorAll(".step");
    cards.forEach(c => c.querySelectorAll(".rv-pf, .rv-time").forEach(n => n.remove()));
    if (!reportViewActive() || !Live.reportSteps || Live.reportSteps.mod !== mod()
        || Live.reportSteps.slot !== reportSlot() || Live.reportSteps.arch_f !== repArch()) return;
    const cols = loadReportCols(), rs = Live.reportSteps.steps;
    // cards carry no index attribute; plan bands are not .step, so pair by order
    let ci = 0;
    State.steps.forEach((s, i) => {
        if (isPlanRef(s)) return;
        const card = cards[ci++];
        const r = card && rs[reportStepNo(i)];
        if (!card) return;
        const del = card.querySelector(".btn-delete");
        const put = (cls, text, title) => {
            const n = document.createElement("span");
            n.className = cls; n.textContent = text; if (title) n.title = title;
            card.insertBefore(n, del);
            return n;
        };
        if (cols.pf) {
            const st = r ? r.status : "";
            const k = st === "PASS" ? "P" : st === "FAIL" || st === "ERROR" ? "F" : st === "WARN" ? "W" : st ? "S" : "";
            put("rv-pf " + k, k || "–", r ? st : "no result in latest report");
        }
        if (cols.time) put("rv-time", r && r.duration != null ? r.duration.toFixed(1) + "s" : "–");
    });
}

// The step's own output in the side panel: it changes with the selected step.
function showReportOcr() {
    const box = $("lv-ocr");
    Live.ocr = null;                     // a stale live preview must not stick
    const i = State.selectedIndex;
    const r = (i != null && Live.reportSteps) ? Live.reportSteps.steps[reportStepNo(i)] : null;
    if (!r) { box.style.display = "none"; return; }
    const v = $("lv-ocr-verdict");
    v.textContent = r.status || "";
    v.className = r.status === "PASS" ? "pass" : r.status === "FAIL" ? "fail" : "wait";
    $("lv-ocr-text").textContent = r.output || "(no output recorded for this step)";
    $("lv-ocr-meta").textContent = `report #${Live.reportSteps.report_id} · step ${reportStepNo(i)}`
        + (r.duration != null ? ` · ${r.duration.toFixed(1)}s` : "");
    box.style.display = "";
}

Live.showReportShot = async function () {
    syncReportColBoxes();
    if (!reportViewActive()) return;
    const seq = ++Live.reportSeq;
    await loadReportSteps(false);
    if (seq !== Live.reportSeq || !reportViewActive()) return;
    decorateReportCols();
    showReportOcr();
    showReportWhich(Live.reportSteps);
    const status = $("lv-view-status"), noimg = $("lv-noimg"), wrap = $("lv-imgwrap");
    const none = msg => {
        wrap.style.display = "none"; noimg.style.display = ""; noimg.textContent = msg;
        status.textContent = "report view";
    };
    if (!mod()) return none("Pick a test.");
    if (Live.reportSteps && Live.reportSteps.none) return none(noReportText());
    if (State.selectedIndex == null) return none("Select a step to see its screenshot from the latest report.");
    const step = reportStepNo(State.selectedIndex);   // reports number the expanded steps from 1
    if (step == null) return none(State.planEdit && !State.planEdit.reportMap
        ? "This template isn't used by the selected test, so its report has no steps for it."
        : "This step isn't in the latest report (new since that run, or not reached).");
    let d;
    const uid = reportUid(State.selectedIndex);
    try {
        d = await api(`/tests/${encodeURIComponent(mod())}/reports/latest/screenshot?step=${step}`
                      + (uid ? "&uid=" + encodeURIComponent(uid) : "") + slotQ("&"));
    } catch (e) {
        if (seq !== Live.reportSeq || !reportViewActive()) return;
        if (e.code === "not_run") {
            // an earlier step's shot would pass for this one's screen: say so,
            // and offer the newest report where this step did run
            const ran = e.detail && e.detail.ran_in;
            none(`${e.message}.` + (ran ? "" : " Pick an older report in the report list."));
            if (ran) {
                const b = document.createElement("button");
                b.textContent = `show report #${ran.report_id} (${ran.status}${ran.when ? " · " + ran.when.slice(5, 16) : ""}), where it ran`;
                b.style.marginLeft = "0.5em";
                b.onclick = () => Live.setRepPick(ran.report_id);
                noimg.appendChild(b);
            }
            return;
        }
        return none(e.code === "no_report" ? noReportText()
                  : e.code === "no_screenshot" ? `${reportLabel(Live.reportSteps)} has no screenshot at or before step ${step}.`
                  : `Report view: ${e.message}`);
    }
    await new Promise(res => {
        const tmp = new Image();
        tmp.onload = () => {
            if (seq === Live.reportSeq && reportViewActive()) {
                $("lv-img").src = tmp.src;
                noimg.style.display = "none"; wrap.style.display = ""; fitImage();
                status.textContent = `report #${d.report_id} · ` + (d.exact ? `step ${d.step}`
                    : `step ${d.shot_step} (last shot before step ${d.step})`);
            }
            res();
        };
        tmp.onerror = () => { if (seq === Live.reportSeq) none("Report screenshot failed to load."); res(); };
        tmp.src = d.url;
    });
};

// Why the report view is empty, and where reports do exist.
function noReportText() {
    const which = [slotName(reportSlot()), repArch()].filter(Boolean).join(" ");
    let t = `No ${which ? which + " " : ""}report for this test yet.`;
    if (reportSlot()) t += ` Press ${$("lv-run").textContent.replace(/^\W+/, "")} to make one.`;
    // only slots the toggle offers: HOST / plain runs aren't reachable from here
    const offered = Object.keys((abShown() && Live.ab.slots) || {});
    const others = Object.entries((Live.repArches && Live.repArches.slots) || {})
        .filter(([sl]) => sl !== reportSlot() && offered.includes(sl));
    if (reportSlot() && others.length)
        t += " Reports exist for: " + others.map(([sl, id]) => `${slotName(sl)} (#${id})`).join(", ") + ".";
    return t;
}

function fitImage() {
    const img = $("lv-img"), box = $("lv-screen");
    if (!img.naturalWidth) return;
    const bw = box.clientWidth - 8, bh = box.clientHeight - 8;
    const k = Math.min(bw / img.naturalWidth, bh / img.naturalHeight, 1.5);
    img.style.width = Math.max(1, Math.floor(img.naturalWidth * k)) + "px";
    img.style.height = Math.max(1, Math.floor(img.naturalHeight * k)) + "px";
    showCropFromParams();
}
window.addEventListener("resize", fitImage);

/* ── OCR preview + crop box ──────────────────────────────────────────── */

Live.previewOcr = async function () {
    const note = $("lv-ocr-bar-note");
    note.textContent = "reading…";
    const param = getParams();
    const inst = currentInstance();
    if (!param.name && inst && inst.id.startsWith("run:")) param.name = inst.id.slice(4);
    try {
        const d = await api(`/tests/${encodeURIComponent(mod())}/ocr-preview`, {method: "POST", body: {param}});
        const r = (d.results || [])[0];
        if (!r) throw new Error("no result");
        Live.ocr = r;
        $("lv-img").src = r.image; await new Promise(res => { $("lv-img").onload = res; setTimeout(res, 500); });
        $("lv-img").onload = null;
        fitImage();
        const v = $("lv-ocr-verdict");
        v.textContent = r.verdict;
        v.className = r.found ? "pass" : r.failphrase_seen ? "fail" : "wait";
        const phrases = [].concat(r.resolved.successphrase || [], r.resolved.failphrase || [], r.resolved.notphrase || []).filter(Boolean);
        let html = esc(r.text);
        phrases.forEach(p => {
            const re = new RegExp(p.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/&/g, "&amp;").replace(/</g, "&lt;"), "gi");
            html = html.replace(re, m => `<mark>${m}</mark>`);
        });
        $("lv-ocr-text").innerHTML = html;
        $("lv-ocr-meta").textContent = `${r.label} · scale ${r.scale}× · ${r.image_size ? r.image_size.join("×") : ""} · drag on the image to set the crop box`;
        $("lv-ocr").style.display = "";
        $("lv-view-status").textContent = "OCR preview (Refresh returns to the live screen)";
        note.textContent = "";
    } catch (e) { note.textContent = e.message; }
};

function scaleOf() {
    // crop params are NATIVE pixels; captures are native × instance scale
    return (Live.ocr && Live.ocr.scale) || 1;
}

function showCropFromParams() {
    const box = $("lv-crop"), img = $("lv-img");
    const val = (k) => { const el = document.getElementById(`p_${k}`); return el ? el.value : ""; };
    const v = ["startx", "starty", "stopx", "stopy"].map(k => parseFloat(val(k)));
    const isOcr = canonAction(State.currentSelectedAction) === "screen.find_text";
    if (!isOcr || v.some(isNaN) || !img.naturalWidth || !Live.ocr) { box.style.display = "none"; return; }
    const k = (img.clientWidth / img.naturalWidth) * scaleOf();
    box.style.left = (v[0] * k) + "px"; box.style.top = (v[1] * k) + "px";
    box.style.width = ((v[2] - v[0]) * k) + "px"; box.style.height = ((v[3] - v[1]) * k) + "px";
    box.style.display = "block";
}
document.addEventListener("input", (e) => { if (e.target.closest && e.target.closest("#param-table")) showCropFromParams(); });

(function setupCropDrag() {
    const wrap = $("lv-imgwrap"), img = $("lv-img"), draw = $("lv-crop-draw");
    const pt = (e) => { const r = img.getBoundingClientRect();
        return [Math.max(0, Math.min(r.width, e.clientX - r.left)), Math.max(0, Math.min(r.height, e.clientY - r.top))]; };
    wrap.addEventListener("mousedown", (e) => {
        if (!Live.ocr || canonAction(State.currentSelectedAction) !== "screen.find_text") return;
        e.preventDefault();
        Live.cropDrag = pt(e);
        wrap.classList.add("cropping");
    });
    window.addEventListener("mousemove", (e) => {
        if (!Live.cropDrag) return;
        const [x0, y0] = Live.cropDrag, [x1, y1] = pt(e);
        Object.assign(draw.style, {display: "block", left: Math.min(x0, x1) + "px", top: Math.min(y0, y1) + "px",
                                   width: Math.abs(x1 - x0) + "px", height: Math.abs(y1 - y0) + "px"});
    });
    window.addEventListener("mouseup", (e) => {
        if (!Live.cropDrag) return;
        const [x0, y0] = Live.cropDrag, [x1, y1] = pt(e);
        Live.cropDrag = null; wrap.classList.remove("cropping"); draw.style.display = "none";
        if (Math.abs(x1 - x0) < 4 || Math.abs(y1 - y0) < 4) return;
        const k = (img.naturalWidth / img.clientWidth) / scaleOf();   // display px -> native px
        const set = (key, v) => { const el = document.getElementById(`p_${key}`); if (el && !el.disabled) el.value = Math.round(v); };
        set("startx", Math.min(x0, x1) * k); set("starty", Math.min(y0, y1) * k);
        set("stopx", Math.max(x0, x1) * k); set("stopy", Math.max(y0, y1) * k);
        showCropFromParams();
        $("lv-ocr-bar-note").textContent = "crop set (unsaved) — Preview OCR to check it";
    });
})();

/* ── send keys (runs a real step inside the suspended run) ───────────── */

const QEMU_KEY = {Return: "ret", Esc: "esc", Tab: "tab", BackSpace: "backspace", Up: "up", Down: "down",
                  Left: "left", Right: "right", F1: "f1", F2: "f2", F3: "f3", F10: "f10", space: "spc"};

function renderKeysBox() {
    const inst = currentInstance();
    const kind = inst ? inst.kind : "";
    const ok = !!(Live.session && Live.session.manual_steps_ok && inst && ["86box", "dosbox", "qemu", "basilisk"].includes(kind));
    $("lv-keys").classList.toggle("disabled", !ok);
    $("lv-keys-send").disabled = !ok;
    $("lv-keys-kind").textContent = inst ? `→ ${inst.label}` : "";
    if (ok && /^available while|^no key step/.test($("lv-keys-status").textContent)) $("lv-keys-status").textContent = "";
    if (!ok) $("lv-keys-status").textContent = !Live.session ? "available while a run of this test is suspended"
        : Live.session.state !== "suspended" ? "available while the run is suspended (Pause / breakpoint / single-step)"
        : inst ? `no key step for ${kind} instances` : "";
    $("lv-keys-record").disabled = !(Live.session && Live.session.follows_draft);
    $("lv-keys-chips").innerHTML = Live.keys.map((k, i) => `<span data-i="${i}" title="click to remove">${esc(k)}</span>`).join("");
    $("lv-keys-chips").querySelectorAll("span").forEach(sp => sp.onclick = () => { Live.keys.splice(+sp.dataset.i, 1); renderKeysBox(); });
}
document.addEventListener("click", (e) => {
    const b = e.target.closest(".lv-kb button");
    if (!b) return;
    Live.keys.push(b.dataset.k); renderKeysBox();
});
Live.clearKeys = () => { Live.keys = []; $("lv-keys-text").value = ""; renderKeysBox(); };

function keySteps(inst, text, keys, shot) {
    const name = inst.id.startsWith("run:") ? inst.id.slice(4) : inst.label;
    if (inst.kind === "qemu" || inst.kind === "basilisk") {
        const out = [];
        if (text) out.push({action: "qemu.type_text", title: `manual: type "${text}"`,
                            param: {name, inputstring: text, takeascreenshot: shot && !keys.length}});
        if (keys.length) out.push({action: "qemu.press_keys", title: `manual: ${keys.join(", ")}`,
                                   param: {name, keys: keys.map(k => QEMU_KEY[k] || k.toLowerCase()), takeascreenshot: shot}});
        return out;
    }
    const param = {name, takeascreenshot: shot};
    if (text) param.cmd_text = text;
    if (keys.length) param.special_keys = keys.slice();
    return [{action: "pc.type_text", title: `manual: ${[text && `"${text}"`, ...keys].filter(Boolean).join(" + ")}`, param}];
}

Live.sendKeys = async function () {
    const inst = currentInstance(), s = Live.session;
    if (!inst || !s) return;
    const text = $("lv-keys-text").value;
    if (!text && !Live.keys.length) return;
    const steps = keySteps(inst, text, Live.keys, $("lv-keys-shot").checked);
    const record = $("lv-keys-record").checked;
    const st = $("lv-keys-status");
    const msgs = [];
    $("lv-keys-send").disabled = true;
    try {
        for (const step of steps) {
            st.textContent = `running ${step.action}…`;
            const d = await api(`/runs/${s.run_id}/adhoc`, {method: "POST", body: {step, record}});
            const rec = (d.result && d.result.record) || {};
            msgs.push(`${rec.status || "?"} · ${step.action}${record ? " · recorded in the draft" : ""}`);
            if (rec.status !== "PASS" && rec.status !== "WARN")
                msgs.push(String((d.result && (d.result.output || d.result.error)) || "").split("\n").slice(-3).join("\n"));
            Live.session = d.session;
        }
        Live.keys = []; $("lv-keys-text").value = "";
        renderKeysBox();
        st.textContent = msgs.join("\n");
    } catch (e) { renderKeysBox(); st.textContent = e.message; }
    $("lv-keys-send").disabled = false;
    Live.ocr = null; Live.refreshShot(true);
    renderLiveTimeline(); renderControlBar();
    if (record) loadDraft();
};

/* ── splitter ────────────────────────────────────────────────────────── */

(function setupSplit() {
    const split = $("lv-split"), pane = $("lv-pane"), col = $("lv-rightcol");
    let drag = null;
    split.addEventListener("mousedown", (e) => { drag = {y: e.clientY, h: pane.getBoundingClientRect().height}; e.preventDefault(); });
    window.addEventListener("mousemove", (e) => {
        if (!drag) return;
        const total = col.getBoundingClientRect().height;
        const h = Math.max(120, Math.min(total - 120, drag.h - (e.clientY - drag.y)));
        pane.style.flex = `0 0 ${h}px`;
        fitImage();
    });
    window.addEventListener("mouseup", () => { drag = null; });
})();

document.addEventListener("DOMContentLoaded", () => {
    // the template's own init() runs on the same event, before this one
    renderKeysBox();
    poll(true);
});
})();
