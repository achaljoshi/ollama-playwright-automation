/* QA Agent Team — single-page app. No framework, no build step.
   Everything from tickets, the KB or the application under test is inserted as TEXT (h() never sets
   innerHTML), so hostile content cannot run script in this page. The one exception is the Ask
   answer view, which sets innerHTML only from mdHtml() (pages2.js) — a renderer that escapes its
   input before generating any tags, so answer text still cannot inject markup. */
"use strict";

const S = { state: null, refresh: null, selItem: null, showBrowser: false, jobWatch: null,
  itemsAll: null, itemsTask: null, eventsAll: null, eventsTask: null };
const TESTING = ["functional", "api", "exploratory", "accessibility", "performance", "visual", "security", "cross_browser", "access",
  "data_access", "contract", "responsive", "email_check", "localization", "load"];
const TYPE_CHOICES = [
  ["functional", "UI flows", "Test cases designed from the story and the KB, run in the browser"],
  ["api", "API", "Contract tests: status codes, fields, auth, latency"],
  ["exploratory", "Exploratory", "A charter session hunting for errors, broken and slow pages"],
  ["regression", "Regression", "Re-run the regression suite"],
  ["accessibility", "Accessibility", "axe-core audit of the key pages"],
  ["performance", "Performance", "Web vitals against budgets and the approved baseline"],
  ["visual", "Visual", "Screenshot diff against approved baselines"],
  ["security", "Security (passive)", "Headers, cookies, CORS, error leakage, anonymous access"],
  ["cross_browser", "Firefox + WebKit", "Re-run the UI cases on other browser engines"],
  ["access", "Roles & access", "Each role signs in and reaches only what it should"],
  ["data_access", "Cross-user data", "Replays each user's API reads as every other user (IDOR)"],
  ["contract", "API contract", "Status codes and response schemas against the OpenAPI spec"],
  ["responsive", "Phone & tablet", "Key pages on iPhone, Pixel and iPad: layout, tap targets, text"],
  ["localization", "Languages", "Each locale: untranslated text, raw keys, cut-off labels"],
  ["load", "Light load", "A few simultaneous users (only where allowed): errors and p95"],
  ["coverage", "Coverage analysis", "What exists vs what was tested; ranked gaps"],
  ["automation", "Automate (TypeScript)", "Write Playwright tests for the cases that pass"],
  ["smoke", "Health check only", "Only check the environment is up"],
];
const MODE_HELP = {
  full: "Agents that may write can create and change data (own test data only).",
  allowlist: "Writes only to the paths you list (login is always allowed).",
  read_mostly: "Reads and login only.",
  denied: "Production: never tested, every request to its hosts is blocked.",
};

// ── DOM + API helpers ────────────────────────────────────────────────────────
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "style") el.style.cssText = v;
    else if (k in el && k !== "list") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const $ = (sel) => document.querySelector(sel);
function fill(el, ...kids) {
  el.replaceChildren();
  for (const k of kids.flat(Infinity)) if (k !== null && k !== undefined && k !== false) el.append(k instanceof Node ? k : String(k));
  return el;
}

async function api(method, path, body) {
  const opts = { method, headers: { "X-OAPW-Token": window.OAPW_TOKEN } };
  if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  const r = await fetch(path, opts);
  const isJson = (r.headers.get("content-type") || "").includes("json");
  const data = isJson ? await r.json() : await r.text();
  if (!r.ok) throw new Error((data && data.detail) || r.statusText);
  return data;
}

function toast(msg, err) {
  const t = h("div", { class: "toast" + (err ? " err" : ""), text: msg });
  $("#toast").append(t);
  setTimeout(() => t.remove(), err ? 7000 : 3500);
}
async function act(fn, ok) {
  try { const r = await fn(); if (ok) toast(ok); return r; } catch (e) { toast(e.message, true); throw e; }
}

/** Toggle buttons (keyboard and screen-reader friendly) that add/remove values in a Set. */
function pickChips(choices, set) {
  return choices.map(([value, label]) => {
    const b = h("button", { type: "button", class: "chip pick", text: label, "aria-pressed": "false" });
    b.addEventListener("click", () => {
      const on = !set.has(value);
      on ? set.add(value) : set.delete(value);
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", String(on));
    });
    return b;
  });
}

const verdict = (v, label) => h("span", { class: "v " + (v || "none"), text: label || v || "—" });
const field = (label, input) => h("label", { class: "field" }, h("span", { text: label }), input);
const panel = (...kids) => h("div", { class: "panel" }, ...kids);
const time = (iso) => (iso ? iso.replace("T", " ").slice(0, 16) : "");

function lightbox(src) { const lb = $("#lightbox"); lb.querySelector("img").src = src; lb.hidden = false; }
$("#lightbox").addEventListener("click", () => { $("#lightbox").hidden = true; });

// ── Shell: state, project picker, health ─────────────────────────────────────
async function loadState() {
  try { S.state = await api("GET", "/api/state"); } catch (e) { return; }
  const st = S.state;
  const pick = $("#project-pick");
  fill(pick, 
    ...(st.project ? [] : [h("option", { value: "", text: "— no project —" })]),
    ...st.projects.map((p) => h("option", { value: p.slug, text: p.name, selected: st.project && p.slug === st.project.slug })),
  );
  const badge = $("#cards-badge");
  badge.hidden = !st.open_cards; badge.textContent = st.open_cards || "";
  foldNav(st);
  const o = st.ollama || {};
  const dot = (ok, warn) => h("span", { class: "dot " + (ok ? "ok" : warn ? "warn" : "") });
  const cloud = o.provider && o.provider !== "ollama";
  // Muse-hosted mode (R2/F10): no in-app model exists by design — Muse does the
  // thinking from outside — so the Ollama lines would be a permanent false alarm.
  fill($("#health"),
    st.claude_hosted ? h("div", {}, dot(true), "Run by Muse — no in-app model to start") : null,
    st.claude_hosted ? null : cloud ? h("a", { href: "#/system", style: "color:inherit" }, dot(o.provider_ok), o.provider_label, o.provider_ok ? "" : ": set it up") : null,
    st.claude_hosted ? null : cloud ? h("div", {}, dot(o.provider_ok), o.judge_model) : null,
    st.claude_hosted ? null : o.needed === false ? h("div", {}, dot(true), "Knowledge search: Voyage AI") : null,
    st.claude_hosted ? null : o.needed === false ? null : o.up ? h("div", {}, dot(true), "Ollama running") : h("a", { href: "#/system", style: "color:inherit" }, dot(false), "Ollama not running: start it"),
    st.claude_hosted ? null : o.needed !== false && o.up && !cloud ? h("div", {}, dot(o.default_ok), o.default_model) : null,
    st.claude_hosted ? null : o.needed !== false && o.up && !cloud ? h("div", {}, dot(o.judge_ok, true), o.judge_model, o.judge_ok ? "" : " (fallback)") : null,
    st.claude_hosted ? null : o.needed !== false && o.up ? h("div", {}, dot(o.embed_ok), o.embed_model) : null,
    st.jobs.length ? h("div", {}, dot(true, true), `${st.jobs.length} job(s) running`) : null,
  );
  const banner = $("#stop-banner");
  if (st.stop) {
    banner.hidden = false;
    fill(banner, h("span", { text: "STOP is set: " + st.stop + " — nothing runs and every write is refused." }),
      h("button", { class: "small", text: "Resume", onclick: () => act(() => api("POST", "/api/resume"), "Resumed").then(loadState) }));
  } else banner.hidden = true;
}
$("#project-pick").addEventListener("change", (e) => {
  if (!e.target.value) return;
  act(() => api("POST", `/api/projects/${e.target.value}/activate`), "Project switched").then(() => { loadState(); route(); });
});

// Fold genuinely-empty subsystems into a "More tools" nav group (R8): only in the
// Muse-hosted model, only while the subsystem holds no rows, and reversibly — the
// links keep working from the group, and a link returns to its place the moment its
// subsystem has data. Runs on every state refresh, so it must be idempotent.
const FOLD_DEFS = [
  ["schedules", (t) => (t.schedules || 0) === 0 && (t.deploys || 0) === 0],
  ["compare", (t) => (t.compare || 0) === 0],
];
function foldNav(st) {
  const nav = $("#nav");
  if (!nav) return;
  let group = nav.querySelector(".nav-more");
  const tools = st.tools || {};
  for (const [key, isEmpty] of FOLD_DEFS) {
    const link = nav.querySelector(`a[data-fold="${key}"]`);
    if (!link) continue;
    if (!link.dataset.home) {          // remember where the link lives when unfolded
      link.dataset.home = "1";
      link._homeParent = link.parentElement;
      link._homeNext = link.nextElementSibling;
    }
    if (st.claude_hosted && isEmpty(tools)) {
      if (!group) {
        group = h("div", { class: "nav-more" },
          h("span", { class: "nav-group", text: "More tools" }),
          h("div", { class: "nav-note", text: "These fill when runs are executed inside the app; current runs are Muse-hosted." }));
        nav.append(group);
      }
      if (link.parentElement !== group) group.append(link);
    } else if (link.parentElement !== link._homeParent) {
      const next = link._homeNext && link._homeNext.parentElement === link._homeParent ? link._homeNext : null;
      link._homeParent.insertBefore(link, next);
    }
  }
  if (group && !group.querySelector("a")) group.remove();
}

// ── Router ───────────────────────────────────────────────────────────────────
const VIEWS = { "": home, runs, approvals, setup, activity, projects };   // pages2.js adds the rest
const DETAIL = { runs: (view, arg) => runDetail(view, arg) };
async function route() {
  const [name, ...rest] = location.hash.replace(/^#\/?/, "").split("/");
  const arg = decodeURIComponent(rest.join("/"));
  document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.view === (name || "home")));
  S.refresh = null;
  clearInterval(S.jobWatch);
  if (!S.state) await loadState();
  if (!S.state.project && !["projects", "system"].includes(name)) { location.hash = "#/projects"; return; }
  // A fresh container per navigation: a slow render from the previous page lands in a detached node.
  const view = h("div");
  fill($("#view"), view);
  try {
    await (arg && DETAIL[name] ? DETAIL[name](view, arg) : (VIEWS[name] || home)(view));
  } catch (e) { fill(view, h("div", { class: "panel" }, h("p", { text: e.message }))); }
}
window.addEventListener("hashchange", route);

setInterval(async () => {
  await loadState();
  const busy = document.activeElement && document.activeElement.closest && document.activeElement.closest("#view") &&
    ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName);
  if (S.refresh && !busy && !document.hidden) S.refresh().catch(() => {});
}, 4000);

