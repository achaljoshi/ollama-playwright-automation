/* QA Agent Team — Users & roles: roles and their access, test users per role and environment, sign-in checks.
   Uses the helpers from app.js. Text only, never HTML. */
"use strict";

const slug = (s) => s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");

function roleEditor(role, onRemove) {
  const name = h("input", { value: role.name || "", placeholder: "admin", "aria-label": "Role name" });
  const desc = h("input", { value: role.description || "", placeholder: "What this role does, e.g. 'company administrator: manages workers and projects'", style: "flex:3" });
  const landing = h("input", { value: role.landing_path || "", placeholder: "/dashboard" });
  const can = listEditor(role.can_access || [], "/reports  or a menu label like Reports");
  const cannot = listEditor(role.cannot_access || [], "/admin/users  or a menu label like Settings");
  const box = h("div", { class: "env-box" },
    h("div", { class: "row" }, field("Role", name), field("Description", desc), field("Lands on after sign-in (optional)", landing),
      h("button", { class: "small danger", text: "Remove", onclick: () => { box.remove(); onRemove && onRemove(); } })),
    h("div", { class: "grid g2", style: "margin-top:8px" },
      h("div", {}, h("h3", { text: "Can access" }), h("p", { class: "muted", style: "font-size:12px;margin:0 0 6px", text: "Paths that must open, or menu labels that must be visible." }), can),
      h("div", {}, h("h3", { text: "Cannot access" }), h("p", { class: "muted", style: "font-size:12px;margin:0 0 6px", text: "Paths that must be refused, or menu labels that must be hidden." }), cannot)));
  box.read = () => ({ name: name.value.trim(), description: desc.value.trim(), landing_path: landing.value.trim(),
    can_access: can.read(), cannot_access: cannot.read() });
  box.nameInput = name;
  return box;
}

