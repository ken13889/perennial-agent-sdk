// <perennial-admin base="" token="..." tab="..."> : accounts, vendors and keys, usage and
// costs, prices, budgets and notifications, over perennial_agent.admin_http. No
// dependencies. Text from the API is only ever set as textContent.
//
// Fires `perennial-updated` with {tab, notifications} after each refresh. Forms are built
// once per tab; a refresh only replaces the lists, so it never clears what is being typed.
const STYLE = `
:host { display: block; font: 14px/1.4 system-ui, sans-serif; color: var(--pa-text, inherit); }
nav button { border: 0; border-bottom: 2px solid transparent; background: none; color: inherit;
             padding: 6px 12px; cursor: pointer; font: inherit; }
nav button[aria-current] { border-color: var(--pa-bar, #3b82f6); font-weight: 600; }
table { width: 100%; border-collapse: collapse; margin: 8px 0; }
th, td { text-align: left; vertical-align: top; padding: 8px; border-bottom: 1px solid #8884; }
td.number, th.number { text-align: right; font-variant-numeric: tabular-nums; }
small { display: block; opacity: .7; }
.bar { width: 160px; height: 6px; border-radius: 3px; background: #8883; overflow: hidden; }
.bar i { display: block; height: 100%; background: var(--pa-bar, #3b82f6); }
.bar i.high { background: #d97706; } .bar i.full { background: #dc2626; }
.warn { color: #d97706; } .error { color: #dc2626; }
button { margin: 0 4px 4px 0; }
ul { list-style: none; padding: 0; } li { padding: 4px 0; }
form { display: flex; flex-wrap: wrap; gap: 8px; align-items: end; margin: 12px 0; }
label { display: flex; flex-direction: column; font-size: 12px; gap: 2px; }
fieldset { border: 1px solid #8884; border-radius: 6px; margin: 12px 0; }
form > fieldset { display: flex; flex-wrap: wrap; gap: 8px; flex-basis: 100%; margin: 0; }
`;
const STATES = { available: "Available", limit_reached: "Limit reached",
                 signed_out: "Signed out", disabled: "Disabled" };
const WINDOWS = { five_hour: "5 hours", seven_day: "7 days", seven_day_opus: "7 days, Opus",
                  seven_day_sonnet: "7 days, Sonnet", overage: "Extra usage" };
const TOKEN_TYPES = ["input", "cache_read", "cache_write", "cache_write_5m", "cache_write_30m",
                     "cache_write_1h", "cache_write_12h", "output", "reasoning", "input_audio",
                     "output_audio"];
const BANDS = [0, 32000, 128000, 200000, 256000, 272000, 512000];
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const TITLES = { accounts: "Claude accounts", vendors: "Vendors", usage: "Usage",
                 prices: "Prices", budgets: "Budgets" };

function span(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s >= 86400) return `${Math.floor(s / 86400)}d ${Math.floor(s % 86400 / 3600)}h`;
  if (s >= 3600) return `${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m`;
  return `${Math.ceil(s / 60)}m`;
}

function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (value !== null && value !== false && value !== undefined) node.setAttribute(name, value);
  }
  node.append(...children.filter((child) => child !== null && child !== undefined));
  return node;
}

function table(headings, rows, empty) {
  if (!rows.length) return el("small", {}, empty);
  return el("table", {},
    el("thead", {}, el("tr", {}, ...headings.map((h) => el("th", {}, h)))),
    el("tbody", {}, ...rows.map((cells) => el("tr", {}, ...cells.map(
      (cell) => cell instanceof HTMLTableCellElement ? cell : el("td", {}, cell))))));
}

function bar(fraction) {
  const fill = el("i", { class: fraction >= 1 ? "full" : fraction >= 0.8 ? "high" : "" });
  fill.style.width = `${Math.min(1, fraction) * 100}%`;
  return el("div", { class: "bar" }, fill);
}

const field = (title, control) => el("label", {}, title, control);
const input = (attributes = {}) => el("input", attributes);
const select = (options, attributes = {}) => el("select", attributes,
  ...options.map(([value, text]) => el("option", { value }, text)));
