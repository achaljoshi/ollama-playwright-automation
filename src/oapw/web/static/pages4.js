/* QA Agent Team — release go/no-go, environment comparison, recording a flow, test data, the deploy
   watcher, the daily digest and lessons. Loaded after pages2.js; starts the router. */
"use strict";

const envSelect = (value) => h("select", {}, ...(S.state.envs || []).map((e) => h("option", { value: e, text: e, selected: e === value })));
const CALL = { "GO": "passed", "CONDITIONAL": "unverified", "NO-GO": "failed" };

// ── Release go/no-go ─────────────────────────────────────────────────────────
async function releasePage(view) {
  const version = h("input", { placeholder: "fix version, e.g. 2026.12", list: "release-versions" });
  const options = h("datalist", { id: "release-versions" });
  const env = envSelect();
  const out = h("div", {});
  api("GET", "/api/release/versions").then((vs) => fill(options, ...vs.map((v) => h("option", { value: v })))).catch(() => {});
  const q = () => `version=${encodeURIComponent(version.value.trim())}&env=${encodeURIComponent(env.value)}`;
  const show = async () => {
    if (!version.value.trim()) { toast("Pick a release", true); return; }
    fill(out, panel(h("p", { class: "muted", text: "Reading the release from Jira…" })));
    try {
      const r = await api("GET", `/api/release?${q()}`);
      fill(out,
        panel(h("div", { class: "row spread" },
            h("div", { class: "row" }, h("span", { class: "v " + CALL[r.call], style: "font-size:22px;padding:6px 16px", text: r.call }),
              h("div", {}, h("div", { class: "stat", text: `${r.score} / 100` }), h("div", { class: "muted", text: Object.entries(r.parts).map(([k, v]) => `${k} ${v}`).join(" · ") }))),
            h("div", { class: "row" },
              h("a", { href: `/api/release/report.html?${q()}`, target: "_blank", rel: "noopener" }, h("button", { text: "Open the one-page report" })),
              h("a", { href: `/api/release/report.pdf?${q()}` }, h("button", { class: "primary", text: "Download PDF" })))),
          r.reasons.length ? h("ul", {}, ...r.reasons.map((x) => h("li", { text: x }))) : h("p", { text: "No open risks found." })),
        h("div", { class: "grid g4" },
          panel(h("div", { class: "stat-label", text: "Stories tested" }), h("div", { class: "stat", text: `${r.tested}/${r.story_count}` })),
          panel(h("div", { class: "stat-label", text: "Results passing" }), h("div", { class: "stat", text: `${Math.round(r.pass_rate * 100)}%` })),
          panel(h("div", { class: "stat-label", text: "Open bugs" }), h("div", { class: "stat", text: r.bugs.length })),
          panel(h("div", { class: "stat-label", text: `Regression passing on ${r.env}` }), h("div", { class: "stat", text: `${r.regression.passed}/${r.regression.cases}` }),
            r.regression.not_run ? h("div", { class: "muted", text: `${r.regression.not_run} not run here yet` }) : null)),
        panel(h("h2", { text: "Stories" }), r.stories.length ? h("table", {}, h("tr", {}, ...["Story", "Summary", "Jira status", `Latest run on ${r.env}`, ""].map((t) => h("th", { text: t }))),
          ...r.stories.map((s) => h("tr", {}, h("td", {}, h("a", { href: s.url, target: "_blank", rel: "noopener", class: "mono", text: s.key })),
            h("td", { text: s.summary }), h("td", { text: s.status }),
            h("td", {}, s.run ? h("a", { href: `#/runs/${s.run.task}` }, verdict(s.run.failed ? "failed" : s.run.status === "done" ? "passed" : "running",
              `${s.run.task}: ${s.run.passed}✓ ${s.run.failed}✗ ${s.run.unverified}?`)) : verdict("failed", "not tested")),
            h("td", {}, s.run ? null : h("button", { class: "small", text: "Test this", onclick: () =>
              act(() => api("POST", "/api/stories/test", { keys: [s.key], env: r.env }), `Testing ${s.key}`) })))))
          : h("p", { class: "muted", text: "No stories in this release." })),
        panel(h("h2", { text: "Open bugs in the release" }), r.bugs.length ? h("table", {}, ...r.bugs.map((b) => h("tr", {},
          h("td", {}, h("a", { href: b.url, target: "_blank", rel: "noopener", class: "mono", text: b.key })), h("td", { text: b.priority }),
          h("td", { text: b.summary }), h("td", { text: b.status })))) : h("p", { class: "muted", text: "None." })));
    } catch (e) { fill(out, panel(h("p", { text: e.message }))); }
  };
  fill(view, h("h1", { text: "Release go/no-go" }),
    h("p", { class: "sub", text: "One page for a Jira release on one environment: which stories were tested and how, open bugs, the regression suite, and a score with the reasons. Download it as a PDF for the release meeting." }),
    panel(h("div", { class: "row" }, field("Release (fix version)", version), options, field("Environment", env),
      h("button", { class: "primary", text: "Build the report", onclick: show }))), out);
}

