/* QA Agent Team — Connections, Knowledge base explorer, Stories, Regression suite, Schedules, Insights, Ask, Database.
   Uses the helpers from app.js (h, fill, api, act, panel, field, verdict, jobLog …). Text only, never HTML. */
"use strict";

const SOURCE_LABEL = { jira: "Jira", confluence: "Confluence", code: "Code", document: "Uploaded", sharepoint: "SharePoint",
  webpage: "Web page", learned: "Learned (approved)" };

// ── Connections ──────────────────────────────────────────────────────────────
function connectorForm(type, conn, onSaved) {
  const inputs = {};
  const rows = type.fields.map((f) => {
    const current = conn ? conn.settings[f.key] : f.default;
    let el;
    if (f.kind === "list") el = h("textarea", { placeholder: f.placeholder, value: (current || []).join ? (current || []).join("\n") : (current || "") });
    else if (f.kind === "bool") el = h("input", { type: "checkbox", checked: !!current });
    else if (f.secret) el = h("input", { type: "password", autocomplete: "new-password",
      placeholder: conn && conn.has_secret[f.key] ? "•••••• stored — leave empty to keep" : (f.placeholder || "") });
    else el = h("input", { value: current || "", placeholder: f.placeholder });
    inputs[f.key] = [f, el];
    return h("label", { class: "field", style: "min-width:260px" },
      h("span", {}, f.label, f.required ? " *" : "", f.secret ? " (stored in the OS keyring)" : ""), el,
      f.help ? h("span", { class: "muted", style: "font-size:11px", text: f.help }) : null);
  });
  const name = h("input", { value: conn ? conn.name : type.label });
  const collect = () => {
    const settings = {}, secrets = {};
    for (const [key, [f, el]] of Object.entries(inputs)) {
      const v = f.kind === "bool" ? el.checked : el.value;
      if (f.secret) { if (v) secrets[key] = v; } else settings[key] = v;
    }
    return { name: name.value, settings, secrets };
  };
  return h("div", { class: "env-box" },
    h("div", { class: "row" }, field("Name", name)),
    type.fields.length ? h("div", { class: "grid g2", style: "margin-top:8px" }, ...rows) : h("p", { class: "muted", text: "No settings: upload files below." }),
    h("div", { class: "row", style: "margin-top:10px" },
      h("button", { class: "primary", text: conn ? "Save changes" : "Add source", onclick: async () => {
        const body = collect();
        const saved = conn ? await act(() => api("PUT", `/api/connectors/${conn.id}`, body), "Saved")
          : await act(() => api("POST", "/api/connectors", { type: type.type, ...body }), "Source added");
        onSaved(saved);
      } })));
}

function uploadPanel(onDone) {
  const list = h("div", {});
  const refresh = async () => {
    const files = await api("GET", "/api/kb/uploads");
    fill(list, files.length ? h("table", {}, ...files.map((f) => h("tr", {}, h("td", { text: f.name }), h("td", { class: "muted", text: `${Math.round(f.size / 1024)} KB` }),
      h("td", {}, h("button", { class: "small danger", text: "Remove", onclick: async () => {
        if (!confirm(`Remove ${f.name} and its chunks from the knowledge base?`)) return;
        await act(() => api("DELETE", `/api/kb/uploads/${encodeURIComponent(f.name)}`), "Removed"); refresh();
      } }))))) : h("p", { class: "muted", text: "No documents uploaded yet." }));
  };
  const picker = h("input", { type: "file", multiple: true, accept: ".pdf,.docx,.pptx,.xlsx,.md,.markdown,.txt,.html,.htm,.csv,.json,.feature,.rst,.adoc,.yaml,.yml" });
  const status = h("span", { class: "muted" });
  const upload = async (files) => {
    for (const file of files) {
      status.textContent = `Indexing ${file.name}…`;
      const data = await new Promise((res, rej) => { const r = new FileReader(); r.onload = () => res(String(r.result).split(",")[1] || ""); r.onerror = rej; r.readAsDataURL(file); });
      try { const r = await api("POST", "/api/kb/upload", { name: file.name, data }); toast(`${file.name}: ${r.chunks} chunk(s) indexed`); }
      catch (e) { toast(`${file.name}: ${e.message}`, true); }
    }
    status.textContent = ""; picker.value = ""; refresh(); onDone && onDone();
  };
  picker.addEventListener("change", () => upload([...picker.files]));
  const drop = h("div", { class: "stage", style: "text-align:center;padding:22px;border:2px dashed var(--line)" },
    "Drop files here, or ", picker, h("div", { class: "muted", style: "font-size:12px;margin-top:6px", text: "PDF, Word, PowerPoint, Excel, Markdown, HTML, CSV, JSON, feature files · 25 MB max each" }), status);
  drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.style.borderColor = "var(--brand)"; });
  drop.addEventListener("dragleave", () => { drop.style.borderColor = ""; });
  drop.addEventListener("drop", (e) => { e.preventDefault(); drop.style.borderColor = ""; upload([...e.dataTransfer.files]); });
  refresh();
  return h("div", {}, drop, h("div", { style: "margin-top:10px" }, list));
}

/** How much the agents trust each source when ranking results and when sources disagree. */
async function trustPanel() {
  const p = await api("GET", "/api/project");
  const levels = [[1.0, "High"], [0.9, "Normal"], [0.85, "Lower"], [0.7, "Low"]];
  const names = { jira: "Jira", code: "Code (repositories)", confluence: "Confluence", sharepoint: "SharePoint", document: "Uploaded documents", webpage: "Web pages" };
  const picks = {};
  const row = (src) => {
    const w = p.source_weights[src];
    const sel = h("select", { "aria-label": `Trust for ${names[src] || src}` }, ...levels.map(([v, t]) => h("option", { value: v, text: t, selected: Math.abs(v - w) < 0.001 })));
    if (!levels.some(([v]) => Math.abs(v - w) < 0.001)) sel.prepend(h("option", { value: w, text: `Custom (${w})`, selected: true }));
    picks[src] = sel;
    return field(names[src] || src, sel);
  };
  return panel(h("h2", { text: "Which sources to trust most" }),
    h("p", { class: "muted", text: "When the agents look something up, more trusted sources rank higher, and when sources disagree the model is told to believe them in this order. Owner-approved knowledge always ranks first. Pages not edited for over a year count a little less." }),
    h("div", { class: "row" }, ...Object.keys(p.source_weights).map(row)),
    h("button", { class: "primary", style: "margin-top:10px", text: "Save trust", onclick: () =>
      act(() => api("PUT", "/api/project", { source_weights: Object.fromEntries(Object.entries(picks).map(([k, s]) => [k, Number(s.value)])) }), "Saved") }));
}

