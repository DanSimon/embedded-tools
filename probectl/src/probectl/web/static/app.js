// The probectl serve page: polls the JSON API and redraws. No framework; every API request carries X-Probectl.
"use strict";

const BENCH_POLL_MS = 2000;

const state = {
  bench: null,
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

function since(started) {
  if (!started) return "";
  // `started` is strftime's %z form (+0100): Date needs +01:00.
  const when = new Date(started.replace(/([+-]\d\d)(\d\d)$/, "$1:$2"));
  const s = Math.max(0, Math.round((Date.now() - when.getTime()) / 1000));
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

function probeCard(probe, boards) {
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
    ),
    table(["Port", "Board", "Chip", "Spec", "Tags", "Lease"], rows),
  );
}

function renderBench() {
  const bench = state.bench;
  const boards = boardsByName();
  replace("inventory", bench.inventory);
  replace("warnings", bench.warnings.map((w) => h("div", { class: "banner warn" }, w)));
  replace(
    "probes",
    bench.probes.length ? bench.probes.map((p) => probeCard(p, boards)) : empty("No probes in the inventory."),
  );
  replace(
    "leases",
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
    "unplaced",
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
          ["Selector", "Name", "Interfaces"],
          bench.unknown.map((u) =>
            h("tr", {}, h("td", { class: "mono" }, u.selector), h("td", {}, u.name), h("td", {}, u.interfaces)),
          ),
        )
      : empty(bench.probe_rs_error ? "Unknown: probe-rs can't list probes." : "None."),
  );
}

// Polling

async function refreshBench() {
  try {
    state.bench = await api("api/bench");
    renderBench();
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

every(BENCH_POLL_MS, refreshBench);