// ── Compare environments ─────────────────────────────────────────────────────
async function comparePage(view, id) {
  const [history, project] = await Promise.all([api("GET", "/api/compare"), api("GET", "/api/project")]);
  const envs = S.state.envs || [];
  const a = envSelect(envs[0]), b = envSelect(envs[1] || envs[0]);
  const role = h("select", {}, h("option", { value: "", text: "first test user" }), ...project.role_names.map((r) => h("option", { value: r, text: r })));
  const log = h("div", {});
  const result = h("div", {});
  const showResult = async (rid) => {
    const r = await api("GET", `/api/compare/${rid}`);
    const sev = { high: "failed", medium: "unverified", low: "none", info: "none" };
    fill(result, panel(h("div", { class: "row spread" }, h("h2", { text: `${r.a} vs ${r.b}` }), h("span", { class: "muted", text: time(r.at) })),
      h("p", { class: "muted", text: `Builds: ${r.a} ${r.versions[r.a]} · ${r.b} ${r.versions[r.b]}. Signed in as: ${r.a} ${r.signed_in[r.a] || "nobody"} · ${r.b} ${r.signed_in[r.b] || "nobody"}.` }),
      r.differences.length ? h("table", {}, h("tr", {}, ...["Page", "What differs", r.a, r.b, ""].map((t) => h("th", { text: t }))),
        ...r.differences.map((d) => h("tr", {}, h("td", { class: "mono", text: d.page }), h("td", { text: d.what }),
          h("td", { text: String(d.a) }), h("td", { text: String(d.b) }), h("td", {}, verdict(sev[d.severity], d.severity)))))
        : h("p", {}, verdict("passed", "no differences"), " on the pages compared."),
      h("h3", { text: "Regression cases with different results" }),
      r.suite.length ? h("table", {}, ...r.suite.map((s) => h("tr", {}, h("td", { class: "mono", text: s.case }),
        h("td", {}, verdict(s.a === "passed" ? "passed" : s.a === "failed" ? "failed" : "none", `${r.a}: ${s.a}`)),
        h("td", {}, verdict(s.b === "passed" ? "passed" : s.b === "failed" ? "failed" : "none", `${r.b}: ${s.b}`)))))
        : h("p", { class: "muted", text: "Same results (or not run on both)." })));
  };
  fill(view, h("h1", { text: "Compare environments" }),
    h("p", { class: "sub", text: "Opens the same pages in two environments as the same role and lists what differs: status, where a page ends up, titles and headings, the menu, script errors, load time and the build, plus regression results. Catches configuration and data drift before a release." }),
    panel(h("div", { class: "row" }, field("Environment A", a), field("Environment B", b), field("Signed in as", role),
      h("button", { class: "primary", text: "Compare", disabled: envs.length < 2, onclick: () =>
        act(() => api("POST", "/api/compare", { a: a.value, b: b.value, role: role.value }), "Comparison started")
          .then((j) => jobLog(j.id, log, async () => { const hs = await api("GET", "/api/compare"); if (hs.length) showResult(hs[0].id); })) })),
      envs.length < 2 ? h("p", { class: "muted", text: "Add a second test environment in Setup first." }) : null,
      h("p", { class: "muted", style: "font-size:12px", text: `Pages: home + the key pages from Setup (${(project.key_pages || []).length}).` }), log),
    result,
    history.length ? panel(h("h2", { text: "Earlier comparisons" }), h("table", {}, ...history.map((x) => h("tr", { class: "click", onclick: () => showResult(x.id) },
      h("td", { class: "muted", text: time(x.at) }), h("td", { text: `${x.a} vs ${x.b}` }), h("td", { text: `${x.differences} difference(s)` }),
      h("td", { text: `${x.suite} case(s) differ` }))))) : null);
  if (history.length) showResult(history[0].id);
}

// ── Teach by showing ─────────────────────────────────────────────────────────
async function recordPage(view) {
  const project = await api("GET", "/api/project");
  const env = envSelect();
  const role = h("select", {}, h("option", { value: "", text: "not signed in" }), ...project.role_names.map((r) => h("option", { value: r, text: r })));
  const title = h("input", { placeholder: "optional: e.g. Create a job for a new customer", style: "min-width:320px" });
  const log = h("div", {});
  fill(view, h("h1", { text: "Record a flow" }),
    h("p", { class: "sub", text: "Show the team a flow once. A browser window opens, already signed in as the role you pick; do the flow, add checks with the Inspector's 'Assert visibility' / 'Assert text' buttons, then close the window. It becomes a test case in plain words, for you to approve into the regression suite (and, if you like, the knowledge base)." }),
    panel(h("div", { class: "row" }, field("Environment", env), field("Sign in as", role), field("Name of the flow", title),
      h("button", { class: "primary", text: "Open the recorder", onclick: () =>
        act(() => api("POST", "/api/record", { env: env.value, role: role.value, title: title.value }), "Recorder opening — look for the new browser window")
          .then((j) => jobLog(j.id, log, () => loadState())) })),
      h("p", { class: "muted", style: "font-size:12px", text: "Passwords you type are never kept (they become <password>). The signed-in session given to the recorder is deleted when the window closes. Production is refused." }),
      log));
}

// ── Test data ────────────────────────────────────────────────────────────────
function requestEditor(req, services) {
  const method = h("select", {}, ...["POST", "PUT", "PATCH", "DELETE", "GET"].map((m) => h("option", { value: m, text: m, selected: m === (req.method || "POST") })));
  const service = h("select", {}, h("option", { value: "", text: "main API" }), ...services.map((s) => h("option", { value: s, text: s, selected: s === req.service })));
  const path = h("input", { value: req.path || "", placeholder: "/api/customers  or  /api/customers/{{customer_id}}", style: "min-width:280px" });
  const body = h("textarea", { value: req.body || "", placeholder: '{"name": "{{run}} customer"}', style: "min-height:50px" });
  const save = h("input", { value: Object.entries(req.save || {}).map(([k, v]) => `${k}=${v}`).join(", "), placeholder: "customer_id=id, job_id=data.id" });
  const box = h("div", { class: "env-box" },
    h("div", { class: "row" }, method, service, path, h("button", { class: "small", text: "✕", "aria-label": "Remove call", onclick: () => box.remove() })),
    field("Body (JSON)", body), field("Save from the answer (name=key.path, …)", save));
  box.read = () => ({ method: method.value, service: service.value, path: path.value.trim(), body: body.value.trim(),
    save: Object.fromEntries(save.value.split(",").map((x) => x.split("=").map((y) => y.trim())).filter(([k, v]) => k && v)) });
  return box;
}