async function connections(view) {
  const [types, conns] = await Promise.all([api("GET", "/api/connectors/types"), api("GET", "/api/connectors")]);
  const byType = Object.fromEntries(types.map((t) => [t.type, t]));
  const logBox = h("div", {});
  const editor = h("div", {});
  const reload = () => connections(view);
  const sync = async (ids, full) => { const j = await act(() => api("POST", "/api/kb/sync", { connectors: ids, full: !!full }), full ? "Full re-sync started" : "Sync started"); jobLog(j.id, logBox, reload); };
  const card = (c) => {
    const t = byType[c.type];
    const result = h("span", { class: "muted" });
    return h("div", { class: "panel" },
      h("div", { class: "row spread" },
        h("div", {}, h("h3", { text: c.name }), h("span", { class: "chip", text: t ? t.label : c.type }), " ",
          c.missing.length ? verdict("unverified", "needs " + c.missing.join(", ")) : verdict("passed", "configured"), " ",
          c.enabled ? null : verdict("none", "disabled")),
        h("div", { class: "row" },
          h("button", { class: "small", text: "Test connection", onclick: async () => {
            result.textContent = "testing…";
            const r = await api("POST", `/api/connectors/${c.id}/test`);
            fill(result, verdict(r.ok ? "passed" : "failed", r.ok ? "connected" : "failed"), " ", r.message);
          } }),
          h("button", { class: "small primary", text: c.type === "jira" && c.last_sync ? "Sync changes" : "Sync now", disabled: !!c.missing.length || !c.enabled, onclick: () => sync([c.id]) }),
          c.type === "jira" && c.last_sync ? h("button", { class: "small", text: "Full re-sync", disabled: !!c.missing.length || !c.enabled,
            onclick: () => confirm("Re-download and re-index every ticket? This can take a while.") && sync([c.id], true) }) : null,
          h("button", { class: "small", text: "Edit", onclick: () => { fill(editor, panel(h("h2", { text: `Edit ${c.name}` }), connectorForm(t, c, reload))); editor.scrollIntoView({ behavior: "smooth" }); } }),
          h("button", { class: "small", text: c.enabled ? "Disable" : "Enable", onclick: () => act(() => api("PUT", `/api/connectors/${c.id}`, { enabled: !c.enabled }), "Saved").then(reload) }),
          h("button", { class: "small danger", text: "Remove", onclick: async () => {
            if (!confirm(`Remove the source "${c.name}"? Documents already imported stay in the knowledge base.`)) return;
            await act(() => api("DELETE", `/api/connectors/${c.id}`), "Source removed"); reload();
          } }))),
      h("p", { class: "muted", style: "margin:6px 0 0" }, t ? t.description : "", c.last_sync ? ` · last sync ${time(c.last_sync)}: ${c.last_status}` : " · never synced"),
      result,
      c.type === "upload" ? h("div", { style: "margin-top:10px" }, uploadPanel()) : null);
  };
  fill(view,
    h("div", { class: "row spread" }, h("h1", { text: "Connections" }),
      conns.length ? h("button", { class: "primary", text: "Sync all sources", onclick: () => sync(conns.filter((c) => c.enabled && !c.missing.length).map((c) => c.id)) }) : null),
    h("p", { class: "sub", text: "Where this project's knowledge comes from. Connect a source, test it, then sync to build the knowledge base. Tokens are stored in your OS keyring, never in files." }),
    logBox,
    ...(conns.length ? conns.map(card) : [h("div", { class: "panel empty", text: "No sources yet: add one below." })]),
    panel(h("h2", { text: "Add a source" }),
      h("div", { class: "grid g4" }, ...types.map((t) => h("div", { class: "stage", style: "cursor:pointer", onclick: () => {
        fill(editor, panel(h("h2", { text: `New ${t.label} source` }), h("p", { class: "muted", text: t.description }), connectorForm(t, null, reload)));
        editor.scrollIntoView({ behavior: "smooth" });
      } }, h("b", { text: t.label }), h("div", { class: "muted", style: "font-size:12px", text: t.description }))))),
    editor, await trustPanel());
  const running = (S.state.jobs || []).find((j) => j.kind === "kb-sync");
  if (running) jobLog(running.id, logBox, reload);
}

// ── Knowledge base explorer ──────────────────────────────────────────────────
const KB = { source: "", contains: "", offset: 0 };

