// The probectl serve page: polls the JSON API and redraws. No framework; every API request carries X-Probectl.
"use strict";

const BENCH_POLL_MS = 2000;
const SCAN_POLL_MS = 1000;
const SWD_POLL_MS = 1000;
// A finished scan's results panel shows for this long after it finished.
const SCAN_SHOWN_MS = 60 * 60 * 1000;
// The tabs, by the URL fragment that selects them; the first is the default. No element may have one of
// these as its id: the browser would scroll to it.
const TABS = ["probes", "leases", "unplaced"];
// How much current history an esp32-swd panel keeps.
const SWD_HISTORY_MS = 5 * 60 * 1000;
// esp32-swd probes have this VID:PID (as do other pid.codes test devices: the server tells them apart).
const SWD_VID_PID = "1209:0001:";

const state = {
  bench: null,
  // The running or last scan, as GET api/scans/current gives it.
  scan: null,
  // Whether the page polls the scan.
  scanPolling: false,
  // Whether the scan panel is closed (until the next scan).
  scanClosed: false,
  // Identify forms by port and target, so a redraw keeps what's typed in them.
  forms: new Map(),
  // esp32-swd panels by probe name: their element, whether open, the last reading and the current history.
  swd: new Map(),
};

// How each scan outcome is styled, as the CLI styles it.
const OUTCOME_CLASSES = {
  verified: "ok",
  moved: "info",
  identified: "info",
  cleared: "info",
  unverified: "warn",
  "no-answer": "warn",
  held: "warn",
  skipped: "warn",
  identify: "bad",
  locked: "bad",
  blocked: "bad",
  unreachable: "bad",
  error: "bad",
};

// API

class ApiError extends Error {
  constructor(message, status, holder) {
    super(message);
    this.status = status;
    this.holder = holder;
  }
}

async function api(path, body) {
  const options = { headers: { "X-Probectl": "1" } };
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch (e) {
    throw new ApiError(`can't reach the server: ${e.message}`, 0, null);
  }
  const data = await response.json().catch(() => ({ error: response.statusText }));
  if (!response.ok) throw new ApiError(data.error || response.statusText, response.status, data.holder);
  return data;
}

// DOM helpers

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key === "class") el.className = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child === undefined || child === null || child === false) continue;
    el.append(child instanceof Node ? child : String(child));
  }
  return el;
}

function replace(id, ...children) {
  document.getElementById(id).replaceChildren(...children.flat(Infinity).filter((c) => c));
}

function dash(text) {
  return text ? text : h("span", { class: "dim" }, "-");
}

function tags(list) {
  return (list || []).map((t) => h("span", { class: "tag" }, t));
}

function table(headings, rows) {
  return h("table", {}, h("thead", {}, h("tr", {}, headings.map((t) => h("th", {}, t)))), h("tbody", {}, rows));
}

function empty(text) {
  return h("p", { class: "dim" }, text);
}

// Holders, as `probectl status` describes them

function holderName(holder) {
  if (!holder) return null;
  if (holder.repo) return holder.repo.split("/").filter((p) => p).pop();
  return holder.project || null;
}

function describeHolder(holder) {
  if (!holder) return "another process (no details recorded)";
  let first = `pid ${holder.pid ?? "?"}`;
  if (holder.host) first += ` on ${holder.host}`;
  const parts = [first];
  for (const key of ["project", "purpose", "repo", "worktree", "started"]) {
    if (holder[key]) parts.push(`${key} ${holder[key]}`);
  }
  return parts.join(", ");
}

function holderShort(holder) {
  if (!holder) return "held";
  const name = holderName(holder);
  return `held by pid ${holder.pid ?? "?"}` + (name ? ` (${name})` : "");
}

// Parses the server's timestamps, strftime's %z form (+0100), which Date only takes as +01:00.
function parseTime(text) {
  return new Date(text.replace(/([+-]\d\d)(\d\d)$/, "$1:$2"));
}