async function usersPage(view) {
  const p = await api("GET", "/api/project");
  const envs = Object.entries(p.environments).filter(([, e]) => !e.is_production).map(([n]) => n);
  const rolesBox = h("div", {});
  const roles = p.roles.length ? p.roles : p.role_names.map((n) => ({ name: n }));
  roles.forEach((r) => rolesBox.append(roleEditor(r)));
  const roleNames = () => [...rolesBox.children].map((b) => b.read().name).filter(Boolean);

  // Matrix: one test user per (role, environment). Existing users keep their names.
  const byKey = {};
  for (const u of p.personas) byKey[`${(u.role || "").toLowerCase()}|${u.env}`] = u;
  const cells = {};
  const matrix = h("div", {});
  const resultBox = (u) => h("div", { class: "muted", style: "font-size:12px" }, u && u.has_secret ? verdict("passed", "password stored") : verdict("none", "no password"));
  const renderMatrix = () => {
    const names = roleNames();
    if (!names.length) { fill(matrix, h("p", { class: "muted", text: "Add a role first." })); return; }
    const head = h("tr", {}, h("th", { text: "Role" }), ...envs.map((e) => h("th", { text: e })));
    const rows = names.map((role) => h("tr", {}, h("td", {}, h("b", { text: role })), ...envs.map((env) => {
      const key = `${role.toLowerCase()}|${env}`;
      const existing = byKey[key];
      const prev = cells[key];
      const user = h("input", { value: prev ? prev.user.value : (existing ? existing.username : ""), placeholder: "username / email", "aria-label": `${role} username on ${env}` });
      const pwd = h("input", { type: "password", autocomplete: "new-password", value: prev ? prev.pwd.value : "",
        placeholder: existing && existing.has_secret ? "•••••• stored" : "password", "aria-label": `${role} password on ${env}` });
      const tenant = h("input", { value: prev ? prev.tenant.value : (existing ? existing.tenant || "" : ""), placeholder: "tenant / company (optional)",
        "aria-label": `${role} tenant on ${env}` });
      const out = resultBox(existing);
      const verify = h("button", { class: "small", text: "Verify sign-in", onclick: async () => {
        const name = existing ? existing.name : `${env}-${slug(role)}`;
        if (!existing || pwd.value) { toast("Save first, then verify", true); return; }
        fill(out, h("span", { text: "signing in…" }));
        try {
          const r = await api("POST", "/api/personas/verify", { name });
          fill(out, verdict(r.ok ? "passed" : "failed", r.ok ? "signed in" : "failed"), " ", r.message, " ",
            r.screenshot ? h("img", { src: r.screenshot, alt: `Screen after signing in as ${role} on ${env}`, style: "height:60px;vertical-align:middle;border-radius:4px;cursor:zoom-in",
              onclick: () => lightbox(r.screenshot) }) : null);
        } catch (e) { fill(out, verdict("failed", "error"), " ", e.message); }
      } });
      cells[key] = { role, env, user, pwd, tenant, existing };
      return h("td", {}, h("div", { style: "display:flex;flex-direction:column;gap:4px;min-width:190px" }, user, pwd, tenant, h("div", { class: "row" }, verify), out));
    })));
    fill(matrix, envs.length ? h("table", {}, h("thead", {}, head), h("tbody", {}, ...rows))
      : h("p", { class: "muted" }, "No test environments yet: add them in ", h("a", { href: "#/setup", text: "Setup" }), "."));
  };
  renderMatrix();

  const save = async () => {
    const rolesOut = [...rolesBox.children].map((b) => b.read()).filter((r) => r.name);
    const keep = p.personas.filter((u) => !rolesOut.some((r) => r.name.toLowerCase() === (u.role || "").toLowerCase()) && u.role === "");
    const personas = [...keep];
    for (const c of Object.values(cells)) {
      if (!rolesOut.some((r) => r.name === c.role)) continue;
      const username = c.user.value.trim();
      if (!username && !c.existing) continue;
      const base = c.existing || { name: `${c.env}-${slug(c.role)}`, env: c.env, login_service: "", notes: "" };
      personas.push({ name: base.name, env: c.env, role: c.role, username, login_service: base.login_service || "",
        enabled: username !== "", notes: base.notes || "", tenant: c.tenant.value.trim() });
    }
    await act(() => api("PUT", "/api/project", { roles: rolesOut, personas }), "Users and roles saved");
    for (const c of Object.values(cells)) {
      if (!c.pwd.value) continue;
      const name = c.existing ? c.existing.name : `${c.env}-${slug(c.role)}`;
      await act(() => api("POST", "/api/project/persona-secret", { name, env: c.env, password: c.pwd.value }));
    }
    toast("Passwords stored in the OS keyring");
    await loadState(); usersPage(view);
  };

  const discoverEnv = h("select", {}, ...envs.map((e) => h("option", { value: e, text: e })));
  fill(view,
    h("div", { class: "row spread" }, h("h1", { text: "Users & roles" }), h("button", { class: "primary", text: "Save users and roles", onclick: save })),
    h("p", { class: "sub", text: "Who the agents sign in as, in each environment, and what each role should be able to reach. The UI often changes by role: the agents test every role separately and check that each one sees only what it should." }),
    panel(h("div", { class: "row spread" }, h("h2", { text: "Roles" }),
      h("button", { class: "small", text: "+ Role", onclick: () => { const ed = roleEditor({ name: "" }, renderMatrix); rolesBox.append(ed); ed.nameInput.addEventListener("change", renderMatrix); ed.nameInput.focus(); } })),
      h("p", { class: "muted", text: "Leave the access lists empty and use 'Discover' below: the team signs in as each role, learns its menu and pages, and proposes the lists for your approval." }),
      rolesBox),
    panel(h("h2", { text: "Test users (one per role and environment)" }),
      h("p", { class: "muted", text: "Passwords go to the OS keyring, never into project files. Save, then 'Verify sign-in' to see exactly what the agents will see. An empty username disables that user. Tenant: the company or account the user belongs to; the cross-user data check treats any record shared across tenants as a failure." }),
      matrix),
    panel(h("h2", { text: "Discover what each role sees" }),
      h("p", { class: "muted", text: "Signs in as every role on the chosen environment, records its menu and the pages it can open, then tries the pages only other roles were shown. A page hidden from a role but still reachable fails the check. You approve the learned access lists before they are saved." }),
      h("div", { class: "row" }, field("Environment", discoverEnv),
        h("button", { text: "Discover roles", disabled: !envs.length, onclick: () => act(() => api("POST", "/api/roles/discover", { env: discoverEnv.value, show_browser: S.showBrowser }), "Discovery started")
          .then((r) => { location.hash = `#/runs/${r.task.id}`; }) }))),
    h("div", { class: "row" }, h("button", { class: "primary", text: "Save users and roles", onclick: save })));
  rolesBox.querySelectorAll("input[aria-label='Role name']").forEach((i) => i.addEventListener("change", renderMatrix));
}

