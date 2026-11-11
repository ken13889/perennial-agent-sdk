const state = {
  runId: null,
  cursor: 0,
  events: [],
  meta: null,
  report: null,
  summaryCount: 0,
  tree: [],
  selected: null,
  selectedMtime: null,
  openDirs: new Set(),
  knownDirs: new Set(),
  timer: null,
  filter: "",
  lastLogFetch: 0,
  seenRunList: "",
};

const $ = (id) => document.getElementById(id);
const number = new Intl.NumberFormat("en-US");

function esc(value) {
  return String(value ?? "");
}

function toast(message) {
  const node = $("toast");
  node.textContent = message;
  node.classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => node.classList.remove("show"), 2600);
}

async function api(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response;
}

function formatTime(epoch) {
  if (!epoch) return "—";
  return new Date(epoch * 1000).toLocaleTimeString([], { hour12: false });
}

function formatDuration(seconds) {
  const value = Math.max(0, Math.floor(seconds || 0));
  const minutes = String(Math.floor(value / 60)).padStart(2, "0");
  const rest = String(value % 60).padStart(2, "0");
  return `${minutes}:${rest}`;
}

function formatBytes(bytes) {
  if (!bytes) return "0 B";
  const units = ["B", "KiB", "MiB", "GiB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(unit ? 1 : 0)} ${units[unit]}`;
}

function truncate(text, limit = 1600) {
  const value = String(text ?? "");
  return value.length > limit ? `${value.slice(0, limit)}\n… [${value.length - limit} chars hidden]` : value;
}

function jsonPreview(value, limit = 1600) {
  try {
    return truncate(JSON.stringify(value, null, 2), limit);
  } catch {
    return String(value);
  }
}

function compactData(value) {
  if (!value || typeof value !== "object") return String(value ?? "");
  return Object.entries(value)
    .map(([key, item]) => `${key}=${typeof item === "object" ? JSON.stringify(item) : item}`)
    .join("  ");
}

function makeEvent(record) {
  const kind = record.type === "event" ? record.kind : record.type;
  const article = document.createElement("article");
  article.className = `event ${kind}`;
  article.dataset.kind = kind;
  article.dataset.search = `${kind} ${JSON.stringify(record)}`.toLowerCase();

  const head = document.createElement("div");
  head.className = "event-head";
  const label = document.createElement("span");
  label.className = "event-kind";
  label.textContent = record.type === "event" ? `#${record.seq} ${kind}` : kind;
  const time = document.createElement("span");
  time.className = "event-time";
  time.textContent = formatTime(record.ts);
  head.append(label, time);
  article.append(head);

  const body = document.createElement("div");
  body.className = "event-body";

  if (record.type === "phase") {
    const detail = record.message || record.error || "";
    body.textContent = `${record.phase}${detail ? ` — ${detail}` : ""}${record.reason ? ` (${record.reason})` : ""}`;
  } else if (record.type === "summary") {
    const counts = `through message ${record.through_id} · ${record.estimated_tokens_before} → ${record.estimated_tokens_after} bytes · ${record.mode || "summary"}`;
    body.textContent = `${counts}\n\n${truncate(record.text, 3500)}`;
    $("summary-text").textContent = truncate(record.text, 12000);
  } else if (record.type === "model_turn") {
    const calls = (record.tool_calls || []).map((call) => `${call.name}(${truncate(call.arguments, 260)})`).join("\n");
    body.textContent = `finish=${record.finish_reason || "?"}${calls ? `\n${calls}` : ""}${record.reasoning ? `\nreasoning: ${truncate(record.reasoning, 500)}` : ""}${record.content ? `\n${truncate(record.content, 700)}` : ""}`;
  } else if (record.type === "tool_result") {
    if (record.is_error) article.classList.add("error");
    body.textContent = `${record.name || "tool"} · ${record.result_chars ?? "?"} chars · is_error=${record.is_error}\n${truncate(record.content, 1800)}`;
  } else if (record.type === "event") {
    if (record.kind === "compaction_completed" || record.kind === "compaction_started") {
      body.textContent = compactData(record.data);
    } else if (record.kind === "model.generation.completed") {
      body.textContent = `${record.data?.finish_reason || ""} · tool_calls=${record.data?.tool_calls ?? 0} · usage=${jsonPreview(record.data?.usage, 260)}`;
    } else if (record.kind === "tool.dispatched") {
      body.textContent = `${record.data?.name || "tool"} · ${String(record.data?.execution_key || "").slice(0, 12)}…`;
    } else if ((record.kind === "tool.completed" || record.kind === "tool.failed")) {
      body.textContent = `${record.data?.name || "tool"} · result_chars=${record.data?.result_chars ?? "?"} · is_error=${record.data?.is_error}`;
    } else if (record.kind === "model.generation.started") {
      body.textContent = `estimated_input_bytes=${number.format(record.data?.estimated_input_tokens ?? 0)} · step=${record.data?.invocation_step ?? "?"}`;
    } else {
      body.textContent = compactData(record.data) || "(no data)";
      if (String(record.kind).includes("failed") || record.kind === "needs_recovery") {
        article.classList.add("error");
      }
      if (record.kind === "compaction_failed") article.classList.add("error");
    }
  } else if (record.type === "report") {
    body.textContent = `report written: ok=${record.report?.ok} task_ok=${record.report?.task_ok}`;
  } else {
    body.textContent = jsonPreview(record, 1600);
  }

  const details = document.createElement("details");
  details.className = "event-details";
  const summary = document.createElement("summary");
  summary.textContent = "raw";
  const pre = document.createElement("pre");
  pre.className = "event-data";
  pre.textContent = jsonPreview(record, 3500);
  details.append(summary, pre);
  body.append(details);
  article.append(body);
  return article;
}

function addEvent(record) {
  if (!record || record.type === "report") {
    if (record && record.type === "report" && record.report) state.report = record.report;
    return;
  }
  state.events.push(record);
  const timeline = $("timeline");
  const stick = timeline.scrollHeight - timeline.scrollTop - timeline.clientHeight < 80;
  const node = makeEvent(record);
  if (state.filter && !node.dataset.search.includes(state.filter)) node.classList.add("hidden");
  timeline.append(node);
  while (timeline.children.length > 1400) timeline.firstElementChild.remove();
  if (stick) timeline.scrollTop = timeline.scrollHeight;
  $("event-count").textContent = `${number.format(timeline.children.length)} events`;
  if (record.type === "summary") {
    state.summaryCount = Math.max(state.summaryCount, Number(record.index) || 0);
  }
  renderMetrics();
}

function updateHeader(status) {
  const pill = $("status-pill");
  const value = String(status || "waiting").toLowerCase();
  pill.textContent = value;
  pill.className = `pill ${value}`;
  const stopMode = state.report?.stop?.mode || state.meta?.stop_mode || "task_complete";
  const done = state.report?.metrics?.compactions ?? state.summaryCount;
  const compactionPill = $("compaction-pill");
  if (stopMode === "compactions") {
    const target = state.meta?.stop_after_compactions ?? state.report?.stop?.requested_after_compactions ?? 2;
    compactionPill.textContent = `${done} / ${target} compactions`;
    compactionPill.className = `pill ${done >= target ? "done" : "muted"}`;
  } else {
    const accepted = state.report?.stop?.task_complete_accepted ?? false;
    const nudges = state.report?.stop?.nudges ?? 0;
    compactionPill.textContent = `${done} compactions · ${accepted ? "task_complete ✓" : "until task_complete"}${nudges ? ` · ${nudges} nudge${nudges === 1 ? "" : "s"}` : ""}`;
    compactionPill.className = `pill ${accepted ? "done" : "muted"}`;
  }
  $("cursor").textContent = `cursor ${state.cursor}`;
  const finished = state.report?.finished_at || (value === "done" || value === "failed" ? Date.now() / 1000 : null);
  const start = state.meta?.started_at || state.report?.started_at;
  if (start) $("elapsed").textContent = formatDuration((finished || Date.now() / 1000) - start);
  $("stop-button").disabled = Boolean(state.report) || value === "done" || value === "failed";
  $("live-dot").classList.toggle("on", value === "running" || value === "starting" || value === "waiting");
}

function renderMetrics() {
  const container = $("metrics");
  const report = state.report;
  const entries = [];
  if (report?.metrics) {
    entries.push(["compactions", report.metrics.compactions]);
    entries.push(["summaries", report.metrics.summaries]);
    entries.push(["messages", report.metrics.messages]);
    entries.push(["tool calls", report.metrics.tool_calls]);
    entries.push(["duration", formatDuration(report.metrics.duration_seconds)]);
    entries.push(["completion", report.stop?.task_complete_accepted ? "accepted" : "not accepted"]);
    entries.push(["nudges", report.stop?.nudges ?? 0]);
    entries.push(["qdrant points", report.memory?.qdrant_points ?? "—"]);
    entries.push(["dense ready", report.memory?.dense_ready ?? "—"]);
  } else {
    const modelTurns = state.events.filter((event) => event.type === "model_turn").length;
    const toolResults = state.events.filter((event) => event.type === "tool_result").length;
    const nudges = state.events.filter(
      (event) => event.type === "phase" && event.phase === "continuation_nudge"
    ).length;
    const accepted = state.events.some(
      (event) => event.type === "phase" && event.phase === "task_complete_accepted"
    );
    entries.push(["compactions", state.summaryCount]);
    entries.push(["model turns", modelTurns]);
    entries.push(["tool results", toolResults]);
    entries.push(["nudges", nudges]);
    entries.push(["completion", accepted ? "accepted" : "pending"]);
    entries.push(["mode", state.meta?.model_mode || "—"]);
  }
  container.replaceChildren();
  for (const [label, value] of entries) {
    const box = document.createElement("dl");
    box.className = "metric";
    const dt = document.createElement("dt");
    dt.textContent = label;
    const dd = document.createElement("dd");
    dd.textContent = String(value ?? "—");
    box.append(dt, dd);
    container.append(box);
  }
}

function renderBanners() {
  const container = $("banners");
  container.replaceChildren();
  const report = state.report;
  if (!report) {
    const banner = document.createElement("div");
    banner.className = "banner";
    banner.textContent = "Run in progress. Required checks appear when the runner force-stops after the configured compaction count.";
    container.append(banner);
    return;
  }
  const push = (text, kind) => {
    const banner = document.createElement("div");
    banner.className = `banner ${kind || ""}`;
    banner.textContent = text;
    container.append(banner);
  };
  if (report.ok) push("Compaction, transcript, and cancellation checks passed.", "good");
  else push("Required compaction/lifecycle checks failed — inspect the table and failure events.", "bad");
  if (!report.task_ok) push("The shop task did not fully verify. This is reported separately and does not fail the compaction lab.", "");
  if (report.agent?.error) push(`Agent error: ${report.agent.error}`, "bad");
  for (const warning of report.warnings || []) {
    push(`Warning · ${warning.id}: ${warning.detail}`, "");
  }
  if (report.gateway && report.gateway.counters) {
    const counters = report.gateway.counters;
    const fallbacks = counters.guided_fallbacks || 0;
    const summaryFallbacks = counters.summary_fallback || 0;
    if (fallbacks) push(`Guided fallback advanced the plan ${fallbacks} time(s); the local model did not emit a usable tool call.`, "");
    if (summaryFallbacks) push(`Deterministic summary fallback was used ${summaryFallbacks} time(s).`, "");
  }
}

function renderChecks() {
  const container = $("report-checks");
  container.replaceChildren();
  const report = state.report;
  if (!report) {
    const muted = document.createElement("p");
    muted.className = "muted";
    muted.textContent = "Checks are calculated after the forced stop.";
    container.append(muted);
    return;
  }
  $("report-status").textContent = `${report.ok ? "PASS" : "FAIL"} · task ${report.task_ok ? "PASS" : "FAIL"}`;
  $("report-status").className = `pill ${report.ok ? "passed" : "failed"}`;
  for (const check of report.checks || []) {
    const row = document.createElement("div");
    const severity = check.severity === "required" ? "required" : check.severity === "task" ? "task" : "warning";
    const status = check.ok ? (severity === "warning" ? "warn" : "ok") : severity === "required" ? "fail" : "warn";
    row.className = `check ${status}`;
    const label = document.createElement("span");
    label.className = "severity";
    label.textContent = severity === "warning" ? (check.ok ? "info" : "warn") : status === "ok" ? "pass" : severity;
    const text = document.createElement("div");
    const id = document.createElement("div");
    id.className = "id";
    id.textContent = check.id;
    const detail = document.createElement("div");
    detail.className = "detail";
    detail.textContent = check.detail;
    text.append(id, detail);
    row.append(label, text);
    container.append(row);
  }
}

function renderReport() {
  renderBanners();
  renderChecks();
  renderMetrics();
  const report = state.report;
  if (report) {
    $("summary-text").textContent = truncate(report.last_summary?.text || "No summary committed.", 20000);
    $("smoke-output").textContent = truncate(report.smoke_test?.content || "Smoke test did not run.", 20000);
    $("metadata").textContent = jsonPreview(report.modes ? { ...state.meta, report_modes: report.modes } : state.meta, 12000);
  } else if (state.meta) {
    $("metadata").textContent = jsonPreview(state.meta, 12000);
  }
}

function buildTree(files) {
  const root = { dirs: new Map(), files: [] };
  for (const file of files) {
    const parts = file.path.split("/");
    const name = parts.pop();
    let node = root;
    for (const part of parts) {
      if (!node.dirs.has(part)) node.dirs.set(part, { dirs: new Map(), files: [] });
      node = node.dirs.get(part);
    }
    node.files.push({ ...file, name });
  }
  return root;
}

function buildFileButton(file) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "file";
  if (file.path === state.selected) button.classList.add("selected");
  if (Date.now() / 1000 - (file.mtime || 0) < 15) button.classList.add("fresh");
  const name = document.createElement("span");
  name.textContent = file.name;
  const size = document.createElement("span");
  size.className = "size";
  size.textContent = formatBytes(file.size);
  button.append(name, size);
  button.title = `${file.path}\n${formatBytes(file.size)}\nmodified ${formatTime(file.mtime)}`;
  button.addEventListener("click", () => loadPreview(file.path));
  return button;
}