function recipeEditor(r, envs, services) {
  const name = h("input", { value: r.name || "", placeholder: "customer-with-job" });
  const desc = h("input", { value: r.description || "", placeholder: "A customer with one open job", style: "min-width:280px" });
  const auto = h("input", { type: "checkbox", checked: !!r.auto });
  const envSet = new Set(r.envs || []);
  const envChips = pickChips(envs.map((e) => [e, e]), envSet);
  envChips.forEach((b) => { const on = envSet.has(b.textContent); b.classList.toggle("on", on); b.setAttribute("aria-pressed", String(on)); });
  const setup = h("div", {}, ...(r.setup || []).map((q) => requestEditor(q, services)));
  const teardown = h("div", {}, ...(r.teardown || []).map((q) => requestEditor(q, services)));
  const box = h("div", { class: "panel" },
    h("div", { class: "row spread" }, h("div", { class: "row" }, field("Name", name), field("What it creates", desc)),
      h("div", { class: "row" },
        h("button", { class: "small", text: "Try it", onclick: async () => {
          const env = prompt(`Environment to create '${name.value}' on (${envs.join(", ")})`, envs[0] || "");
          if (env) act(() => api("POST", "/api/testdata/try", { recipe: name.value.trim(), env }), "Trying it (save first)")
            .then((t) => { location.hash = `#/runs/${t.task}`; });
        } }),
        h("button", { class: "small danger", text: "Remove", onclick: () => box.remove() }))),
    h("div", { class: "row", style: "margin-top:6px" }, h("span", { class: "muted", text: "Environments (none = all):" }), envChips,
      h("label", { class: "row", style: "margin-left:auto" }, auto, "Use in every run")),
    h("h3", { text: "Setup: calls that create the data" }), setup, h("button", { class: "small", text: "+ Call", onclick: () => setup.append(requestEditor({}, services)) }),
    h("h3", { text: "Teardown: calls that remove it (run after the tests, even if they failed)" }), teardown,
    h("button", { class: "small", text: "+ Call", onclick: () => teardown.append(requestEditor({ method: "DELETE" }, services)) }));
  box.read = () => ({ name: name.value.trim(), description: desc.value.trim(), auto: auto.checked, envs: [...envSet],
    setup: [...setup.children].map((c) => c.read()), teardown: [...teardown.children].map((c) => c.read()) });
  return box;
}

function knownRow(k, envs) {
  const name = h("input", { value: k.name || "", placeholder: "project_id", class: "mono", style: "width:160px", "aria-label": "Name" });
  const desc = h("input", { value: k.description || "", placeholder: "A customer with one open order", style: "min-width:260px", "aria-label": "What it must be" });
  const vals = Object.fromEntries(envs.map((e) => [e, h("input", { value: (k.values || {})[e] || "", placeholder: e, style: "width:120px", "aria-label": `Value on ${e}` })]));
  const row = h("tr", {}, h("td", {}, name), h("td", {}, desc), ...envs.map((e) => h("td", {}, vals[e])),
    h("td", {}, h("button", { class: "small danger", text: "✕", "aria-label": "Remove value", onclick: () => row.remove() })));
  row.read = () => ({ name: name.value.trim(), description: desc.value.trim(),
    values: Object.fromEntries(envs.map((e) => [e, vals[e].value.trim()]).filter(([, v]) => v)) });
  return row;
}

async function testdataPage(view) {
  const t = await api("GET", "/api/testdata");
  const list = h("div", {}, ...t.recipes.map((r) => recipeEditor(r, t.envs, t.services)));
  const known = h("tbody", {}, ...(t.known || []).map((k) => knownRow(k, t.envs)));
  const save = () => act(() => api("PUT", "/api/testdata", { recipes: [...list.children].map((b) => b.read()),
    known: [...known.children].map((r) => r.read()).filter((k) => k.name) }), "Test data saved").then(() => testdataPage(view));
  fill(view, h("div", { class: "row spread" }, h("h1", { text: "Test data" }), h("button", { class: "primary", text: "Save", onclick: save })),
    h("p", { class: "sub", text: "Every designed test case lists the data it needs. Values it types are generated for it (exact lengths, invalid emails, harmless script markers…). Records that must already exist come from the Known test data below or from a recipe that creates them; a case missing one is not run, and the run page asks you for it." }),
    panel(h("h2", { text: "Known test data" }),
      h("p", { class: "muted", text: "Records that already exist in each environment and that tests may use, e.g. a project id. Cases refer to them by name ({{project_id}}). Values typed on a run page are saved here. Not for passwords: those belong to test users." }),
      h("table", {}, h("thead", {}, h("tr", {}, h("th", { text: "Name" }), h("th", { text: "What it must be" }),
        ...t.envs.map((e) => h("th", { text: e })), h("th", {}))), known),
      h("button", { class: "small", text: "+ Value", onclick: () => known.append(knownRow({}, t.envs)) })),
    h("h2", { text: "Recipes: data a run creates and removes" }),
    h("p", { class: "muted", text: "Data a run creates through your API before testing, and removes afterwards, so tests never depend on shared data that drifts. {{run}} is a unique tag for the run (e.g. qa-T12-4f9c). Values saved from an answer ({{customer_id}}) can be used by the next calls and are given to the tests. Writes follow the environment's mode: a read-mostly environment refuses them." }),
    list,
    h("div", { class: "row" }, h("button", { text: "+ Recipe", onclick: () => list.append(recipeEditor({ setup: [{ method: "POST" }], teardown: [{ method: "DELETE" }] }, t.envs, t.services)) }),
      h("button", { class: "primary", text: "Save", onclick: save })));
}