function since(started) {
  if (!started) return "";
  const s = Math.max(0, Math.round((Date.now() - parseTime(started).getTime()) / 1000));
  if (isNaN(s)) return started;
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

// Bench

function boardsByName() {
  return new Map((state.bench?.boards || []).map((b) => [b.name, b]));
}

function presence(probe) {
  if (probe.present === null) return h("span", { class: "badge warn" }, "unknown");
  return probe.present ? h("span", { class: "badge ok" }, "present") : h("span", { class: "badge bad" }, "absent");
}

function leaseCell(port) {
  if (!port.held) return "";
  return h("span", { class: "warn", title: describeHolder(port.holder) }, holderShort(port.holder));
}

function outcomeBadge(result) {
  if (!result) return "";
  return h("span", { class: `badge ${OUTCOME_CLASSES[result.outcome] || ""}`, title: result.message }, result.outcome);
}

function scanResults() {
  return new Map((state.scan?.ports || []).map((p) => [p.port, p]));
}

function scanning() {
  return state.scan?.state === "running";
}

// Whether `scan` finished more than SCAN_SHOWN_MS ago.
function scanStale(scan) {
  if (!scan?.finished || scan.state === "running") return false;
  return Date.now() - parseTime(scan.finished).getTime() > SCAN_SHOWN_MS;
}

function scanButton(only, label, disabled) {
  return h("button", { class: "small", disabled: disabled || scanning(), onclick: () => startScan(only) }, label);
}

function probeCard(probe, boards, results) {
  const rows = probe.port_status.map((port) => {
    const board = port.board ? boards.get(port.board) : null;
    return h(
      "tr",
      {},
      h("td", { class: "mono" }, port.port),
      h("td", {}, board ? h("strong", {}, board.name) : dash()),
      h("td", {}, board ? board.chip : ""),
      h("td", {}, board ? dash(board.spec) : ""),
      h("td", {}, board ? tags(board.tags) : ""),
      h("td", {}, leaseCell(port)),
      h("td", {}, outcomeBadge(results.get(port.port))),
      h("td", { class: "actions" }, scanButton([port.port], "Scan", port.held || probe.present === false)),
    );
  });
  return h(
    "div",
    { class: "card" },
    h(
      "div",
      { class: "card-head" },
      h("h3", {}, probe.name),
      h("span", { class: "mono dim" }, probe.selector),
      presence(probe),
      probe.manual && h("span", { class: "badge info", title: "only used when named, never by tag" }, "manual"),
      tags(probe.tags),
      probe.description && h("span", { class: "dim" }, probe.description),
      h("span", { class: "spacer" }),
      isSwd(probe) &&
        h(
          "button",
          { class: "small", title: "esp32-swd status, polling and current", onclick: () => toggleSwd(probe.name) },
          swdPanel(probe.name).open ? "Hide esp32-swd" : "esp32-swd",
        ),
      scanButton([probe.name], "Scan probe", probe.present === false),
    ),
    table(["Port", "Board", "Chip", "Spec", "Tags", "Lease", "Last scan", ""], rows),
    isSwd(probe) && swdPanel(probe.name).open && swdPanel(probe.name).el,
  );
}

function renderBench() {
  const bench = state.bench;
  const boards = boardsByName();
  const results = scanResults();
  replace("inventory", bench.inventory);
  renderActions();
  replace("warnings", bench.warnings.map((w) => h("div", { class: "banner warn" }, w)));
  replace("count-probes", ` (${bench.probes.length})`);
  replace("count-leases", ` (${bench.leases.length})`);
  replace("count-unplaced", ` (${bench.unplaced.length})`);
  replace(
    "probe-list",
    bench.probes.length ? bench.probes.map((p) => probeCard(p, boards, results)) : empty("No probes in the inventory."),
  );
  replace(
    "lease-list",
    bench.leases.length
      ? table(
          ["Lease", "Purpose", "Repo", "Worktree", "PID", "Host", "Held for"],
          bench.leases.map(({ lock, holder }) =>
            h(
              "tr",
              { title: describeHolder(holder) },
              h("td", { class: "mono" }, lock),
              h("td", {}, dash(holder?.purpose)),
              h("td", {}, dash(holder?.repo || holder?.project)),
              h("td", {}, dash(holder?.worktree)),
              h("td", {}, dash(holder?.pid)),
              h("td", {}, dash(holder?.host)),
              h("td", {}, since(holder?.started)),
            ),
          ),
        )
      : empty("No leases held."),
  );
  replace(
    "unplaced-list",
    bench.unplaced.length
      ? table(
          ["Board", "Chip", "Spec", "Tags", "Device ID", "Description"],
          bench.unplaced.map((b) =>
            h(
              "tr",
              {},
              h("td", {}, h("strong", {}, b.name)),
              h("td", {}, b.chip),
              h("td", {}, dash(b.spec)),
              h("td", {}, tags(b.tags)),
              h("td", { class: "mono" }, dash(b.device_id)),
              h("td", { class: "dim" }, b.description),
            ),
          ),
        )
      : empty("No unplaced boards."),
  );
  replace(
    "unknown",
    bench.unknown.length
      ? table(
          ["Selector", "Name", "Interfaces", ""],
          bench.unknown.map((u) =>
            h(
              "tr",
              {},
              h("td", { class: "mono" }, u.selector),
              h("td", {}, u.name),
              h("td", {}, u.interfaces),
              h(
                "td",
                { class: "actions" },
                h("button", { class: "small", onclick: () => openAddProbe(u) }, "Add probe"),
              ),
            ),
          ),
        )
      : empty(bench.probe_rs_error ? "Unknown: probe-rs can't list probes." : "None."),
  );
}

// Tabs: the URL fragment selects one, so a reload keeps it.

function currentTab() {
  const tab = location.hash.slice(1);
  return TABS.includes(tab) ? tab : TABS[0];
}

function showTab() {
  const tab = currentTab();
  for (const name of TABS) {
    document.getElementById(`tab-${name}`).setAttribute("aria-selected", String(name === tab));
    document.getElementById(`pane-${name}`).hidden = name !== tab;
  }
}

// Top bar

function renderActions() {
  replace(
    "actions",
    h("button", { class: "primary", disabled: scanning(), onclick: () => startScan([]) }, "Scan all"),
    h("button", { onclick: openAddBoard }, "Add board"),
  );
}

// Scans

async function startScan(only) {
  state.scanClosed = false;
  try {
    state.scan = await api("api/scans", { only });
  } catch (e) {
    state.scan = state.scan || { state: "none", ports: [], report: null };
    showScanError(e.message);
    return;
  }
  renderScan();
  if (state.bench) renderBench();
  pollScan();
}

async function refreshScan() {
  try {
    state.scan = await api("api/scans/current");
  } catch (e) {
    showScanError(e.message);
    return;
  }
  renderScan();
}

async function pollScan() {
  if (state.scanPolling) return;
  state.scanPolling = true;
  try {
    while (scanning()) {
      await new Promise((resolve) => setTimeout(resolve, SCAN_POLL_MS));
      await refreshScan();
    }
  } finally {
    state.scanPolling = false;
  }
  await refreshBench();
}

function showScanError(message) {
  state.scanClosed = false;
  renderScan();
  scanPanel();
  replace("scan-error", message);
}

function scanPanel() {
  let panel = document.getElementById("scan-panel");
  if (panel) return panel;
  panel = h(
    "section",
    { id: "scan-panel", class: "card panel" },
    h(
      "div",
      { class: "card-head" },
      h("h3", {}, "Scan"),
      h("span", { id: "scan-state" }),
      h("span", { class: "spacer" }),
      h("button", { class: "small", title: "Close", onclick: closeScan }, "Close"),
    ),
    h("p", { id: "scan-error", class: "error" }),
    h("div", { id: "scan-ports", class: "results" }),
    h("div", { id: "scan-report" }),
    h("div", { id: "identify-forms" }),
  );
  document.getElementById("panels").prepend(panel);
  return panel;
}

function closeScan() {
  state.scanClosed = true;
  document.getElementById("scan-panel")?.remove();
  state.forms.clear();
}

function scanStateText(scan) {
  const what = scan.only?.length ? scan.only.join(", ") : "every port";
  if (scan.state === "running") return h("span", { class: "info" }, `scanning ${what}…`);
  if (scan.state === "failed") return h("span", { class: "bad" }, `scan of ${what} failed: ${scan.error}`);
  return h("span", { class: "dim" }, `scan of ${what}, finished ${since(scan.finished)} ago`);
}

function renderScan() {
  const scan = state.scan;
  if (!scan || scan.state === "none" || state.scanClosed || scanStale(scan)) return;
  scanPanel();
  replace("scan-error");
  replace("scan-state", scanStateText(scan));
  replace(
    "scan-ports",
    scan.ports.length
      ? table(
          ["Port", "Outcome", "Message"],
          scan.ports.map((p) =>
            h("tr", {}, h("td", { class: "mono" }, p.port), h("td", {}, outcomeBadge(p)), h("td", {}, p.message)),
          ),
        )
      : empty(scanning() ? "Waiting for the first port…" : "No ports scanned."),
  );
  renderReport(scan.report);
  renderIdentifyForms(scan);
}

// Keeps the scan panel's age current, and closes it once its scan is stale, unless it has focus or shows an error.
function ageScan() {
  const panel = document.getElementById("scan-panel");
  if (!panel || !state.scan?.finished || scanning()) return;
  if (!scanStale(state.scan)) {
    replace("scan-state", scanStateText(state.scan));
  } else if (!panel.contains(document.activeElement) && !document.getElementById("scan-error").textContent) {
    closeScan();
  }
}

function renderReport(report) {
  if (!report) {
    replace("scan-report");
    return;
  }
  const lines = [];
  if (report.probe_rs_error) lines.push(h("p", { class: "error" }, `can't scan: ${report.probe_rs_error}`));
  for (const r of report.resized) lines.push(h("p", {}, `${r.name}: ${r.ports} ports (was ${r.was})`));
  for (const p of report.absent) lines.push(h("p", { class: "bad" }, `${p.name}: not on USB (${p.selector})`));
  const declared = new Set((state.bench?.probes || []).map((p) => p.selector.toLowerCase()));
  for (const u of report.unknown.filter((u) => !declared.has(u.selector.toLowerCase()))) {
    lines.push(
      h(
        "p",
        { class: "row" },
        h("span", {}, `${u.selector}: on USB but not in the inventory (${u.name})`),
        h("button", { class: "small", onclick: () => openAddProbe(u) }, "Add probe"),
      ),
    );
  }
  for (const w of report.warnings) lines.push(h("p", { class: "warn" }, `warning: ${w}`));
  replace("scan-report", lines);
}

// Identify forms

function formKey(port) {
  const read = port.read || {};
  return `${port.port}|${read.device_id ?? ""}|${read.dpidr ?? ""}|${read.device_code ?? ""}`;
}

function renderIdentifyForms(scan) {
  const container = document.getElementById("identify-forms");
  const wanted = new Map(
    (scan.report?.ports || []).filter((p) => p.outcome === "identify").map((p) => [formKey(p), p]),
  );
  for (const [key, form] of state.forms) {
    if (!wanted.has(key)) {
      form.remove();
      state.forms.delete(key);
    }
  }
  for (const [key, port] of wanted) {
    if (state.forms.has(key)) continue;
    const form = identifyForm(port);
    state.forms.set(key, form);
    container.append(form);
  }
}

let fieldIds = 0;

function fieldId() {
  fieldIds += 1;
  return `f${fieldIds}`;
}

// A labelled field for a `form.grid`.
function labelled(label, input, hint) {
  if (!input.id) input.id = fieldId();
  return [h("label", { for: input.id }, label), hint ? h("div", { class: "row" }, input, hint) : input];
}

function textInput(name, value, attrs) {
  return h("input", { type: "text", name, value: value ?? "", autocomplete: "off", ...(attrs || {}) });
}

function setOptions(datalist, items) {
  datalist.replaceChildren(...items.map(([value, label]) => h("option", { value, label })));
}

function debounce(ms, fn) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), ms);
  };
}

