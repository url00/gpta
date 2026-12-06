"use strict";

const modulesEl = document.getElementById("module-list");
const simSelect = document.getElementById("sim-select");
const receiptImg = document.getElementById("receipt-img");
const receiptEmpty = document.getElementById("receipt-empty");
const simMeta = document.getElementById("sim-meta");
const simText = document.getElementById("sim-text");
const bannerEl = document.getElementById("banner");
const serverStatus = document.getElementById("server-status");
const serverInfo = document.getElementById("server-info");
const printerState = document.getElementById("printer-state");
const logFilter = document.getElementById("log-filter");
const logList = document.getElementById("log-list");

const DEFAULT_TAB = "instant";
const DEFAULT_PAPER = "80mm";
const LOG_SHOWN = 300;
const SERVER_LOGS = "__server__";

let state = null;
let queue = null;        // the print queue, from /api/queue
let selected = "total";
let refreshing = false;
let bannerTimer = null;
let logEntries = [];
let nextLogSeq = null;
let logView = "";        // key of what the log list currently shows
let imgUrl = null;       // receipt image URL currently requested
let imgFailed = null;    // receipt image URL that last failed to load
const cards = new Map();

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function api(path, options = {}) {
  const opts = { ...options, headers: { ...(options.headers || {}) } };
  if (opts.body && typeof opts.body !== "string") {
    opts.body = JSON.stringify(opts.body);
    opts.headers["Content-Type"] = "application/json";
  }
  const response = await fetch(path, opts);
  const text = await response.text();
  let data = {};
  try { data = text ? JSON.parse(text) : {}; } catch { data = { error: text }; }
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function showBanner(message) {
  bannerEl.textContent = message;
  bannerEl.classList.remove("hidden");
  if (bannerTimer) clearTimeout(bannerTimer);
  bannerTimer = setTimeout(() => bannerEl.classList.add("hidden"), 8000);
}

async function busy(button, fn) {
  if (button) button.disabled = true;
  try { await fn(); }
  catch (error) { showBanner(error.message); }
  finally { if (button) button.disabled = false; }
}

function setIfIdle(input, value) {
  if (document.activeElement !== input) input.checked = Boolean(value);
}

function setValueIfIdle(input, value) {
  if (document.activeElement === input) return;
  if (input.type === "checkbox") input.checked = Boolean(value);
  else input.value = value === null || value === undefined ? "" : String(value);
}

// ---- tabs ------------------------------------------------------------
// Tabs are discovered from the markup: every [role=tab] in the tablist
// with a data-tab name and aria-controls pointing at its panel. The URL
// hash (#about, #modules, ...) holds the current tab.

const tabs = [...document.querySelectorAll('.tabs [role="tab"]')];

function tabNames() {
  return tabs.map((tab) => tab.dataset.tab);
}

function tabFromHash() {
  const name = decodeURIComponent(location.hash.replace(/^#/, ""));
  return tabNames().includes(name) ? name : DEFAULT_TAB;
}

function showTab(name, { focus = false } = {}) {
  for (const tab of tabs) {
    const active = tab.dataset.tab === name;
    tab.setAttribute("aria-selected", active ? "true" : "false");
    tab.tabIndex = active ? 0 : -1;
    document.getElementById(tab.getAttribute("aria-controls")).hidden = !active;
    if (active && focus) tab.focus();
  }
}

// replace=true for arrow-key moves so they don't flood the history.
function goToTab(name, { focus = false, replace = false } = {}) {
  if (!tabNames().includes(name)) name = DEFAULT_TAB;
  if (location.hash !== `#${name}`) {
    if (replace) history.replaceState(null, "", `#${name}`);
    else history.pushState(null, "", `#${name}`);
  }
  showTab(name, { focus });
}

function bindTabs() {
  for (const [index, tab] of tabs.entries()) {
    tab.addEventListener("click", () => goToTab(tab.dataset.tab));
    tab.addEventListener("keydown", (event) => {
      let next = null;
      if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
      else if (event.key === "ArrowLeft") next = (index - 1 + tabs.length) % tabs.length;
      else if (event.key === "Home") next = 0;
      else if (event.key === "End") next = tabs.length - 1;
      if (next === null) return;
      event.preventDefault();
      goToTab(tabs[next].dataset.tab, { focus: true, replace: true });
    });
  }
  // In-page links such as <a data-goto="modules">.
  document.addEventListener("click", (event) => {
    const link = event.target.closest("[data-goto]");
    if (!link) return;
    event.preventDefault();
    goToTab(link.dataset.goto, { focus: true });
  });
  window.addEventListener("popstate", () => showTab(tabFromHash()));
  window.addEventListener("hashchange", () => showTab(tabFromHash()));
  showTab(tabFromHash());
}

// ---- module cards ----------------------------------------------------

const SIZE_CHOICES = [
  ["tiny", "Tiny (12px)"], ["small", "Small (16px)"], ["compact", "Compact (20px)"],
  ["body", "Normal (24px)"], ["large", "Large (30px)"], ["huge", "Huge (36px)"],
];
const LAYOUT_CHOICES = [
  ["single", "One column"], ["double", "Two columns"], ["triple", "Three columns"],
];

function schemaInput(schema, value, key, kind) {
  let input;
  if (schema.type === "bool") {
    input = document.createElement("input");
    input.type = "checkbox";
    input.checked = Boolean(value);
  } else if (schema.type === "select") {
    input = document.createElement("select");
    for (const choice of schema.choices || []) {
      const option = document.createElement("option");
      option.value = String(choice.value ?? choice);
      option.textContent = String(choice.label ?? choice.value ?? choice);
      input.append(option);
    }
    input.value = value === null || value === undefined ? "" : String(value);
  } else {
    input = document.createElement("input");
    input.type = schema.type === "int" ? "number" : "text";
    if (schema.min !== undefined) input.min = schema.min;
    if (schema.max !== undefined) input.max = schema.max;
    if (schema.max_length !== undefined) input.maxLength = schema.max_length;
    input.value = value === null || value === undefined ? "" : String(value);
    input.spellcheck = false;
  }
  input.dataset.key = key;
  input.dataset.kind = kind;
  input.dataset.schemaType = schema.type;
  input.dataset.optional = schema.optional ? "1" : "0";
  return input;
}

function field(labelText, input) {
  const wrap = make("label", "field");
  wrap.append(make("span", "", labelText), input);
  return wrap;
}

function outputLink(key, suffix, text) {
  const link = make("a", "", text);
  link.href = `/api/output/${encodeURIComponent(key)}${suffix}`;
  link.target = "_blank";
  link.rel = "noopener";
  return link;
}

function buildCard(module) {
  const root = make("article", "card");
  root.dataset.moduleId = module.id;

  const head = make("div", "card-head");
  const titleBox = make("div");
  const title = make("h2", "", module.name);
  const desc = make("p", "desc", module.description);
  titleBox.append(title, desc);
  const toggleLabel = make("label", "switch");
  const enabled = document.createElement("input");
  enabled.type = "checkbox";
  enabled.className = "mod-enabled";
  toggleLabel.append(enabled, document.createTextNode("Enabled"));
  head.append(titleBox, toggleLabel);

  const badges = make("div", "badges");
  const badge = make("span", "badge never", "never");
  const meta = make("span", "meta", "");
  badges.append(badge, meta);

  const fields = make("div", "fields");
  const interval = document.createElement("input");
  interval.type = "number";
  interval.min = "5";
  interval.max = "604800";
  interval.dataset.key = "interval_seconds";
  interval.dataset.kind = "interval";
  fields.append(field("Interval (seconds)", interval));

  const fieldEntries = [];
  for (const [key, schema] of Object.entries(module.limits_schema || {})) {
    const input = schemaInput(schema, module.limits[key], key, "limit");
    fields.append(field(schema.label || key, input));
    fieldEntries.push({ input, schema, kind: "limit", key });
  }
  for (const [key, schema] of Object.entries(module.options_schema || {})) {
    const input = schemaInput(schema, module.options[key], key, "option");
    fields.append(field(schema.label || key, input));
    fieldEntries.push({ input, schema, kind: "option", key });
  }

  const styleInputs = {};
  for (const [key, label, choices] of [
    ["size", "Print size", SIZE_CHOICES],
    ["layout", "Layout", LAYOUT_CHOICES],
  ]) {
    const select = document.createElement("select");
    select.append(new Option("Use default", "default"));
    for (const [value, text] of choices) select.append(new Option(text, value));
    select.value = (module.style && module.style[key]) || "default";
    fields.append(field(label, select));
    styleInputs[key] = select;
  }

  const actions = make("div", "actions");
  const save = make("button", "", "Save");
  save.type = "button";
  const run = make("button", "secondary", "Run now");
  run.type = "button";
  const links = make("span", "links");
  links.append(outputLink(module.id, "", "Text"), outputLink(module.id, ".png", "Image"));
  actions.append(save, run, links);

  const error = make("p", "card-error", "");
  const note = make("p", "card-note", "");
  const details = make("details");
  details.append(make("summary", "", "Debug output"));
  details.append(make("h3", "", "Latest receipt"));
  const output = make("pre", "module-output", "");
  details.append(output);
  const showLogs = make("button", "linkish", "Show logs for this module");
  showLogs.type = "button";
  details.append(showLogs);

  root.append(head, badges, fields, actions, error, note, details);
  modulesEl.append(root);

  const entry = {
    root, title, desc, enabled, badge, meta, interval,
    fieldEntries, styleInputs, save, run, error, note, output, module, busy: false,
  };
  cards.set(module.id, entry);

  enabled.addEventListener("change", () => {
    busy(save, async () => {
      await api(`/api/modules/${encodeURIComponent(module.id)}`, {
        method: "PATCH", body: { enabled: enabled.checked },
      });
      await refresh();
    });
  });

  save.addEventListener("click", () => {
    busy(save, async () => {
      await api(`/api/modules/${encodeURIComponent(module.id)}`, {
        method: "PATCH", body: collectPatch(entry),
      });
      await refresh();
    });
  });

  run.addEventListener("click", () => {
    busy(run, async () => {
      const result = await api(`/api/modules/${encodeURIComponent(module.id)}/run`, {
        method: "POST", body: {},
      });
      if (!result.ok) showBanner(`${module.name}: ${result.error}`);
      else if (result.print_skipped) showBanner(`${module.name}: not printed (${result.print_skipped})`);
      else if (result.job && result.job.needs_approval) showBanner(`${module.name}: ${heldNotice(result.job)}`);
      await refresh();
    });
  });

  showLogs.addEventListener("click", () => {
    logFilter.value = module.id;
    renderLogs();
    goToTab("printer", { focus: true });
  });

  return entry;
}

function readValue(input, schema) {
  if (schema.type === "bool") return input.checked;
  if (schema.type === "int") {
    if (input.value === "") return schema.optional ? null : 0;
    return Number(input.value);
  }
  return input.value;
}

function collectPatch(entry) {
  const patch = {
    interval_seconds: Number(entry.interval.value),
    limits: {},
    options: {},
    style: {
      size: entry.styleInputs.size.value,
      layout: entry.styleInputs.layout.value,
    },
  };
  for (const item of entry.fieldEntries) {
    const value = readValue(item.input, item.schema);
    if (item.kind === "limit") patch.limits[item.key] = value;
    else patch.options[item.key] = value;
  }
  return patch;
}

function updateCard(entry, module) {
  entry.module = module;
  entry.title.textContent = module.name;
  entry.desc.textContent = module.description;
  setIfIdle(entry.enabled, module.enabled);
  const runtime = module.runtime;
  let label = "never";
  let badgeClass = "badge never";
  if (runtime.running) { label = "running"; badgeClass = "badge running"; }
  else if (runtime.last_ok === true) { label = "ok"; badgeClass = "badge ok"; }
  else if (runtime.last_ok === false) { label = "error"; badgeClass = "badge error"; }
  entry.badge.textContent = label;
  entry.badge.className = badgeClass;
  const parts = [];
  if (runtime.last_run_at) parts.push(`last ${runtime.last_run_at}`);
  parts.push(`${runtime.run_count} run${runtime.run_count === 1 ? "" : "s"}`);
  if (runtime.next_due_seconds !== null && runtime.next_due_seconds !== undefined) {
    parts.push(`next in ${runtime.next_due_seconds}s`);
  }
  if (runtime.consecutive_failures) {
    parts.push(`${runtime.consecutive_failures} failure(s), backoff ${runtime.effective_interval_seconds}s`);
  }
  entry.meta.textContent = parts.join(" · ");
  setValueIfIdle(entry.interval, module.interval_seconds);
  for (const item of entry.fieldEntries) {
    const value = item.kind === "limit" ? module.limits[item.key] : module.options[item.key];
    setValueIfIdle(item.input, value);
  }
  for (const [key, select] of Object.entries(entry.styleInputs)) {
    setValueIfIdle(select, (module.style && module.style[key]) || "default");
  }
  entry.error.textContent = runtime.print_error
    ? `print failed: ${runtime.print_error}`
    : runtime.last_error || "";
  entry.note.textContent = runtime.print_skipped ? `Not printed: ${runtime.print_skipped}` : "";
  entry.output.textContent = module.output.text || "No output yet.";
}

// ---- server, printer, simulator --------------------------------------

function updateServer() {
  const server = state.server;
  const bits = [
    `v${server.version}`,
    `up ${server.uptime_seconds}s`,
    server.scheduler_running ? "scheduler on" : "scheduler off",
  ];
  if (server.scheduler_running && server.last_tick_age_seconds !== null) {
    bits.push(`tick ${server.last_tick_age_seconds}s ago`);
  }
  if (server.scheduler_stale) bits.push("SCHEDULER STALLED");
  const errors = state.registry_errors || [];
  if (errors.length) bits.push(`${errors.length} quarantined module(s)`);
  serverStatus.textContent = bits.join(" · ");
  serverStatus.title = errors.map((item) => `${item.module}: ${item.error}`).join("\n");
  serverStatus.classList.toggle("error", Boolean(server.scheduler_stale));

  const scheduler = [server.scheduler_running ? "running" : "stopped"];
  if (server.scheduler_running && server.last_tick_age_seconds !== null) {
    scheduler.push(`last tick ${server.last_tick_age_seconds}s ago`);
  }
  if (server.scheduler_stale) scheduler.push("STALLED");
  const rows = [
    ["Version", server.version],
    ["Address", server.host && server.port ? `${server.host}:${server.port}` : ""],
    ["Uptime", `${server.uptime_seconds}s`],
    ["Scheduler", scheduler.join(" · ")],
    ["Modules", `${state.modules.length} loaded, ${state.modules.filter((m) => m.enabled).length} enabled`],
    ["Config", server.config_path],
    ["Modules dir", server.modules_dir],
  ];
  for (const item of errors) rows.push(["Quarantined", `${item.module}: ${item.error}`]);
  serverInfo.replaceChildren();
  for (const [key, value] of rows) {
    if (value === undefined || value === null || value === "") continue;
    serverInfo.append(make("dt", "", key), make("dd", "", String(value)));
  }
}

function updatePrinter() {
  const printer = state.printer;
  setIfIdle(document.getElementById("printer-enabled"), printer.enabled);
  setIfIdle(document.getElementById("printer-auto"), printer.auto_print);
  setValueIfIdle(document.getElementById("printer-paper"), printer.paper || DEFAULT_PAPER);
  setValueIfIdle(document.getElementById("printer-device"), printer.device);
  setValueIfIdle(document.getElementById("printer-queue"), printer.cups_queue);
  setValueIfIdle(document.getElementById("printer-warn"), printer.warn_length_mm / 1000);
  setValueIfIdle(document.getElementById("printer-expiry"), printer.job_expiry_hours);
  setValueIfIdle(document.getElementById("printer-module-size"), printer.module_size);
  setValueIfIdle(document.getElementById("printer-module-layout"), printer.module_layout);
  const target = printer.cups_queue ? `CUPS queue ${printer.cups_queue}` : printer.device;
  const bits = [printer.enabled ? `printing to ${target}` : "simulator only"];
  if (printer.paper) bits.push(printer.width_px ? `${printer.paper} paper, ${printer.width_px}px` : `${printer.paper} paper`);
  if (printer.last_print_at) bits.push(`last print ${printer.last_print_at}`);
  if (printer.disabled_reason) bits.push(printer.disabled_reason);
  if (printer.last_error) bits.push(`error: ${printer.last_error}`);
  printerState.textContent = bits.join(" · ");
}

// Shows the image at url, or the placeholder when url is null or the image
// failed to load. Only touches img.src when the URL changes, so polling
// doesn't reload (and flicker) the same receipt.
function showReceipt(url, emptyText) {
  receiptEmpty.textContent = emptyText;
  if (!url || url === imgFailed) {
    receiptImg.hidden = true;
    receiptEmpty.hidden = false;
    return;
  }
  if (url !== imgUrl) {
    imgUrl = url;
    receiptImg.src = url;
  }
  // Keep showing the previous image until the new one has loaded.
  if (receiptImg.complete && receiptImg.naturalWidth > 0) {
    receiptImg.hidden = false;
    receiptEmpty.hidden = true;
  }
}

function bindReceiptImage() {
  receiptImg.addEventListener("load", () => {
    if (receiptImg.src.endsWith(imgUrl)) imgFailed = null;
    receiptImg.hidden = false;
    receiptEmpty.hidden = true;
  });
  receiptImg.addEventListener("error", () => {
    imgFailed = imgUrl;
    receiptImg.hidden = true;
    receiptEmpty.hidden = false;
  });
}

function updateSimulator() {
  const ids = state.modules.map((module) => module.id);
  const wanted = ["total", ...ids];
  const existing = [...simSelect.options].map((option) => option.value);
  if (existing.join(",") !== wanted.join(",")) {
    simSelect.replaceChildren();
    simSelect.append(new Option("Total output", "total"));
    for (const module of state.modules) simSelect.append(new Option(module.name, module.id));
  }
  if (!wanted.includes(selected)) selected = "total";
  simSelect.value = selected;

  let generatedAt = null;
  let empty = "";
  let meta = "";
  if (selected === "total") {
    generatedAt = state.total.generated_at;
    empty = "No output from enabled modules.";
    meta = `${state.total.module_ids.length} enabled module(s) · ${generatedAt || "no output yet"}`;
  } else {
    const module = state.modules.find((item) => item.id === selected);
    if (module) {
      generatedAt = module.output.generated_at;
      empty = "No output yet for this module.";
      meta = generatedAt || "no output yet";
    }
  }
  const key = encodeURIComponent(selected);
  const url = generatedAt ? `/api/output/${key}.png?v=${encodeURIComponent(generatedAt)}` : null;
  showReceipt(url, empty);
  receiptImg.alt = `Receipt preview: ${simSelect.selectedOptions[0]?.textContent || selected}`;
  simText.href = `/api/output/${key}`;
  simMeta.textContent = meta;
}

// ---- logs -------------------------------------------------------------

function updateLogFilter() {
  const wanted = [["", "All logs"], [SERVER_LOGS, "Server"]];
  for (const module of state.modules) wanted.push([module.id, module.name]);
  const existing = [...logFilter.options].map((option) => option.value);
  if (existing.join(",") === wanted.map(([value]) => value).join(",")) return;
  const current = logFilter.value;
  logFilter.replaceChildren();
  for (const [value, label] of wanted) logFilter.append(new Option(label, value));
  logFilter.value = wanted.some(([value]) => value === current) ? current : "";
}

function renderLogs() {
  const filter = logFilter.value;
  const last = logEntries.length ? logEntries[logEntries.length - 1].seq : 0;
  const view = `${filter}|${last}|${logEntries.length}`;
  if (view === logView) return;
  logView = view;

  let shown = logEntries;
  if (filter === SERVER_LOGS) shown = shown.filter((item) => !item.module);
  else if (filter) shown = shown.filter((item) => item.module === filter);
  shown = shown.slice(-LOG_SHOWN);

  const atBottom = logList.scrollHeight - logList.scrollTop - logList.clientHeight < 8;
  logList.replaceChildren();
  for (const item of shown) {
    const li = make("li", `lvl-${item.level}`);
    const source = item.module ? ` [${item.module}]` : "";
    li.append(
      document.createTextNode(`${item.ts} `),
      make("span", "lvl", item.level),
      document.createTextNode(`${source} ${item.message}`),
    );
    logList.append(li);
  }
  if (!shown.length) logList.append(make("li", "", "No logs yet."));
  if (atBottom) logList.scrollTop = logList.scrollHeight;
}

async function refreshLogs() {
  const since = nextLogSeq === null ? 0 : nextLogSeq;
  const data = await api(`/api/logs?since=${since}`);
  const entries = data.entries || [];
  if (entries.length) {
    logEntries.push(...entries);
    if (logEntries.length > 2000) logEntries = logEntries.slice(-2000);
  }
  nextLogSeq = data.next === undefined ? since : data.next;
}

// ---- polling ------------------------------------------------------------

function updateAll() {
  updateServer();
  updatePrinter();
  updateSettings();

  const seen = new Set();
  for (const module of state.modules) {
    seen.add(module.id);
    const entry = cards.get(module.id) || buildCard(module);
    updateCard(entry, module);
  }
  for (const [id, entry] of cards) {
    if (!seen.has(id)) {
      entry.root.remove();
      cards.delete(id);
    }
  }
  updateSimulator();
  updateQueue();
  updateInstant();
  updateLogFilter();
  renderLogs();
}

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    state = await api("/api/state");
    queue = await api("/api/queue");
    await refreshLogs();
    await refreshSelections();
    updateAll();
  } catch (error) {
    serverStatus.textContent = "server unreachable";
    serverStatus.classList.add("error");
    showBanner(error.message);
  } finally {
    refreshing = false;
  }
}

function bindPrinterControls() {
  const save = document.getElementById("printer-save");
  const test = document.getElementById("printer-test");
  save.addEventListener("click", () => {
    busy(save, async () => {
      await api("/api/printer", {
        method: "PATCH",
        body: {
          enabled: document.getElementById("printer-enabled").checked,
          auto_print: document.getElementById("printer-auto").checked,
          paper: document.getElementById("printer-paper").value,
          device: document.getElementById("printer-device").value,
          cups_queue: document.getElementById("printer-queue").value.trim(),
          warn_length_mm: Math.round(Number(document.getElementById("printer-warn").value) * 1000),
          job_expiry_hours: Number(document.getElementById("printer-expiry").value),
          module_size: document.getElementById("printer-module-size").value,
          module_layout: document.getElementById("printer-module-layout").value,
        },
      });
      await refresh();
    });
  });
  test.addEventListener("click", () => {
    busy(test, async () => {
      const result = await api("/api/printer/test", { method: "POST", body: {} });
      showBanner(queuedNotice(result.job));
      await refresh();
    });
  });
}

// ---- instant print ---------------------------------------------------
// ---- long prints -----------------------------------------------------
// Instant text and web pages print whole. A print longer than the
// printer's warning limit asks first; a confirmed print is sent with
// confirmed: true so the queue does not hold it for approval again.
const confirmDialog = document.getElementById("confirm-print");
const confirmText = document.getElementById("confirm-print-text");

function paperLength(mm) {
  return mm >= 1000 ? `${(mm / 1000).toFixed(1)} m` : `${Math.max(1, Math.round(mm / 10))} cm`;
}

function warnLimit() {
  return state && state.printer.warn_length_mm ? state.printer.warn_length_mm : 2500;
}

// Resolves "ok" for a short print, "confirmed" when the operator agreed to
// a long one, or null when they cancelled. ``what`` names the print, e.g.
// "This page"; ``print`` has chars and paper_mm.
function confirmLongPrint(what, print) {
  if (print.paper_mm <= warnLimit()) return Promise.resolve("ok");
  confirmText.textContent =
    `${what} is ${print.chars.toLocaleString()} characters long and will use ` +
    `about ${paperLength(print.paper_mm)} of paper, over the ` +
    `${paperLength(warnLimit())} limit. Print all of it?`;
  confirmDialog.returnValue = "";
  confirmDialog.showModal();
  return new Promise((resolve) => {
    confirmDialog.addEventListener(
      "close",
      () => resolve(confirmDialog.returnValue === "print" ? "confirmed" : null),
      { once: true },
    );
  });
}

function heldNotice(job) {
  return `job ${job.id} is ${paperLength(job.length_mm)} long and waits for approval on the Queue tab`;
}

function queuedNotice(job) {
  if (job.needs_approval) return `Queued, but ${heldNotice(job)}.`;
  const ahead = queue ? queue.pending.filter((item) => item.id !== job.id).length : 0;
  const wait = queue && queue.blocked ? ` (${queue.blocked})` : "";
  return `Queued as job ${job.id}${ahead ? `, ${ahead} ahead of it` : ""}${wait}.`;
}

const INSTANT_DRAFT_KEY = "gpta.instant";
const instantText = document.getElementById("instant-text");
const instantSize = document.getElementById("instant-size");
const instantLayout = document.getElementById("instant-layout");
const instantFormat = document.getElementById("instant-format");
const instantImg = document.getElementById("instant-img");
const instantEmpty = document.getElementById("instant-empty");
const instantNote = document.getElementById("instant-note");
let instantTimer = null;
let instantSeq = 0;      // drops preview responses that arrive out of order
let instantPaper = null; // paper width the preview was drawn for
let instantShown = null; // the last preview, with the request it answers
// Pictures added to the print, in order: the server's id, and the shrunk
// picture itself (shown as a thumbnail, and sent again if the server has
// forgotten it, after a restart say).
let instantPictures = [];
const instantPictureList = document.getElementById("instant-picture-list");

function instantBody() {
  return {
    text: instantText.value,
    size: instantSize.value,
    layout: instantLayout.value,
    format: instantFormat.value,
    pictures: instantPictures.map((picture) => picture.id),
  };
}

function hasInstantContent() {
  return Boolean(instantText.value.trim()) || instantPictures.length > 0;
}

// Calls an Instant endpoint; if the server no longer has the pictures,
// sends them again and retries once.
async function instantApi(path, extra = {}) {
  try {
    return await api(path, { method: "POST", body: { ...instantBody(), ...extra } });
  } catch (error) {
    if (!/no longer loaded/.test(error.message) || !instantPictures.length) throw error;
    for (const picture of instantPictures) {
      picture.id = (await api("/api/pictures", { method: "POST", body: { data: picture.data } })).id;
    }
    return api(path, { method: "POST", body: { ...instantBody(), ...extra } });
  }
}

function renderInstantPictures() {
  instantPictureList.replaceChildren();
  instantPictures.forEach((picture, index) => {
    const item = make("li");
    const thumb = make("img");
    thumb.src = picture.data;
    thumb.alt = `Picture ${index + 1}`;
    const remove = make("button", "secondary", "×");
    remove.type = "button";
    remove.title = "Remove this picture";
    remove.setAttribute("aria-label", `Remove picture ${index + 1}`);
    remove.addEventListener("click", () => {
      instantPictures = instantPictures.filter((item) => item !== picture);
      renderInstantPictures();
      scheduleInstantPreview();
    });
    item.append(thumb, remove);
    instantPictureList.append(item);
  });
}

async function addInstantPictures(files) {
  const images = [...files].filter((file) => file.type.startsWith("image/"));
  if (!images.length) return;
  instantNote.textContent = `Adding ${images.length} picture${images.length === 1 ? "" : "s"}...`;
  try {
    for (const file of images) {
      if (instantPictures.length >= 10) throw new Error("At most 10 pictures per print.");
      const data = await shrinkPicture(file);
      const added = await api("/api/pictures", { method: "POST", body: { data } });
      instantPictures.push({ id: added.id, data });
      renderInstantPictures();
    }
    instantNote.textContent = "";
  } catch (error) {
    instantNote.textContent = "";
    showBanner(error.message);
  }
  scheduleInstantPreview();
}

function pictureNote(note) {
  if (!note || !note.found) return "";
  const printed = `${note.printed} picture${note.printed === 1 ? "" : "s"}`;
  return note.failed ? ` · ${printed} (${note.failed} could not be loaded)` : ` · ${printed}`;
}

function saveInstantDraft() {
  try { localStorage.setItem(INSTANT_DRAFT_KEY, JSON.stringify(instantBody())); } catch { /* private mode */ }
}

function loadInstantDraft() {
  try {
    const draft = JSON.parse(localStorage.getItem(INSTANT_DRAFT_KEY) || "null");
    if (draft && typeof draft.text === "string") instantText.value = draft.text;
    const saved = [
      [instantSize, draft && draft.size],
      [instantLayout, draft && draft.layout],
      [instantFormat, draft && draft.format],
    ];
    for (const [select, value] of saved) {
      if ([...select.options].some((o) => o.value === value)) select.value = value;
    }
  } catch { /* nothing saved */ }
}

function showInstantCount(preview) {
  const chars = `${instantText.value.length.toLocaleString()} characters`;
  document.getElementById("instant-count").textContent = preview
    ? `${chars}${pictureNote(preview.pictures)} · about ${paperLength(preview.paper_mm)} of paper`
    : chars;
}

// The preview for the current text and settings, fetched if needed.
async function currentInstantPreview() {
  const body = instantBody();
  const key = JSON.stringify(body);
  if (instantShown && instantShown.key === key) return instantShown.preview;
  const preview = await instantApi("/api/instant/preview");
  instantShown = { key: JSON.stringify(instantBody()), preview };
  return preview;
}

async function updateInstantPreview() {
  const seq = ++instantSeq;
  showInstantCount(null);
  if (!hasInstantContent()) {
    instantImg.hidden = true;
    instantEmpty.hidden = false;
    return;
  }
  try {
    const preview = await currentInstantPreview();
    if (seq !== instantSeq) return;
    instantImg.src = preview.png;
    instantImg.hidden = false;
    instantEmpty.hidden = true;
    showInstantCount(preview);
  } catch (error) {
    if (seq === instantSeq) showBanner(error.message);
  }
}

function scheduleInstantPreview() {
  saveInstantDraft();
  clearTimeout(instantTimer);
  instantTimer = setTimeout(updateInstantPreview, 300);
}

function updateInstant() {
  const printer = state.printer;
  const disabled = "The printer is disabled. Turn it on in the Printer tab to print.";
  if (!printer.enabled) instantNote.textContent = disabled;
  else if (instantNote.textContent === disabled) instantNote.textContent = "";
  // Re-draw the preview when the paper width changes.
  if (instantPaper !== null && instantPaper !== printer.width_px) scheduleInstantPreview();
  instantPaper = printer.width_px;
}

function bindInstant() {
  loadInstantDraft();
  instantText.addEventListener("input", scheduleInstantPreview);
  instantSize.addEventListener("change", scheduleInstantPreview);
  instantLayout.addEventListener("change", scheduleInstantPreview);
  instantFormat.addEventListener("change", scheduleInstantPreview);
  const print = document.getElementById("instant-print");
  print.addEventListener("click", () => {
    busy(print, async () => {
      if (!hasInstantContent()) throw new Error("Nothing to print yet.");
      const answer = await confirmLongPrint("This print", await currentInstantPreview());
      if (!answer) return;
      const result = await instantApi("/api/instant/print", { confirmed: answer === "confirmed" });
      await refresh();
      instantNote.textContent = queuedNotice(result.job);
    });
  });
  const pictureFile = document.getElementById("instant-picture-file");
  document.getElementById("instant-add-picture").addEventListener("click", () => pictureFile.click());
  pictureFile.addEventListener("change", () => {
    addInstantPictures(pictureFile.files);
    pictureFile.value = "";
  });
  instantText.addEventListener("paste", (event) => {
    const files = [...(event.clipboardData ? event.clipboardData.files : [])];
    if (!files.some((file) => file.type.startsWith("image/"))) return;
    // A copied picture alone: add it. With text alongside, paste the text too.
    if (!event.clipboardData.getData("text/plain")) event.preventDefault();
    addInstantPictures(files);
  });
  const editor = instantText.closest(".instant-editor");
  editor.addEventListener("dragover", (event) => {
    if (![...event.dataTransfer.types].includes("Files")) return;
    event.preventDefault();
    editor.classList.add("dropping");
  });
  editor.addEventListener("dragleave", () => editor.classList.remove("dropping"));
  editor.addEventListener("drop", (event) => {
    editor.classList.remove("dropping");
    if (!event.dataTransfer.files.length) return;
    event.preventDefault();
    addInstantPictures(event.dataTransfer.files);
  });
  document.getElementById("instant-clear").addEventListener("click", () => {
    instantText.value = "";
    instantPictures = [];
    renderInstantPictures();
    scheduleInstantPreview();
    instantText.focus();
  });
  updateInstantPreview();
}

// ---- reader mode -----------------------------------------------------
// Whole pages print; long ones ask first (see confirmLongPrint).
const readerUrl = document.getElementById("reader-url");
const readerSize = document.getElementById("reader-size");
const readerLayout = document.getElementById("reader-layout");
const readerImg = document.getElementById("reader-img");
const readerEmpty = document.getElementById("reader-empty");
const readerMeta = document.getElementById("reader-meta");
const readerNote = document.getElementById("reader-note");
const readerPrint = document.getElementById("reader-print");
let readerPage = null; // the fetched page the preview shows; printed as-is

function readerSummary(page) {
  const chars = page.chars < page.total
    ? `the first ${page.chars.toLocaleString()} of ${page.total.toLocaleString()} characters`
    : `${page.chars.toLocaleString()} characters`;
  return `${chars} · about ${paperLength(page.paper_mm)} of paper`;
}

function showReaderPage(page) {
  readerPage = page;
  readerImg.src = page.png;
  readerImg.hidden = false;
  readerEmpty.hidden = true;
  readerPrint.disabled = false;
  readerMeta.textContent = `${page.title || page.url} · ${readerSummary(page)}${pictureNote(page.pictures)}`;
}

function bindReader() {
  const fetchButton = document.getElementById("reader-fetch");
  const fetchPage = (button = fetchButton) => busy(button, async () => {
    const url = readerUrl.value.trim();
    if (!url) throw new Error("Paste a page URL first.");
    readerMeta.textContent = "Fetching...";
    readerNote.textContent = "";
    try {
      showReaderPage(await api("/api/reader/fetch", {
        method: "POST",
        body: {
          url, size: readerSize.value, layout: readerLayout.value,
          pictures: document.getElementById("reader-pictures").checked,
        },
      }));
    } catch (error) {
      readerMeta.textContent = "";
      throw error;
    }
  });
  fetchButton.addEventListener("click", () => fetchPage());
  readerUrl.addEventListener("keydown", (event) => {
    if (event.key === "Enter") fetchPage();
  });
  // Re-fetch so the preview matches the new size (only after a fetch).
  for (const select of [readerSize, readerLayout, document.getElementById("reader-pictures")]) {
    select.addEventListener("change", () => { if (readerPage) fetchPage(); });
  }
  readerPrint.addEventListener("click", () => {
    busy(readerPrint, async () => {
      if (!readerPage) throw new Error("Fetch a page first.");
      const page = readerPage;
      const answer = await confirmLongPrint("This page", page);
      if (!answer) return;
      const result = await api("/api/reader/print", {
        method: "POST",
        body: {
          id: page.id, size: readerSize.value, layout: readerLayout.value,
          confirmed: answer === "confirmed",
        },
      });
      await refresh();
      readerNote.textContent = queuedNotice(result.job);
    });
  });
}

// ---- print queue -----------------------------------------------------

const queueChip = document.getElementById("queue-chip");
const queuePause = document.getElementById("queue-pause");
const queueMargins = document.getElementById("queue-margins");
const SOURCE_NAMES = { instant: "Instant print", reader: "Web page", test: "Test page" };
let queueView = "";      // what the queue lists currently show

function sourceName(source) {
  if (SOURCE_NAMES[source]) return SOURCE_NAMES[source];
  const module = state && state.modules.find((item) => item.id === source);
  return module ? module.name : source;
}

function shortTime(iso) {
  return iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
}

async function queuePost(path, body = {}) {
  queue = await api(`/api/queue/${path}`, { method: "POST", body });
  await refresh();
}

function jobButton(label, title, action) {
  const button = make("button", "secondary", label);
  button.type = "button";
  button.title = title;
  button.addEventListener("click", () => busy(button, action));
  return button;
}

function jobRow(job, where, index, count) {
  const row = make("li", job.needs_approval ? "held" : "");
  const what = make("span", "job-what");
  what.append(make("b", "", `#${job.id} ${sourceName(job.source)}`));
  const bits = [paperLength(job.length_mm), job.kind === "auto" ? "automatic" : "manual"];
  if (where === "pending") bits.push(`queued ${shortTime(job.created_at)}`);
  if (where === "current") bits.push(`started ${shortTime(job.started_at)}`);
  if (where === "history") bits.push(`${job.state} ${shortTime(job.finished_at)}`);
  if (job.needs_approval) bits.push(`over the ${paperLength(queue.warn_length_mm)} limit: needs approval`);
  if (job.error && job.error !== "cancelled") bits.push(job.error);
  what.append(make("span", "job-meta", bits.join(" · ")));
  const actions = make("span", "job-actions");
  const id = job.id;
  if (where === "pending") {
    if (job.needs_approval) {
      actions.append(jobButton("Approve", "Print this job despite its length", () => queuePost(`${id}/approve`)));
    }
    if (index > 0) {
      actions.append(
        jobButton("Top", "Print this job next", () => queuePost(`${id}/move`, { to: "top" })),
        jobButton("Up", "Move up", () => queuePost(`${id}/move`, { to: "up" })),
      );
    }
    if (index < count - 1) {
      actions.append(jobButton("Down", "Move down", () => queuePost(`${id}/move`, { to: "down" })));
    }
    actions.append(jobButton("Cancel", "Remove this job", () => queuePost(`${id}/cancel`)));
  } else if (where === "current") {
    actions.append(jobButton("Stop", "Stop this print as soon as the printer allows", () => queuePost(`${id}/cancel`)));
  } else if (job.can_retry) {
    actions.append(jobButton("Retry", "Queue this job again", () => queuePost(`${id}/retry`)));
  }
  if (where !== "history" || job.can_retry) {
    const link = make("a", "", "Image");
    link.href = `/api/queue/${id}.png`;
    link.target = "_blank";
    link.rel = "noopener";
    actions.append(link);
  }
  row.append(what, actions);
  return row;
}

function fillJobs(listId, jobs, where, emptyText) {
  const list = document.getElementById(listId);
  list.replaceChildren();
  if (!jobs.length) list.append(make("li", "empty", emptyText));
  jobs.forEach((job, index) => list.append(jobRow(job, where, index, jobs.length)));
}

function updateQueue() {
  if (!queue) return;
  const pending = queue.pending.length;
  const bits = [];
  if (queue.paused) bits.push("PRINTING PAUSED");
  else if (queue.current) bits.push("printing");
  else if (queue.blocked) bits.push("queue held");
  else bits.push("queue idle");
  if (pending) bits.push(`${pending} waiting`);
  queueChip.textContent = bits.join(" · ");
  queueChip.title = queue.blocked || "";
  queueChip.classList.toggle("error", Boolean(queue.paused || queue.blocked));
  queuePause.textContent = queue.paused ? "Resume printing" : "Pause printing";
  queuePause.classList.toggle("paused", queue.paused);
  queueMargins.textContent = `Margins: ${queue.wide_margins ? "on" : "off"}`;
  queueMargins.classList.toggle("on", Boolean(queue.wide_margins));
  queueMargins.setAttribute("aria-pressed", String(Boolean(queue.wide_margins)));
  document.getElementById("tab-queue").textContent = pending ? `Queue (${pending})` : "Queue";

  document.getElementById("queue-blocked").textContent = queue.blocked
    ? `Queue held: ${queue.blocked}` : "";
  const used = queue.history
    .filter((job) => job.state === "done")
    .reduce((sum, job) => sum + job.length_mm, 0);
  const summary = [
    state.printer.enabled ? "printer on" : "printer off: prints are refused, not queued",
    `approval needed over ${paperLength(queue.warn_length_mm)}`,
  ];
  if (used) summary.push(`${paperLength(used)} printed in the recent jobs below`);
  document.getElementById("queue-state").textContent = summary.join(" · ");
  document.getElementById("queue-clear").disabled = !pending;

  // Rebuild the lists only when something changed, so buttons keep focus.
  const view = JSON.stringify([queue.current, queue.pending, queue.history, queue.warn_length_mm]);
  if (view === queueView) return;
  queueView = view;
  fillJobs("queue-current", queue.current ? [queue.current] : [], "current", "Nothing is printing.");
  fillJobs("queue-pending", queue.pending, "pending", "No jobs waiting.");
  fillJobs("queue-history", queue.history, "history", "Nothing printed yet.");
}

function bindQueue() {
  queuePause.addEventListener("click", () => {
    busy(queuePause, () => queuePost(queue && queue.paused ? "resume" : "pause"));
  });
  queueMargins.addEventListener("click", () => {
    busy(queueMargins, () => queuePost(queue && queue.wide_margins ? "no-margins" : "margins"));
  });
  const clear = document.getElementById("queue-clear");
  clear.addEventListener("click", () => {
    if (!queue || !queue.pending.length) return;
    if (!window.confirm(`Cancel all ${queue.pending.length} waiting job(s)?`)) return;
    busy(clear, () => queuePost("clear"));
  });
}

function bindSimulator() {
  simSelect.addEventListener("change", () => {
    selected = simSelect.value;
    if (state) updateSimulator();
  });
  bindReceiptImage();
}

// ---- settings: public address and the QR selection test ---------------
const selectImg = document.getElementById("select-img");
const selectEmpty = document.getElementById("select-empty");
let selectView = "";     // what the code list currently shows

function updateSettings() {
  setValueIfIdle(document.getElementById("server-public-url"), state.server.public_url);
  setValueIfIdle(document.getElementById("server-before-work"), state.server.before_work_time);
  updateImages();
}

// ---- image printing ----------------------------------------------------
// The form holds unsaved changes, so polling fills it only until the
// operator edits it (and again after Save or Undo). Every change previews
// with the form's values; nothing is kept until Save.
const imagePanel = document.getElementById("panel-settings");
const imageInputs = [...imagePanel.querySelectorAll("[data-key]")];
const imageImg = document.getElementById("image-img");
const imageEmpty = document.getElementById("image-empty");
const imageMeta = document.getElementById("image-meta");
const imageKind = document.getElementById("image-kind");
let imageSaved = null;     // settings as saved on the server
let imageEdited = false;   // the form differs from imageSaved
let imageUpload = null;    // the chosen picture, shrunk, as a data URL
let imagePreviewTimer = null;
let imagePreviewSeq = 0;
let imagePreviewed = false;

const DIFFUSION = ["floyd_steinberg", "atkinson", "stucki"];
const ALGORITHM_NOTES = {
  halftone: "Round dots that grow with the shade, like newsprint. Robust on thermal paper.",
  bayer: "A fine regular pattern. Even and quick, with a visible crosshatch.",
  floyd_steinberg: "Scattered dots with the most detail; single dots may print faintly.",
  atkinson: "Scattered dots with clean highlights and shadows; loses some tone at the ends.",
  stucki: "Scattered dots, smoother than Floyd-Steinberg; slowest.",
  threshold: "Each dot black or white by its shade alone. For line art and text.",
};

function imageValues() {
  const values = {};
  for (const input of imageInputs) {
    const key = input.dataset.key;
    if (input.type === "checkbox") values[key] = input.checked;
    else values[key] = input.dataset.number !== undefined || input.type === "number" || input.type === "range"
      ? Number(input.value) : input.value;
  }
  return values;
}

function sameSettings(a, b) {
  if (!a || !b) return false;
  return Object.keys(a).every((key) => a[key] === b[key]);
}

function fillImageForm(values) {
  for (const input of imageInputs) {
    const value = values[input.dataset.key];
    if (input.type === "checkbox") input.checked = Boolean(value);
    else input.value = String(value);
  }
  showImageControls();
}

function screenNote(cell, angle) {
  const spacing = angle === 45 ? cell * Math.SQRT2 : cell;
  const shades = (angle === 45 ? 4 * cell * cell : cell * cell) + 1;
  return `${Math.round(203 / spacing)} lines per inch, ${shades} shades.`;
}

function showImageControls() {
  const values = imageValues();
  for (const node of imagePanel.querySelectorAll("[data-for]")) {
    node.hidden = !node.dataset.for.split(" ").includes(values.algorithm);
  }
  let note = ALGORITHM_NOTES[values.algorithm] || "";
  if (values.algorithm === "halftone") note += ` ${screenNote(values.halftone_cell, values.halftone_angle)}`;
  document.getElementById("image-algorithm-note").textContent = note;
  const show = (key, text) => { document.getElementById(`image-${key}-value`).textContent = text; };
  show("diffusion", `${values.diffusion}%`);
  show("threshold", String(values.threshold));
  show("brightness", values.brightness > 0 ? `+${values.brightness}` : String(values.brightness));
  show("contrast", values.contrast > 0 ? `+${values.contrast}` : String(values.contrast));
  show("gamma", values.gamma.toFixed(2));
  show("sharpen", `${values.sharpen}%`);
  document.getElementById("image-revert").disabled = !imageEdited;
}

function updateImages() {
  if (!state.images) return;
  const saved = JSON.stringify(state.images);
  if (!imageEdited && saved !== JSON.stringify(imageSaved)) {
    imageSaved = state.images;
    fillImageForm(imageSaved);
    imagePreviewed = false;
  }
  if (!imagePreviewed && !document.getElementById("panel-settings").hidden) schedulePreview(0);
}

function imageBody(print) {
  const body = { image: imageKind.value, settings: imageValues(), print };
  if (imageKind.value === "upload") body.upload = imageUpload;
  return body;
}

function showImageResult(result) {
  imageImg.src = result.png;
  imageImg.hidden = false;
  imageEmpty.hidden = true;
  imageImg.onload = () => {
    const zoom = document.getElementById("image-zoom").checked;
    imageImg.style.width = zoom ? `${imageImg.naturalWidth * 2}px` : `${imageImg.naturalWidth}px`;
  };
  imageMeta.textContent = `${result.height_px} dots tall, about ${paperLength(result.paper_mm)} of paper.`;
}

function schedulePreview(delay = 250) {
  imagePreviewed = true;
  if (imagePreviewTimer) clearTimeout(imagePreviewTimer);
  imagePreviewTimer = setTimeout(previewImage, delay);
}

async function previewImage() {
  if (imageKind.value === "upload" && !imageUpload) {
    imageImg.hidden = true;
    imageEmpty.hidden = false;
    imageEmpty.textContent = "Choose a picture to preview it.";
    imageMeta.textContent = "";
    return;
  }
  const seq = ++imagePreviewSeq;
  try {
    const result = await api("/api/images/test", { method: "POST", body: imageBody(false) });
    if (seq === imagePreviewSeq) showImageResult(result);
  } catch (error) {
    if (seq === imagePreviewSeq) showBanner(error.message);
  }
}

// Shrinks a picture to at most twice the paper width (plenty to dither
// from) and re-encodes it as JPEG on white, so uploads stay small. The file
// is read as a data: URL because the console's Content-Security-Policy
// allows images only from the server and data: URLs (not blob: URLs).
const UPLOAD_MAX_CHARS = 900 * 1024; // the server takes 1 MB request bodies

function readAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error("That file could not be read."));
    reader.readAsDataURL(file);
  });
}