// ── Dashboard ────────────────────────────────────────────────────────────────
function newRunForm(onDone) {
  const st = S.state;
  const title = h("input", { placeholder: "What to test: a Jira key like ABC-123, or plain text", style: "flex:3" });
  const env = h("select", {}, ...(st.envs || []).map((e) => h("option", { value: e, text: e })));
  const types = new Set();
  const chips = pickChips(TYPE_CHOICES, types);
  const show = h("input", { type: "checkbox", checked: S.showBrowser, onchange: (e) => { S.showBrowser = e.target.checked; } });
  const data = new Set();
  let dataPicked = false;
  const dataBox = h("span", { class: "row" });
  api("GET", "/api/testdata").then((t) => {
    if (!t.recipes.length) return;
    fill(dataBox, h("span", { class: "muted", text: "Test data:" }),
      ...pickChips(t.recipes.map((r) => [r.name, r.name + (r.auto ? " (auto)" : "")]), data).map((b) => { b.addEventListener("click", () => { dataPicked = true; }); return b; }),
      h("span", { class: "muted", text: "(none picked = the recipes marked auto)" }));
  }).catch(() => {});
  const go = h("button", { class: "primary", text: "Run tests", onclick: async () => {
    go.disabled = true;
    try {
      const r = await act(() => api("POST", "/api/tasks", { title: title.value, env: env.value, types: [...types],
        options: dataPicked ? { data: [...data] } : {}, run: true, show_browser: S.showBrowser }), "Test run started");
      onDone ? onDone(r.task) : (location.hash = `#/runs/${r.task.id}`);
    } finally { go.disabled = false; }
  } });
  title.addEventListener("keydown", (e) => { if (e.key === "Enter") go.click(); });
  if (!(st.envs || []).length) {
    return h("div", { class: "banner note" }, "No test environment yet. ", h("a", { href: "#/setup", text: "Add one in Setup" }), ".");
  }
  return h("div", {},
    h("div", { class: "row" }, title, field("Environment", env), go),
    h("div", { class: "row", style: "margin-top:10px" }, h("span", { class: "muted", text: "Limit to:" }), chips,
      h("span", { class: "muted", text: "(none = the team decides)" }),
      h("label", { class: "row", style: "margin-left:auto" }, show, "Show the browser while testing")),
    h("div", { class: "row", style: "margin-top:8px" }, dataBox));
}

function dispatcherControls() {
  const st = S.state;
  return h("div", { class: "row" },
    h("button", { text: "Run pending work now", onclick: () => act(() => api("POST", "/api/dispatcher/run", { show_browser: S.showBrowser }), "Dispatcher started") }),
    st.auto_dispatch
      ? h("button", { text: "Stop auto-run", onclick: () => act(() => api("POST", "/api/dispatcher/auto", { on: false }), "Auto-run stopping").then(loadState) })
      : h("button", { text: "Start auto-run", onclick: () => act(() => api("POST", "/api/dispatcher/auto", { on: true, show_browser: S.showBrowser }), "Auto-run on").then(loadState) }),
    st.stop
      ? h("button", { text: "Resume", onclick: () => act(() => api("POST", "/api/resume"), "Resumed").then(loadState) })
      : h("button", { class: "danger", text: "STOP everything", onclick: () => {
          const reason = prompt("Why stop? Nothing new runs and every write is refused until you resume.");
          if (reason !== null) act(() => api("POST", "/api/stop", { reason: reason || "stopped" }), "Stopped").then(loadState);
        } }),
  );
}

// The Dashboard (R2): where things stand, panel by panel. The page paints immediately
// from the shell state and each panel fills in from its own cheap endpoint — nothing
// waits on the knowledge-base index (the old home awaited /api/kb/stats before drawing
// anything, and that call cold-loads Chroma: minutes of blank page after every
// restart, audit F1). Verdicts come from the R1 run flow, not the task status (F2).
async function home(view) {
  const st = S.state;
  const loading = (title) => panel(h("h2", { text: title }), h("div", { class: "muted", text: "Loading…" }));
  const failed = (title) => panel(h("h2", { text: title }),
    h("div", { class: "muted", text: "Could not load this just now — refresh the page to try again." }));
  const decisionsBox = h("div", {}), outcomesBox = h("div", {}), defectsBox = h("div", {}),
    kbBox = h("div", {}), checkBox = h("div", {});
  const tally = (r) => [[r.passed, "passed"], [r.failed, "failed"], [r.unverified, "unverified"]]
    .filter(([n]) => n).map(([n, w]) => `${n} ${w}`).join(" · ");

  const showDecisions = (d) => fill(decisionsBox, panel(
    h("div", { class: "row spread" }, h("h2", { text: "Needs your decision" }), h("a", { href: "#/approvals", text: "Approvals →" })),
    d.total
      ? h("p", { class: "muted", text: `${d.total} waiting: ${d.by_kind.map((k) => `${k.count} ${k.label.toLowerCase()}${k.count === 1 ? "" : "s"}`).join(" · ")}` })
      : h("div", { class: "empty", text: "Nothing is waiting for you." }),
    ...d.groups.map((g) => h("div", { style: "margin-top:10px" },
      h("div", {}, h("b", { text: g.story }),
        h("span", { class: "muted", text: ` — ${g.count} waiting${g.oldest_days ? `, the oldest for ${g.oldest_days} day${g.oldest_days === 1 ? "" : "s"}` : ""}` })),
      ...g.cards.slice(0, 5).map((c) => h("div", { class: "row", style: "gap:8px;margin-top:4px" },
        h("span", { class: "chip", text: c.kind_label }),
        h("a", { href: "#/approvals", text: c.title }),
        h("span", { class: "muted", text: c.days_waiting ? `waiting ${c.days_waiting}d` : "waiting today" }))),
      g.cards.length > 5 ? h("div", { class: "muted", style: "margin-top:4px" },
        `…and ${g.cards.length - 5} more — see `, h("a", { href: "#/approvals", text: "Approvals" })) : null))));

  const showOutcomes = (rows) => fill(outcomesBox, panel(
    h("div", { class: "row spread" }, h("h2", { text: "Latest story outcomes" }), h("a", { href: "#/runs", text: "All runs →" })),
    rows.length ? h("table", {}, h("tr", {}, ...["Story", "Outcome", "Cases", "Latest run"].map((t) => h("th", { text: t }))),
      ...rows.map((r) => { const fs = (r.outcome && OUTCOME_STATES[r.outcome]) || FLOW_STATES[r.verdict_state] || FLOW_STATES.not_recorded; return h("tr", { class: "click", onclick: () => { location.hash = `#/runs/${r.task_id}`; } },
        h("td", {}, h("b", { text: r.story }), r.title && r.title !== r.story ? h("div", { class: "muted", text: r.title }) : null),
        h("td", {}, verdict(fs[1], fs[0]), h("div", { class: "muted", text: r.verdict_summary })),
        h("td", { text: tally(r) || "—" }),
        h("td", { class: "muted", text: `${r.task_id} · ${time(r.created_at)}` })); }))
    : h("div", { class: "empty", text: "No runs yet." })));

  const showDefects = (d) => fill(defectsBox, panel(
    h("div", { class: "row spread" }, h("h2", { text: "Defects" }), h("a", { href: "#/defects", text: "Defect register →" })),
    h("div", { class: "stat", text: d.waiting }),
    h("div", { class: "muted", text: "defect draft(s) waiting for your decision" }),
    ...d.waiting_cards.slice(0, 5).map((c) => h("div", { style: "margin-top:6px" },
      h("a", { href: "#/approvals", text: c.title }), h("span", { class: "muted", text: ` — ${c.story}` }))),
    h("div", { class: "muted", style: "margin-top:8px",
      text: `${d.filed_count} defect(s) filed${d.filed && d.filed.length ? `: ${d.filed.map((f) => f.key).join(", ")}` : ""}` }),
    h("div", { class: "muted", text: `${d.held || 0} held · ${d.decided} draft(s) already decided · ${d.total} in the register in all` })));

  const showKb = (k) => fill(kbBox, panel(
    h("div", { class: "row spread" }, h("h2", { text: "Knowledge base & sync" }), h("a", { href: "#/knowledge", text: "Knowledge base →" })),
    ...(k.warnings || []).map((w) => h("div", { class: "banner note", style: "margin-bottom:8px", text: w })),
    h("div", { class: "stat", text: k.chunks == null ? "—" : k.chunks.toLocaleString() }),
    h("div", { class: "muted", text: "chunks of knowledge the tests are designed from" }),
    ...(k.sources || []).map((s) => h("div", { class: "row", style: "gap:8px;margin-top:6px" },
      h("b", { text: s.label }),
      s.ok ? verdict("passed", "synced") : verdict("failed", "did not finish"),
      h("span", { class: "muted", text: s.last_sync ? `last synced ${time(s.last_sync)}${s.added ? ` · ${s.added} added` : ""}` : "no sync recorded" }))),
    k.sources && k.sources.length ? null : h("div", { class: "muted", text: "No source has synced yet." })));

  fill(view,
    h("h1", { text: st.project.name }), h("p", { class: "sub", text: "Where things stand: what needs you, what the latest testing found, and whether the knowledge base is fresh." }),
    checkBox,
    decisionsBox, outcomesBox,
    h("div", { class: "grid g2" }, defectsBox, kbBox),
    panel(h("h2", { text: "New test run" }), newRunForm()),
    panel(h("div", { class: "row spread" }, h("h2", { text: "Dispatcher" }), st.auto_dispatch ? verdict("running", "auto-run on") : null),
      h("p", { class: "muted", text: "Runs queued work one item at a time (one model loaded at a time on this machine)." }), dispatcherControls()),
  );
  fill(decisionsBox, loading("Needs your decision"));
  fill(outcomesBox, loading("Latest story outcomes"));
  fill(defectsBox, loading("Defects"));
  fill(kbBox, loading("Knowledge base & sync"));

  const loadDecisions = () => api("GET", "/api/dashboard/decisions").then(showDecisions)
    .catch(() => fill(decisionsBox, failed("Needs your decision")));
  const loadOutcomes = () => api("GET", "/api/dashboard/outcomes").then((r) => showOutcomes(r.rows || []))
    .catch(() => fill(outcomesBox, failed("Latest story outcomes")));
  loadDecisions(); loadOutcomes();
  api("GET", "/api/dashboard/defects").then(showDefects).catch(() => fill(defectsBox, failed("Defects")));
  api("GET", "/api/dashboard/kb").then(showKb).catch(() => fill(kbBox, failed("Knowledge base & sync")));
  // The getting-started checklist only exists in standalone mode: in Muse-hosted mode
  // its model-provider step can never complete (no in-app provider by design, F10).
  if (!st.claude_hosted) loadChecklist(checkBox, st);
  // Refresh reloads the two panels that change while you watch; the form keeps its input.
  S.refresh = async () => { loadDecisions(); loadOutcomes(); };
}

// Standalone mode only (see home): the original getting-started checklist, loaded
// into its own panel without blocking the rest of the page.
async function loadChecklist(box, st) {
  const [kb, tasks, project] = await Promise.all([
    api("GET", "/api/kb/stats").catch(() => ({ total: 0 })), api("GET", "/api/tasks").catch(() => []),
    api("GET", "/api/project").catch(() => null)]);
  if (!project) return;
  const o = st.ollama || {};
  const envsOk = (st.envs || []).length > 0;
  const personasOk = project.personas.length > 0 && project.personas.every((p) => p.has_secret);
  const checklist = [
    [envsOk, "Add your test environments and their URLs", "#/setup"],
    [project.connectors.length > 0, "Connect your knowledge sources (Jira, Confluence, repos, SharePoint, documents)", "#/connections"],
    [kb.total > 0, "Build the knowledge base: sync your sources", "#/connections"],
    o.provider && o.provider !== "ollama"
      ? [o.provider_ok && (o.needed === false || (o.up && o.embed_ok)), `Set up ${o.provider_label || "the model provider"}${o.needed === false ? "" : " and start Ollama for knowledge search (or rebuild it with Voyage AI)"} (System page)`, "#/system"]
      : [o.up && o.default_ok && o.embed_ok, `Choose a model provider, or start Ollama and download ${o.default_model || "the default model"} and ${o.embed_model || "the embedding model"} (System page)`, "#/system"],
    [personasOk, "Add your roles and a test user per role (Users & roles), then verify they can sign in", "#/users"],
    [tasks.length > 0, "Run your first test: pick a story on the Stories page, or type one below", "#/stories"],
  ];
  if (checklist.some(([ok]) => !ok)) {
    fill(box, panel(h("h2", { text: "Getting started" }),
      h("ol", { class: "steps" }, ...checklist.map(([ok, text, href]) =>
        h("li", { class: ok ? "done" : "" }, href && !ok ? h("a", { href, text }) : text)))));
  }
}

