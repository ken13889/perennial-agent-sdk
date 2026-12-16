// <claude-accounts base="" token="..."> : the owner's Claude accounts, their usage and
// notifications, over perennial_agent.claude_http. No dependencies. Text from the API is
// only ever set as textContent.
const STYLE = `
:host { display: block; font: 14px/1.4 system-ui, sans-serif; color: var(--ca-text, inherit); }
table { width: 100%; border-collapse: collapse; }
th, td { text-align: left; vertical-align: top; padding: 8px; border-bottom: 1px solid #8884; }
small { display: block; opacity: .7; }
.bar { width: 160px; height: 6px; border-radius: 3px; background: #8883; overflow: hidden; }
.bar i { display: block; height: 100%; background: var(--ca-bar, #3b82f6); }
.bar i.high { background: #d97706; } .bar i.full { background: #dc2626; }
.warn { color: #d97706; } .error { color: #dc2626; }
button { margin: 0 4px 4px 0; }
ul { list-style: none; padding: 0; } li { padding: 4px 0; }
form { margin-top: 12px; }
`;
const STATES = { available: "Available", limit_reached: "Limit reached",
                 signed_out: "Signed out", disabled: "Disabled" };
const WINDOWS = { five_hour: "5 hours", seven_day: "7 days", seven_day_opus: "7 days, Opus",
                  seven_day_sonnet: "7 days, Sonnet", overage: "Extra usage" };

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
    else if (value !== null && value !== false) node.setAttribute(name, value);
  }
  node.append(...children.filter((child) => child !== null));
  return node;
}

class ClaudeAccounts extends HTMLElement {
  connectedCallback() {
    this.root = this.shadowRoot || this.attachShadow({ mode: "open" });
    this.error = el("p", { class: "error", role: "alert" });
    this.content = el("div");
    const label = el("input", { placeholder: "Label of another account", required: "" });
    const form = el("form", { onsubmit: (event) => {
      event.preventDefault();
      this.act("POST", "/api/accounts", { label: label.value }).then(() => { label.value = ""; });
    } }, label, el("button", {}, "Add account"));
    this.root.replaceChildren(el("style", {}, STYLE), this.error, this.content, form);
    this.refresh();
    this.timer = setInterval(() => this.refresh(), 5000);
  }

  disconnectedCallback() { clearInterval(this.timer); }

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
    try {
      await this.call(method, path, body);
      this.actionError = "";
    } catch (error) {
      this.actionError = error.message;
    }
    await this.refresh();
  }

  async refresh() {
    try {
      const [{ accounts }, { notifications }] = await Promise.all([
        this.call("GET", "/api/accounts"), this.call("GET", "/api/notifications")]);
      this.render(accounts, notifications);
      this.error.textContent = this.actionError || "";
      this.dispatchEvent(new CustomEvent("claude-accounts-updated",
        { detail: { accounts, notifications } }));
    } catch (error) {
      this.error.textContent = error.message;
    }
  }

  render(accounts, notifications) {
    const open = notifications.filter((n) => !n.acknowledged && n.resolved_at === null);
    const list = el("ul", {}, ...open.map((n) => el("li",
      { class: n.level === "error" ? "error" : n.level === "warning" ? "warn" : "" },
      n.message + " ",
      el("button", { onclick: () => this.act("POST", `/api/notifications/${n.id}/ack`) }, "Dismiss"))));
    const head = el("tr", {}, ...["Account", "State", "Sign-in left", "Usage", ""]
      .map((title) => el("th", {}, title)));
    this.content.replaceChildren(list,
      el("table", {}, el("thead", {}, head), el("tbody", {}, ...accounts.map((a) => this.row(a)))));
  }

  row(account) {
    const path = `/api/accounts/${encodeURIComponent(account.id)}`;
    const now = Date.now() / 1000;
    const button = (text, method, url, body, confirmText) => el("button", { onclick: () => {
      if (!confirmText || confirm(confirmText)) this.act(method, url, body);
    } }, text);
    const left = account.login_seconds_left;
    const usage = Object.entries(account.usage).map(([window, entry]) => {
      const used = typeof entry.utilization === "number" ? Math.min(1, entry.utilization) : null;
      const details = [
        used === null ? "usage unknown" : `${Math.round(used * 100)}% used`,
        entry.resets_at ? `resets in ${span(entry.resets_at - now)}` : null,
        `updated ${span(now - entry.observed_at)} ago`,
      ].filter(Boolean).join(" · ");
      const fill = el("i", { class: used >= 1 ? "full" : used >= 0.9 ? "high" : "" });
      fill.style.width = `${(used || 0) * 100}%`;
      return el("div", {}, WINDOWS[window] || window,
        used === null ? null : el("div", { class: "bar" }, fill), el("small", {}, details));
    });
    const limit = account.state === "limit_reached"
      ? el("small", {}, account.limit_resets_at
          ? `resets in ${span(account.limit_resets_at - now)}`
          : `next try in ${span(account.next_try - now)}`)
      : null;
    const actions = [
      account.login === "pending"
        ? button("Cancel sign-in", "DELETE", `${path}/login`)
        : button("Sign in", "POST", `${path}/login`, {}),
      button(account.enabled ? "Disable" : "Enable", "PATCH", path, { enabled: !account.enabled }),
      account.state === "limit_reached"
        ? button("Retry now", "POST", "/api/retry", { account: account.id }) : null,
      account.email
        ? button("Sign out", "POST", `${path}/logout`, undefined, `Sign ${account.label} out?`) : null,
      account.id === "default" ? null
        : button("Remove", "DELETE", path, undefined,
                 `Remove ${account.label} and delete its sign-in and sessions?`),
    ];
    return el("tr", {},
      el("td", {}, account.label,
        el("small", {}, [account.email, account.plan].filter(Boolean).join(" · ")),
        account.duplicate_of
          ? el("small", { class: "warn" }, `Same subscription as ${account.duplicate_of}`) : null),
      el("td", {}, STATES[account.state] || account.state, limit,
        account.overage ? el("small", { class: "warn" }, "Using pay-as-you-go") : null,
        account.login === "pending" ? el("small", {}, "Finish signing in in your browser") : null,
        account.login === "failed" ? el("small", { class: "error" }, "Sign-in failed") : null),
      el("td", { class: left !== null && left <= 86400 ? "warn" : "" },
        left === null ? "unknown" : left === 0 ? "expired" : span(left)),
      el("td", {}, ...(usage.length ? usage : [el("small", {}, "No figures yet")])),
      el("td", {}, ...actions));
  }
}

customElements.define("claude-accounts", ClaudeAccounts);