// A chip field: `candidates` first, then probe-rs's chip names as you type.
function chipField(value, candidates) {
  const list = h("datalist", { id: fieldId() });
  const input = textInput("chip", value, { list: list.id, required: true, placeholder: "probe-rs chip name" });
  const offer = (chips) => {
    const seen = new Set(candidates);
    setOptions(list, [
      ...candidates.map((c) => [c, "read from the chip"]),
      ...chips.filter((c) => !seen.has(c)).map((c) => [c, ""]),
    ]);
  };
  offer([]);
  input.addEventListener(
    "input",
    debounce(250, async () => {
      if (input.value.length < 3) return offer([]);
      try {
        offer((await api(`api/chips?prefix=${encodeURIComponent(input.value)}`)).chips);
      } catch (e) {
        offer([]);
      }
    }),
  );
  return { input, list };
}

// A spec field offering the specs for the chip in `chipInput`: the only one is filled in until it's edited.
function specField(chipInput) {
  const list = h("datalist", { id: fieldId() });
  const input = textInput("spec", "", { list: list.id, placeholder: "none" });
  const note = h("span", { class: "dim" });
  let edited = false;
  let filled = "";
  input.addEventListener("input", () => {
    edited = true;
  });
  const load = async () => {
    const chip = chipInput.value.trim();
    if (!chip) return;
    try {
      const data = await api(`api/specs?chip=${encodeURIComponent(chip)}`);
      setOptions(list, data.specs.map((s) => [s.name, s.description]));
      if (!edited && (input.value === "" || input.value === filled)) {
        filled = data.specs.length === 1 ? data.specs[0].name : "";
        input.value = filled;
      }
      note.replaceChildren(data.warning || (data.specs.length ? "" : `no spec in ${data.dir} is for a ${chip}`));
    } catch (e) {
      note.replaceChildren(e.message);
    }
  };
  chipInput.addEventListener("change", load);
  load();
  return { input, list, note };
}