// Testing outcomes (R5): what the testing concluded — Pass / Fail / Partial /
// Unverified / In progress / Not recorded — kept apart from the run's execution
// status, which only says how the machinery ended. [label, chip class]
const OUTCOME_STATES = { pass: ["Pass", "passed"], fail: ["Fail", "failed"], partial: ["Partial", "unverified"],
  unverified: ["Unverified", "unverified"], in_progress: ["In progress", "running"], not_recorded: ["Not recorded", "none"] };

function outcomeChip(o) {
  if (!o || !o.outcome) return null;
  const [label, cls] = OUTCOME_STATES[o.outcome] || OUTCOME_STATES.not_recorded;
  return verdict(cls, label);
}

function taskRow(t) {
  const lead = storyLead(t);
  return h("tr", { class: "click", onclick: () => { location.hash = `#/runs/${t.id}`; } },
    h("td", {}, h("b", { text: lead }),
      lead !== t.title && t.title ? h("div", { class: "muted", style: "font-size:11px", text: t.title }) : null),
    h("td", { class: "mono", text: t.id }), h("td", { text: t.env }),
    h("td", {}, t.outcome ? outcomeChip(t.outcome) : verdict(t.status === "done" ? "passed" : t.status === "open" ? "running" : t.status, t.status),
      h("div", { class: "muted", style: "font-size:11px", title: "How the run's machinery ended — the outcome chip is the testing result", text: `execution · ${t.status}` })),
    h("td", {}, t.passed ? verdict("passed", `${t.passed} ✓`) : null, " ", t.failed ? verdict("failed", `${t.failed} ✗`) : null, " ",
      t.unverified ? verdict("unverified", `${t.unverified} ?`) : null, t.running ? h("span", { class: "muted", text: ` ${t.running} in progress` }) : null),
    h("td", { class: "muted", text: time(t.created_at) }));
}

// ── Runs ─────────────────────────────────────────────────────────────────────
async function runs(view) {
  const listBox = h("div", {});
  const show = (tasks) => fill(listBox, tasks.length
    ? h("table", {}, h("tr", {}, ...["Story", "Run", "Env", "Outcome", "Results", "Created"].map((t) => h("th", { text: t }))), ...tasks.map(taskRow))
    : h("div", { class: "empty", text: "No runs yet." }));
  show(await api("GET", "/api/tasks"));
  fill(view, h("h1", { text: "Test runs" }), h("p", { class: "sub", text: "Every run, newest first." }),
    panel(h("h2", { text: "New test run" }), newRunForm()), panel(listBox));
  S.refresh = async () => show(await api("GET", "/api/tasks"));
}

const LANES = [["1 · Plan", "read the story, design the test cases", ["orchestrator", "test_designer", "story_reviewer"]],
  ["2 · Is it up?", "check the environment before testing", ["smoke", "test_data"]],
  ["3 · Run the tests", "one card per test case", ["functional", "api", "exploratory", "cross_browser", "contract", "email_check", "bug_retester"]],
  ["4 · Quality checks", "accessibility, speed, security…", ["accessibility", "performance", "visual", "security", "access", "data_access", "responsive", "localization", "load"]],
  ["5 · Double-check", "a second agent checks each result", ["reviewer", "server_logs"]],
  ["6 · Follow-up", "bug drafts, learning, automation", ["curator", "bug_reporter", "auditor", "automation", "coverage", "tms_sync"]]];

// ── Plain language (R6): agents are people with roles, stories lead, codes follow ──
// Wherever the UI presents an agent as a person it shows the role, not the internal
// agent id (the id stays in the tooltip). Unknown ids fall back to spaced words.
const AGENT_ROLES = { orchestrator: "Planner", test_designer: "Test designer", story_reviewer: "Story reviewer",
  smoke: "Environment checker", test_data: "Test data preparer", functional: "Tester", api: "Tester",
  cross_browser: "Tester", exploratory: "Explorer", reviewer: "Reviewer", server_logs: "Log reader",
  curator: "Curator", bug_reporter: "Bug reporter", claude_bug_reporter: "Bug reporter",
  claude_code_designer: "Test designer", auditor: "Auditor", automation: "Automation writer",
  coverage: "Coverage analyst", tms_sync: "Test-management sync", bug_retester: "Bug retester",
  accessibility: "Accessibility checker", performance: "Performance checker", visual: "Visual checker",
  security: "Security checker", access: "Access checker", data_access: "Data-access checker",
  contract: "Contract checker", responsive: "Responsive checker", localization: "Language checker",
  load: "Load checker", email_check: "Email checker", owner: "Owner", system: "System" };
function roleName(agent) { return AGENT_ROLES[agent] || String(agent || "").replace(/_/g, " "); }