function renderNodeInto(node, path, depth, parent) {
  const files = [...node.files].sort((a, b) => a.name.localeCompare(b.name));
  for (const file of files) {
    const li = document.createElement("li");
    li.append(buildFileButton(file));
    parent.append(li);
  }
  const directories = [...node.dirs.entries()].sort(([a], [b]) => a.localeCompare(b));
  for (const [name, child] of directories) {
    const childPath = path ? `${path}/${name}` : name;
    if (!state.knownDirs.has(childPath)) {
      state.knownDirs.add(childPath);
      if (depth < 1) state.openDirs.add(childPath);
    }
    const li = document.createElement("li");
    const details = document.createElement("details");
    details.open = state.openDirs.has(childPath);
    details.addEventListener("toggle", () => {
      if (details.open) state.openDirs.add(childPath);
      else state.openDirs.delete(childPath);
    });
    const summary = document.createElement("summary");
    summary.textContent = name;
    const ul = document.createElement("ul");
    renderNodeInto(child, childPath, depth + 1, ul);
    details.append(summary, ul);
    li.append(details);
    parent.append(li);
  }
}

function renderTree() {
  const container = $("tree");
  container.replaceChildren();
  const files = state.tree || [];
  const total = files.reduce((sum, file) => sum + (file.size || 0), 0);
  $("tree-meta").textContent = `${files.length} files · ${formatBytes(total)}`;
  if (!files.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "Workspace is empty.";
    container.append(empty);
    return;
  }
  const list = document.createElement("ul");
  renderNodeInto(buildTree(files), "", 0, list);
  container.append(list);
}