async function knowledgeExplorer(view) {
  const kb = await api("GET", "/api/kb/stats");
  const src = kb.by_source || {};
  const list = h("div", {});
  const sourceSel = h("select", {}, h("option", { value: "", text: "All sources" }),
    ...Object.keys(src).sort().map((s) => h("option", { value: s, text: `${SOURCE_LABEL[s] || s} (${src[s].toLocaleString()})`, selected: s === KB.source })));
  const contains = h("input", { placeholder: "Contains text… (exact words)", value: KB.contains, style: "flex:1" });
  const q = h("input", { placeholder: "Or ask by meaning: 'worker licence expiry rules'", style: "flex:1" });
  const load = async () => {
    KB.source = sourceSel.value; KB.contains = contains.value;
    fill(list, h("p", { class: "muted", text: "Loading…" }));
    const r = await act(() => api("GET", `/api/kb/docs?source=${encodeURIComponent(KB.source)}&contains=${encodeURIComponent(KB.contains)}&offset=${KB.offset}&limit=25`));
    fill(list, r.docs.length ? h("table", {}, h("tr", {}, ...["Source", "Title", "Preview"].map((t) => h("th", { text: t }))),
      ...r.docs.map((d) => h("tr", { class: "click", onclick: () => { location.hash = `#/knowledge/${encodeURIComponent(d.id)}`; } },
        h("td", {}, h("span", { class: "chip", text: SOURCE_LABEL[d.source] || d.source }), d.meta.superseded_by ? verdict("none", "superseded") : null, d.meta.retired ? verdict("none", "retired") : null),
        h("td", { text: d.title }), h("td", { class: "muted", style: "font-size:12px", text: d.preview })))) : h("p", { class: "muted", text: "No documents match." }),
      h("div", { class: "row", style: "margin-top:10px" },
        h("button", { class: "small", text: "← Previous", disabled: KB.offset === 0, onclick: () => { KB.offset = Math.max(0, KB.offset - 25); load(); } }),
        h("span", { class: "muted", text: `${KB.offset + 1}–${KB.offset + r.docs.length}` }),
        h("button", { class: "small", text: "Next →", disabled: !r.more, onclick: () => { KB.offset += 25; load(); } })));
  };
  const semantic = async () => {
    if (!q.value.trim()) return;
    fill(list, h("p", { class: "muted", text: "Searching…" }));
    const hits = await act(() => api("GET", `/api/kb/search?q=${encodeURIComponent(q.value)}&source=${sourceSel.value}`));
    fill(list, ...(hits.length ? hits.map((x) => h("div", { class: "crit", style: "cursor:pointer", onclick: () => { location.hash = `#/knowledge/${encodeURIComponent(x.id)}`; } },
      h("div", {}, h("span", { class: "chip", text: SOURCE_LABEL[x.source] || x.source }), h("div", { class: "muted", style: "font-size:12px", text: `match ${x.score}` })),
      h("div", {}, h("b", { text: x.title }), x.file ? h("div", { class: "mono muted", text: x.file }) : null,
        h("div", { class: "muted", style: "white-space:pre-wrap;font-size:12px", text: x.text.slice(0, 400) }))))
      : [h("p", { class: "muted", text: "No matches." })]));
  };
  sourceSel.addEventListener("change", () => { KB.offset = 0; load(); });
  contains.addEventListener("keydown", (e) => { if (e.key === "Enter") { KB.offset = 0; load(); } });
  q.addEventListener("keydown", (e) => { if (e.key === "Enter") semantic(); });
  // Sync health (R9): when each source last synced and whether it worked — the same
  // aggregation the Dashboard shows (R2), loaded on its own so this page never waits
  // on it. Chunk counts come from the stats above, matched by source name; Bitbucket's
  // record counts repositories, not chunks, so it shows those instead.
  const syncBox = h("div", { class: "muted", text: "Loading sync status…" });
  (async () => {
    try {
      const kh = await api("GET", "/api/dashboard/kb");
      const rows = (kh.sources || []).map((s) => {
        const extra = s.name === "bitbucket"
          ? (s.total ? `${s.total} repositories` : "")
          : (src[s.name] != null ? `${Number(src[s.name]).toLocaleString()} chunks` : "");
        return h("tr", {},
          h("td", { text: s.label }),
          h("td", { class: "muted", text: s.last_sync ? `${time(s.last_sync)} (${agoText(s.last_sync)})` : "no sync recorded" }),
          h("td", {}, s.ok == null ? h("span", { class: "muted", text: "—" })
            : s.ok ? verdict("passed", `OK · ${s.added || 0} added`) : verdict("failed", `Failed · ${s.failed || 0} item(s) failed`)),
          h("td", { class: "muted", text: extra }));
      });
      fill(syncBox,
        ...(kh.warnings || []).map((w) => h("div", { class: "banner " + (w.startsWith("Last sync failed") ? "danger" : "note"), style: "margin-bottom:8px", text: w })),
        rows.length ? h("table", {}, h("tr", {}, ...["Source", "Last sync", "Result", "In the knowledge base"].map((t) => h("th", { text: t }))), ...rows)
          : h("p", { class: "muted", text: "No sync has been recorded yet." }),
        kh.chunks != null ? h("p", { class: "muted", style: "margin-top:6px", text: `${kh.chunks.toLocaleString()} chunks in the knowledge base in total.` }) : null);
    } catch (e) { fill(syncBox, h("p", { class: "muted", text: `Sync status unavailable: ${e.message}` })); }
  })();
  const learned = kb.learned || {};
  fill(view,
    h("div", { class: "row spread" }, h("h1", { text: "Knowledge base" }), h("a", { href: "#/connections" }, h("button", { text: "Manage sources" }))),
    h("p", { class: "sub", text: "Everything the agents know about this application, and what they learned with your approval." }),
    h("div", { class: "grid g4" },
      panel(h("div", { class: "stat-label", text: "Documents" }), h("div", { class: "stat", text: (kb.total || 0).toLocaleString() })),
      ...Object.entries(src).sort((a, b) => b[1] - a[1]).slice(0, 5).map(([s, n]) =>
        panel(h("div", { class: "stat-label", text: SOURCE_LABEL[s] || s }), h("div", { class: "stat", text: n.toLocaleString() }))),
      panel(h("div", { class: "stat-label", text: "Learned" }), h("div", { class: "stat", text: learned.active || 0 }),
        h("div", { class: "muted", text: `${learned.superseded || 0} superseded · ${learned.retired || 0} retired` }))),
    panel(h("h2", { text: "Sync health" }),
      h("p", { class: "muted", style: "margin-top:0", text: "When each source last synced into the knowledge base, and whether it worked — the same record the Dashboard shows." }),
      syncBox),
    panel(h("div", { class: "row" }, sourceSel, contains, h("button", { text: "Filter", onclick: () => { KB.offset = 0; load(); } })),
      h("div", { class: "row", style: "margin-top:8px" }, q, h("button", { text: "Search by meaning", onclick: semantic })),
      h("div", { style: "margin-top:12px" }, list)),
    h("div", { class: "grid g2" },
      panel(h("h2", { text: "Jira projects" }), Object.keys(kb.jira_projects || {}).length ? h("table", {}, ...Object.entries(kb.jira_projects).map(([p, n]) => h("tr", {}, h("td", { text: p }), h("td", { text: n.toLocaleString() })))) : h("p", { class: "muted", text: "None." })),
      panel(h("h2", { text: "Repositories" }), (kb.repos || []).length ? h("table", {}, h("tr", {}, h("th", { text: "Repo" }), h("th", { text: "Files" }), h("th", { text: "Chunks" })),
        ...kb.repos.map((r) => h("tr", {}, h("td", { text: r.name }), h("td", { text: r.files.toLocaleString() }), h("td", { text: r.chunks.toLocaleString() })))) : h("p", { class: "muted", text: "None." }))));
  load();
}

async function knowledgeDoc(view, id) {
  const d = await api("GET", `/api/kb/doc/${encodeURIComponent(id)}`);
  const m = d.meta;
  fill(view,
    h("div", { class: "row spread" }, h("div", {}, h("a", { href: "#/knowledge", text: "← Knowledge base" }), h("h1", { text: m.title || d.id })),
      h("button", { class: "danger", text: "Delete from the knowledge base", onclick: async () => {
        if (!confirm("Delete this document from the knowledge base? It is gone until the next sync re-imports it (learned knowledge does not come back).")) return;
        await act(() => api("DELETE", `/api/kb/doc/${encodeURIComponent(id)}`), "Deleted"); location.hash = "#/knowledge";
      } })),
    panel(h("div", { class: "row" }, h("span", { class: "chip", text: SOURCE_LABEL[m.source] || m.source }),
        m.url ? h("a", { href: m.url, target: "_blank", rel: "noopener", text: "Open the source ↗" }) : null,
        m.superseded_by ? verdict("none", `superseded by ${m.superseded_by}`) : null, m.retired ? verdict("none", "retired") : null),
      h("table", { style: "margin-top:8px" }, ...Object.entries(m).filter(([k]) => !["title", "jira_fingerprints"].includes(k)).map(([k, v]) =>
        h("tr", {}, h("td", { class: "muted", style: "width:180px", text: k }), h("td", { class: "mono", text: String(v) }))))),
    panel(h("h2", { text: "Content" }), h("div", { style: "white-space:pre-wrap;font-size:13px", text: d.text })));
}