function formMessages() {
  return h("div", { class: "full messages" });
}

function showMessages(el, error, warnings) {
  el.replaceChildren(
    ...(warnings || []).map((w) => h("p", { class: "note" }, `warning: ${w}`)),
    error ? h("p", { class: "error" }, error) : "",
  );
}

function readTags(input) {
  return input.value.split(/\s+/).filter((t) => t);
}

function identifyForm(port) {
  const read = port.read;
  const boards = port.boards || [];
  const radio = `kind-${fieldId()}`;
  const newRadio = h("input", { type: "radio", name: radio, value: "new", checked: !boards.length });
  const existingRadio = h("input", {
    type: "radio",
    name: radio,
    value: "existing",
    checked: !!boards.length,
    disabled: !boards.length,
  });
  const chip = chipField(port.chip || port.candidates[0] || "", port.candidates);
  const name = textInput("name", port.suggested_name, { required: true });
  const description = textInput("description", "");
  const spec = specField(chip.input);
  const tagInput = textInput("tags", "", { placeholder: "space-separated" });
  const newFields = h(
    "div",
    { class: "grid sub" },
    labelled("Chip", chip.input),
    chip.list,
    labelled("Name", name),
    labelled("Description", description),
    labelled("Spec", spec.input, spec.note),
    spec.list,
    labelled("Tags", tagInput),
  );
  const boardSelect = h(
    "select",
    { name: "board" },
    boards.map((b) =>
      h(
        "option",
        { value: b.name },
        `${b.name} (${b.chip}, ${b.placement ? b.placement.port_name : "unplaced"}${b.spec ? `, ${b.spec}` : ""})`,
      ),
    ),
  );
  const existingFields = h("div", { class: "grid sub" }, labelled("Board", boardSelect));
  const messages = formMessages();
  const submit = h("button", { type: "submit", class: "primary" }, "Record");
  const sync = () => {
    newFields.hidden = !newRadio.checked;
    existingFields.hidden = !existingRadio.checked;
  };
  newRadio.addEventListener("change", sync);
  existingRadio.addEventListener("change", sync);
  sync();

  const form = h(
    "form",
    { class: "identify" },
    h("h4", {}, h("span", { class: "mono" }, port.port), ": unknown board"),
    h("p", { class: "dim" }, (port.described || []).join(", ")),
    h(
      "div",
      { class: "row" },
      h("label", {}, newRadio, " New board"),
      h(
        "label",
        { title: boards.length ? "" : "no board without a device ID could be this chip" },
        existingRadio,
        " Existing board",
      ),
    ),
    newFields,
    existingFields,
    messages,
    h("div", { class: "row" }, submit, h("button", { type: "button", onclick: () => form.remove() }, "Dismiss")),
  );
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const body = {
      port: port.port,
      device_id: read.device_id,
      dpidr: read.dpidr,
      device_code: read.device_code,
    };
    if (newRadio.checked) {
      Object.assign(body, {
        kind: "new",
        name: name.value.trim(),
        chip: chip.input.value.trim(),
        description: description.value.trim(),
        spec: spec.input.value.trim() || null,
        tags: readTags(tagInput),
      });
    } else {
      Object.assign(body, { kind: "existing", name: boardSelect.value });
    }
    submit.disabled = true;
    showMessages(messages, "");
    try {
      const data = await api("api/identify", body);
      flash(data.port.message + data.warnings.map((w) => `. Warning: ${w}`).join(""));
      await refreshScan();
      refreshBench();
    } catch (e) {
      showMessages(messages, e.message);
      if (e.status === 409) await refreshScan();
    } finally {
      submit.disabled = false;
    }
  });
  return form;
}