// ── Schedules: deploy watcher and daily digest ───────────────────────────────
async function deployPanel() {
  const d = await api("GET", "/api/deploys");
  const out = h("div", {});
  return panel(h("h2", { text: "Deploy watcher" }),
    h("p", { class: "muted", text: "Environments with 'Test new builds automatically' (Setup) are checked every 2 minutes. A new build starts a run by itself." }),
    d.watched.length ? h("table", {}, h("tr", {}, ...["Environment", "Build now", "Runs", ""].map((x) => h("th", { text: x }))),
      ...d.watched.map((w) => h("tr", {}, h("td", { text: w.env }), h("td", { class: "mono", text: w.last ? w.last.version : "not read yet" }),
        h("td", { class: "muted", text: w.types.join(", ") }),
        h("td", {}, h("button", { class: "small", text: "Check now", onclick: () => act(() => api("POST", "/api/deploys/check", { env: w.env }))
          .then((r) => fill(out, h("p", { class: "muted", text: r.changed ? `New build ${r.version} (was ${r.was}): run ${r.task} started.` : `${r.env}: ${r.version}${r.note ? " — " + r.note : " (unchanged)"}` }))) })))))
      : h("p", {}, "No environment is watched yet. ", h("a", { href: "#/setup", text: "Turn it on in Setup" }), "."),
    out,
    d.history.length ? h("details", {}, h("summary", { text: `Builds seen (${d.history.length})` }), h("table", {}, ...d.history.map((x) => h("tr", {},
      h("td", { class: "muted", text: time(x.seen_at) }), h("td", { text: x.env }), h("td", { class: "mono", text: x.version }),
      h("td", {}, x.task_id ? h("a", { href: `#/runs/${x.task_id}`, text: x.task_id }) : h("span", { class: "muted", text: x.note })))))) : null);
}

async function digestPanel() {
  const n = await api("GET", "/api/notify");
  const inp = (v, ph) => h("input", { value: v || "", placeholder: ph || "" });
  const f = { daily_at: h("input", { type: "time", value: n.daily_at || "" }), weekdays: h("input", { type: "checkbox", checked: n.weekdays_only }),
    teams: h("input", { type: "checkbox", checked: n.teams }), slack: h("input", { type: "checkbox", checked: n.slack }),
    teams_url: h("input", { type: "password", placeholder: n.secrets.teams_webhook ? "•••••• stored" : "Teams incoming webhook URL", autocomplete: "off" }),
    slack_url: h("input", { type: "password", placeholder: n.secrets.slack_webhook ? "•••••• stored" : "Slack incoming webhook URL", autocomplete: "off" }),
    email_to: inp((n.email_to || []).join(", "), "qa-lead@example.com, pm@example.com"), smtp_host: inp(n.smtp_host, "smtp.office365.com"),
    smtp_port: h("input", { type: "number", value: n.smtp_port || 587, style: "width:90px" }), smtp_user: inp(n.smtp_user, "sender account"),
    smtp_from: inp(n.smtp_from, "qa-bot@example.com"),
    smtp_pw: h("input", { type: "password", placeholder: n.secrets.smtp_password ? "•••••• stored" : "SMTP password", autocomplete: "new-password" }),
    auto: h("input", { type: "checkbox", checked: n.auto_send }) };
  const preview = h("div", {});
  const save = () => act(() => api("PUT", "/api/notify", { daily_at: f.daily_at.value, weekdays_only: f.weekdays.checked, teams: f.teams.checked,
    slack: f.slack.checked, email_to: f.email_to.value.split(",").map((x) => x.trim()).filter(Boolean), smtp_host: f.smtp_host.value.trim(),
    smtp_port: Number(f.smtp_port.value) || 587, smtp_user: f.smtp_user.value.trim(), smtp_from: f.smtp_from.value.trim(), auto_send: f.auto.checked,
    secrets: { teams_webhook: f.teams_url.value || null, slack_webhook: f.slack_url.value || null, smtp_password: f.smtp_pw.value || null } }), "Digest settings saved");
  return panel(h("h2", { text: "Daily digest" }),
    h("p", { class: "muted", text: `The last day of testing in a few lines. Each digest waits for your approval on the Approvals page unless you allow sending without asking. Ready channels: ${n.channels.join(", ") || "none yet"}. Webhook URLs and the SMTP password go to the OS keyring.` }),
    h("div", { class: "row" }, field("Every day at", f.daily_at), h("label", { class: "row" }, f.weekdays, "Weekdays only")),
    h("div", { class: "row", style: "margin-top:8px" }, h("label", { class: "row" }, f.teams, "Microsoft Teams"), f.teams_url, h("label", { class: "row" }, f.slack, "Slack"), f.slack_url),
    h("details", { style: "margin-top:8px" }, h("summary", { text: "Email" }),
      h("div", { class: "row" }, field("To", f.email_to)), h("div", { class: "row" }, field("SMTP server", f.smtp_host), field("Port", f.smtp_port),
        field("User", f.smtp_user), field("Password", f.smtp_pw), field("From", f.smtp_from))),
    h("label", { class: "row", style: "margin-top:8px" }, f.auto, "Send without asking me each time"),
    h("div", { class: "row", style: "margin-top:10px" }, h("button", { class: "primary", text: "Save digest settings", onclick: save }),
      h("button", { text: "Preview", onclick: async () => { const d = await api("GET", "/api/notify/preview"); fill(preview, h("div", { class: "log", text: d.text })); } }),
      h("button", { text: "Prepare one now (for approval)", onclick: () => act(() => api("POST", "/api/notify/propose"), "Digest card created: see Approvals").then(loadState) })),
    preview);
}