async function loadPreview(path, silent = false) {
  state.selected = path;
  state.selectedMtime = state.tree.find((file) => file.path === path)?.mtime ?? null;
  $("preview-path").textContent = path;
  try {
    const response = await api(`/api/file?path=${encodeURIComponent(path)}`);
    $("preview-content").textContent = await response.text();
    renderTree();
  } catch (error) {
    $("preview-content").textContent = `Unable to preview ${path}: ${error.message}`;
    if (!silent) toast(`Preview failed: ${error.message}`);
  }
}

async function loadRuns() {
  try {
    const response = await api("/api/runs");
    const data = await response.json();
    const signature = JSON.stringify(data.runs || []);
    if (signature === state.seenRunList) return;
    state.seenRunList = signature;
    const select = $("run-select");
    const current = state.runId;
    select.replaceChildren();
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "latest";
    select.append(placeholder);
    for (const run of data.runs || []) {
      const option = document.createElement("option");
      option.value = run.run_id;
      const task = run.task_ok === true ? " · task PASS" : run.task_ok === false ? " · task FAIL" : "";
      option.textContent = `${run.run_id} · ${run.model_mode || "?"}/${run.summary_mode || "?"} · ${run.status || "running"}${task}`;
      select.append(option);
    }
    if (current) select.value = current;
  } catch {
    // The run list is optional; state polling still works.
  }
}