// Add board, add probe

function openForm(title, form) {
  closeForm();
  const panel = h(
    "section",
    { id: "form-panel", class: "card panel" },
    h(
      "div",
      { class: "card-head" },
      h("h3", {}, title),
      h("span", { class: "spacer" }),
      h("button", { class: "small", onclick: closeForm }, "Close"),
    ),
    form,
  );
  document.getElementById("panels").append(panel);
  form.querySelector("input")?.focus();
}

function closeForm() {
  document.getElementById("form-panel")?.remove();
}

// Show `text` above the panels for a few seconds.
function flash(text) {
  const note = h("div", { class: "banner ok" }, text);
  document.getElementById("flash").append(note);
  setTimeout(() => note.remove(), 8000);
}

function done(text) {
  closeForm();
  flash(text);
  refreshBench();
}

function openAddBoard() {
  const chip = chipField("", []);
  const name = textInput("name", "", { required: true });
  const description = textInput("description", "");
  const spec = specField(chip.input);
  const tagInput = textInput("tags", "", { placeholder: "space-separated" });
  const ports = h("datalist", { id: fieldId() });
  setOptions(
    ports,
    (state.bench?.probes || []).flatMap((p) =>
      p.port_status.map((port) => [port.port, port.board ? `${p.name}: ${port.board} is here` : `${p.name}: free`]),
    ),
  );
  const port = textInput("port", "", { list: ports.id, placeholder: "unplaced" });
  const deviceId = textInput("device_id", "", { placeholder: "hex" });
  const dpidr = textInput("dpidr", "", { placeholder: "0x..." });
  const deviceCode = textInput("device_code", "", { placeholder: "0x..." });
  const flashKb = h("input", { type: "number", name: "flash_kb", min: 0 });
  const messages = formMessages();
  const submit = h("button", { type: "submit", class: "primary" }, "Add board");
  const form = h(
    "form",
    { class: "grid" },
    labelled("Name", name),
    labelled("Chip", chip.input),
    chip.list,
    labelled("Description", description),
    labelled("Spec", spec.input, spec.note),
    spec.list,
    labelled("Tags", tagInput),
    labelled("Port", port),
    ports,
    h(
      "details",
      { class: "full" },
      h("summary", {}, "What scan would read"),
      h(
        "div",
        { class: "grid sub" },
        labelled("Device ID", deviceId),
        labelled("DPIDR", dpidr),
        labelled("Device code", deviceCode),
        labelled("Flash (KB)", flashKb),
      ),
    ),
    messages,
    h("div", { class: "full row" }, submit),
  );
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    submit.disabled = true;
    showMessages(messages, "");
    try {
      const data = await api("api/boards", {
        name: name.value.trim(),
        chip: chip.input.value.trim(),
        description: description.value.trim(),
        spec: spec.input.value.trim() || null,
        tags: readTags(tagInput),
        port: port.value.trim() || null,
        device_id: deviceId.value.trim() || null,
        dpidr: dpidr.value.trim() || null,
        device_code: deviceCode.value.trim() || null,
        flash_kb: flashKb.value === "" ? null : Number(flashKb.value),
      });
      const where = data.board.placement ? ` on ${data.board.placement.port_name}` : "";
      done(`Added board ${data.board.name}${where}.` + data.warnings.map((w) => ` Warning: ${w}.`).join(""));
    } catch (e) {
      showMessages(messages, e.message);
    } finally {
      submit.disabled = false;
    }
  });
  openForm("Add board", form);
}