const choices = (node, options) => {
  const chosen = node.value;
  node.replaceChildren(...options.map(([value, text]) => el("option", { value }, text)));
  if (options.some(([value]) => value === chosen)) node.value = chosen;
};
const part = encodeURIComponent;
// A datetime-local value, read as the browser's local time.
const moment = (value) => value ? new Date(value).toISOString() : null;
const local = (value) => value ? new Date(value).toLocaleString() : "";

class PerennialAdmin extends HTMLElement {
  async connectedCallback() {
    this.root = this.shadowRoot || this.attachShadow({ mode: "open" });
    this.error = el("p", { class: "error", role: "alert" });
    this.alerts = el("ul");
    this.nav = el("nav");
    this.body = el("div");
    this.root.replaceChildren(el("style", {}, STYLE), this.error, this.alerts, this.nav, this.body);
    try {
      const meta = await this.call("GET", "/api/meta");
      this.tabs = [...(meta.accounts ? ["accounts"] : []),
                   ...(meta.platform ? ["vendors", "usage", "prices", "budgets"] : [])];
      const wanted = this.getAttribute("tab");
      this.show(this.tabs.includes(wanted) ? wanted : this.tabs[0]);
      this.timer = setInterval(() => this.refresh(), 5000);
    } catch (error) {
      this.error.textContent = error.message;
    }
  }

  disconnectedCallback() { clearInterval(this.timer); }

  show(tab) {
    this.tab = tab;
    this.actionError = "";
    this.nav.replaceChildren(...this.tabs.map((name) => el("button", {
      "aria-current": name === tab ? "page" : false, onclick: () => this.show(name),
    }, TITLES[name])));
    this.body.replaceChildren();
    this.update = this[`build_${tab}`](this.body);
    this.refresh();
  }