async function shrinkPicture(file) {
  const source = await readAsDataUrl(file);
  const img = new Image();
  await new Promise((resolve, reject) => {
    img.onload = resolve;
    img.onerror = () => reject(new Error("That file is not a picture this browser can open."));
    img.src = source;
  });
  const paper = (state && state.printer.width_px) || 576;
  let scale = Math.min(1, (2 * paper) / img.naturalWidth, (8 * paper) / img.naturalHeight);
  const canvas = document.createElement("canvas");
  const ctx = canvas.getContext("2d");
  // Lower the JPEG quality first, then the size, down to the paper width.
  for (;;) {
    canvas.width = Math.max(1, Math.round(img.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(img.naturalHeight * scale));
    ctx.fillStyle = "#fff";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
    for (const quality of [0.92, 0.8, 0.65]) {
      const data = canvas.toDataURL("image/jpeg", quality);
      if (data.length <= UPLOAD_MAX_CHARS) return data;
    }
    if (canvas.width <= paper) break;
    scale = Math.max(scale * 0.7, paper / img.naturalWidth);
  }
  throw new Error("That picture is too large to upload, even shrunk; try a smaller one.");
}

function bindImages() {
  for (const input of imageInputs) {
    input.addEventListener("input", () => {
      imageEdited = !sameSettings(imageValues(), imageSaved);
      showImageControls();
      schedulePreview();
    });
  }
  imageKind.addEventListener("change", () => {
    document.getElementById("image-file-field").hidden = imageKind.value !== "upload";
    schedulePreview(0);
  });
  document.getElementById("image-file").addEventListener("change", async (event) => {
    const file = event.target.files[0];
    if (!file) return;
    try {
      imageUpload = await shrinkPicture(file);
      schedulePreview(0);
    } catch (error) {
      showBanner(error.message);
    }
  });
  document.getElementById("image-zoom").addEventListener("change", (event) => {
    imageImg.closest(".paper").classList.toggle("zoom", event.target.checked);
    if (imageImg.naturalWidth) {
      imageImg.style.width = `${imageImg.naturalWidth * (event.target.checked ? 2 : 1)}px`;
    }
  });
  const save = document.getElementById("image-save");
  save.addEventListener("click", () => {
    busy(save, async () => {
      const result = await api("/api/images", { method: "PATCH", body: imageValues() });
      imageSaved = result.images;
      imageEdited = false;
      fillImageForm(imageSaved);
      showBanner("Image settings saved.");
    });
  });
  document.getElementById("image-revert").addEventListener("click", () => {
    imageEdited = false;
    fillImageForm(imageSaved);
    schedulePreview(0);
  });
  document.getElementById("image-defaults").addEventListener("click", () => {
    fillImageForm(state.image_defaults);
    imageEdited = !sameSettings(imageValues(), imageSaved);
    showImageControls();
    schedulePreview(0);
  });
  const print = document.getElementById("image-print");
  print.addEventListener("click", () => {
    busy(print, async () => {
      if (imageKind.value === "upload" && !imageUpload) throw new Error("Choose a picture first.");
      const result = await api("/api/images/test", { method: "POST", body: imageBody(true) });
      showImageResult(result);
      showBanner(queuedNotice(result.job));
      await refresh();
    });
  });
}

function dayTime(iso) {
  return new Date(iso).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function selectBody(print) {
  return {
    count: Number(document.getElementById("select-count").value),
    side: document.getElementById("select-side").value,
    qr: document.getElementById("select-qr").value,
    expires_hours: Number(document.getElementById("select-hours").value),
    numbered: document.getElementById("select-numbered").checked,
    rules: document.getElementById("select-rules").checked,
    print,
  };
}

function showSelections(data) {
  document.getElementById("select-debounce").textContent = data.debounce_seconds;
  const view = JSON.stringify(data.selections);
  if (view === selectView) return;
  selectView = view;
  const list = document.getElementById("select-list");
  list.replaceChildren();
  if (!data.selections.length) {
    list.append(make("li", "empty", "No codes yet."));
    return;
  }
  for (const item of data.selections) {
    const row = make("li", item.expired ? "expired" : "");
    const what = make("span", "job-what");
    what.append(make("b", "", item.title));
    const bits = [
      item.module === "_test" ? "Selection test" : sourceName(item.module),
      item.expired ? "expired" : `works until ${dayTime(item.expires_at)}`,
      `${item.use_count} scan${item.use_count === 1 ? "" : "s"}`,
    ];
    if (item.last_used_at) bits.push(`last ${shortTime(item.last_used_at)}`);
    if (item.last_result) bits.push(item.last_result);
    what.append(make("span", "job-meta", bits.join(" · ")));
    row.append(what);
    const open = make("a", "", "Open");
    open.href = item.path;
    open.target = "_blank";
    open.rel = "noopener";
    open.title = "Act as a scan of this code";
    const actions = make("span", "job-actions");
    actions.append(open);
    row.append(actions);
    list.append(row);
  }
}

async function refreshSelections() {
  if (document.getElementById("panel-settings").hidden) return;
  showSelections(await api("/api/selections"));
}

function bindSettings() {
  const saveTime = document.getElementById("before-work-save");
  saveTime.addEventListener("click", () => {
    busy(saveTime, async () => {
      const input = document.getElementById("server-before-work");
      const result = await api("/api/server", {
        method: "PATCH",
        body: { before_work_time: input.value },
      });
      input.value = result.server.before_work_time;
      showBanner(`Before work time set to ${result.server.before_work_time}.`);
      await refresh();
    });
  });
  const save = document.getElementById("server-save");
  save.addEventListener("click", () => {
    busy(save, async () => {
      const url = document.getElementById("server-public-url");
      const result = await api("/api/server", {
        method: "PATCH",
        body: { public_url: url.value.trim() },
      });
      url.value = result.server.public_url;
      showBanner(result.server.public_url ? "Public address saved." : "Public address cleared.");
      await refresh();
    });
  });
  const run = (button, print) => {
    button.addEventListener("click", () => {
      busy(button, async () => {
        const result = await api("/api/selections/test", { method: "POST", body: selectBody(print) });
        selectImg.src = result.png;
        selectImg.hidden = false;
        selectEmpty.hidden = true;
        showSelections(result);
        if (result.job) showBanner(queuedNotice(result.job));
      });
    });
  };
  run(document.getElementById("select-preview"), false);
  run(document.getElementById("select-print"), true);
}

function bindLogs() {
  logFilter.addEventListener("change", renderLogs);
}

async function init() {
  bindTabs();
  bindInstant();
  bindReader();
  bindPrinterControls();
  bindQueue();
  bindSimulator();
  bindSettings();
  bindImages();
  bindLogs();
  await refresh();
  setInterval(refresh, 2000);
}

document.addEventListener("DOMContentLoaded", init);