function openAddProbe(unknown) {
  const name = textInput("name", "", { required: true });
  const selector = textInput("selector", unknown.selector, { required: true, class: "mono" });
  const ports = h("input", { type: "number", name: "ports", min: 1, value: Math.max(unknown.interfaces, 1) });
  const manual = h("input", { type: "checkbox", name: "manual" });
  const description = textInput("description", "");
  const tagInput = textInput("tags", "", { placeholder: "space-separated" });
  const messages = formMessages();
  const submit = h("button", { type: "submit", class: "primary" }, "Add probe");
  const form = h(
    "form",
    { class: "grid" },
    h("p", { class: "full dim" }, `${unknown.name}, ${unknown.interfaces} interface(s) on USB`),
    labelled("Name", name),
    labelled("Selector", selector),
    labelled("Ports", ports),
    labelled("Manual", manual, h("span", { class: "dim" }, "only used when named, never by tag")),
    labelled("Description", description),
    labelled("Tags", tagInput),
    messages,
    h("div", { class: "full row" }, submit),
  );
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    submit.disabled = true;
    showMessages(messages, "");
    try {
      const data = await api("api/probes", {
        name: name.value.trim(),
        selector: selector.value.trim(),
        ports: Number(ports.value),
        manual: manual.checked,
        description: description.value.trim(),
        tags: readTags(tagInput),
      });
      done(`Added probe ${data.probe.name} (${data.probe.ports} port(s)).`);
    } catch (e) {
      showMessages(messages, e.message);
    } finally {
      submit.disabled = false;
    }
  });
  openForm("Add probe", form);
}