async function loadLogs(force = false) {
  const now = Date.now();
  if (!force && now - state.lastLogFetch < 4000) return;
  state.lastLogFetch = now;
  try {
    const query = new URLSearchParams({ name: "runner", tail: "500" });
    if (state.runId) query.set("run", state.runId);
    const response = await api(`/api/logs?${query}`);
    $("runner-log").textContent = (await response.text()) || "No runner log yet.";
  } catch {
    $("runner-log").textContent = "Runner log unavailable.";
  }
}

function applyFilter() {
  state.filter = $("filter").value.trim().toLowerCase();
  for (const node of $("timeline").children) {
    node.classList.toggle("hidden", Boolean(state.filter) && !node.dataset.search.includes(state.filter));
  }
}

function schedule(interval) {
  clearTimeout(state.timer);
  state.timer = setTimeout(poll, interval);
}

async function poll() {
  try {
    const query = new URLSearchParams({ after: String(state.cursor) });
    if (state.runId) query.set("run", state.runId);
    const response = await api(`/api/state?${query}`);
    const data = await response.json();
    if (!state.runId && data.run_id) {
      state.runId = data.run_id;
      const select = $("run-select");
      if ([...select.options].some((option) => option.value === state.runId)) {
        select.value = state.runId;
      }
    }
    state.meta = data.metadata || state.meta;
    if (data.report) state.report = data.report;
    state.summaryCount = Math.max(state.summaryCount, Number(data.summary_count) || 0);
    state.tree = data.tree || [];
    if (Array.isArray(data.events) && data.events.length) {
      for (const record of data.events) addEvent(record);
      state.cursor = data.cursor;
    }
    if (!state.selected) {
      const preferred = state.tree.find((file) => file.path === "TASK.md") || state.tree.find((file) => file.path === "README.md");
      if (preferred) await loadPreview(preferred.path, true);
    } else {
      const selected = state.tree.find((file) => file.path === state.selected);
      if (selected && selected.mtime !== state.selectedMtime) await loadPreview(state.selected, true);
    }
    updateHeader(data.status);
    renderTree();
    renderReport();
    loadRuns();
    loadLogs();
    const status = String(data.status || "").toLowerCase();
    const interval = status === "done" || status === "failed" ? 3000 : 1000;
    schedule(interval);
  } catch (error) {
    $("live-dot").classList.remove("on");
    toast(`Polling failed: ${error.message}`);
    schedule(3000);
  }
}