// "3 days ago" for an ISO timestamp; "" when there is nothing to show.
function agoText(iso) {
  if (!iso) return "";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "";
  const mins = Math.max(0, Math.round((Date.now() - then) / 60000));
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins} min ago`;
  const hrs = Math.round(mins / 60);
  if (hrs < 24) return `${hrs} hour${hrs === 1 ? "" : "s"} ago`;
  const days = Math.round(hrs / 24);
  return `${days} day${days === 1 ? "" : "s"} ago`;
}

// Story-first heading (R6): "ABC-123 — <title>" when the run's source is a story key
// and its title is more than the key itself; otherwise the title as it stands.
function storyLead(t) {
  const key = (t.source_ref || "").trim();
  if (key && /^[A-Z][A-Z0-9]+-\d+$/.test(key) && t.title && t.title !== key && !t.title.startsWith(key))
    return `${key} — ${t.title}`;
  return t.title || key || t.id;
}

// What a work item did, in plain words (its id and agent are shown small underneath).
function plainTitle(i, items) {
  const target = i.target ? items.find((x) => x.id === i.target) : null;
  const caseName = (x) => (x && x.case && x.case.id) ? `${x.case.id} ${x.case.title || ""}`.trim() : (x ? x.title : "");
  const words = {
    orchestrator: () => "Read the story and planned the run",
    test_designer: () => "Designed the test cases",
    story_reviewer: () => "Reviewed the story",
    smoke: () => "Checked the environment is up",
    test_data: () => i.spec_phase === "teardown" ? "Removed the test data" : "Created the test data",
    functional: () => `Ran ${caseName(i)} in the browser`,
    api: () => `Called the API for ${caseName(i)}`,
    cross_browser: () => `Ran ${caseName(i)} in Firefox and WebKit`,
    exploratory: () => "Explored the app looking for problems",
    reviewer: () => `Double-checked ${target ? caseName(target) || target.id : "a result"}`,
    server_logs: () => `Read the server logs for ${target ? caseName(target) : "a failure"}`,
    curator: () => "Looked for things to learn or keep",
    bug_reporter: () => `Drafted a bug for ${target ? caseName(target) : "a failure"}`,
    auditor: () => "Audited the verdicts",
    automation: () => `Wrote an automated test for ${caseName(i)}`,
  };
  return (words[i.agent] || (() => i.title))();
}

// The run's journey as a flow (R1): seven stages in plain words, each with its state and a
// one-line summary, derived server-side from the run's own records (oapw.team.flow). Clicking a
// stage scrolls to the part of the page that holds its detail.
const FLOW_STATES = { done: ["Done", "passed"], in_progress: ["In progress", "running"],
  waiting: ["Waiting for you", "unverified"], blocked: ["Blocked", "failed"],
  not_started: ["Not started", "none"], not_recorded: ["Not recorded", "none"] };
const FLOW_ANCHORS = { readiness: "flow-cases", design: "flow-cases", approval: "flow-decisions",
  execution: "flow-cases", evidence_review: "flow-evidence", verdict: "flow-verdict", defects: "flow-decisions" };

function flowPanel(flow) {
  if (!flow || !flow.stages) return null;
  const box = (st) => {
    const [label, cls] = FLOW_STATES[st.state] || FLOW_STATES.not_recorded;
    return h("div", { class: "fstage", title: "Go to the detail for this stage",
      onclick: () => { const el = document.getElementById(FLOW_ANCHORS[st.key]); if (el) el.scrollIntoView({ behavior: "smooth", block: "start" }); } },
      h("div", { class: "row spread" }, h("b", { text: st.title }), verdict(cls, label)),
      h("div", { class: "muted", style: "font-size:12px;margin-top:4px", text: st.summary }));
  };
  return panel(h("h2", { text: "How this run went" }),
    h("p", { class: "muted", style: "margin-top:0", text: "The story's journey, stage by stage — from the run's own records. “Not recorded” means the app holds no record of that stage (it may have happened outside the app). Click a stage to jump to its detail." }),
    h("div", { class: "flow" }, ...flow.stages.flatMap((st, n) => n ? [h("div", { class: "farrow", text: "→" }), box(st)] : [box(st)])));
}

// The testing outcome (R5): what this run concluded, apart from how its
// machinery ended. The select is the owner's word — for runs driven from a
// Muse session the verdict may live outside the app (a story verified by hand
// in the product, say), and his setting is stored, provenance-stamped, and
// never overwritten by the record's own derivation.
function outcomePanel(s, redraw) {
  const o = s.outcome;
  if (!o) return null;
  const manual = o.provenance === "manual";
  const sel = h("select", { "aria-label": "Testing outcome" },
    h("option", { value: "", text: "Work it out from the record", ...(manual ? {} : { selected: true }) }),
    ...(s.outcome_options || []).map((op) => h("option", { value: op.key, text: op.label,
      ...(manual && o.outcome === op.key ? { selected: true } : {}) })));
  sel.addEventListener("change", () => act(
    () => api("POST", `/api/tasks/${s.task.id}/outcome`, { outcome: sel.value }),
    sel.value ? "Outcome saved" : "Outcome handed back to the record").then(redraw));
  const prov = o.stored
    ? `${o.provenance_label}${o.set_at ? ` · ${time(o.set_at)}` : ""}`
    : "Worked out from the test record — saved when the run closes";
  return panel(h("h2", { text: "Testing outcome" }),
    h("div", { class: "row", style: "gap:10px;flex-wrap:wrap" },
      outcomeChip(o),
      o.tally ? h("span", { text: o.tally }) : h("span", { class: "muted", text: "no test results in the record" }),
      h("span", { class: "muted", text: prov })),
    h("div", { class: "row", style: "gap:8px;margin-top:8px;flex-wrap:wrap" },
      h("span", { class: "muted", text: "Set outcome:" }), sel,
      h("span", { class: "muted", text: "Your setting is never overwritten. “Work it out from the record” hands it back to the test record." })));
}

// ── Reports from the run (R3): the documents the owner posts to Jira, generated
// on demand from the run's own records. Jira-ready PDFs are scan-gated server-side;
// a refusal comes back as an error and is shown here, never as a download.
function reportsPanel(t) {
  const box = h("div", { class: "muted", text: "Loading…" });
  const status = h("p", { class: "muted", style: "margin:8px 0 0" });
  const dl = async (btn, url, name) => {
    const old = btn.textContent;
    btn.disabled = true; btn.textContent = "Generating…";
    status.textContent = "Generating from this run's records — a PDF can take a few seconds.";
    try {
      const r = await fetch(url, { headers: { "X-OAPW-Token": window.OAPW_TOKEN } });
      if (!r.ok) {
        let msg = r.statusText;
        try { const d = await r.json(); if (d.detail) msg = d.detail; } catch (e) { /* keep statusText */ }
        throw new Error(msg);
      }
      const blob = await r.blob();
      const a = h("a", { href: URL.createObjectURL(blob), download: name });
      document.body.append(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 5000);
      status.textContent = "";
      toast(`Downloaded ${name}`);
    } catch (e) {
      status.textContent = e.message;
      toast(e.message, true);
    }
    btn.disabled = false; btn.textContent = old;
  };
  const btn = (label, url, name) => h("button", { text: label, onclick: (ev) => dl(ev.target, url, name) });
  (async () => {
    try {
      const r = await api("GET", `/api/tasks/${t.id}/reports`);
      const te = r.test_evidence, pk = r.evidence_pack;
      const rows = [
        h("div", { class: "row" },
          btn("Test-evidence PDF", `/api/tasks/${t.id}/reports/test-evidence.pdf`, te.filename),
          btn("Jira-ready test-evidence PDF", `/api/tasks/${t.id}/reports/test-evidence-jira.pdf`, te.filename),
          h("span", { class: "muted", text: `${te.cases} case(s) · verdict ${te.verdict} · ${te.screenshots} screenshot(s)` }))];
      if (r.defects.length) rows.push(h("h3", { text: "Defect evidence" }));
      for (const d of r.defects) {
        rows.push(h("div", { style: "margin-top:8px" },
          h("div", {}, h("b", { text: d.title }),
            h("span", { class: "muted", text: ` · ${d.status_label} · ${d.images} screenshot(s)` })),
          h("div", { class: "row", style: "margin-top:4px" },
            btn("Defect-evidence PDF", `/api/tasks/${t.id}/reports/defect-${d.card_id}.pdf`, d.filename),
            btn("Jira-ready defect PDF", `/api/tasks/${t.id}/reports/defect-${d.card_id}-jira.pdf`, d.filename))));
      }
      if (r.defects_note) rows.push(h("p", { class: "muted", text: r.defects_note }));
      rows.push(h("div", { class: "row", style: "margin-top:10px" },
        btn("Evidence pack (.zip)", `/api/tasks/${t.id}/reports/evidence-pack.zip`, pk.filename),
        h("span", { class: "muted", text: `${pk.files} file(s) · ${pk.screenshots} screenshot(s) in step order`
          + (pk.excluded ? ` · ${pk.excluded} large file(s) stay in the app only` : "") })));
      fill(box, ...rows);
    } catch (e) { fill(box, h("p", { class: "muted", text: `Reports unavailable: ${e.message}` })); }
  })();
  return panel(h("h2", { text: "Reports" }),
    h("p", { class: "muted", style: "margin-top:0", text: "The documents for this run — test evidence, one evidence PDF per recorded defect, and the evidence pack — generated from the run's own records when you click. The Jira-ready variants are scrubbed of run IDs, agent names and internal references, and are only served after the banned-term scan of the finished PDF comes back clean; if the scan finds anything, the download is refused and the reason is shown here." }),
    box, status);
}

async function runDetail(view, id) {
  const s = await api("GET", `/api/tasks/${id}`);
  const t = s.task;
  // R11: the payload carries only the first page of items; pages accumulate here so
  // the board, the case links and the item detail can reach every item without the
  // page ever shipping them all at once. The accumulation is keyed by run and only
  // grows, so it survives the 4-second auto-refresh redraws.
  if (S.itemsTask !== t.id) { S.itemsTask = t.id; S.itemsAll = []; S.eventsTask = t.id; S.eventsAll = null; }
  const seenIds = new Set(S.itemsAll.map((i) => i.id));
  for (const it of s.items) if (!seenIds.has(it.id)) { S.itemsAll.push(it); seenIds.add(it.id); }
  const items = S.itemsAll;
  const itemsTotal = s.items_total ?? items.length;
  const loadMoreItems = async () => {
    const page = await api("GET", `/api/tasks/${t.id}/items?offset=${items.length}&limit=100`);
    const have = new Set(items.map((i) => i.id));
    for (const it of page.items) if (!have.has(it.id)) items.push(it);
    await runDetail(view, id);
  };
  // A case link can point at an item beyond the loaded pages: fetch just that item.
  const selectItem = async (itemId) => {
    if (!items.find((i) => i.id === itemId)) {
      try {
        const one = await api("GET", `/api/tasks/${t.id}/items/${itemId}`);
        if (one && one.id) items.push(one);
      } catch (e) { /* superseded or gone: the redraw shows what exists */ }
    }
    S.selItem = itemId;
    await runDetail(view, id);
  };
  if (!S.selItem || !items.find((i) => i.id === S.selItem)) {
    const firstTest = items.find((i) => TESTING.includes(i.agent)) || items[0];
    S.selItem = firstTest ? firstTest.id : null;
  }
  const c = s.counts;
  const openCards = s.cards.filter((x) => x.status === "open");
  // Events arrive as the latest page; "Show all" walks the paging endpoint back
  // through the whole history and refills only this panel.
  const events = S.eventsAll && S.eventsTask === t.id ? S.eventsAll : s.events;
  const eventsTotal = s.events_total ?? events.length;
  const eventsBox = h("div", {});
  const renderEvents = (list) => fill(eventsBox, h("table", {}, ...list.map((e) => h("tr", {},
    h("td", { class: "mono muted", text: time(e.ts) }), h("td", { class: "mono", text: e.item_id }),
    h("td", { title: e.actor, text: roleName(e.actor) }), h("td", { text: e.kind }),
    h("td", { class: "muted", text: e.detail })))));
  renderEvents(events);
  const evSummary = h("summary", { text: `History (${events.length} of ${eventsTotal} events)` });
  const showAllEvents = async () => {
    let list = [];
    let offset = 0;
    while (list.length < eventsTotal) {
      const page = await api("GET", `/api/tasks/${t.id}/events?offset=${offset}&limit=500`);
      if (!page.events.length) break;
      list = [...page.events, ...list];
      offset += page.events.length;
    }
    S.eventsAll = list; S.eventsTask = t.id;
    renderEvents(list);
    evSummary.textContent = `History (${list.length} of ${eventsTotal} events)`;
  };
  fill(view,
    h("div", { class: "row spread" },
      h("div", {}, h("h1", { text: storyLead(t) }),
        h("p", { class: "sub" }, `Run ${t.id} · Environment ${t.env} · created ${time(t.created_at)} · `,
          s.outcome ? outcomeChip(s.outcome) : verdict(t.status === "done" ? "passed" : t.status === "open" ? "running" : t.status, t.status),
          h("span", { class: "muted", title: "How the run's machinery ended — the outcome chip is the testing result", text: ` · execution ${t.status}` }))),
      h("div", { class: "row" },
        h("a", { href: `/api/tasks/${t.id}/report.html` }, h("button", { text: "Download report", title: "The run's full HTML report" })),
        h("a", { href: `/api/tasks/${t.id}/junit.xml` }, h("button", { text: "JUnit XML", title: "Test results in JUnit XML format (for CI tools)" })),
        h("a", { href: `/api/tasks/${t.id}/test-record.md` }, h("button", { text: "Test record", title: "The run's test record as a Markdown file: cases, results and evidence links" })),
        h("button", { text: "Run pending work", onclick: () => act(() => api("POST", "/api/dispatcher/run", { show_browser: S.showBrowser }), "Dispatcher started") }))),
    flowPanel(s.flow),
    outcomePanel(s, () => runDetail(view, id)),
    reportsPanel(t),
    h("div", { class: "grid g4", id: "flow-verdict" },
      panel(h("div", { class: "stat-label", text: "Passed" }), h("div", { class: "stat", style: "color:var(--pass)", text: c.passed })),
      panel(h("div", { class: "stat-label", text: "Failed" }), h("div", { class: "stat", style: "color:var(--fail)", text: c.failed })),
      panel(h("div", { class: "stat-label", text: "Unverified" }), h("div", { class: "stat", style: "color:var(--warn)", text: c.unverified })),
      panel(h("div", { class: "stat-label", text: "In progress / blocked" }), h("div", { class: "stat", text: `${c.open} / ${c.blocked}` }))),
    openCards.length ? h("div", { id: "flow-decisions" }, panel(h("h2", { text: "Waiting for your answer" }), ...openCards.map((card) => {
      const from = items.filter((i) => i.agent === card.agent && i.target === card.item_id);
      const stale = from.length && from.every((i) => i.outdated);
      return h("div", {}, stale ? h("p", { class: "warn-note", text: `⚠ Based on an earlier attempt: ${card.item_id} was run again after this was drafted. Probably out of date: reject it unless the latest result below also failed.` }) : null,
        cardView(card, () => runDetail(view, id)));
    }))) : null,
    t.plan && t.plan.focus ? panel(h("h3", { text: "Plan" }), h("p", { text: t.plan.focus }),
      h("div", { class: "row" }, ...(t.plan.types || []).map((x) => h("span", { class: "chip", text: x })),
        ...(t.plan.kb_sources || []).slice(0, 6).map((x) => h("span", { class: "chip kb", text: "KB: " + x })))) : null,
    h("div", { id: "flow-cases" }, testCasesPanel(s.record, selectItem, () => runDetail(view, id))),
    h("details", { class: "boardfold", ...(S.boardOpen ? { open: true } : {}) },
      h("summary", { text: "Advanced — agent work board", onclick: () => { S.boardOpen = !S.boardOpen; } }),
      pipelinePanel(items, () => runDetail(view, id),
        { total: itemsTotal, loaded: items.length, onMore: loadMoreItems })),
    h("div", { id: "flow-evidence" }, itemDetail(items.find((i) => i.id === S.selItem), items)),
    panel(h("details", {}, evSummary, eventsBox,
      events.length < eventsTotal ? h("button", { class: "small", text: `Show all ${eventsTotal} events`, onclick: showAllEvents }) : null))
  );
  S.refresh = async () => { if (location.hash === `#/runs/${id}` && ["open", "needs_answer"].includes(t.status)) await runDetail(view, id); };
}