const _schedules = VIEWS.schedules;
VIEWS.schedules = async (view) => {
  await _schedules(view);
  const [dp, np] = await Promise.all([deployPanel().catch((e) => panel(h("p", { text: e.message }))), digestPanel().catch((e) => panel(h("p", { text: e.message })))]);
  view.append(dp, np);
};

// ── Insights: what the team learned from you ─────────────────────────────────
const _insights = VIEWS.insights;
VIEWS.insights = async (view) => {
  await _insights(view);
  const ls = await api("GET", "/api/lessons").catch(() => []);
  const said = { verdict: (l) => `correct verdict: ${l.verdict}`, not_a_bug: () => "not a bug", real_bug: () => "a real bug" };
  view.append(panel(h("h2", { text: `What the team learned from you (${ls.length})` }),
    h("p", { class: "muted", text: "Your corrections and bug decisions. Before judging a similar check, the model sees the three closest as examples. Delete any that no longer hold." }),
    ls.length ? h("table", {}, ...ls.map((l) => h("tr", {}, h("td", { class: "muted", text: time(l.created_at) }),
      h("td", {}, h("b", { text: l.criterion }), l.note ? h("div", { class: "muted", text: l.note }) : null),
      h("td", {}, h("span", { class: "chip", text: (said[l.kind] || (() => l.kind))(l) })),
      h("td", { class: "mono muted", text: l.source }),
      h("td", {}, h("button", { class: "small danger", text: "Delete", onclick: () => act(() => api("DELETE", `/api/lessons/${l.id}`), "Deleted").then(() => route()) })))))
      : h("p", { class: "muted", text: "Nothing yet. Use 'Correct this verdict' on a run, or answer a bug draft." })));
};