// ── Stories ──────────────────────────────────────────────────────────────────
async function stories(view, jqlOverride) {
  const st = S.state;
  fill(view, h("h1", { text: "Stories" }), panel(h("p", { class: "muted", text: "Loading from Jira…" })));
  let data;
  try { data = await api("GET", "/api/stories" + (jqlOverride ? `?jql=${encodeURIComponent(jqlOverride)}` : "")); }
  catch (e) {
    fill(view, h("h1", { text: "Stories" }), panel(h("p", { text: e.message }), h("a", { href: "#/connections", text: "Set up a Jira connection →" })));
    return;
  }
  const cfg = data.settings;
  const jql = h("input", { value: data.jql, style: "flex:1", class: "mono" });
  const env = h("select", {}, ...(st.envs || []).map((e) => h("option", { value: e, text: e, selected: e === cfg.auto_env })));
  const types = new Set();
  const chips = pickChips(TYPE_CHOICES.filter(([t]) => !["regression", "smoke"].includes(t)), types);
  const picked = new Set();
  const testKeys = async (keys) => {
    const r = await act(() => api("POST", "/api/stories/test", { keys, env: env.value, types: [...types], show_browser: S.showBrowser }),
      `${keys.length} run(s) started`);
    if (r.tasks.length === 1) location.hash = `#/runs/${r.tasks[0]}`; else stories(view, jqlOverride);
  };
  const rows = data.stories.map((s) => {
    const box = h("input", { type: "checkbox", onchange: (e) => { e.target.checked ? picked.add(s.key) : picked.delete(s.key); } });
    const last = s.runs[0];
    return h("tr", {}, h("td", {}, box),
      h("td", {}, h("a", { href: s.url, target: "_blank", rel: "noopener", class: "mono", style: "white-space:nowrap", text: s.key })),
      h("td", {}, h("div", { text: s.summary }), h("div", { class: "muted", style: "font-size:12px", text: `${s.type} · ${s.priority} · ${s.assignee}` })),
      h("td", {}, h("span", { class: "chip", text: s.status })),
      h("td", { class: "muted", text: time(s.updated) }),
      h("td", {}, last ? h("a", { href: `#/runs/${last.task}` }, verdict(
        // The run's testing outcome (R5) when one is stored; the execution status only as a fallback.
        last.outcome ? ({ pass: "passed", fail: "failed", partial: "unverified", unverified: "unverified", in_progress: "running", not_recorded: "none" })[last.outcome] || "none"
          : last.status === "done" ? "passed" : last.status === "open" ? "running" : last.status,
        `${last.task} · ${last.env}` + (last.outcome_label ? ` · ${last.outcome_label}` : ""))) : h("span", { class: "muted", text: "not tested" })),
      h("td", {}, h("div", { class: "row" }, h("button", { class: "small primary", text: "Test this", onclick: () => testKeys([s.key]) }),
        h("button", { class: "small", text: s.type.toLowerCase() === "bug" ? "Re-test" : "Review", onclick: () =>
          act(() => api("POST", s.type.toLowerCase() === "bug" ? "/api/bugs/retest" : "/api/stories/review", { keys: [s.key], env: env.value }),
            s.type.toLowerCase() === "bug" ? "Re-test started" : "Story review started").then((r) => { location.hash = `#/runs/${r.tasks[0]}`; }) }))));
  });
  const watch = { on: h("input", { type: "checkbox", checked: cfg.auto_test }), statuses: h("input", { value: (cfg.watch_statuses || []).join(", "), style: "flex:1" }) };
  fill(view,
    h("h1", { text: "Stories" }),
    h("p", { class: "sub", text: "Work assigned to you (or anyone: change the JQL). Pick stories and say \"test this\": the agents fetch the latest acceptance criteria, plan, test and report back." }),
    panel(h("div", { class: "row" }, jql, h("button", { text: "Search", onclick: () => stories(view, jql.value) }),
        h("button", { class: "small", text: "Save as default", onclick: () => act(() => api("PUT", "/api/stories/settings", { ...cfg, jql: jql.value }), "Saved") })),
      h("div", { class: "row", style: "margin-top:10px" }, field("Test on", env), h("span", { class: "muted", text: "Testing:" }), chips,
        h("span", { class: "muted", text: "(none = the team decides)" }),
        h("button", { class: "primary", style: "margin-left:auto", text: "Test selected", onclick: () => picked.size ? testKeys([...picked]) : toast("Tick at least one story", true) }),
        h("button", { text: "Review selected", onclick: () => picked.size
          ? act(() => api("POST", "/api/stories/review", { keys: [...picked], env: env.value }), "Story reviews started").then(() => stories(view, jqlOverride))
          : toast("Tick at least one story", true) }))),
    panel(rows.length ? h("table", {}, h("tr", {}, ...["", "Key", "Story", "Status", "Updated", "Last run", ""].map((t) => h("th", { text: t }))), ...rows)
      : h("div", { class: "empty", text: "No stories match this query." })),
    panel(h("p", { class: "muted", style: "margin:0", text: "Review: the Story Reviewer checks a story before it is built (missing or vague acceptance criteria, conflicts) and drafts a Jira comment for your approval. Re-test: for a bug, re-runs its reproduction and nearby regression cases. Automatic reviews and re-tests are set on the Integrations page." })),
    panel(h("h2", { text: "Story watcher" }),
      h("p", { class: "muted", text: "When a story in this query reaches one of these statuses, the team tests it automatically (once per change of the story). Checked every 10 minutes while this app runs." }),
      h("div", { class: "row" }, h("label", { class: "row" }, watch.on, "Auto-test"), field("Statuses (comma-separated)", watch.statuses),
        h("button", { text: "Save watcher", onclick: () => act(() => api("PUT", "/api/stories/settings", { ...cfg, jql: jql.value, auto_test: watch.on.checked,
          watch_statuses: watch.statuses.value.split(",").map((x) => x.trim()).filter(Boolean), auto_env: env.value, auto_types: [...types] }), "Watcher saved") }))));
}