// What the agents did: one card per work item, in the order of the run's stages.
function pipelinePanel(items, redraw, page) {
  const old = items.filter((i) => i.outdated);
  const shown = S.showOutdated ? items : items.filter((i) => !i.outdated);
  const card = (i) => h("div", { class: "item" + (i.id === S.selItem ? " sel" : "") + (i.outdated ? " outdated" : ""),
    title: i.outdated ? `Outdated: ${i.outdated}` : "", onclick: () => { S.selItem = i.id; redraw(); } },
    h("div", { class: "row spread" }, h("b", { text: plainTitle(i, items) }),
      i.outdated ? h("span", { class: "chip", text: "outdated" }) : verdict(i.verdict || i.stage, i.verdict || i.stage)),
    h("div", { class: "muted", style: "font-size:11px;margin-top:4px" },
      h("span", { class: "mono", text: i.id }), " · ", h("span", { title: i.agent, text: roleName(i.agent) })));
  return panel(
    h("div", { class: "row spread" }, h("h2", { text: "What the agents did" }),
      old.length ? h("button", { class: "small", text: S.showOutdated ? `Hide ${old.length} outdated` : `Show ${old.length} outdated (earlier attempts)`,
        onclick: () => { S.showOutdated = !S.showOutdated; redraw(); } }) : null),
    h("p", { class: "muted", style: "margin-top:0", text: "Each card is one job an agent did for this story (W… is the job's number). Click a card for its details and evidence." }),
    h("div", { class: "pipeline" }, ...LANES.map(([label, hint, agents]) => h("div", { class: "stage" },
      h("h4", { text: label }), h("div", { class: "muted", style: "font-size:11px;margin:-4px 0 6px", text: hint }),
      ...shown.filter((i) => agents.includes(i.agent)).map(card)))),
    // R11: items load a page at a time; the board says how much of the run it holds.
    page && page.loaded < page.total ? h("div", { class: "row", style: "margin-top:10px" },
      h("span", { class: "muted", text: `Showing ${page.loaded} of ${page.total} jobs` }),
      h("button", { class: "small", text: "Load more", onclick: () => page.onMore() })) : null);
}

// The story's test record: every designed case, what it checks, where it came from, its test data and results.
const SRC_LABEL = { story: "Story", jira: "Jira", code: "Code", confluence: "Confluence", learned: "Learned", document: "Document" };
const DATA_FROM = { generated: "generated", designer: "written by the designer", setup: "created by this run", saved: "known test data", missing: "missing" };

function sourceChip(src) {
  const kind = src.kind || "document";
  const short = kind === "code" ? (src.ref || src.title).split("/").pop().replace(/:L\d+-\d+$/, "")
    : kind === "jira" || kind === "story" ? (src.ref || src.title) : src.title;
  const text = `${SRC_LABEL[kind] || kind} · ${String(short).slice(0, 40)}`;
  const tip = `${src.tag ? `[${src.tag}] ` : ""}${src.title}${src.ref && src.ref !== src.title ? `\n${src.ref}` : ""}${src.why ? `\n(${src.why})` : ""}`;
  return src.url ? h("a", { class: `chip src src-${kind}`, href: src.url, target: "_blank", rel: "noopener", title: tip, text })
    : h("span", { class: `chip src src-${kind}`, title: tip, text });
}

function dataLines(data) {
  return (data || []).map((d) => d.source === "missing"
    ? h("div", { class: "data-line missing", title: d.about || "" }, `${d.name}: missing`)
    : h("div", { class: "data-line", title: d.about || "" }, h("span", { class: "mono" }, `${d.name} = ${d.value === "" ? '""' : d.value.length > 60 ? d.value.slice(0, 57) + "…" : d.value}`),
      " ", h("span", { class: "src-tag", text: DATA_FROM[d.source] || d.source })));
}

function testDataNeeded(rec, redraw) {
  if (!rec.missing_data || !rec.missing_data.length) return null;
  const inputs = {};
  const rows = rec.missing_data.map((m) => {
    inputs[m.name] = h("input", { placeholder: `value on ${rec.env}`, "aria-label": `${m.name} on ${rec.env}`, style: "min-width:220px" });
    return h("div", { class: "row", style: "margin:6px 0" },
      h("div", { style: "min-width:260px" }, h("b", { class: "mono", text: m.name }),
        h("div", { class: "muted", style: "font-size:12px", text: `${m.about || "no description"} · needed by ${m.cases.join(", ")}` })),
      inputs[m.name]);
  });
  const save = () => {
    const values = Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value.trim()]).filter(([, v]) => v));
    if (!Object.keys(values).length) { toast("Type at least one value", true); return; }
    act(() => api("POST", `/api/tasks/${rec.task}/test-data`, { values })).then((r) => {
      toast(r.requeued.length ? `Saved for ${r.env}; running ${r.requeued.join(", ")} again` : `Saved for ${r.env}`);
      redraw();
    }).catch(() => {});
  };
  return h("div", { class: "need-box" },
    h("b", { text: `Test data needed on ${rec.env}: ${rec.missing_data.length}` }),
    h("p", { class: "muted", style: "margin:4px 0", text: "These cases need a record that already exists in the environment (the team never guesses ids). Type the value once: it is saved under Known test data for this environment and reused by later runs." }),
    ...rows,
    h("button", { class: "primary small", text: "Save and run those cases again", onclick: save }));
}

function testCasesPanel(rec, select, redraw) {
  if (!rec) return null;
  if (!rec.cases.length) {
    return rec.design_note ? panel(h("h2", { text: "Test cases" }), h("p", { class: "muted", text: rec.design_note })) : null;
  }
  const rows = rec.cases.map((c) => {
    const checks = c.runs.flatMap((r) => r.checks);
    const files = checks.reduce((n, ch) => n + ch.evidence.length, 0);
    const srcs = c.sources || [];
    return h("tr", {},
      h("td", {}, h("b", { text: c.id }), " ", c.title,
        h("div", { class: "row", style: "margin-top:4px" }, h("span", { class: "chip", text: c.type }),
          c.role ? h("span", { class: "chip", text: "as " + c.role }) : null),
        h("div", { class: "row", style: "margin-top:4px;gap:4px" },
          ...(srcs.length ? srcs.map(sourceChip) : [h("span", { class: "chip src src-none", text: "no source cited", title: "The designer did not say which source this case is based on: check it before trusting it." })]),
          (c.conditions || []).length ? h("span", { class: "muted", style: "font-size:11px", text: `covers ${c.conditions.join(", ")}` }) : null)),
      h("td", {},
        c.expected.length ? h("ul", { style: "margin:0;padding-left:18px" }, ...c.expected.map((x) => h("li", { text: x }))) : null,
        c.api ? h("div", { class: "mono muted", text: `${c.api.method} ${c.api.path} → ${(c.api.expected_status || []).join(", ")}` }) : null,
        c.steps.length ? h("details", {}, h("summary", { class: "muted", text: `${c.steps.length} steps` }),
          h("ol", { style: "margin:4px 0 0;padding-left:18px" }, ...c.steps.map((x) => h("li", { text: x })))) : null),
      h("td", { style: "max-width:260px" }, ...(c.data && c.data.length ? dataLines(c.data) : [h("span", { class: "muted", text: "none" })])),
      h("td", { style: "max-width:300px" }, verdict(c.result === "not run" ? "none" : c.result, c.result),
        c.why ? h("div", { class: "muted", style: "margin-top:4px;font-size:12px", text: "Why: " + c.why }) : null,
        ...c.runs.map((r) => h("div", { style: "margin-top:4px;font-size:12px" },
          h("a", { href: "#", text: `details (${r.item})`, onclick: (e) => { e.preventDefault(); select(r.item); } })))),
      h("td", { class: "muted", text: checks.length ? `${checks.filter((x) => x.verdict === "passed").length}/${checks.length} checks passed · ${files} evidence file(s)` : "—" }));
  });
  const n = (r) => rec.cases.filter((c) => c.result === r).length;
  const tally = [["passed", n("passed")], ["failed", n("failed")], ["unverified", n("unverified")],
    ["running", n("running")], ["not run", n("not run")]].filter(([, k]) => k).map(([r, k]) => `${k} ${r}`).join(" · ");
  const counts = rec.knowledge_counts || {};
  const kinds = Object.keys(counts).filter((k) => k !== "story");
  const cost = rec.cost ? h("div", { class: "muted", style: "font-size:12px;margin:4px 0",
    text: `Model use for this run: ${rec.cost.calls} calls · ${(rec.cost.input + rec.cost.cache_read + rec.cost.cache_write).toLocaleString()} tokens in, ${rec.cost.output.toLocaleString()} out · $${Number(rec.cost.usd).toFixed(2)}` }) : null;
  const knowledge = (rec.knowledge || []).length ? h("details", { style: "margin:6px 0" },
    h("summary", {}, h("span", { class: "muted", text: "Knowledge used: " }),
      h("span", { class: "chip src src-story", text: "Story" }), " ",
      ...kinds.map((k) => h("span", { class: `chip src src-${k}`, style: "margin-right:4px", text: `${counts[k]} ${SRC_LABEL[k] || k}` })),
      kinds.length ? null : h("span", { class: "muted", text: " (nothing relevant in the knowledge base)" }),
      (rec.searches || []).length ? h("span", { class: "muted", text: ` · the designer searched ${rec.searches.length} more time(s)` }) : null),
    (rec.searches || []).length ? h("div", { class: "muted", style: "font-size:12px;margin:4px 0" },
      "Designer searches: ", ...rec.searches.map((q, i) => h("span", { class: "mono", text: (i ? " · " : "") +
        (q.tool === "kb_fetch" ? `read ${q.input.ref}` : `"${q.input.query}"${q.input.source && q.input.source !== "any" ? ` in ${q.input.source}` : ""}${q.input.bugs_only ? " (bugs)" : ""}`) + ` → ${q.found}` }))) : null,
    h("table", { style: "margin-top:6px" }, ...(rec.knowledge || []).map((k) => h("tr", {},
      h("td", { class: "mono", text: k.tag }), h("td", {}, sourceChip(k)),
      h("td", {}, k.url ? h("a", { href: k.url, target: "_blank", rel: "noopener", text: k.title }) : k.title,
        k.kind === "code" && k.ref ? h("div", { class: "mono muted", text: k.ref }) : null),
      h("td", { class: "muted", text: k.why || "" }))))) : null;
  const conds = rec.conditions || [];
  const conditions = conds.length ? h("details", { style: "margin:6px 0" },
    h("summary", { class: "muted", text: `${conds.length} test conditions found in the story and the knowledge base · ${conds.length - (rec.uncovered || []).length} covered by a case`
      + ((rec.uncovered || []).length ? ` · ${(rec.uncovered || []).length} not covered (raise "Test cases per story" on the System page to cover more)` : "") }),
    h("table", { style: "margin-top:6px" }, ...conds.map((c) => h("tr", {},
      h("td", { class: "mono", text: c.id }), h("td", {}, h("span", { class: "chip", text: c.category || "—" })),
      h("td", { text: c.text }),
      h("td", {}, ...(c.sources || []).map(sourceChip)),
      h("td", { class: (c.covered_by || []).length ? "muted" : "", style: (c.covered_by || []).length ? "" : "color:var(--warn)",
        text: (c.covered_by || []).length ? c.covered_by.join(", ") : "not covered" }))))) : null;
  return panel(
    h("div", { class: "row spread" }, h("h2", { text: `Test cases generated for this story: ${rec.cases.length}` }),
      h("span", { class: "muted", text: "Saved with the run's evidence as test-record.md / .json" })),
    h("p", { class: "muted", style: "margin-top:0", text: `${tally}. Unverified means the team could not prove pass or fail: the reason is under each result.` }),
    knowledge, cost, conditions, testDataNeeded(rec, redraw),
    h("table", {}, h("thead", {}, h("tr", {}, h("th", { text: "Case (and where it came from)" }), h("th", { text: "What it checks" }),
      h("th", { text: "Test data" }), h("th", { text: "Result" }), h("th", { text: "Evidence" }))), h("tbody", {}, ...rows)),
    rec.other_checks.length ? h("p", { class: "muted", style: "margin-top:8px" },
      "Other checks: ", ...rec.other_checks.map((o, n) => h("span", {}, n ? ", " : "",
        h("a", { href: "#", title: o.agent, text: `${o.item} ${roleName(o.agent)}`, onclick: (e) => { e.preventDefault(); select(o.item); } }),
        ` (${o.verdict || o.stage})`))) : null);
}