Object.assign(VIEWS, { users: usersPage });

// ── Model provider: one for the whole team ─────────────────────────────────
const CLAUDE_MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"];
const usd = (n) => "$" + Number(n || 0).toFixed(2);

function providerPanel(s, reload, watch) {
  const P = s.providers;
  if (!P) return [];
  const current = P.current;
  const pick = h("select", { "aria-label": "Model provider" },
    ...P.providers.map((p) => h("option", { value: p.name, text: p.label, selected: p.name === current })));
  const box = h("div", {});
  const draw = () => {
    const p = P.providers.find((x) => x.name === pick.value);
    const inputs = {};
    const fields = p.fields.map((f) => {
      inputs[f.key] = h("input", { value: p.settings[f.key] || "", placeholder: f.hint || "", "aria-label": f.label });
      return field(f.label, inputs[f.key]);
    });
    const listId = `models-${p.name}`;
    const models = {};
    const tierLabel = { strong: "Strong (designs tests, judges evidence, reviews)", fast: "Fast (browser steps, drafts)", code: "Code (Playwright TypeScript)" };
    const modelFields = p.local ? [] : ["strong", "fast", "code"].map((tier) => {
      models[tier] = h("input", { value: p.settings.models[tier] || "", list: listId, "aria-label": `${tier} model`, style: "min-width:220px" });
      return field(tierLabel[tier], models[tier]);
    });
    const secret = p.secret ? h("input", { type: "password", autocomplete: "off", "aria-label": p.secret,
      placeholder: p.has_secret ? "saved in the keyring; paste a new one to replace it" : "not saved yet" }) : null;
    const saveAll = async () => {
      const settings = Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value]));
      if (!p.local) settings.models = Object.fromEntries(Object.entries(models).map(([t, el]) => [t, el.value]));
      await act(() => api("POST", "/api/system/provider", { provider: pick.value, name: p.name, settings }));
      if (secret && secret.value.trim()) await act(() => api("POST", "/api/system/secret", { name: p.name, value: secret.value }));
      toast(`${p.label} is now used by every agent`);
      reload();
    };
    const test = h("button", { text: "Test connection", onclick: async (e) => {
      e.target.disabled = true; e.target.textContent = "Testing…";
      try { const r = await api("POST", "/api/system/provider/test", { name: p.name }); toast(r.message, !r.ok); }
      catch (err) { toast(err.message, true); }
      e.target.disabled = false; e.target.textContent = "Test connection"; } });
    fill(box,
      p.local ? h("p", { class: "muted", text: "Models run in Ollama on this machine, one at a time. Choose them in 'Which model does what' below." })
        : h("p", { class: "muted", text: p.models_hint + " Every agent uses this provider; the strong model does the thinking, the fast one the many small browser steps." }),
      fields.length ? h("div", { class: "row" }, ...fields) : null,
      modelFields.length ? h("div", { class: "row" }, ...modelFields) : null,
      p.name === "anthropic" || p.name === "foundry" ? h("datalist", { id: listId }, ...CLAUDE_MODELS.map((m) => h("option", { value: m })))
        : p.name === "bedrock" ? h("datalist", { id: listId }, ...CLAUDE_MODELS.map((m) => h("option", { value: "anthropic." + m }))) : null,
      secret ? field(p.secret + (p.has_secret ? " ✓ saved" : ""), secret) : null,
      p.name === "anthropic" && !p.has_secret ? h("p", { class: "muted", style: "font-size:12px",
        text: "No key saved: the Claude SDK also uses ANTHROPIC_API_KEY or a Claude Console sign-in (ant auth login) on this machine." }) : null,
      p.name === "bedrock" ? h("p", { class: "muted", style: "font-size:12px", text: "Uses your AWS credentials (the profile above, or the default ones). Nothing is stored here." }) : null,
      h("div", { class: "row", style: "margin-top:8px" },
        h("button", { class: "primary", text: p.name === current ? "Save" : `Use ${p.label}`, onclick: saveAll }), p.local ? null : test));
  };
  pick.addEventListener("change", draw);
  draw();

  // Knowledge base embeddings (Voyage AI) and the rebuild.
  const K = s.knowledge || {};
  const vkey = h("input", { type: "password", autocomplete: "off", "aria-label": "Voyage AI key",
    placeholder: K.voyage_key ? "saved in the keyring; paste a new one to replace it" : "not saved yet" });
  const kb = panel(h("h2", { text: "Knowledge base search (embeddings)" }),
    h("p", { class: "muted", text: K.backend === "voyage"
      ? `Voyage AI: ${K.models.code} for code (${K.code} pieces), ${K.models.text} for Jira, Confluence and documents (${K.text} pieces).`
      : `Ollama nomic-embed-text on this machine (${K.legacy} pieces). Rebuild with Voyage AI for better search and no local model.` }),
    h("div", { class: "row" }, field("Voyage AI key" + (K.voyage_key ? " ✓ saved" : ""), vkey),
      h("button", { text: "Save key", onclick: () => act(() => api("POST", "/api/system/secret", { name: "voyage", value: vkey.value })).then((r) => { toast(r.message); reload(); }) }),
      h("button", { text: "Test", disabled: !K.voyage_key, onclick: () => api("POST", "/api/system/voyage/test").then((r) => toast(r.message, !r.ok)) })),
    h("div", { class: "row", style: "margin-top:8px" },
      h("button", { class: K.backend === "voyage" ? "" : "primary", disabled: !K.voyage_key,
        text: K.backend === "voyage" ? "Rebuild again" : "Rebuild the knowledge base with Voyage AI",
        onclick: () => { if (confirm("Re-embed Jira, Confluence and documents with Voyage AI, then index all code repositories again. This runs in the background and can take a while. Continue?"))
          act(() => api("POST", "/api/kb/rebuild"), "Rebuild started").then(watch); } }),
      K.backend === "voyage" && K.legacy ? h("button", { class: "small", text: `Delete the old knowledge base (${K.legacy} pieces)`,
        onclick: () => { if (confirm("Delete the old Ollama knowledge base for good? Searches already use the Voyage one; this only frees disk space and cannot be undone."))
          act(() => api("POST", "/api/kb/legacy/delete")).then((r) => { toast(r.message, !r.ok); reload(); }); } }) : null),
    h("p", { class: "muted", style: "font-size:12px", text: "Jira, Confluence and documents are re-embedded from the text already stored (nothing is fetched again); code is synced again in full. The old knowledge base stays until you delete it." }));

  // Cost and budgets.
  const U = s.usage || { month: {}, budgets: {} };
  const runB = h("input", { type: "number", min: 0.5, step: 0.5, value: U.budgets.run, style: "width:90px", "aria-label": "Budget per run" });
  const monthB = h("input", { type: "number", min: 1, step: 1, value: U.budgets.month, style: "width:90px", "aria-label": "Budget per month" });
  const maxCases = h("input", { type: "number", min: 0, max: 50, value: (s.settings && s.settings.max_cases) || 0, style: "width:70px", "aria-label": "Test cases per story" });
  const m = U.month || {};
  const top = Object.entries(m.by_agent || {}).slice(0, 5).map(([a, v]) => `${a} ${usd(v)}`).join(" · ");
  const cost = panel(h("h2", { text: "Cost and limits" }),
    h("div", { class: "grid g4" },
      h("div", {}, h("div", { class: "stat-label", text: "This month" }), h("div", { class: "stat", text: usd(m.usd) }), h("div", { class: "muted", text: `${m.calls || 0} model calls` })),
      h("div", {}, h("div", { class: "stat-label", text: "Tokens in / out" }), h("div", { class: "stat", style: "font-size:18px", text: `${((m.input || 0) + (m.cache_read || 0) + (m.cache_write || 0)).toLocaleString()} / ${(m.output || 0).toLocaleString()}` })),
      h("div", { style: "grid-column: span 2" }, h("div", { class: "stat-label", text: "Most spent by" }), h("div", { class: "muted", text: top || "nothing yet" }),
        (m.unpriced || []).length ? h("div", { class: "muted", style: "font-size:12px", text: `No price known for ${m.unpriced.join(", ")}: their cost shows as $0.` }) : null)),
    h("div", { class: "row", style: "margin-top:10px" }, field("Budget per run ($)", runB), field("Budget per month ($)", monthB),
      field(`Test cases per story (0 = default: ${s.max_cases})`, maxCases),
      h("button", { text: "Save", onclick: () => act(() => api("POST", "/api/system/settings", { run_budget_usd: Number(runB.value), month_budget_usd: Number(monthB.value), max_cases: Number(maxCases.value) }), "Saved").then(reload) })),
    h("p", { class: "muted", style: "font-size:12px", text: "When a run or the month reaches its budget, no further model calls are made and the waiting work is blocked with the reason, until you raise the budget." }));

  return [panel(h("div", { class: "row spread" }, h("h2", { text: "Model provider" }), field("Every agent uses", pick)), box), kb, current === "ollama" ? null : cost];
}