// ── Regression suite ─────────────────────────────────────────────────────────
async function suitePage(view) {
  const cases = await api("GET", "/api/suite");
  const st = S.state;
  const automate = (ids) => act(() => api("POST", "/api/automation", { suite_ids: ids, env: env.value }), "Automation started")
    .then((r) => { location.hash = `#/runs/${r.tasks[0]}`; });
  const autoBadge = (a) => !a ? null : a.pr_url ? h("a", { href: a.pr_url, target: "_blank", rel: "noopener", class: "chip", text: "PR ↗" })
    : h("span", { class: "chip", text: { proposed: "awaiting approval", local: "automated (local)", committed: "committed", discarded: "discarded" }[a.status] || a.status });
  const env = h("select", {}, ...(st.envs || []).map((e) => h("option", { value: e, text: e })));
  const since = h("input", { type: "number", min: 0, value: 0, style: "width:90px" });
  const run = () => act(() => api("POST", "/api/suite/run", { env: env.value, since_days: Number(since.value) || 0, show_browser: S.showBrowser }), "Regression started")
    .then((r) => { location.hash = `#/runs/${r.task.id}`; });
  fill(view,
    h("h1", { text: "Regression suite" }),
    h("p", { class: "sub", text: "Cases worth re-running. Add them from a finished run (\"Add to regression suite\") or approve the Curator's proposal. A case that fails, then passes on an automatic re-run, is flaky; after 3 flaky runs it is quarantined." }),
    panel(h("div", { class: "row" }, field("Environment", env), field("Only cases affected by code changed in the last N days (0 = all)", since),
      h("button", { class: "primary", text: "Run regression", disabled: !cases.length, onclick: run }),
      h("button", { text: "Automate the rest (Playwright TypeScript)", disabled: !cases.some((c) => !c.automation || c.automation.status === "discarded"),
        onclick: () => automate(cases.filter((c) => !c.quarantined && (!c.automation || c.automation.status === "discarded")).map((c) => c.id)) }))),
    panel(cases.length ? h("table", {}, h("tr", {}, ...["Case", "Title", "Type", "Runs", "Pass / fail / flaky", "Last", "Automated", ""].map((t) => h("th", { text: t }))),
      ...cases.map((c) => h("tr", {}, h("td", { class: "mono", text: c.id }),
        h("td", {}, h("div", { text: c.title }), c.source_task ? h("a", { class: "muted", style: "font-size:12px", href: `#/runs/${c.source_task}`, text: `from ${c.source_task}` }) : null),
        h("td", { text: c.type }), h("td", { text: c.runs }), h("td", { text: `${c.passes} / ${c.fails} / ${c.flaky}` }),
        h("td", {}, c.quarantined ? verdict("unverified", "quarantined") : c.last_verdict ? verdict(c.last_verdict === "flaky" ? "unverified" : c.last_verdict, c.last_verdict) : h("span", { class: "muted", text: "never run" })),
        h("td", {}, autoBadge(c.automation)),
        h("td", {}, h("div", { class: "row" },
          !c.automation || c.automation.status === "discarded" ? h("button", { class: "small", text: "Automate", onclick: () => automate([c.id]) }) : null,
          h("button", { class: "small", text: c.quarantined ? "Release" : "Quarantine", onclick: () => act(() => api("POST", `/api/suite/${c.id}/quarantine`, { on: !c.quarantined }), "Saved").then(() => suitePage(view)) }),
          h("button", { class: "small danger", text: "Remove", onclick: () => confirm(`Remove ${c.id} from the suite?`) && act(() => api("DELETE", `/api/suite/${c.id}`), "Removed").then(() => suitePage(view)) }))))))
      : h("div", { class: "empty", text: "The suite is empty. Finish a run, then add its passing cases." })));
}

// ── Schedules ────────────────────────────────────────────────────────────────
async function schedulesPage(view) {
  const list = await api("GET", "/api/schedules");
  const st = S.state;
  const f = { name: h("input", { placeholder: "Nightly regression" }), kind: h("select", {}, ...[["regression", "Regression suite"], ["run", "A test run"], ["audit", "Weekly team audit"]].map(([v, t]) => h("option", { value: v, text: t }))),
    env: h("select", {}, ...(st.envs || []).map((e) => h("option", { value: e, text: e }))), title: h("input", { placeholder: "What to test (for 'A test run')" }),
    daily: h("input", { type: "time", value: "02:00" }), every: h("input", { type: "number", min: 0, value: 0, style: "width:100px" }),
    weekdays: h("input", { type: "checkbox" }) };
  const types = new Set();
  const chips = pickChips(TYPE_CHOICES, types);
  fill(view, h("h1", { text: "Schedules" }),
    h("p", { class: "sub", text: "Recurring runs, fired by the app itself. Turn on 'Start when I log in' on the System page so they keep running after a restart. Production is never scheduled." }),
    panel(list.length ? h("table", {}, h("tr", {}, ...["", "Name", "What", "Env", "When", "Last run", ""].map((t) => h("th", { text: t }))),
      ...list.map((s) => h("tr", {}, h("td", { class: "mono", text: s.id }), h("td", { text: s.name }),
        h("td", { text: s.kind === "run" ? `${s.title} ${s.types.length ? "(" + s.types.join(", ") + ")" : ""}` : s.kind }),
        h("td", { text: s.env }), h("td", { text: (s.daily_at ? `daily at ${s.daily_at}` : `every ${s.every_minutes} min`) + (s.weekdays_only ? ", weekdays" : "") }),
        h("td", { class: "muted", text: time(s.last_run) || "never" }),
        h("td", {}, h("button", { class: "small danger", text: "Delete", onclick: () => act(() => api("DELETE", `/api/schedules/${s.id}`), "Deleted").then(() => schedulesPage(view)) })))))
      : h("div", { class: "empty", text: "No schedules yet." })),
    panel(h("h2", { text: "New schedule" }),
      h("div", { class: "row" }, field("Name", f.name), field("What", f.kind), field("Environment", f.env)),
      h("div", { class: "row", style: "margin-top:8px" }, field("Title (for a test run)", f.title)),
      h("div", { class: "row", style: "margin-top:8px" }, h("span", { class: "muted", text: "Types (test run):" }), chips),
      h("div", { class: "row", style: "margin-top:8px" }, field("Daily at", f.daily), field("…or every N minutes (≥ 15; overrides the time)", f.every),
        h("label", { class: "row" }, f.weekdays, "Weekdays only")),
      h("button", { class: "primary", style: "margin-top:10px", text: "Save schedule", onclick: () => act(() => api("POST", "/api/schedules", {
        name: f.name.value, kind: f.kind.value, env: f.env.value, title: f.title.value, types: [...types],
        daily_at: Number(f.every.value) ? "" : f.daily.value, every_minutes: Number(f.every.value) || 0, weekdays_only: f.weekdays.checked }), "Schedule saved").then(() => schedulesPage(view)) })));
}