function itemDetail(it, items) {
  if (!it) return null;
  const staleNote = it.outdated ? h("p", { class: "warn-note", text: `Outdated: ${it.outdated}. This describes an earlier attempt; the newer result is what counts.` }) : null;
  const review = it.review ? items.find((x) => x.id === it.review) : null;
  const caseInfo = it.case ? h("div", {},
    it.case.preconditions ? h("p", {}, h("b", { text: "Preconditions: " }), it.case.preconditions) : null,
    it.case.steps && it.case.steps.length ? h("ol", {}, ...it.case.steps.map((x) => h("li", { text: x }))) : null,
    it.case.api ? h("p", { class: "mono", text: `${it.case.api.method} ${it.case.api.path} → expect ${it.case.api.expected_status.join(", ")}` }) : null,
    it.case.role ? h("span", { class: "chip", text: "as " + it.case.role }) : null) : null;
  const finished = ["done", "failed", "blocked"].includes(it.stage);
  const actions = h("div", { class: "row" },
    it.suite_id ? h("span", { class: "chip", text: `suite ${it.suite_id}` }) : null,
    finished && it.case && ["functional", "api"].includes(it.agent) && !it.suite_id && !it.rerun_of
      ? h("button", { class: "small", text: "Add to regression suite", onclick: () =>
          act(() => api("POST", "/api/suite", { item_id: it.id }), "Added to the regression suite") }) : null,
    finished && TESTING.includes(it.agent) ? h("button", { class: "small", text: "Run again", onclick: () =>
      act(() => api("POST", `/api/item/${it.id}/requeue`), "Queued again") }) : null);
  const rec = it.recordings || {};
  const media = h("div", {});
  const causeBox = h("div", {});
  const extras = h("div", { class: "row", style: "margin:6px 0" },
    rec.video ? h("button", { class: "small", text: "▶ Watch video", onclick: () => fill(media,
      h("video", { src: rec.video, controls: true, autoplay: true, style: "max-width:100%;border-radius:8px;border:1px solid var(--line)" })) }) : null,
    rec.trace ? h("a", { href: `/trace/index.html?trace=${encodeURIComponent(location.origin + rec.trace)}`, target: "_blank", rel: "noopener" },
      h("button", { class: "small", text: "Open the step-by-step trace ↗" })) : null,
    it.verdict === "failed" && TESTING.includes(it.agent) ? h("button", { class: "small", text: "Likely cause", onclick: () => showCauses(it.id, causeBox) }) : null,
    it.heal_card ? h("a", { href: "#/approvals", class: "chip", text: `self-healing proposal ${it.heal_card}` }) : null);
  return panel(
    h("div", { class: "row spread" }, h("div", {}, h("h2", { text: plainTitle(it, items) }),
        h("div", { class: "muted", style: "font-size:12px" }, h("span", { class: "mono", text: it.id }), " · ",
          h("span", { title: it.agent, text: roleName(it.agent) }), h("span", { class: "mono", text: ` · ${it.title}` }))),
      h("div", { class: "row" }, actions, verdict(it.verdict || it.stage, it.verdict || it.stage), it.attempts > 1 ? h("span", { class: "muted", text: `attempt ${it.attempts}` }) : null)),
    staleNote,
    h("p", { class: "muted", text: it.summary || it.reason }),
    review ? h("p", { class: "muted" }, "Reviewed by ", h("b", { text: review.id }), ": ", review.summary || review.stage) : null,
    extras, media, causeBox,
    caseInfo,
    ...it.criteria.map((c) => h("div", { class: "crit" },
      h("div", {}, verdict(c.verdict), c.tester_verdict !== c.verdict ? h("div", { class: "muted", style: "font-size:12px", text: `tester said ${c.tester_verdict}` }) : null,
        c.classification && c.classification !== "none" ? h("div", { class: "chip", style: "margin-top:4px", text: c.classification.replace("_", " ") }) : null,
        h("div", { class: "muted", style: "font-size:11px;margin-top:4px", text: c.method === "deterministic" ? "checked by code" : "judged by model" })),
      h("div", {}, h("b", { text: c.criterion }), h("div", { class: "muted", text: c.explanation }),
        c.owner ? h("div", { class: "kb", text: `Set by you (was ${c.owner.was}): ${c.owner.note}` }) : null,
        finished && TESTING.includes(it.agent) ? correctButton(it, c) : null,
        c.kb_refs.length ? h("div", { class: "kb", text: "Expected per KB: " + c.kb_refs.slice(0, 4).join(" · ") }) : null,
        h("div", { class: "thumbs" }, ...c.evidence.map((e) => e.kind === "image"
          ? h("img", { src: e.url, alt: e.ref, onclick: () => lightbox(e.url) })
          : h("a", { href: e.url, target: "_blank", rel: "noopener", class: "chip", text: e.ref })))))),
    it.blocked_requests.length ? h("details", {}, h("summary", { text: `${it.blocked_requests.length} request(s) blocked by the environment policy` }),
      h("ul", {}, ...it.blocked_requests.map((b) => h("li", { class: "mono", text: b })))) : null,
    it.notes.length ? h("details", {}, h("summary", { text: "Notes" }), h("ul", {}, ...it.notes.map((n) => h("li", { text: n })))) : null,
  );
}

/** "Correct this": the owner sets the right verdict and says why; the team learns from it. */
function correctButton(it, c) {
  const box = h("span", {});
  const open = () => {
    const pick = h("select", {}, h("option", { value: "passed", text: "It passed" }), h("option", { value: "failed", text: "It failed" }));
    pick.value = c.verdict === "passed" ? "failed" : "passed";
    const why = h("input", { placeholder: "Why? (the team learns from this)", style: "min-width:260px" });
    fill(box, h("div", { class: "row", style: "margin-top:6px" }, pick, why,
      h("button", { class: "small primary", text: "Save", onclick: () => act(() => api("POST", `/api/item/${it.id}/override`,
        { criterion: c.criterion, verdict: pick.value, note: why.value }), "Saved: the team will use this next time").then(() => route()) }),
      h("button", { class: "small", text: "Cancel", onclick: () => fill(box, link) })));
    why.focus();
  };
  const link = h("button", { class: "small link", style: "margin-top:4px", text: "Correct this verdict", onclick: open });
  fill(box, link);
  return box;
}

async function showCauses(itemId, box) {
  fill(box, h("p", { class: "muted", text: "Looking at recent commits…" }));
  try {
    const r = await api("GET", `/api/item/${itemId}/causes`);
    const s = r.signals;
    fill(box, h("div", { class: "env-box" }, h("h3", { text: `Likely cause (commits of the last ${r.days} days)` }),
      r.note ? h("p", { class: "muted", text: r.note }) : null,
      ...r.likely.map((c) => h("div", { class: "crit" }, h("div", {}, h("span", { class: "chip mono", text: c.sha }), h("div", { class: "muted", style: "font-size:12px", text: c.date })),
        h("div", {}, h("b", { text: c.subject }), h("div", { class: "muted", text: `${c.repo} · ${c.author}` }),
          h("div", { class: "muted", style: "font-size:12px", text: c.why.join("; ") }),
          h("div", { class: "mono muted", style: "font-size:11px", text: c.files.slice(0, 5).join("  ") })))),
      h("details", {}, h("summary", { text: "What the evidence showed" }),
        h("ul", {}, ...[...s.server_errors, ...s.paths.map((p) => "path " + p), ...s.console.slice(0, 5)].map((x) => h("li", { class: "mono", text: x })))),
      h("p", { class: "muted", style: "font-size:12px", text: `${r.commits_checked} commit(s) checked in ${r.repos.join(", ") || "no repositories"}. A hint for routing the bug, not a verdict.` })));
  } catch (e) { fill(box, h("p", { text: e.message })); }
}

// ── Approvals ────────────────────────────────────────────────────────────────
// The third argument is the card's triage row (R7) when the caller has one — the
// Approvals page does, the run page does not. Triage buttons park a card as held or
// mark it superseded/duplicate (and bring it back); they never touch the card itself.
function cardView(card, after, triage) {
  const note = h("input", { placeholder: "Note for the agent (optional)", style: "width:100%" });
  const open = card.status === "open";
  const editable = open && ["kb_proposal", "bug_draft"].includes(card.kind);
  const original = card.kind === "kb_proposal" ? (card.payload.text || "") : (card.payload.description || "");
  const editor = editable ? h("textarea", { style: "min-height:140px", value: original }) : null;
  const kindLabel = { kb_proposal: "knowledge update", bug_draft: "bug draft", promote_script: "regression suite",
    baseline: "baseline", question: "question", role_map: "access matrix", heal_case: "self-healing",
    recorded_flow: "recorded flow", digest: "daily digest", automation_pr: "automated test", jira_comment: "Jira comment",
    tms_publish: "test management", coverage_gaps: "coverage gaps" }[card.kind] || card.kind;
  const similar = (card.payload && card.payload.similar) || [];
  return h("div", { class: "panel" },
    h("div", { class: "row spread" }, h("h3", { text: `${card.id} · ${card.title}` }),
      h("div", { class: "row" }, h("span", { class: "chip", text: kindLabel }), h("span", { class: "chip", title: card.agent, text: roleName(card.agent) }),
        card.task_id ? h("a", { href: `#/runs/${card.task_id}`, class: "chip", text: card.task_id }) : null)),
    h("p", { style: "white-space:pre-wrap", text: card.body }),
    similar.length ? h("div", { class: "row" }, h("span", { class: "muted", text: "Possible duplicates:" }), ...similar.map((d) => d.url
      ? h("a", { href: d.url, target: "_blank", rel: "noopener", class: "chip", text: `${d.key} · ${Math.round(d.score * 100)}%` })
      : h("span", { class: "chip", text: `${d.key} · ${Math.round(d.score * 100)}%` }))) : null,
    editable ? h("details", {}, h("summary", { text: card.kind === "kb_proposal" ? "Edit the text that goes into the knowledge base" : "Edit the bug description before filing" }), editor) : null,
    open ? h("div", { class: "card-opts" }, ...card.options.map((opt, i) => h("button", { class: i + 1 === card.rec ? "rec" : "",
      text: `${i + 1}. ${opt}${i + 1 === card.rec ? "   (recommended)" : ""}`,
      onclick: () => act(() => api("POST", `/api/cards/${card.id}/answer`, { option: i + 1, note: note.value,
        text: editor && editor.value !== original ? editor.value : undefined }), "Answer recorded").then(() => { loadState(); after && after(); }) }))) : null,
    open ? note : h("p", { class: "muted" }, `Answered ${time(card.answered_at)}: `, h("b", { text: `${card.answer}. ${card.answer_label}` }),
      card.answer_note ? ` — ${card.answer_note}` : "", ` · ${card.state}`),
    triageControls(card, triage, after),
  );
}