// esp32-swd panels: read only while open and on screen; the server pauses them while a port is leased.

function isSwd(probe) {
  return probe.selector.toLowerCase().startsWith(SWD_VID_PID);
}

function swdPanel(name) {
  let panel = state.swd.get(name);
  if (!panel) {
    panel = { el: h("div", { class: "swd" }), open: false, running: false, data: null, error: null, history: [] };
    state.swd.set(name, panel);
  }
  return panel;
}

function toggleSwd(name) {
  const panel = swdPanel(name);
  panel.open = !panel.open;
  if (panel.open) {
    drawSwd(name);
    pollSwd(name);
  }
  renderBench();
}

async function pollSwd(name) {
  const panel = swdPanel(name);
  if (panel.running) return;
  panel.running = true;
  try {
    while (panel.open) {
      if (document.visibilityState === "visible" && currentTab() === "probes") await refreshSwd(name);
      await new Promise((resolve) => setTimeout(resolve, SWD_POLL_MS));
    }
  } finally {
    panel.running = false;
  }
}

async function refreshSwd(name) {
  const panel = swdPanel(name);
  try {
    panel.data = await api(`api/probes/${encodeURIComponent(name)}/esp32-swd`);
    panel.error = null;
    recordCurrent(panel);
  } catch (e) {
    panel.error = e.message;
  }
  drawSwd(name);
}

function recordCurrent(panel) {
  const current = panel.data.current;
  const now = Date.now();
  const last = panel.history[panel.history.length - 1];
  if (!panel.data.paused && current?.state === "ok" && (!last || last.sample !== current.sample)) {
    panel.history.push({ t: now, sample: current.sample, ma: current.current_ma });
  }
  while (panel.history.length && panel.history[0].t < now - SWD_HISTORY_MS) panel.history.shift();
}

async function setSwdPolling(name, port, on) {
  const panel = swdPanel(name);
  try {
    const body = port === null ? { on } : { port, on };
    await api(`api/probes/${encodeURIComponent(name)}/esp32-swd/polling`, body);
    panel.error = null;
  } catch (e) {
    panel.error = e.holder ? `${e.message} (${describeHolder(e.holder)})` : e.message;
  }
  await refreshSwd(name);
}

const TARGET_CLASSES = {
  present: "ok",
  absent: "dim",
  unknown: "warn",
  "not routed": "dim",
  "in use": "warn",
  error: "bad",
};

function hex(n) {
  return n === null || n === undefined ? "" : `0x${n.toString(16).padStart(8, "0")}`;
}

function targetCell(port) {
  const text = port.target === "present" && port.dpidr !== null ? `present, DPIDR ${hex(port.dpidr)}` : port.target;
  return h("span", { class: TARGET_CLASSES[port.target] || "", title: port.error || "" }, text);
}

function currentText(current) {
  if (!current) return h("span", { class: "dim" }, "-");
  switch (current.state) {
    case "ok":
      return h(
        "span",
        {},
        h("strong", {}, `${current.current_ma.toFixed(2)} mA`),
        h(
          "span",
          { class: "dim" },
          ` · ${Math.round(current.bus_voltage_mv)} mV · ${current.power_mw.toFixed(1)} mW`,
        ),
      );
    case "none":
      return h("span", { class: "dim" }, "no monitor in this build");
    case "absent":
      return h("span", { class: "warn" }, "monitor not answering");
    case "in use":
      return h("span", { class: "warn", title: "another client, such as probe-rs, holds the probe" }, "in use");
    default:
      return h("span", { class: "bad" }, current.error || current.state);
  }
}

function svg(tag, attrs, ...children) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs || {})) el.setAttribute(key, value);
  el.append(...children);
  return el;
}