// ── Integrations ─────────────────────────────────────────────────────────────
async function integrationsPage(view) {
  const d = await api("GET", "/api/integrations");
  const inp = (v, ph, extra) => h("input", { value: v ?? "", placeholder: ph || "", ...(extra || {}) });
  const pick = (value, options) => h("select", {}, ...options.map(([v, t]) => h("option", { value: v, text: t, selected: v === value })));
  const secret = (has, ph) => h("input", { type: "password", autocomplete: "new-password", placeholder: has ? "•••••• stored" : ph });
  const testBtn = (what, env) => {
    const out = h("span", { class: "muted" });
    return h("span", { class: "row" }, h("button", { class: "small", text: "Test", onclick: async () => {
      out.textContent = "testing…";
      const r = await api("POST", "/api/integrations/test", { what, env });
      fill(out, verdict(r.ok ? "passed" : "failed", r.ok ? "ok" : "failed"), " ", r.message);
    } }), out);
  };
  const a = d.automation;
  const au = { provider: pick(a.provider, [["github", "GitHub"], ["gitlab", "GitLab"], ["bitbucket", "Bitbucket"], ["azure", "Azure DevOps"], ["git", "Other git (push only)"]]),
    repo_url: inp(a.repo_url, "https://github.com/acme/e2e-tests.git", { style: "min-width:340px" }), api_url: inp(a.api_url, "only for self-hosted GitHub/GitLab"),
    username: inp(a.username, "Bitbucket / Azure DevOps user"), base_branch: inp(a.base_branch, "main"), folder: inp(a.folder, "tests/e2e"),
    branch_prefix: inp(a.branch_prefix, "qa-agent/"), author_name: inp(a.author_name, "commit author (empty: this machine's git identity)"),
    author_email: inp(a.author_email, "author email"), token: secret(a.has_token, "access token (repository write + pull requests)") };
  const m = d.mailbox;
  const mb = { type: pick(m.type, [["", "None"], ["mailpit", "Mailpit"], ["mailhog", "MailHog"], ["mailosaur", "Mailosaur"], ["imap", "IMAP inbox"]]),
    url: inp(m.url, "http://mailpit.qa.example.com:8025 or imap.example.com"), server_id: inp(m.server_id, "Mailosaur server id"),
    username: inp(m.username, "IMAP user"), port: inp(m.port, "993", { type: "number", style: "width:90px" }), secret: secret(m.has_secret, "password / API key") };
  const t = d.test_management;
  const tm = { type: pick(t.type, [["", "None"], ["xray", "Xray (Jira Cloud)"], ["zephyr", "Zephyr Scale"]]), project_key: inp(t.project_key, "Jira project key"),
    client_id: inp(t.client_id, "Xray API client id"), secret: secret(t.has_secret, "Xray client secret / Zephyr API token") };
  const locales = inp(d.locales.join(", "), "fr-FR, es-ES, de-DE", { style: "min-width:260px" });
  const sw = { review: inp(d.stories.review_statuses.join(", "), "Ready for Development, Refinement", { style: "min-width:300px" }),
    retest: h("input", { type: "checkbox", checked: d.stories.retest_bugs }), retestStatuses: inp(d.stories.retest_statuses.join(", "), "Ready for QA, Resolved") };
  const envRows = Object.entries(d.envs).map(([name, e]) => {
    const r = { type: pick(e.logs.type, [["", "None"], ["appinsights", "Application Insights"], ["seq", "Seq"], ["elastic", "Elasticsearch / OpenSearch"], ["loki", "Grafana Loki"]]),
      url: inp(e.logs.url, "base URL (Seq / Elastic / Loki)"), app_id: inp(e.logs.app_id, "App Insights application id"), index: inp(e.logs.index, "index pattern (Elastic)"),
      query: inp(e.logs.query, "extra filter (optional)"), key: secret(e.has_key, "API key"), load: h("input", { type: "checkbox", checked: e.allow_load }) };
    r.box = h("div", { class: "env-box" }, h("div", { class: "row" }, h("b", { text: name }), h("span", { class: "chip", text: e.mode }), testBtn("logs", name)),
      h("div", { class: "row" }, field("Server logs", r.type), field("URL", r.url), field("App id", r.app_id), field("Index", r.index)),
      h("div", { class: "row" }, field("Filter", r.query), field("Key", r.key)),
      h("label", { class: "row", style: "margin-top:6px" }, r.load, "Allow light load checks on this environment (a few simultaneous users)"));
    return [name, r];
  });
  const csv = (s) => s.split(",").map((x) => x.trim()).filter(Boolean);
  const save = () => act(() => api("PUT", "/api/integrations", {
    automation: Object.fromEntries(Object.entries(au).filter(([k]) => k !== "token").map(([k, el]) => [k, el.value.trim()])),
    mailbox: { type: mb.type.value, url: mb.url.value.trim(), server_id: mb.server_id.value.trim(), username: mb.username.value.trim(), port: Number(mb.port.value) || 993 },
    test_management: { type: tm.type.value, project_key: tm.project_key.value.trim(), client_id: tm.client_id.value.trim() },
    locales: csv(locales.value),
    stories: { review_statuses: csv(sw.review.value), retest_bugs: sw.retest.checked, retest_statuses: csv(sw.retestStatuses.value) },
    envs: Object.fromEntries(envRows.map(([n, r]) => [n, { allow_load: r.load.checked, logs: { type: r.type.value, url: r.url.value.trim(),
      app_id: r.app_id.value.trim(), index: r.index.value.trim(), query: r.query.value.trim() } }])),
    secrets: { automation: au.token.value, mailbox: mb.secret.value, tms: tm.secret.value,
      ...Object.fromEntries(envRows.map(([n, r]) => [`logs-${n}`, r.key.value])) },
  }), "Integrations saved").then(() => integrationsPage(view));
  fill(view, h("div", { class: "row spread" }, h("h1", { text: "Integrations" }), h("button", { class: "primary", text: "Save", onclick: save })),
    h("p", { class: "sub", text: "Where the team commits automated tests, reads emails, server logs and publishes results. Tokens and passwords go to the OS keyring. Everything that writes outside this machine waits for your approval." }),
    panel(h("div", { class: "row spread" }, h("h2", { text: "Automation repository (Playwright TypeScript)" }), testBtn("automation")),
      h("p", { class: "muted", text: `Approved tests are committed to a new branch with a pull/merge request. They live in a self-contained folder (package.json, config, page objects, specs); nothing else in the repository changes. Without a repository, tests stay in ${a.workspace}.` }),
      h("div", { class: "row" }, field("Provider", au.provider), field("Repository (https clone URL)", au.repo_url), field("Base branch", au.base_branch)),
      h("div", { class: "row" }, field("Folder", au.folder), field("Branch prefix", au.branch_prefix), field("User", au.username), field("Token", au.token)),
      h("details", {}, h("summary", { text: "More" }), h("div", { class: "row" }, field("API URL", au.api_url), field("Commit author", au.author_name), field("Author email", au.author_email)))),
    panel(h("div", { class: "row spread" }, h("h2", { text: "Test mailbox" }), testBtn("mailbox")),
      h("p", { class: "muted", text: "Where the application's emails arrive on test environments. When a story mentions an email, the designed case expects it and the Email checker reads it." }),
      h("div", { class: "row" }, field("Type", mb.type), field("URL / host", mb.url), field("Server id", mb.server_id), field("User", mb.username), field("Port", mb.port), field("Secret", mb.secret))),
    panel(h("h2", { text: "Test management" }),
      h("p", { class: "muted", text: "After each run with designed cases, a card offers to publish the cases and results. Xray uses the Jira connection to create Test issues." }),
      h("div", { class: "row" }, field("Tool", tm.type), field("Project key", tm.project_key), field("Client id", tm.client_id), field("Secret / token", tm.secret))),
    panel(h("h2", { text: "Story review and bug re-test" }),
      h("div", { class: "row" }, field("Review stories that reach these statuses (empty = off)", sw.review)),
      h("div", { class: "row", style: "margin-top:8px" }, h("label", { class: "row" }, sw.retest, "Re-test bugs the team filed when they reach"), sw.retestStatuses)),
    panel(h("h2", { text: "Languages" }), h("p", { class: "muted", text: "Locales the Languages check opens the key pages in." }), field("Locales", locales)),
    panel(h("h2", { text: "Per environment: server logs and load checks" }),
      h("p", { class: "muted", text: "When a test fails, the server's errors from those minutes are read (read-only) and added to the evidence and the bug draft." }),
      ...envRows.map(([, r]) => r.box)),
    d.automated.length ? panel(h("h2", { text: "Automated tests" }), h("table", {}, ...d.automated.map((x) => h("tr", {},
      h("td", { class: "mono", text: x.case_id }), h("td", { class: "mono", text: x.file }), h("td", {}, h("span", { class: "chip", text: x.status })),
      h("td", {}, x.pr_url ? h("a", { href: x.pr_url, target: "_blank", rel: "noopener", text: "pull request ↗" }) : null))))) : null,
    h("div", { class: "row" }, h("button", { class: "primary", text: "Save", onclick: save })));
}