// The triage row under a card on the Approvals page (R7). `triage` is undefined
// everywhere else, so the row exists only there.
function triageControls(card, triage, after) {
  if (!triage || card.status !== "open") return null;
  const set = (state, msg) => act(() => api("POST", `/api/cards/${card.id}/triage`, { state }), msg)
    .then(() => { loadState(); after && after(); });
  if (triage.state === "held" || triage.state === "superseded") {
    return h("div", { class: "row", style: "margin-top:8px" },
      h("span", { class: "chip", text: triage.state === "held" ? "Held — parked by your decision" : "Superseded / duplicate" }),
      triage.note ? h("span", { class: "muted", style: "font-size:12px", text: triage.note }) : null,
      h("button", { class: "small", text: "Back to live", title: "Count this as a live decision again",
        onclick: () => set("", "Back among the live decisions") }));
  }
  return h("div", { class: "row", style: "margin-top:8px" },
    h("span", { class: "muted", style: "font-size:12px", text: "Not a live decision?" }),
    h("button", { class: "small", text: "Park as held", title: "Parked by your decision: it leaves the live count and waits under Held",
      onclick: () => set("held", "Parked as held") }),
    h("button", { class: "small", text: "Mark duplicate / superseded", title: "A duplicate, or already settled by another card: it leaves the live count",
      onclick: () => set("superseded", "Marked superseded") }));
}

async function approvals(view, showAll) {
  const [cards, tv] = await Promise.all([
    api("GET", "/api/cards" + (showAll ? "?all=true" : "")),
    api("GET", "/api/cards/triage"),
  ]);
  const byId = new Map(cards.map((c) => [c.id, c]));
  const redraw = () => approvals(view, showAll);
  // Every open card's triage row, by id (live rows carry an empty state).
  const tmap = new Map();
  for (const g of tv.live_groups) for (const v of g.cards) tmap.set(v.id, v);
  for (const v of [...tv.held, ...tv.superseded]) tmap.set(v.id, v);
  const render = (v) => {
    const c = byId.get(v.id);
    return c ? cardView(c, redraw, { state: v.triage, note: v.triage_note }) : null;
  };
  const answered = cards.filter((c) => c.status !== "open");
  const counts = tv.counts;
  fill(view, h("div", { class: "row spread" }, h("h1", { text: "Approvals" }),
      h("label", { class: "row" }, h("input", { type: "checkbox", checked: !!showAll, onchange: (e) => approvals(view, e.target.checked) }), "Show answered")),
    h("p", { class: "sub", text: `${counts.live} live decision${counts.live === 1 ? "" : "s"} waiting`
      + (counts.held ? ` · ${counts.held} held` : "") + (counts.superseded ? ` · ${counts.superseded} superseded/duplicates` : "")
      + ". Live decisions are grouped by story, longest-waiting first; the sidebar badge and the Dashboard count live decisions only. Park a card as held, or mark it a duplicate, and it leaves the live count without being answered or deleted." }),
    ...(counts.live ? tv.live_groups.map((g) => h("div", {},
        h("h2", { style: "margin-top:18px", text: `${g.story} — ${g.count} waiting · oldest ${g.oldest_days} day${g.oldest_days === 1 ? "" : "s"}` }),
        ...g.cards.map(render)))
      : [h("div", { class: "panel empty", text: "Nothing live is waiting for you." })]),
    tv.held.length ? h("details", { style: "margin-top:16px" },
      h("summary", { text: `Held — parked by your decision (${tv.held.length})` }), ...tv.held.map(render)) : null,
    tv.superseded.length ? h("details", { style: "margin-top:8px" },
      h("summary", { text: `Superseded / duplicates (${tv.superseded.length})` }), ...tv.superseded.map(render)) : null,
    showAll && answered.length ? h("details", { style: "margin-top:8px" },
      h("summary", { text: `Answered (${answered.length})` }), ...answered.map((c) => cardView(c, redraw))) : null);
  S.refresh = async () => { if (location.hash === "#/approvals") await approvals(view, showAll); };
}

// ── Knowledge base ───────────────────────────────────────────────────────────
function jobLog(jobId, box, onEnd) {
  clearInterval(S.jobWatch);
  const tick = async () => {
    const j = await api("GET", `/api/jobs/${jobId}`).catch(() => null);
    if (!j) return;
    fill(box, h("div", { class: "row spread" }, h("b", { text: j.title }), verdict(j.status === "done" ? "passed" : j.status === "running" ? "running" : "failed", j.status)),
      h("div", { class: "log", text: j.log.join("\n") || "starting…" }));
    const log = box.querySelector(".log"); log.scrollTop = log.scrollHeight;
    if (j.status !== "running") { clearInterval(S.jobWatch); onEnd && onEnd(); }
  };
  tick(); S.jobWatch = setInterval(tick, 1500);
}

// ── Setup ────────────────────────────────────────────────────────────────────
function listEditor(values, placeholder) {
  const box = h("div", {});
  const add = (v = "") => box.append(h("div", { class: "list-row" }, h("input", { value: v, placeholder }),
    h("button", { class: "small", text: "✕", onclick: (e) => e.target.parentElement.remove() })));
  values.forEach((v) => add(v));
  const wrap = h("div", {}, box, h("button", { class: "small", text: "+ Add", onclick: () => add() }));
  wrap.read = () => [...box.querySelectorAll("input")].map((i) => i.value.trim()).filter(Boolean);
  return wrap;
}

function envEditor(name, env) {
  const nameIn = h("input", { value: name, placeholder: "qa" });
  const mode = h("select", {}, ...Object.keys(MODE_HELP).map((m) => h("option", { value: m, text: m, selected: m === env.mode })));
  const help = h("div", { class: "muted", style: "font-size:12px", text: MODE_HELP[env.mode] });
  mode.addEventListener("change", () => { help.textContent = MODE_HELP[mode.value]; });
  const svc = h("div", {});
  const addSvc = (k = "", u = "") => svc.append(h("div", { class: "svc-row" }, h("input", { value: k, placeholder: "web", "aria-label": "Service name" }),
    h("input", { value: u, placeholder: "https://app.qa.example.com", "aria-label": "Service base URL" }),
    h("button", { class: "small", text: "✕", "aria-label": "Remove service", onclick: (e) => e.target.parentElement.remove() })));
  Object.entries(env.services || {}).forEach(([k, u]) => addSvc(k, u));
  if (!Object.keys(env.services || {}).length) { addSvc("web"); addSvc("api"); }
  const loginUrl = h("input", { value: env.login_url || "", placeholder: "optional, e.g. https://login.qa.example.com/signin" });
  const paths = listEditor(env.allow_write_paths || [], "^/api/notes (regex; for allowlist mode)");
  const watch = h("input", { type: "checkbox", checked: !!env.deploy_watch });
  const versionUrl = h("input", { value: env.version_url || "", placeholder: "optional, e.g. https://api.qa.example.com/version" });
  const versionPattern = h("input", { value: env.version_pattern || "", placeholder: "optional: build.version, or a regex with one ( )" });
  const deployTypes = new Set(env.deploy_types || ["smoke", "regression"]);
  const deployChips = pickChips(TYPE_CHOICES, deployTypes);
  deployChips.forEach((b) => { const on = deployTypes.has(TYPE_CHOICES.find(([, l]) => l === b.textContent)[0]); b.classList.toggle("on", on); b.setAttribute("aria-pressed", String(on)); });
  const openapi = h("input", { value: env.openapi_url || "", placeholder: "optional, e.g. https://api.qa.example.com/swagger/v1/swagger.json" });
  const box = h("div", { class: "env-box" },
    h("div", { class: "row" }, field("Environment", nameIn), field("Mode", mode),
      env.is_production || ["prod", "production", "prd", "live"].includes(name) ? verdict("failed", "production · never tested") : null,
      h("button", { class: "small danger", text: "Remove", onclick: () => box.remove() })),
    help, h("h3", { style: "margin-top:10px", text: "Application URLs (service name → base URL)" }),
    h("p", { class: "muted", style: "font-size:12px;margin:0 0 6px", text: "The main web app and API keys are set under Application above (e.g. web, api). Add any other apps of this environment." }),
    svc, h("button", { class: "small", text: "+ URL", onclick: () => addSvc() }),
    h("div", { class: "row", style: "margin-top:8px" }, field("Sign-in page for this environment", loginUrl)),
    h("div", { class: "row", style: "margin-top:8px" }, field("OpenAPI / Swagger spec of this environment's API (for contract checks)", openapi)),
    h("details", { style: "margin-top:8px", open: !!env.deploy_watch }, h("summary", { text: "Test new builds automatically (deploy watcher)" }),
      h("label", { class: "row" }, watch, "When a new build appears on this environment, start a run"),
      h("div", { class: "row", style: "margin-top:6px" }, field("Version URL", versionUrl), field("Where the version is", versionPattern)),
      h("p", { class: "muted", style: "font-size:12px", text: "Without a version URL, the app's script and style bundle names are fingerprinted: they change with every front-end build." }),
      h("div", { class: "row" }, h("span", { class: "muted", text: "Run:" }), deployChips)),
    h("details", { style: "margin-top:8px" }, h("summary", { text: "Allowed write paths (allowlist mode)" }), paths));
  box.read = () => ({ name: nameIn.value.trim(), env: { mode: mode.value, allow_write_paths: paths.read(), notes: env.notes || "",
    login_url: loginUrl.value.trim(), openapi_url: openapi.value.trim(), deploy_watch: watch.checked,
    version_url: versionUrl.value.trim(), version_pattern: versionPattern.value.trim(), deploy_types: [...deployTypes],
    services: Object.fromEntries([...svc.querySelectorAll(".svc-row")].map((r) => [...r.querySelectorAll("input")].map((i) => i.value.trim())).filter(([k, u]) => k && u)) } });
  return box;
}