function resetForRun(runId) {
  state.runId = runId || null;
  state.cursor = 0;
  state.events = [];
  state.meta = null;
  state.report = null;
  state.summaryCount = 0;
  state.tree = [];
  state.selected = null;
  state.selectedMtime = null;
  state.openDirs = new Set();
  state.knownDirs = new Set();
  state.lastLogFetch = 0;
  $("timeline").replaceChildren();
  $("preview-content").textContent = "";
  $("preview-path").textContent = "Select a file to preview";
  $("summary-text").textContent = "No summary yet.";
  $("smoke-output").textContent = "Not run yet.";
  $("runner-log").textContent = "Loading…";
  $("report-status").textContent = "in progress";
  $("report-status").className = "pill";
  const query = new URLSearchParams(window.location.search);
  if (runId) query.set("run", runId);
  else query.delete("run");
  history.replaceState(null, "", `${window.location.pathname}${query.toString() ? `?${query}` : ""}`);
  clearTimeout(state.timer);
  poll();
}

function wire() {
  $("filter").addEventListener("input", applyFilter);
  $("refresh-preview").addEventListener("click", () => {
    if (state.selected) loadPreview(state.selected);
  });
  $("run-select").addEventListener("change", (event) => resetForRun(event.target.value));
  $("stop-button").addEventListener("click", async () => {
    if (!window.confirm("Force-stop the agent now? The runner will cancel the run and write a verification report.")) return;
    try {
      await api("/api/stop", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: "ui_manual_stop" }),
      });
      toast("Stop requested. Waiting for the runner to cancel and verify…");
      $("stop-button").disabled = true;
    } catch (error) {
      toast(`Stop failed: ${error.message}`);
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) poll();
  });
}

async function init() {
  wire();
  await loadRuns();
  const fromUrl = new URLSearchParams(window.location.search).get("run");
  if (fromUrl) {
    state.runId = fromUrl;
    $("run-select").value = fromUrl;
  }
  poll();
  setInterval(() => {
    const start = state.meta?.started_at || state.report?.started_at;
    if (!start) return;
    const finished = state.report?.finished_at;
    $("elapsed").textContent = formatDuration((finished || Date.now() / 1000) - start);
  }, 1000);
}

init().catch((error) => toast(`Initialization failed: ${error.message}`));