// ── Model router: which model does what ────────────────────────────────────
function routerPanel(s, reload) {
  const r = s.router;
  if (!r) return null;
  const installed = new Set(s.models.filter((m) => m.installed).map((m) => m.name));
  const names = [...new Set([...installed, ...Object.values(r.models), ...Object.values(r.recommended)])]
    .filter((n) => !n.startsWith("nomic-embed")).sort();
  const TIER_TEXT = { strong: "Strong: thinks (plans, designs tests, judges evidence)", fast: "Fast: acts (steps through pages, drafts)",
    code: "Code: writes Playwright TypeScript" };
  const pickers = {};
  const tierRow = (tier) => {
    pickers[tier] = h("select", { "aria-label": `${tier} model` }, ...names.map((n) => h("option", { value: n, selected: r.models[tier] === n,
      text: n + (installed.has(n) ? "" : " (not downloaded)") + (r.recommended[tier] === n ? " · recommended" : "") })));
    return field(TIER_TEXT[tier], pickers[tier]);
  };
  const intentPick = {};
  const rows = r.intents.map((i) => {
    intentPick[i.name] = h("select", { "aria-label": `tier for ${i.name}` },
      ...["strong", "fast", "code"].map((t) => h("option", { value: t, text: t + (t === i.default_tier ? " (default)" : ""), selected: i.tier === t })));
    return h("tr", {}, h("td", {}, h("b", { text: i.name })), h("td", { class: "muted", text: i.label }), h("td", {}, intentPick[i.name]),
      h("td", { class: "mono", text: i.model }));
  });
  const saver = h("input", { type: "checkbox", checked: r.memory_saver });
  const save = () => act(() => api("POST", "/api/system/settings", {
    models: Object.fromEntries(Object.entries(pickers).map(([t, el]) => [t, el.value])),
    intent_tiers: Object.fromEntries(Object.entries(intentPick).map(([n, el]) => [n, el.value])),
    memory_saver: saver.checked }), "Model routing saved").then(reload);
  const loaded = (s.loaded || []).filter((n) => !n.startsWith("nomic-embed"));
  return panel(
    h("div", { class: "row spread" }, h("h2", { text: "Which model does what" }),
      h("span", { class: "muted", text: `This machine: ${r.memory_gb} GB memory` })),
    h("p", { class: "muted", text: "Every model call says what it is for, and the router picks the model: the strong model where quality decides the result (test design, judging evidence, reviews), the fast one for the many small steps of driving a browser. A model that is not downloaded falls back to the next tier." }),
    h("div", { class: "row" }, tierRow("strong"), tierRow("fast"), tierRow("code")),
    h("table", { style: "margin-top:10px" }, h("tr", {}, ...["Intent", "Used for", "Tier", "Model"].map((t) => h("th", { text: t }))), ...rows),
    h("label", { class: "row", style: "margin-top:10px" }, saver,
      "Memory saver: one model in memory at a time, unloaded when idle and when the queue is empty (keeps the machine usable)"),
    h("div", { class: "row", style: "margin-top:8px" },
      h("button", { class: "primary", text: "Save model routing", onclick: save }),
      h("span", { class: "muted", text: loaded.length ? `In memory now: ${loaded.join(", ")}` : "No model in memory" }),
      loaded.length ? h("button", { class: "small", text: "Free memory now", onclick: () =>
        act(() => api("POST", "/api/system/models/unload"), "Models unloaded").then(reload) }) : null));
}