// ── Insights: coverage ───────────────────────────────────────────────────────
const _insights2 = VIEWS.insights;
VIEWS.insights = async (view) => {
  await _insights2(view);
  const cov = await api("GET", "/api/coverage").catch(() => ({}));
  const envs = Object.keys(cov);
  view.append(panel(h("h2", { text: "Coverage" }),
    envs.length ? h("table", {}, h("tr", {}, ...["Environment", "API endpoints tested", "Pages tested", "Untested roles", "Biggest gaps", "As of"].map((x) => h("th", { text: x }))),
      ...envs.map((e) => { const c = cov[e]; return h("tr", {}, h("td", { text: e }), h("td", { text: `${c.api.tested}/${c.api.known}` }),
        h("td", { text: `${c.pages.tested}/${c.pages.known}` }), h("td", { text: c.roles.untested.join(", ") || "—" }),
        h("td", { class: "muted", text: c.top.slice(0, 4).map((x) => x.item).join(" · ") }), h("td", { class: "muted", text: time(c.at) })); }))
      : h("p", { class: "muted", text: "No coverage analysis yet: pick 'Coverage analysis' on a new run." })));
};

// ── Defect register (R4) ─────────────────────────────────────────────────────
// Every defect in one list, grouped by where it is in its life: draft, held,
// filed, moved to the dev board, retested/closed, discarded. The status select
// is the owner's own tracking — saving it never touches Jira.
async function defectsPage(view) {
  const data = await api("GET", "/api/defects");
  const stories = [...new Set(data.entries.map((e) => e.story).filter(Boolean))].sort();
  const storySel = h("select", {}, h("option", { value: "", text: "All stories" }),
    ...stories.map((s) => h("option", { value: s, text: s })));
  const listBox = h("div", {});
  const counts = data.counts || {};
  const tally = data.statuses.filter((s) => counts[s.key]).map((s) => `${counts[s.key]} ${s.label.split(" — ")[0].toLowerCase()}`).join(" · ");

  const sourceText = (e) => e.source === "external" ? "Filed outside the app, recorded here"
    : e.source === "filed" ? "Filed from the app" : `Draft card ${e.card_id}`;
  const row = (e) => {
    const sel = h("select", { "aria-label": "Lifecycle status" },
      ...data.statuses.map((s) => h("option", { value: s.key, text: s.label, selected: s.key === e.status })));
    sel.addEventListener("change", () => act(
      () => api("POST", `/api/defects/${encodeURIComponent(e.id)}/status`, { status: sel.value }),
      "Status saved").then(() => defectsPage(view)));
    return h("div", { style: "padding:10px 0;border-top:1px solid var(--line)" },
      h("div", { class: "row", style: "gap:8px;flex-wrap:wrap" },
        e.story ? h("b", { text: e.story }) : h("span", { class: "muted", text: "No story" }),
        e.severity ? h("span", { class: "chip", text: e.severity }) : null,
        h("span", { text: e.title })),
      h("div", { class: "row", style: "gap:10px;margin-top:4px;flex-wrap:wrap" },
        h("span", { class: "muted", text: sourceText(e) }),
        e.created_at ? h("span", { class: "muted", text: time(e.created_at) }) : null,
        e.jira_key ? h("a", { href: e.jira_url || "#", target: "_blank", rel: "noopener", text: e.jira_key }) : null,
        e.task_id ? h("a", { href: `#/runs/${e.task_id}`, text: `Run ${e.task_id}` }) : null,
        e.card_id ? h("a", { href: "#/approvals", text: `Card ${e.card_id}` }) : null,
        h("span", { style: "margin-left:auto" }, sel)),
      e.duplicate_of ? h("div", { class: "muted", style: "margin-top:4px",
        text: `Raised from the same check as ${e.duplicate_of} — a likely duplicate of it. Kept here so nothing is silently dropped.` }) : null,
      e.note ? h("div", { class: "muted", style: "margin-top:4px", text: e.note }) : null,
      e.updated_at && e.updated_at !== e.created_at
        ? h("div", { class: "muted", style: "margin-top:2px", text: `Status last changed ${time(e.updated_at)}` }) : null);
  };

  const render = () => {
    const pick = storySel.value;
    const shown = data.entries.filter((e) => !pick || e.story === pick);
    fill(listBox, ...(shown.length
      ? data.statuses.map((s) => {
          const rows = shown.filter((e) => e.status === s.key);
          return rows.length ? panel(h("h2", { text: `${s.label} (${rows.length})` }), ...rows.map(row)) : null;
        })
      : [panel(h("div", { class: "empty", text: "No defects recorded yet." }))]));
  };
  storySel.addEventListener("change", render);

  // Record a defect filed outside the app (by hand, or on another board).
  const ext = { id: h("input", { placeholder: "Jira key or your own reference, e.g. ABC-123" }),
    title: h("input", { placeholder: "What is wrong, in one line" }),
    story: h("input", { placeholder: "Story key (optional)" }),
    severity: h("input", { placeholder: "Severity (optional)" }),
    url: h("input", { placeholder: "Jira link (optional)" }) };
  const extForm = h("details", {}, h("summary", { text: "Record a defect filed outside the app" }),
    h("div", { class: "row", style: "gap:6px;flex-wrap:wrap;margin-top:8px" }, ext.id, ext.title, ext.story, ext.severity, ext.url,
      h("button", { text: "Record", onclick: () => {
        const id = ext.id.value.trim();
        act(() => api("POST", "/api/defects/external", { id, title: ext.title.value, story: ext.story.value.trim(),
          severity: ext.severity.value.trim(), jira_url: ext.url.value.trim(),
          jira_key: /^[A-Z][A-Z0-9]+-\d+$/.test(id) ? id : "" }), "Defect recorded").then(() => defectsPage(view));
      } })));

  fill(view,
    h("h1", { text: "Defects" }),
    h("p", { class: "sub", text: "Every defect in one place: the drafts waiting for you, the ones you parked, and the defects filed in Jira, by the app or by hand. Changing a status here is your own tracking — it never touches Jira." }),
    panel(h("div", { class: "row spread" },
      h("div", {}, h("span", { class: "stat", text: data.total }), h("span", { class: "muted", text: ` defect(s) in the register${tally ? ` — ${tally}` : ""}` })),
      h("label", { class: "row" }, h("span", { class: "muted", text: "Story:" }), storySel)),
      extForm),
    listBox);
  render();
}