// ── Insights ─────────────────────────────────────────────────────────────────
function bars(daily) {
  if (!daily.length) return h("p", { class: "muted", text: "No results yet." });
  const max = Math.max(...daily.map((d) => d.passed + d.failed + d.unverified), 1);
  return h("div", { style: "display:flex;gap:4px;align-items:flex-end;height:120px" }, ...daily.slice(-30).map((d) =>
    h("div", { title: `${d.day}: ${d.passed} passed, ${d.failed} failed, ${d.unverified} unverified`, style: "flex:1;display:flex;flex-direction:column-reverse;min-width:8px" },
      ...[["passed", "var(--pass)"], ["unverified", "var(--warn)"], ["failed", "var(--fail)"]].map(([k, c]) =>
        h("div", { style: `height:${(d[k] / max) * 110}px;background:${c};border-radius:2px` })))));
}

async function insightsPage(view) {
  const d = await api("GET", "/api/insights");
  const m = d.metrics;
  fill(view, h("h1", { text: "Insights" }), h("p", { class: "sub", text: "Is the release ready, which stories are covered, and how well is the team itself working?" }),
    panel(h("h2", { text: "Release readiness (last 7 days)" }), d.readiness.length ? h("div", { class: "grid g4" }, ...d.readiness.map((r) => h("div", { class: "stage" },
      h("div", { class: "row spread" }, h("b", { text: r.env }), verdict(r.call === "ready" ? "passed" : r.call === "at risk" ? "unverified" : "failed", r.call)),
      h("div", { class: "stat", text: `${Math.round(r.pass_rate * 100)}%` }),
      h("div", { class: "muted", text: `${r.passed} passing · ${r.failed} failing · ${r.unclear} unclear of ${r.cases}` })))) : h("p", { class: "muted", text: "No results in the last 7 days." })),
    h("div", { class: "grid g2" },
      panel(h("h2", { text: `Results per day (${m.days} days)` }), bars(m.daily)),
      panel(h("h2", { text: "Trust" }),
        h("p", {}, h("b", { text: `${Math.round(m.review.rate * 100)}%` }), ` of ${m.review.criteria} reviewed criteria were overturned by the fresh reviewer.`),
        h("p", {}, h("b", { text: `${m.cards.median_wait_min} min` }), ` median wait for your answers · ${m.cards.open} open now.`),
        h("p", {}, h("b", { text: m.suite.cases }), ` suite cases · ${m.suite.quarantined} quarantined.`),
        m.suite.flaky.length ? h("div", {}, h("h3", { text: "Flakiest cases" }), ...m.suite.flaky.map((f) => h("div", { class: "muted", text: `${f.id} ${f.title}: ${f.flaky} flaky` }))) : null)),
    panel(h("h2", { text: "Agents" }), h("table", {}, h("tr", {}, ...["Agent", "Items", "Done", "Failed", "Blocked", "Retries", "Avg time", "Verdicts"].map((t) => h("th", { text: t }))),
      ...m.agents.map((a) => h("tr", {}, h("td", { class: "mono", text: a.agent }), h("td", { text: a.items }), h("td", { text: a.done }), h("td", { text: a.failed }),
        h("td", { text: a.blocked }), h("td", { text: a.retries }), h("td", { text: `${a.avg_seconds}s` }),
        h("td", { class: "muted", text: Object.entries(a.verdicts).map(([k, v]) => `${k} ${v}`).join(" · ") }))))),
    panel(h("h2", { text: "Story traceability" }), d.traceability.length ? h("table", {}, h("tr", {}, ...["Story", "Runs", "Per environment"].map((t) => h("th", { text: t }))),
      ...d.traceability.map((r) => h("tr", {}, h("td", { class: "mono", text: r.story }), h("td", { text: r.runs }),
        h("td", {}, ...Object.entries(r.envs).map(([env, e]) => h("a", { href: `#/runs/${e.task}`, style: "margin-right:8px" },
          verdict(e.failed ? "failed" : e.status === "done" ? "passed" : e.status === "open" ? "running" : "unverified", `${env}: ${e.passed}✓ ${e.failed}✗ ${e.unverified}?`)))))))
      : h("p", { class: "muted", text: "No Jira stories tested yet." })));
}

/* MDHTML:BEGIN — safe markdown subset → HTML, used for Ask answers.
   The input is escaped FIRST, so no markup from the answer text itself can
   reach the page; the only tags in the output are the ones generated here
   (p, ul, ol, li, strong, em, code, h3–h5). This is the one place the app
   sets innerHTML, and it is safe precisely because of that escaping.
   Keep this function free of DOM and app globals: the unit tests extract
   it and run it under node. */