async function setup(view) {
  const p = await api("GET", "/api/project");
  const inp = (v, ph) => h("input", { value: v || "", placeholder: ph || "" });
  const gen = { name: inp(p.name), description: inp(p.description, "What this application does"), web_service: inp(p.web_service, "web"),
    api_service: inp(p.api_service, "api"), production_hosts: inp((p.production_hosts || []).join(", "), "example.com, live.example.net"),
    login_paths: inp((p.login_paths || []).join(", "), "^/sso/callback"), extra_write_hosts: inp((p.extra_write_hosts || []).join(", ")),
    login_hosts: inp((p.login_hosts || []).join(", "), "auth.example.com") };
  const envBox = h("div", {}, ...Object.entries(p.environments).map(([n, e]) => envEditor(n, e)));
  const lg = p.login || {};
  const login = { login_path: inp(lg.login_path, "/login  (empty: the app redirects to its sign-in page)"),
    success_text: inp(lg.success_text, "Sign out"), success_url_contains: inp(lg.success_url_contains, "/dashboard"),
    username_selector: inp(lg.username_selector, "#email"), password_selector: inp(lg.password_selector, "#password"),
    submit_selector: inp(lg.submit_selector, "button#sign-in"),
    denied_texts: inp((lg.denied_texts || []).join(", "), "access denied, not authorized") };
  const pages = listEditor(p.key_pages || [], "/workers  (a path the page-level checks visit)");
  const b = p.bugs || {};
  const bugs = { project_key: inp(b.project_key, "QA"), issue_type: inp(b.issue_type || "Bug", "Bug"),
    labels: inp((b.labels || []).join(", "), "qa-agent-team"), attach: h("input", { type: "checkbox", checked: b.attach_screenshots !== false }),
    staging_key: inp(b.staging_key || "", "e.g. QAS (optional)"), private_terms: inp((b.private_terms || []).join(", "), "e.g. your own name") };
  const csv = (s) => s.split(",").map((x) => x.trim()).filter(Boolean);
  const save = async () => {
    const environments = {};
    for (const box of envBox.children) { const { name, env } = box.read(); if (name) environments[name] = env; }
    const body = { name: gen.name.value, description: gen.description.value, web_service: gen.web_service.value || "web",
      api_service: gen.api_service.value || "api", production_hosts: csv(gen.production_hosts.value), login_paths: csv(gen.login_paths.value),
      extra_write_hosts: csv(gen.extra_write_hosts.value), login_hosts: csv(gen.login_hosts.value), environments, key_pages: pages.read(),
      login: { login_path: login.login_path.value.trim(), success_text: login.success_text.value.trim(),
        success_url_contains: login.success_url_contains.value.trim(), username_selector: login.username_selector.value.trim(),
        password_selector: login.password_selector.value.trim(), submit_selector: login.submit_selector.value.trim(),
        denied_texts: csv(login.denied_texts.value) },
      bugs: { project_key: bugs.project_key.value.trim(), issue_type: bugs.issue_type.value.trim() || "Bug",
        labels: csv(bugs.labels.value), attach_screenshots: bugs.attach.checked,
        staging_key: bugs.staging_key.value.trim().toUpperCase(), private_terms: csv(bugs.private_terms.value) } };
    await act(() => api("PUT", "/api/project", body), "Project saved");
    await loadState(); setup(view);
  };
  fill(view,
    h("div", { class: "row spread" }, h("h1", { text: "Setup" }), h("button", { class: "primary", text: "Save project", onclick: save })),
    h("p", { class: "sub" }, `Where ${p.name} runs and how to sign in. Users and roles are on `, h("a", { href: "#/users", text: "Users & roles" }),
      "; knowledge sources on ", h("a", { href: "#/connections", text: "Connections" }), ". Data folder: ", h("span", { class: "mono", text: p.data_path })),
    panel(h("h2", { text: "Application" }), h("div", { class: "row" }, field("Name", gen.name), field("Description", gen.description)),
      h("div", { class: "row", style: "margin-top:8px" }, field("Main web app key", gen.web_service), field("Main API key", gen.api_service)),
      h("div", { class: "row", style: "margin-top:8px" }, field("Production host suffixes (always blocked)", gen.production_hosts)),
      h("details", { style: "margin-top:8px" }, h("summary", { text: "Advanced policy" }),
        h("div", { class: "row" }, field("Extra login path regexes", gen.login_paths), field("Extra hosts that may receive writes", gen.extra_write_hosts)))),
    panel(h("div", { class: "row spread" }, h("h2", { text: "Environments and URLs" }),
      h("button", { class: "small", text: "+ Environment", onclick: () => envBox.append(envEditor("", { mode: "full", services: {} })) })),
      h("p", { class: "muted", text: "Change a URL here and every agent uses the new one on its next run. An environment named prod/production/live, or with mode 'denied', is production: it is never tested and its hosts are blocked." }), envBox),
    panel(h("h2", { text: "How to sign in" }),
      h("p", { class: "muted", text: "Common login forms (including email-then-password) work without any of this. Fill it in when sign-in needs help, then use Verify sign-in on the Users & roles page." }),
      h("div", { class: "row" }, field("Sign-in path on the web app", login.login_path), field("Visible once signed in (text)", login.success_text),
        field("URL once signed in contains", login.success_url_contains)),
      h("div", { class: "row", style: "margin-top:8px" }, field("Sign-in hosts outside the environment (your own identity server; Cognito, Auth0, Microsoft, Okta are known)", gen.login_hosts)),
      h("details", { style: "margin-top:8px" }, h("summary", { text: "Unusual form: CSS selectors" }),
        h("div", { class: "row" }, field("Username field", login.username_selector), field("Password field", login.password_selector), field("Sign-in button", login.submit_selector))),
      h("div", { class: "row", style: "margin-top:8px" }, field("Texts that mean 'access denied' (for role checks)", login.denied_texts))),
    panel(h("h2", { text: "Key pages" }), h("p", { class: "muted", text: "Paths the accessibility, performance, visual and security agents visit (the home page is always included)." }), pages),
    panel(h("h2", { text: "Bug filing (Jira)" }),
      h("p", { class: "muted", text: "Approved bug drafts are filed with the first Jira connector into this project. Nothing is filed without your approval." }),
      h("div", { class: "row" }, field("Jira project key", bugs.project_key), field("Issue type", bugs.issue_type), field("Labels", bugs.labels)),
      h("label", { class: "row", style: "margin-top:8px" }, bugs.attach, "Attach screenshots"),
      h("div", { class: "row" }, field("Staging board key", bugs.staging_key), field("Never in Jira-ready reports", bugs.private_terms)),
      h("p", { class: "muted", text: "Jira-ready reports scrub the staging board's issue keys (e.g. QAS-12) and these words (comma-separated), and are refused if any remain." })),
    h("div", { class: "row" }, h("button", { class: "primary", text: "Save project", onclick: save })),
  );
}

// ── Activity ─────────────────────────────────────────────────────────────────
async function activity(view) {
  const a = await api("GET", "/api/activity");
  const logBox = h("div", {});
  fill(view, h("h1", { text: "Activity" }), h("p", { class: "sub", text: "The agents, background jobs and every outward or blocked action." }),
    panel(h("h2", { text: `Agents (one work item at a time: max_parallel ${a.max_parallel})` }),
      h("table", {}, h("tr", {}, ...["Agent", "Model", "May write", "Budget", "Tries", "Does"].map((t) => h("th", { text: t }))),
        ...a.agents.map((x) => h("tr", {}, h("td", { class: "mono", text: x.name }), h("td", { text: x.model }), h("td", { text: x.writes ? "yes" : "no" }),
          h("td", { text: `${x.budget_s}s` }), h("td", { text: x.attempts }), h("td", { class: "muted", text: x.description }))))),
    panel(h("h2", { text: "Jobs" }), a.jobs.length ? h("table", {}, ...a.jobs.map((j) => h("tr", { class: "click", onclick: () => jobLog(j.id, logBox) },
      h("td", { class: "mono", text: j.id }), h("td", { text: j.title }), h("td", {}, verdict(j.status === "done" ? "passed" : j.status === "running" ? "running" : "failed", j.status)),
      h("td", { class: "muted", text: time(j.started) })))) : h("p", { class: "muted", text: "No jobs since the server started." }), logBox),
    panel(h("h2", { text: "Ledger" }), h("div", { class: "log", text: a.ledger.join("\n") || "Nothing yet." })));
}

// ── Projects ─────────────────────────────────────────────────────────────────
async function projects(view) {
  const st = S.state || (await api("GET", "/api/state"));
  const c = { slug: h("input", { placeholder: "acme-portal" }), name: h("input", { placeholder: "Acme Portal" }), description: h("input", { placeholder: "optional" }) };
  const im = { env_file: h("input", { value: st.dotenv || "", placeholder: "/path/to/.env" }), slug: h("input", { placeholder: "my-app" }), name: h("input", { placeholder: "My App" }),
    data_dir: h("input", { value: st.dotenv_data_dir || "", placeholder: "existing data folder to reuse its KB (optional)" }),
    production_hosts: h("input", { placeholder: "example.com" }), jira_jql: h("textarea", { placeholder: "project = ABC\nproject = DEF" }) };
  fill(view, h("h1", { text: "Projects" }),
    h("p", { class: "sub", text: "One project per application under test. Each has its own environments, knowledge base, runs and approvals." }),
    panel(h("h2", { text: "Your projects" }), st.projects.length ? h("table", {}, ...st.projects.map((p) => h("tr", {},
      h("td", { class: "mono", text: p.slug }), h("td", { text: p.name }),
      h("td", {}, st.project && st.project.slug === p.slug ? verdict("passed", "active") : h("button", { class: "small", text: "Switch to", onclick: () =>
        act(() => api("POST", `/api/projects/${p.slug}/activate`), "Project switched").then(async () => { await loadState(); location.hash = "#/"; }) })))))
      : h("p", { class: "muted", text: "No projects yet: create one below, or import from an existing .env." })),
    h("div", { class: "grid g2" },
      panel(h("h2", { text: "New project" }), h("p", { class: "muted", text: "Then add environments, personas and knowledge sources in Setup, and import the knowledge base." }),
        field("Id (lower-case, dashes)", c.slug), field("Name", c.name), field("Description", c.description),
        h("button", { class: "primary", style: "margin-top:10px", text: "Create project", onclick: async () => {
          await act(() => api("POST", "/api/projects", { slug: c.slug.value, name: c.name.value, description: c.description.value }), "Project created");
          await loadState(); location.hash = "#/setup";
        } })),
      panel(h("h2", { text: "Import from an existing .env" }), h("p", { class: "muted", text: "Reads OAPW_URL_{ENV}_{SERVICE}, OAPW_ATLASSIAN_* and BITBUCKET_REPO_N. Environments named prod are marked production." }),
        field(".env file", im.env_file), h("div", { class: "row" }, field("Id", im.slug), field("Name", im.name)), field("Reuse data folder", im.data_dir),
        field("Production host suffixes", im.production_hosts), field("Jira queries (one per line)", im.jira_jql),
        h("button", { class: "primary", style: "margin-top:10px", text: "Import project", onclick: async () => {
          await act(() => api("POST", "/api/projects/import", Object.fromEntries(Object.entries(im).map(([k, el]) => [k, el.value]))), "Project imported");
          await loadState(); location.hash = "#/setup";
        } }))),
    shareProjectPanels());
}

/** Export the active project as a bundle for a teammate; import one. Passwords and tokens never travel. */
function shareProjectPanels() {
  const st = S.state;
  const full = h("input", { type: "checkbox" });
  const file = h("input", { type: "file", accept: ".zip" });
  const slugIn = h("input", { placeholder: "id for the imported project (optional)" });
  const log = h("div", {});
  return h("div", { class: "grid g2" },
    panel(h("h2", { text: "Share this project" }),
      st.project ? h("div", {},
        h("p", { class: "muted", text: "Exports environments, URLs, roles, test users (names only), connectors (without tokens), test-data recipes, the regression suite, schedules, what the team learned and uploaded documents. Passwords and tokens stay in your keyring." }),
        h("label", { class: "row" }, full, "Include the whole knowledge base (large; the teammate can also re-sync it)"),
        h("button", { class: "primary", style: "margin-top:10px", text: `Download ${st.project.name} bundle`, onclick: () => {
          location.href = `/api/project/export?full=${full.checked}`; } }))
        : h("p", { class: "muted", text: "Pick a project first." })),
    panel(h("h2", { text: "Import a shared project" }),
      h("p", { class: "muted", text: "A bundle from a teammate. It becomes a new project here; add your own passwords and tokens afterwards." }),
      file, field("Project id", slugIn),
      h("button", { class: "primary", style: "margin-top:10px", text: "Import bundle", onclick: async () => {
        if (!file.files.length) { toast("Choose a .zip bundle first", true); return; }
        const r = await fetch("/api/projects/import-bundle", { method: "POST", body: file.files[0],
          headers: { "X-OAPW-Token": window.OAPW_TOKEN, "Content-Type": "application/zip", "X-Project-Id": slugIn.value.trim() } });
        const j = await r.json();
        if (!r.ok) { toast(j.detail || "Import failed", true); return; }
        jobLog(j.id, log, async () => { await loadState(); toast("Project imported"); });
      } }), log));
}