// ── How this works (R6): the run's journey and the words the app uses ────────
// The seven stages are the same ones the run page draws (oapw.team.flow); the
// glossary defines every term the other pages assume.
const HOW_STAGES = [
  ["Readiness", "The story is checked — is it clear and testable, is the environment up, is the test data there — before any cases are designed."],
  ["Test design", "Test cases are designed from the story and the knowledge base, each with its expected results and the data it needs."],
  ["Your approval", "Nothing runs until you approve the design. The approval card waits here and on the Approvals page."],
  ["Execution", "The approved cases run — in the browser or against the API — with a screenshot at every step."],
  ["Evidence review", "A second pair of eyes double-checks every result against its evidence before it counts."],
  ["Verdict", "The run's outcome — Pass, Fail, Partial or Unverified — from the checked results."],
  ["Defect drafts", "Failures become bug drafts for your decision. Nothing is filed to Jira without your say-so."],
];
const HOW_WORDS = [
  ["Run", "One testing job for one story (or one suite), from readiness to verdict. Runs have numbers like T19; the story always leads."],
  ["Test case", "One thing to check, written from the story: the steps, the expected result, and the data it needs."],
  ["Criterion", "One thing a case checks, with its own evidence and its own verdict — a case passes only when its criteria do."],
  ["Verdict", "The result of one case or one criterion: passed, failed or unverified."],
  ["Outcome", "The result of a whole run, rolled up from its verdicts: Pass, Fail, Partial, Unverified, In progress or Not recorded. It is the testing result; the run's “execution” status only says how the machinery ended."],
  ["Approval card", "A question the team cannot answer itself — a design to approve, a bug draft to file or hold, a knowledge note to accept. Cards wait on the Approvals page; the badge counts the live ones."],
  ["Knowledge base", "Everything synced from Jira, Confluence and the code, plus what the team learned with your approval. Cases and Ask answers are grounded in it."],
  ["Defect register", "Every defect in one list — drafts, held drafts, and the bugs filed in Jira — with where each one stands."],
  ["Evidence", "The screenshots, recordings and request logs behind a result, kept with the run in step order."],
  ["Regression suite", "The saved cases re-run to check that what worked still works."],
  ["Environment", "Where testing happens — QA, RC and so on. Production is never tested."],
];

async function howPage(view) {
  fill(view,
    h("h1", { text: "How this works" }),
    h("p", { class: "sub", text: "What happens to a story in this app, stage by stage, and what the words on the other pages mean." }),
    panel(h("h2", { text: "A run, stage by stage" }),
      h("p", { class: "muted", style: "margin-top:0", text: "Every run page draws this same journey at the top, filled in from that run's own records." }),
      h("div", { class: "flow" }, ...HOW_STAGES.flatMap(([title, text], n) => n
        ? [h("div", { class: "farrow", text: "→" }),
           h("div", { class: "fstage" }, h("b", { text: `${n + 1} · ${title}` }),
             h("div", { class: "muted", style: "font-size:12px;margin-top:4px", text }))]
        : [h("div", { class: "fstage" }, h("b", { text: `${n + 1} · ${title}` }),
             h("div", { class: "muted", style: "font-size:12px;margin-top:4px", text }))]))),
    panel(h("h2", { text: "Words used in this app" }),
      h("table", {}, ...HOW_WORDS.map(([term, text]) => h("tr", {},
        h("td", { style: "white-space:nowrap" }, h("b", { text: term })),
        h("td", { class: "muted", text }))))),
    panel(h("h2", { text: "How runs happen today" }),
      h("p", { text: "Most runs today are driven by Muse working with this app: the records, evidence, verdicts and reports all land here, and this app is where you approve designs, answer cards and read outcomes." }),
      h("p", { class: "muted", text: "A few pages only fill when runs are executed inside the app itself — Schedules and Compare environments sit under “More tools” in the menu while they are empty. Answers on the Ask page are prepared by the Muse checker every few minutes, and the Database page reads the test databases read-only, for finding test data." })));
}

Object.assign(VIEWS, { release: releasePage, compare: (v) => comparePage(v), record: recordPage, testdata: testdataPage,
  integrations: integrationsPage, defects: defectsPage, how: howPage });
route();