// The current history as a line, scaled to its own span and range.
function sparkline(history) {
  if (history.length < 2) return null;
  const values = history.map((p) => p.ma);
  const lo = Math.min(...values);
  const hi = Math.max(...values);
  const span = hi - lo || 1;
  const start = history[0].t;
  const end = history[history.length - 1].t;
  const duration = end - start || 1;
  const width = 600;
  const height = 48;
  const points = history
    .map((p) => {
      const x = ((p.t - start) / duration) * width;
      const y = height - 2 - ((p.ma - lo) / span) * (height - 4);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
  return [
    svg(
      "svg",
      { class: "spark", viewBox: `0 0 ${width} ${height}`, preserveAspectRatio: "none" },
      svg("polyline", { points, "vector-effect": "non-scaling-stroke" }),
    ),
    h(
      "p",
      { class: "dim" },
      `last ${Math.round(duration / 1000)} s: ${lo.toFixed(2)} to ${hi.toFixed(2)} mA`,
    ),
  ];
}

function drawSwd(name) {
  const panel = swdPanel(name);
  const data = panel.data;
  const parts = [h("h4", {}, "esp32-swd")];
  if (panel.error) parts.push(h("p", { class: "error" }, panel.error));
  if (!data) {
    panel.el.replaceChildren(...parts, empty("Reading…"));
    return;
  }
  if (data.paused) parts.push(h("p", { class: "note", title: describeHolder(data.paused.holder) }, data.paused.text));
  if (data.note) parts.push(h("p", { class: "dim" }, data.note));
  for (const e of data.errors || []) parts.push(h("p", { class: "error" }, e));
  if (data.warning) parts.push(h("p", { class: "note" }, `warning: ${data.warning}`));
  const body = [];
  const status = data.status;
  if (status) {
    const features = Object.entries(status.features)
      .filter(([, on]) => on)
      .map(([f]) => h("span", { class: "tag" }, f.replace(/_/g, " ")));
    body.push(
      h(
        "p",
        { class: "row" },
        h("span", {}, `firmware ${status.firmware_version}`),
        h("span", { class: "dim" }, `${status.port_count} port(s), ${status.interfaces} interface(s)`),
        features,
      ),
    );
    const switchable = !data.paused && data.polling !== null;
    body.push(
      table(
        ["Port", "Interface", "Target", "Polling"],
        data.ports.map((port) =>
          h(
            "tr",
            {},
            h("td", { class: "mono" }, port.port),
            h("td", {}, port.interface === null ? dash() : port.interface),
            h("td", {}, targetCell(port)),
            h(
              "td",
              {},
              port.polling === null
                ? dash()
                : h(
                    "label",
                    {},
                    h("input", {
                      type: "checkbox",
                      checked: port.polling,
                      disabled: !switchable,
                      onchange: (event) => setSwdPolling(name, port.index, event.target.checked),
                    }),
                    port.polling ? " on" : " off",
                  ),
            ),
          ),
        ),
      ),
      h(
        "p",
        { class: "row" },
        [true, false].map((on) =>
          h(
            "button",
            { class: "small", disabled: !switchable, onclick: () => setSwdPolling(name, null, on) },
            on ? "All on" : "All off",
          ),
        ),
        h("span", { class: "dim" }, "Polling settings last until the probe reboots."),
      ),
    );
  }
  if (status || data.current) {
    body.push(h("p", { class: "row" }, h("span", { class: "dim" }, "current"), currentText(data.current)));
    body.push(sparkline(panel.history));
  }
  panel.el.className = data.paused ? "swd stale" : "swd";
  panel.el.replaceChildren(...parts, ...body.flat().filter((c) => c));
}

// Polling

async function refreshBench() {
  try {
    state.bench = await api("api/bench");
    renderBench();
    ageScan();
    replace("updated", `updated ${new Date().toLocaleTimeString()}`);
  } catch (e) {
    replace("warnings", h("div", { class: "banner bad" }, e.message));
  }
}

function every(ms, fn) {
  let timer = null;
  const tick = async () => {
    timer = null;
    if (document.visibilityState === "visible") await fn();
    timer = setTimeout(tick, ms);
  };
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && timer !== null) {
      clearTimeout(timer);
      tick();
    }
  });
  tick();
}

window.addEventListener("hashchange", showTab);
showTab();
every(BENCH_POLL_MS, refreshBench);
refreshScan().then(() => {
  if (scanning()) pollScan();
});