  async call(method, path, body) {
    const response = await fetch((this.getAttribute("base") || "") + path, {
      method,
      headers: { Authorization: `Bearer ${this.getAttribute("token") || ""}`,
                 "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || response.statusText);
    return data;
  }

  async act(method, path, body) {
    let done = true;
    try {
      await this.call(method, path, body);
      this.actionError = "";
    } catch (error) {
      this.actionError = error.message;
      done = false;
    }
    await this.refresh();
    return done;
  }

  async refresh() {
    const tab = this.tab;
    try {
      const [{ notifications }] = await Promise.all([
        this.call("GET", "/api/notifications"), this.update()]);
      this.showNotifications(notifications);
      this.error.textContent = this.actionError || "";
      this.dispatchEvent(new CustomEvent("perennial-updated", { detail: { tab, notifications } }));
    } catch (error) {
      this.error.textContent = error.message;
    }
  }

  showNotifications(notifications) {
    const open = notifications.filter((n) => !n.acknowledged && n.resolved_at === null);
    this.alerts.replaceChildren(...open.map((n) => el("li",
      { class: n.level === "error" ? "error" : n.level === "warning" ? "warn" : "" },
      n.message + " ",
      el("button", { onclick: () => this.act("POST", `/api/notifications/${n.source}/${n.id}/ack`) },
        "Dismiss"))));
  }

  button(text, method, url, body, confirmText) {
    return el("button", { type: "button", onclick: () => {
      if (!confirmText || confirm(confirmText)) this.act(method, url, body);
    } }, text);
  }

  form(submitText, fields, submit) {
    const node = el("form", { onsubmit: async (event) => {
      event.preventDefault();
      if (await submit()) node.reset();
    } }, ...fields, el("button", {}, submitText));
    return node;
  }

  // -- Claude accounts -----------------------------------------------------------------

  build_accounts(body) {
    const list = el("div");
    const name = input({ placeholder: "Label of another account", required: "" });
    body.append(list, this.form("Add account", [name],
      () => this.act("POST", "/api/accounts", { label: name.value })));
    return async () => {
      const { accounts } = await this.call("GET", "/api/accounts");
      list.replaceChildren(table(["Account", "State", "Sign-in left", "Usage", ""],
        accounts.map((a) => this.accountRow(a)), "No accounts."));
    };
  }

  accountRow(account) {
    const path = `/api/accounts/${part(account.id)}`;
    const now = Date.now() / 1000;
    const left = account.login_seconds_left;
    const usage = Object.entries(account.usage).map(([window, entry]) => {
      const used = typeof entry.utilization === "number" ? Math.min(1, entry.utilization) : null;
      const details = [
        used === null ? "usage unknown" : `${Math.round(used * 100)}% used`,
        entry.resets_at ? `resets in ${span(entry.resets_at - now)}` : null,
        `updated ${span(now - entry.observed_at)} ago`,
      ].filter(Boolean).join(" · ");
      return el("div", {}, WINDOWS[window] || window,
        used === null ? null : bar(used), el("small", {}, details));
    });
    const limit = account.state === "limit_reached"
      ? el("small", {}, account.limit_resets_at
          ? `resets in ${span(account.limit_resets_at - now)}`
          : `next try in ${span(account.next_try - now)}`)
      : null;
    return [
      el("div", {}, account.label,
        el("small", {}, [account.email, account.plan].filter(Boolean).join(" · ")),
        account.duplicate_of
          ? el("small", { class: "warn" }, `Same subscription as ${account.duplicate_of}`) : null),
      el("div", {}, STATES[account.state] || account.state, limit,
        account.overage ? el("small", { class: "warn" }, "Using pay-as-you-go") : null,
        account.login === "pending" ? el("small", {}, "Finish signing in in your browser") : null,
        account.login === "failed" ? el("small", { class: "error" }, "Sign-in failed") : null),
      el("span", { class: left !== null && left <= 86400 ? "warn" : "" },
        left === null ? "unknown" : left === 0 ? "expired" : span(left)),
      el("div", {}, ...(usage.length ? usage : [el("small", {}, "No figures yet")])),
      el("div", {},
        account.login === "pending"
          ? this.button("Cancel sign-in", "DELETE", `${path}/login`)
          : this.button("Sign in", "POST", `${path}/login`, {}),
        this.button(account.enabled ? "Disable" : "Enable", "PATCH", path, { enabled: !account.enabled }),
        account.state === "limit_reached"
          ? this.button("Retry now", "POST", "/api/retry", { account: account.id }) : null,
        account.email
          ? this.button("Sign out", "POST", `${path}/logout`, undefined, `Sign ${account.label} out?`) : null,
        account.id === "default" ? null
          : this.button("Remove", "DELETE", path, undefined,
                        `Remove ${account.label} and delete its sign-in and sessions?`)),
    ];
  }

  // -- vendors, keys and models --------------------------------------------------------

  build_vendors(body) {
    const list = el("div");
    const detail = el("div");
    const label = input({ required: "" });
    const kind = select([["openai_compatible", "OpenAI compatible"],
                         ["claude_subscription", "Claude subscription"]]);
    const url = input({ type: "url", placeholder: "https://api.openai.com/v1", size: 32 });
    const style = select([["chat", "Chat Completions"], ["responses", "Responses"]]);
    body.append(list, this.form("Add vendor", [field("Label", label), field("Kind", kind),
      field("Base URL", url), field("API", style)], () => this.act("POST", "/api/vendors",
      kind.value === "claude_subscription" ? { label: label.value, kind: kind.value }
        : { label: label.value, base_url: url.value, api_style: style.value })), detail);
    let open = null;
    let refreshDetail = null;
    const choose = (vendor) => {
      open = vendor.label;
      detail.replaceChildren();
      refreshDetail = this.buildVendor(detail, vendor);
      this.refresh();
    };
    return async () => {
      const { vendors } = await this.call("GET", "/api/vendors");
      list.replaceChildren(table(["Vendor", "Kind", "Base URL", "API", "Keys", ""],
        vendors.map((v) => [v.label, v.kind, v.base_url || "", v.api_style, String(v.keys),
          el("div", {},
            el("button", { onclick: () => choose(v) }, "Keys and models"),
            this.button("Remove", "DELETE", `/api/vendors/${part(v.label)}`, undefined,
                        `Remove ${v.label}, its keys and its models?`))]), "No vendors yet."));
      if (open && !vendors.some((v) => v.label === open)) {
        open = refreshDetail = null;
        detail.replaceChildren();
      }
      if (refreshDetail) await refreshDetail();
    };
  }

  buildVendor(body, vendor) {
    const path = `/api/vendors/${part(vendor.label)}`;
    const keys = el("div");
    const models = el("div");
    const sections = [el("h3", {}, vendor.label)];
    if (vendor.kind === "openai_compatible") {
      const name = input({ required: "", placeholder: "main" });
      const secret = input({ type: "password", required: "", autocomplete: "off", size: 40 });
      sections.push(el("fieldset", {}, el("legend", {}, "API keys"), keys,
        this.form("Add key", [field("Label", name), field("Key", secret)],
          () => this.act("POST", `${path}/keys`, { label: name.value, secret: secret.value }))));
    }
    const model = input({ required: "" });
    const context = input({ type: "number", min: 1024, step: 1 });
    sections.push(el("fieldset", {}, el("legend", {}, "Models"),
      vendor.kind === "openai_compatible"
        ? this.button("Fetch from the provider", "POST", `${path}/models/refresh`) : null,
      models, this.form("Add model", [field("Model id", model), field("Context window", context)],
        () => this.act("POST", `${path}/models`, { model: model.value,
          context_window: context.value ? Number(context.value) : null }))));
    body.append(...sections);
    return async () => {
      if (vendor.kind === "openai_compatible") {
        const found = await this.call("GET", `${path}/keys`);
        keys.replaceChildren(table(["Key", "Ends in", "State", ""], found.keys.map((k) => {
          const key = `${path}/keys/${part(k.label)}`;
          const state = !k.enabled ? "Disabled"
            : k.held_reason ? `${k.held_reason === "refused" ? "Refused" : "Rate limited"} for ${span(k.held_until - Date.now() / 1000)}`
            : "Available";
          return [k.label, k.hint, state, el("div", {},
            this.button(k.enabled ? "Disable" : "Enable", "PATCH", key, { enabled: !k.enabled }),
            k.held_reason ? this.button("Retry now", "PATCH", key, { release: true }) : null,
            this.button("Remove", "DELETE", key, undefined, `Remove the key ${k.label}?`))];
        }), "No keys: requests are sent without authentication."));
      }
      const found = await this.call("GET", `${path}/models`);
      models.replaceChildren(table(["Model", "Context window", "Source", ""], found.models.map((m) =>
        [m.model, m.context_window ? m.context_window.toLocaleString() : "", m.source,
         this.button("Remove", "DELETE", `${path}/models?model=${part(m.model)}`)]), "No models yet."));
    };
  }

  // Vendor and model dropdowns that follow each other.
  pickers({ anyVendor = false } = {}) {
    const vendor = el("select", anyVendor ? {} : { required: "" });
    const model = el("select", anyVendor ? {} : { required: "" });
    const load = async () => {
      if (!vendor.value) return choices(model, anyVendor ? [["", "All models"]] : []);
      const { models } = await this.call("GET", `/api/vendors/${part(vendor.value)}/models`);
      choices(model, [...(anyVendor ? [["", "All models"]] : []), ...models.map((m) => [m.model, m.model])]);
    };
    vendor.addEventListener("change", load);
    const update = async () => {
      const { vendors } = await this.call("GET", "/api/vendors");
      choices(vendor, [...(anyVendor ? [["", "All vendors"]] : []), ...vendors.map((v) => [v.label, v.label])]);
      await load();
    };
    return { vendor, model, load, update };
  }

  // -- usage and costs -----------------------------------------------------------------

  build_usage(body) {
    const list = el("div");
    const project = input({ placeholder: "acme.web" });
    const from = input({ type: "datetime-local" });
    const to = input({ type: "datetime-local" });
    const group = select([["vendor,model", "Vendor and model"], ["project", "Project"],
      ["project,model", "Project and model"], ["vendor,key", "Vendor and key"], ["day", "Day"],
      ["model,service_tier", "Model and tier"]]);
    const depth = input({ type: "number", min: 1, max: 8, placeholder: "all" });
    const filters = el("form", { onsubmit: (e) => { e.preventDefault(); this.refresh(); } },
      field("Project", project), field("From", from), field("To", to), field("Group by", group),
      field("Project depth", depth), el("button", {}, "Show"));
    body.append(filters, list);
    group.addEventListener("change", () => this.refresh());
    return async () => {
      const query = new URLSearchParams({ group_by: group.value });
      if (project.value) query.set("project", project.value);
      if (from.value) query.set("from", moment(from.value));
      if (to.value) query.set("to", moment(to.value));
      if (depth.value) query.set("depth", depth.value);
      const { usage } = await this.call("GET", `/api/usage?${query}`);
      const names = group.value.split(",");
      const kinds = TOKEN_TYPES.filter((kind) => usage.some((row) => row.tokens[kind]));
      const money = (row) => Object.entries(row.cost).map(([c, v]) => `${Number(v).toFixed(4)} ${c}`).join(", ");
      const number = (value) => el("td", { class: "number" }, value ? value.toLocaleString() : "");
      list.replaceChildren(table([...names.map((n) => n.replace("_", " ")),
          ...kinds.map((k) => k.replaceAll("_", " ")), "Cost (estimate)"],
        usage.map((row) => {
          const unpriced = Object.values(row.unpriced).reduce((a, b) => a + b, 0);
          return [...names.map((n) => String(row[n] ?? "") || "(none)"),
            ...kinds.map((kind) => number(row.tokens[kind])),
            el("div", {}, money(row) || "no price",
              unpriced ? el("small", { class: "warn" }, `${unpriced.toLocaleString()} tokens without a price`) : null,
              row.unreported_calls ? el("small", { class: "warn" }, `${row.unreported_calls} calls without usage`) : null)];
        }), "No usage for this selection."));
    };
  }

  // -- prices --------------------------------------------------------------------------

  build_prices(body) {
    const list = el("div");
    const { vendor, model, load, update } = this.pickers();
    const kinds = TOKEN_TYPES.map((kind) => [kind, input({ inputmode: "decimal", size: 8 })]);
    const currency = input({ value: "USD", size: 4, required: "", maxlength: 3 });
    const from = input({ type: "datetime-local", step: 900 });
    const to = input({ type: "datetime-local", step: 900 });
    const tier = input({ placeholder: "any", size: 8 });
    const size = select(BANDS.map((b) => [String(b), b ? `over ${b / 1000}k` : "any"]));
    const start = input({ type: "time", step: 900 });
    const end = input({ type: "time", step: 900 });
    const zone = input({ value: Intl.DateTimeFormat().resolvedOptions().timeZone, size: 18 });
    const days = DAYS.map((day) => input({ type: "checkbox", checked: "" }));
    const form = this.form("Add price", [
      field("Vendor", vendor), field("Model", model), field("Currency", currency),
      el("fieldset", {}, el("legend", {}, "Price per million tokens"),
        ...kinds.map(([kind, box]) => field(kind.replaceAll("_", " "), box))),
      field("Valid from", from), field("Valid to", to), field("Service tier", tier),
      field("Prompt size", size),
      el("fieldset", {}, el("legend", {}, "Only at these times (optional)"),
        field("Start", start), field("End", end), field("Time zone", zone),
        ...days.map((box, i) => field(DAYS[i], box))),
    ], () => {
      const prices = Object.fromEntries(kinds.filter(([, box]) => box.value)
        .map(([kind, box]) => [kind, box.value.trim()]));
      const recurrence = start.value || end.value ? { start: start.value, end: end.value,
        timezone: zone.value, weekdays: days.flatMap((box, i) => box.checked ? [i] : []) } : null;
      return this.act("POST", "/api/prices", { vendor: vendor.value, model: model.value, prices,
        currency: currency.value.toUpperCase(), valid_from: moment(from.value),
        valid_to: moment(to.value), service_tier: tier.value,
        min_prompt_tokens: Number(size.value), recurrence });
    });
    // A reset goes back to the first vendor, whose models must be listed again.
    form.addEventListener("reset", () => setTimeout(load));
    body.append(list, form);
    let loaded = false;
    return async () => {
      if (!loaded) { await update(); loaded = vendor.options.length > 0; }
      const { prices } = await this.call("GET", "/api/prices");
      list.replaceChildren(table(["Vendor", "Model", "Tokens", "Per million", "Applies", ""],
        prices.map((p) => {
          const applies = [
            p.valid_from ? `from ${local(p.valid_from)}` : null,
            p.valid_to ? `until ${local(p.valid_to)}` : null,
            p.service_tier ? `tier ${p.service_tier}` : null,
            p.min_prompt_tokens ? `prompts over ${p.min_prompt_tokens / 1000}k` : null,
            p.recurrence ? `${p.recurrence.start}-${p.recurrence.end} ${p.recurrence.timezone}, ${p.recurrence.weekdays.map((d) => DAYS[d]).join(" ")}` : null,
          ].filter(Boolean).join(", ") || "always";
          const path = `/api/prices/${part(p.id)}`;
          const now = new Date(Math.ceil(Date.now() / 900000) * 900000).toISOString();
          return [p.vendor, p.model, p.token_type.replaceAll("_", " "), `${p.price} ${p.currency}`, applies,
            el("div", {},
              p.valid_to ? null : this.button("End now", "PATCH", path, { valid_to: now }),
              this.button("Delete", "DELETE", path, undefined,
                          "Delete this rule? Past costs change with it."))];
        }), "No prices yet: costs show as unpriced."));
    };
  }

  // -- budgets -------------------------------------------------------------------------

  build_budgets(body) {
    const list = el("div");
    const { vendor, update } = this.pickers({ anyVendor: true });
    const key = input({ placeholder: "any", size: 10 });
    const project = input({ placeholder: "all projects" });
    const limit = input({ required: "", inputmode: "decimal", size: 8 });
    const currency = input({ value: "USD", size: 4, required: "", maxlength: 3 });
    const period = select([["month", "Month"], ["week", "Week"], ["day", "Day"]]);
    body.append(list, this.form("Add budget", [field("Project", project), field("Vendor", vendor),
      field("Key", key), field("Limit", limit), field("Currency", currency), field("Per", period)],
      () => this.act("POST", "/api/budgets", { project: project.value, vendor: vendor.value,
        key: key.value, limit: limit.value.trim(), currency: currency.value.toUpperCase(),
        period: period.value })));
    let loaded = false;
    return async () => {
      if (!loaded) { await update(); loaded = true; }
      const { budgets } = await this.call("GET", "/api/budgets");
      list.replaceChildren(table(["Watches", "Per", "Spent", "Limit", ""], budgets.map((b) => {
        const watches = [b.project, b.vendor, b.key].filter(Boolean).join(" · ") || "all usage";
        const path = `/api/budgets/${part(b.id)}`;
        return [watches, b.period,
          el("div", {}, `${Number(b.spent).toFixed(2)} ${b.currency} (${Math.round(b.fraction * 100)}%)`,
            bar(b.fraction),
            b.has_unpriced ? el("small", { class: "warn" }, "Some usage has no price") : null),
          `${b.limit} ${b.currency}`,
          el("div", {},
            el("button", { onclick: () => {
              const value = prompt("New limit", b.limit);
              if (value) this.act("PATCH", path, { limit: value.trim() });
            } }, "Change"),
            this.button("Remove", "DELETE", path, undefined, "Remove this budget?"))];
      }), "No budgets yet."));
    };
  }
}

customElements.define("perennial-admin", PerennialAdmin);