function mdHtml(md) {
  const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const inline = (s) => {
    const codes = [];
    let out = s.replace(/`([^`]+)`/g, (_, c) => { codes.push(c); return "\u0000" + (codes.length - 1) + "\u0000"; });
    out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>").replace(/\*([^*]+)\*/g, "<em>$1</em>");
    return out.replace(/\u0000(\d+)\u0000/g, (_, i) => "<code>" + codes[Number(i)] + "</code>");
  };
  const blocks = [];
  let list = null; // {tag, items} — the list currently being collected
  let para = [];   // paragraph lines currently being collected
  const flushPara = () => { if (para.length) { blocks.push("<p>" + inline(esc(para.join(" "))) + "</p>"); para = []; } };
  const flushList = () => {
    if (list) {
      blocks.push("<" + list.tag + ">" + list.items.map((i) => "<li>" + inline(esc(i)) + "</li>").join("") + "</" + list.tag + ">");
      list = null;
    }
  };
  for (const raw of String(md || "").split("\n")) {
    const line = raw.trim();
    const head = line.match(/^(#{1,3})\s+(.*)$/);
    const bullet = line.match(/^[-*]\s+(.*)$/);
    const numbered = line.match(/^\d{1,2}[.)]\s+(.*)$/);
    if (!line) { flushPara(); flushList(); }
    else if (head) {
      flushPara(); flushList();
      const lvl = head[1].length + 2;
      blocks.push("<h" + lvl + ">" + inline(esc(head[2])) + "</h" + lvl + ">");
    } else if (bullet || numbered) {
      flushPara();
      const tag = bullet ? "ul" : "ol";
      if (!list || list.tag !== tag) { flushList(); list = { tag, items: [] }; }
      list.items.push((bullet || numbered)[1]);
    } else { flushList(); para.push(line); }
  }
  flushPara(); flushList();
  return blocks.join("\n");
}
/* MDHTML:END */

// ── Ask the knowledge base ───────────────────────────────────────────────────
// Questions are queued (POST /api/ask) and answered by Muse through the Ask
// bridge; this page lists them in a table and polls so a status change to
// "answered" appears without a reload. Clicking a row opens the full outcome.
// The only statuses the queue holds (oapw.team.ask_queue) — there is no
// "being answered" state, so the page never claims one (R10).
const ASK_STATUS = { pending: "Queued — waiting for the checker", answered: "Answered", failed: "Couldn't be answered" };

async function askPage(view) {
  const q = h("textarea", { placeholder: "e.g. What should happen when a worker's licence has expired? Which roles can delete a job?", style: "min-height:70px" });
  const src = h("select", {}, h("option", { value: "", text: "All sources" }), ...Object.entries(SOURCE_LABEL).map(([v, t]) => h("option", { value: v, text: t })));
  const detail = h("div", {});
  const listBox = h("div", {});
  let selected = null;

  const sourcePanels = (sources) => sources && sources.length ? panel(h("h2", { text: "Sources" }), ...sources.map((s) => h("div", { class: "crit" },
    h("div", {}, h("b", { text: `[${s.n}]` }), " ", h("span", { class: "chip", text: SOURCE_LABEL[s.source] || s.source })),
    h("div", {}, s.url ? h("a", { href: s.url, target: "_blank", rel: "noopener", text: s.title }) : h("b", { text: s.title }),
      s.file ? h("div", { class: "mono muted", text: s.file }) : null, h("div", { class: "muted", style: "font-size:12px;white-space:pre-wrap", text: s.text || "" }))))) : null;

  const showDetail = (r) => {
    selected = r.id;
    if (r.status === "answered") {
      const ansBox = h("div", { class: "answer-md" });
      ansBox.innerHTML = mdHtml(r.answer); // mdHtml escapes its input first; only renderer tags are emitted
      fill(detail, panel(h("h2", { text: "Answer" }), h("p", { class: "muted", text: r.question }),
        h("p", { class: "muted", style: "font-size:12px", text: `Asked ${agoText(r.asked_at)} · answered ${agoText(r.answered_at)}` }),
        ansBox), sourcePanels(r.sources));
    } else if (r.status === "failed") {
      fill(detail, panel(h("h2", { text: "Could not answer" }), h("p", { class: "muted", text: r.question }),
        h("p", { text: r.answer || "No answer could be produced." })));
    } else {
      fill(detail, panel(h("h2", { text: "Queued — waiting for the checker" }), h("p", { class: "muted", text: r.question }),
        h("p", { class: "muted", text: `Asked ${agoText(r.asked_at)}. The Muse checker picks up new questions every few minutes and answers them from the knowledge base — typical wait a few minutes. This panel updates on its own when the answer lands.` })));
    }
  };

  const openRow = async (id) => {
    try { showDetail(await api("GET", `/api/ask/${id}`)); } catch (e) { fill(detail, panel(h("p", { text: e.message }))); }
  };

  const renderList = (rows) => {
    fill(listBox, rows.length ? h("table", {},
      h("tr", {}, ...["Question", "Asked", "Status"].map((t) => h("th", { text: t }))),
      ...rows.map((r) => h("tr", { style: "cursor:pointer" + (r.id === selected ? ";font-weight:600" : ""), onclick: () => openRow(r.id) },
        h("td", { text: r.question.length > 140 ? r.question.slice(0, 140) + "…" : r.question }),
        h("td", { class: "muted", text: `${r.asked_at.replace("T", " ")} (${agoText(r.asked_at)})` }),
        h("td", {}, h("span", { class: "chip", text: ASK_STATUS[r.status] || r.status }),
          r.status === "answered" && r.answered_at ? h("div", { class: "muted", style: "font-size:11px", text: `answered ${agoText(r.answered_at)}` }) : null)))) : h("p", { class: "muted", text: "No questions yet — ask one above." }));
  };

  const refresh = async () => {
    try {
      const r = await api("GET", "/api/ask");
      renderList(r.questions);
      if (selected) { const cur = r.questions.find((x) => x.id === selected); if (cur && cur.status !== "pending") openRow(selected); }
    } catch (e) { /* keep the last render; the next poll retries */ }
  };

  const go = async () => {
    if (!q.value.trim()) return;
    try {
      const r = await api("POST", "/api/ask", { question: q.value, source: src.value });
      q.value = "";
      showDetail(r);
      refresh();
    } catch (e) { fill(detail, panel(h("p", { text: e.message }))); }
  };
  q.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) go(); });
  fill(view, h("h1", { text: "Ask the knowledge base" }),
    h("p", { class: "sub", text: "Answers are prepared by the Muse checker, which picks up new questions every few minutes and answers them from the knowledge base — typical wait a few minutes. Ask, then watch the table: the answer appears here when it's ready, with numbered sources." }),
    panel(q, h("div", { class: "row", style: "margin-top:8px" }, src, h("button", { class: "primary", text: "Ask (⌘↵)", onclick: go }))),
    detail, h("h2", { text: "Asked questions", style: "margin-top:18px" }), listBox);
  refresh();
  // Poll while this page is open; stop once the router has replaced the view.
  const timer = setInterval(() => { if (!document.contains(listBox)) { clearInterval(timer); return; } refresh(); }, 15000);
}

// ── Database: read-only SQL on the project's test databases ─────────────
// Queries run through POST /api/db/query (SELECT/WITH/EXPLAIN/SHOW only, and
// the database session itself is read-only). The project sets its databases
// up in databases.json in its own folder; without it the page says so. The
// status strip shows what can be down: each environment's reachability and,
// for AWS RDS IAM sign-in, the AWS SSO session (re-login here, device-code).
async function dbPage(view) {
  const statusBox = h("div", {});
  const ssoBox = h("div", {});
  const resultBox = h("div", {});
  const envSel = h("select", {});
  const dbSel = h("select", {});
  const samplesRow = h("div", { class: "row", style: "margin-top:8px;flex-wrap:wrap;gap:6px" });
  const sql = h("textarea", { class: "mono", placeholder: "SELECT …", style: "min-height:110px;width:100%" });
  const runBtn = h("button", { class: "primary", text: "Run (⌘↵)" });
  let samples = [];
  let loginTimer = null;

  const editor = h("div", {});
  const renderStatus = (st) => {
    if (!st.configured) {
      fill(statusBox, panel(h("h2", { text: "No databases are set up for this project" }),
        st.error ? h("p", { text: st.error }) : null,
        h("p", { text: "Add a databases.json file to the project's folder to query its test databases (read-only):" }),
        h("p", { class: "mono", text: st.config_path || "$OAPW_HOME/projects/<project>/databases.json" }),
        h("p", { class: "muted", text: "It names the database user, the databases and each test environment's endpoint. Passwords go to the secret store (service oapw:db, key = environment), never into the file. Production environments are always refused." })));
      fill(editor);
      return;
    }
    fill(editor, panel(h("div", { class: "row", style: "gap:6px" }, envSel, dbSel), samplesRow, sql,
      h("div", { class: "row", style: "margin-top:8px" }, runBtn)));
    const iam = st.auth === "rds_iam" && st.sso;
    const sso = !iam ? null : st.sso.present && !st.sso.expired
      ? h("span", { class: "chip", text: `SSO session valid until ${st.sso.expires_at.replace("T", " ").slice(0, 19)} UTC` })
      : h("span", { class: "chip", text: "SSO session expired — re-login below" });
    fill(statusBox, panel(h("div", { class: "row", style: "flex-wrap:wrap;gap:6px" },
      sso,
      ...st.envs.map((e) => h("span", { class: "chip", text: e.enabled
        ? `${e.label}: ${e.reachable ? "reachable" : "not reachable"} — ${e.detail}`
        : `${e.label}: ${e.note}` }))),
      h("div", { class: "row", style: "margin-top:8px" },
        h("button", { text: "Refresh status", onclick: () => refreshStatus() }),
        iam ? h("button", { text: "Re-login to AWS SSO", onclick: () => startLogin() }) : null)));
    fill(envSel, ...st.envs.map((e) => h("option", { value: e.id, text: e.label, ...(e.enabled ? {} : { disabled: "disabled" }) })));
    fill(dbSel, ...st.databases.map((d) => h("option", { value: d, text: d, ...(d === st.default_database ? { selected: "selected" } : {}) })));
    samples = st.samples || [];
    fill(samplesRow, h("span", { class: "muted", text: "Samples:" }),
      ...samples.map((s, i) => h("button", { text: s.name, onclick: () => { sql.value = samples[i].sql; } })));
  };

  const refreshStatus = async () => {
    try { renderStatus(await api("GET", "/api/db/status")); }
    catch (e) { fill(statusBox, panel(h("p", { text: e.message }))); }
  };

  const renderLogin = (r) => {
    if (r.done) {
      fill(ssoBox);
      if (loginTimer) { clearInterval(loginTimer); loginTimer = null; }
      toast("AWS SSO login complete");
      refreshStatus();
      return;
    }
    if (r.error) {
      fill(ssoBox, panel(h("h2", { text: "SSO login did not complete" }), h("p", { text: r.error }),
        h("p", { class: "muted", text: "Start the login again with the “Re-login to AWS SSO” button above." })));
      if (loginTimer) { clearInterval(loginTimer); loginTimer = null; }
      return;
    }
    fill(ssoBox, panel(h("h2", { text: "Approve the AWS SSO login" }),
      h("p", { text: "Open this link in your browser, sign in if asked, and confirm the device:" }),
      r.url ? h("p", {}, h("a", { href: r.url, target: "_blank", rel: "noopener", text: r.url, style: "word-break:break-all" })) : h("p", { class: "muted", text: "Waiting for the login link…" }),
      h("p", { text: "If the page asks for a code, enter:" }),
      h("div", { class: "mono", style: "font-size:30px;letter-spacing:4px", text: r.code || "…" }),
      h("p", { class: "muted", text: "This panel updates on its own when the login lands." })));
  };

  const pollLogin = async () => {
    try { renderLogin(await api("GET", "/api/db/sso/status")); } catch (e) { /* next poll retries */ }
  };

  const startLogin = async () => {
    try {
      renderLogin({ done: false, error: "", ...(await api("POST", "/api/db/sso/start")) });
      if (loginTimer) clearInterval(loginTimer);
      loginTimer = setInterval(() => { if (!document.contains(ssoBox)) { clearInterval(loginTimer); return; } pollLogin(); }, 4000);
    } catch (e) { fill(ssoBox, panel(h("p", { text: e.message }))); }
  };

  const run = async () => {
    if (!sql.value.trim()) return;
    runBtn.disabled = true;
    fill(resultBox, h("p", { class: "muted", text: "Running…" }));
    try {
      const r = await api("POST", "/api/db/query", { env: envSel.value, database: dbSel.value, sql: sql.value });
      const table = h("table", {},
        h("tr", {}, ...r.columns.map((c) => h("th", { text: c }))),
        ...r.rows.map((row) => h("tr", {}, ...row.map((cell) => cell === null
          ? h("td", { class: "muted", text: "NULL" })
          : h("td", { text: String(cell) })))));
      fill(resultBox,
        h("p", { class: "muted", text: `${r.rowCount} row${r.rowCount === 1 ? "" : "s"}${r.truncated ? ` (capped at ${r.rowCount} — narrow the query)` : ""} · ${r.elapsedMs} ms · ${envSel.value.toUpperCase()} / ${dbSel.value}` }),
        h("div", { style: "overflow:auto;max-height:60vh" }, table));
    } catch (e) {
      fill(resultBox, panel(h("h2", { text: "Query failed" }), h("p", { text: e.message })));
    } finally { runBtn.disabled = false; }
  };
  runBtn.addEventListener("click", run);
  sql.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) run(); });

  fill(view, h("h1", { text: "Database" }),
    h("p", { class: "sub", text: "Read-only SQL on this project's test databases, signed in as a read-only user. Queries are limited to SELECT / WITH / EXPLAIN / SHOW, run in a read-only transaction, and capped at 500 rows. Database access is read-only by design: data creation stays through the app UI/API — the database is for finding fixtures, proving preconditions, and verifying results after a test." }),
    statusBox, ssoBox, editor, resultBox);
  refreshStatus();
  // Keep the status strip fresh while this page is open; stop when routed away.
  const timer = setInterval(() => { if (!document.contains(statusBox)) { clearInterval(timer); return; } refreshStatus(); }, 30000);
}

Object.assign(VIEWS, { connections, knowledge: knowledgeExplorer, stories: (v) => stories(v), suite: suitePage,
  schedules: schedulesPage, insights: insightsPage, ask: askPage, database: dbPage });
DETAIL.knowledge = knowledgeDoc;   // pages4.js starts the router