// ── System: everything that used to need a terminal ─────────────────────────
async function systemPage(view) {
  const s = await api("GET", "/api/system");
  const o = s.ollama;
  const logBox = h("div", {});
  const reload = () => { loadState(); systemPage(view); };
  const watch = (job) => jobLog(job.id, logBox, reload);
  const auto = h("input", { type: "checkbox", checked: s.settings.ollama_autostart, onchange: (e) =>
    act(() => api("POST", "/api/system/settings", { ollama_autostart: e.target.checked }), e.target.checked ? "Ollama will start with QA Agent Team" : "Auto-start off") });
  const login = h("input", { type: "checkbox", checked: s.login_item, disabled: !s.macos, onchange: (e) =>
    act(() => api("POST", "/api/system/login-item", { on: e.target.checked })).then((r) => { toast(r.message, !r.ok); reload(); }) });
  const ollamaBtn = (action, label, primary) => h("button", { class: primary ? "primary" : "", text: label, onclick: async (e) => {
    e.target.disabled = true; e.target.textContent = action === "start" ? "Starting…" : "Stopping…";
    try { const r = await api("POST", "/api/system/ollama", { action }); toast(r.message, !r.ok); } catch (err) { toast(err.message, true); }
    reload(); } });
  fill(view,
    h("h1", { text: "System" }),
    h("p", { class: "sub", text: "Everything QA Agent Team needs to run, managed from here. Nothing has to be typed in a terminal." }),
    h("div", { class: "grid g4" },
      panel(h("div", { class: "stat-label", text: "QA Agent Team" }), h("div", {}, verdict("passed", "running")), h("div", { class: "muted mono", style: "margin-top:6px;word-break:break-all", text: s.server.url })),
      o.needed ? panel(h("div", { class: "stat-label", text: "Ollama (local model)" }), h("div", {}, o.up ? verdict("passed", "running") : verdict("failed", o.installed ? "stopped" : "not installed")),
        h("div", { class: "muted", style: "margin-top:6px;font-size:12px", text: o.up ? (o.started_here ? "started by QA Agent Team" : "started outside the app") : "" }))
        : panel(h("div", { class: "stat-label", text: "Model provider" }), h("div", { style: "font-weight:600", text: (s.providers.providers.find((p) => p.name === s.providers.current) || {}).label || s.providers.current }),
          h("div", { class: "muted", style: "margin-top:6px;font-size:12px", text: "Ollama is not used" })),
      o.needed ? panel(h("div", { class: "stat-label", text: "Models" }), h("div", { class: "stat", text: `${s.models.filter((m) => m.installed).length}/${s.models.length}` }), h("div", { class: "muted", text: "installed" }))
        : panel(h("div", { class: "stat-label", text: "This month" }), h("div", { class: "stat", text: usd(s.usage.month.usd) }), h("div", { class: "muted", text: `${s.usage.month.calls} model calls` })),
      panel(h("div", { class: "stat-label", text: "Scheduler" }), h("div", {}, s.scheduler ? verdict("passed", "running") : verdict("unverified", "off")), h("div", { class: "muted", style: "margin-top:6px;font-size:12px", text: "schedules + story watcher" }))),
    logBox,
    ...providerPanel(s, reload, watch),
    !o.needed ? null : panel(h("h2", { text: "Ollama" }),
      h("p", { class: "muted", text: o.installed ? "Runs the AI models on this machine, one model in memory at a time." : "Ollama is not installed yet. Download it from ollama.com, install it like any app, then press Start." }),
      h("div", { class: "row" },
        o.up ? null : ollamaBtn("start", "Start Ollama", true),
        o.up && o.started_here ? ollamaBtn("stop", "Stop Ollama") : null,
        !o.installed ? h("a", { href: "https://ollama.com/download", target: "_blank", rel: "noopener" }, h("button", { text: "Get Ollama ↗" })) : null,
        h("label", { class: "row", style: "margin-left:auto" }, auto, "Start Ollama automatically with QA Agent Team"))),
    !o.needed ? null : panel(h("h2", { text: "Models" }),
      o.up ? null : h("p", { class: "muted", text: "Start Ollama to download models." }),
      h("table", {}, h("tr", {}, ...["Model", "Used for", "Status", ""].map((t) => h("th", { text: t }))),
        ...s.models.map((m) => h("tr", {}, h("td", { class: "mono", text: m.name }), h("td", { class: "muted", text: m.role }),
          h("td", {}, m.installed ? verdict("passed", `installed · ${m.size_gb} GB`) : verdict(m.required === "yes" ? "failed" : "unverified", m.required === "yes" ? "missing" : "not installed (optional)")),
          h("td", {}, m.installed ? null : h("button", { class: "small" + (m.required === "yes" ? " primary" : ""), text: "Download", disabled: !o.up,
            onclick: () => act(() => api("POST", "/api/system/models/pull", { name: m.name }), `Downloading ${m.name}`).then(watch) })))))),
    s.providers && s.providers.current === "ollama" ? routerPanel(s, reload) : null,
    panel(h("h2", { text: "Replays of test runs" }),
      h("p", { class: "muted", text: "Every browser test records a Playwright trace (a step-by-step replay with the page, network and console) and a video. Keeping them only for tests that did not pass saves disk space." }),
      h("div", { class: "row" }, ...[["trace", "Trace"], ["video", "Video"]].map(([key, label]) => field(label,
        h("select", { onchange: (e) => act(() => api("POST", "/api/system/settings", { [key]: e.target.value }), `${label}: saved`) },
          ...[["on_failure", "Keep when a test did not pass"], ["always", "Always keep"], ["off", "Do not record"]].map(([v, t]) =>
            h("option", { value: v, text: t, selected: (s.settings[key] || "on_failure") === v }))))))),
    panel(h("h2", { text: "Browsers" }),
      h("p", { class: "muted", text: "Chromium is installed with QA Agent Team. Firefox and WebKit (Safari's engine) are needed only for cross-browser runs." }),
      h("button", { text: "Install Firefox and WebKit", onclick: () => act(() => api("POST", "/api/system/browsers", { engines: ["firefox", "webkit"] }), "Installing browsers").then(watch) })),
    panel(h("h2", { text: "Open it without a terminal" }),
      s.macos ? h("div", {},
        h("p", { class: "muted", text: "Add an app icon that starts QA Agent Team (if it is not running) and opens this page. Find it in Spotlight, Launchpad or drag it to the Dock." }),
        h("div", { class: "row" },
          h("button", { class: "primary", text: s.app_bundle ? "Re-create the app icon" : "Add QA Agent Team to Applications", onclick: () =>
            act(() => api("POST", "/api/system/app")).then((r) => { toast(r.message, !r.ok); reload(); }) }),
          s.app_bundle ? h("span", { class: "muted mono", text: s.app_bundle }) : null),
        h("label", { class: "row", style: "margin-top:12px" }, login, "Start QA Agent Team when I log in (keeps schedules and the story watcher running)"),
        h("p", { class: "muted", style: "font-size:12px", text: "Takes effect from your next login, so it never starts a second copy next to this one." }))
      : h("p", { class: "muted", text: "The app icon and start-at-login are available on macOS. On other systems, start QA Agent Team from your desktop's startup settings." })));
  const running = (s.jobs || [])[0];
  if (running) watch(running);
}

Object.assign(VIEWS, { system: systemPage });
