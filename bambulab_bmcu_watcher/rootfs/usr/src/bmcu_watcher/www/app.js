"use strict";

const REFRESH_MS = 10000;
const UPDATING_MS = 1500;
let words = {};
let state = null;
let onSubmit = null;
let soon = null;

const $ = (id) => document.getElementById(id);

function t(key, values = {}) {
  const text = words[key] ?? key;
  return text.replace(/\{(\w+)\}/g, (_, name) => values[name] ?? "");
}

// Everything goes in as text, never as HTML.
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key === "style") Object.assign(node.style, value);
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.filter((c) => c !== null && c !== undefined));
  return node;
}

const css = (color) => (color ? `#${color.slice(0, 6)}` : "transparent");
const grams = (value) => Math.round(value);

async function request(path, body) {
  const options = body
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
    : {};
  const response = await fetch(path, options);
  const answer = await response.json();
  if (!response.ok) throw new Error(answer.error || response.status);
  state = answer;
  return answer;
}

function notice(text) {
  $("notice").textContent = text;
  $("notice").hidden = !text;
}

async function send(path, body) {
  try {
    const answer = await request(path, body);
    const message = answer.message || "";
    const refused = "not written: ";
    if (message.startsWith(refused)) notice(t("not_written", { reason: message.slice(refused.length) }));
    else notice(message ? t(message) : "");
    render();
    return true;
  } catch (error) {
    const text = t("error", { reason: error.message });
    if ($("dialog").open) $("form-error").textContent = text;
    else notice(text);
    return false;
  }
}

// page -------------------------------------------------------------------------------

function amount(left, full) {
  const percent = Math.max(0, Math.min(100, (100 * left) / full));
  return [
    el("div", { class: "big" }, t("left", { grams: grams(left) })),
    el("div", { class: "bar" }, el("div", { style: { width: `${percent}%` } })),
  ];
}

function slotCard(slot) {
  const spool = state.spools.find((s) => s.id === slot.spool_id);
  const tray = slot.tray;
  const title = [t("slot", { n: slot.number })];
  if (slot.active) title.push(t("active"));
  if (tray?.empty) title.push(t("slot_empty"));
  const card = el(
    "article",
    { class: "card" },
    el(
      "div",
      { class: "head" },
      el("span", { class: "swatch", style: { background: css(spool?.color || tray?.color) } }),
      el("h3", {}, title.join(" · ")),
    ),
    el("div", {}, spool ? `#${spool.id} ${spool.name}` : t("no_spool")),
  );
  if (spool) card.append(...amount(spool.remaining, spool.full));
  if (slot.print_needs > 0) {
    card.append(el("div", { class: "muted" }, t("needs", { grams: slot.print_needs })));
    if (slot.lasts === false) {
      const backup = slot.backup_slots[0];
      card.append(el("div", { class: "hint" }, backup ? t("short_backup", { n: backup }) : t("short_none")));
    }
  }
  const actions = el("div", { class: "actions" });
  if (slot.confirm_spool && spool) {
    card.append(el("div", { class: "hint" }, t("confirm")));
    actions.append(
      el("button", { class: "primary", onclick: () => send("api/slot", { slot: slot.number, spool_id: spool.id, write: false }) }, t("yes")),
    );
  }
  actions.append(el("button", { onclick: () => assignDialog(slot) }, t("assign")));
  card.append(actions);
  return card;
}

function spoolCard(spool) {
  const facts = [spool.type, spool.slot ? t("in_slot", { n: spool.slot }) : "", spool.note].filter(Boolean);
  return el(
    "article",
    { class: "card" },
    el(
      "div",
      { class: "head" },
      el("span", { class: "swatch", style: { background: css(spool.color) } }),
      el("h3", {}, `#${spool.id} ${spool.name}`),
    ),
    facts.length ? el("div", { class: "muted" }, facts.join(" · ")) : null,
    ...amount(spool.remaining, spool.full),
    spool.left_at_runout !== null
      ? el("div", { class: "muted" }, t("runout_error", { grams: grams(spool.left_at_runout) }))
      : null,
    el(
      "div",
      { class: "actions" },
      el("button", { onclick: () => weighDialog(spool) }, t("weigh")),
      el("button", { onclick: () => spoolDialog(spool) }, t("edit")),
      el("button", { onclick: () => removeSpool(spool) }, t("remove")),
    ),
  );
}

function historyLine(entry) {
  const used = entry.used.map((u) => `${u.spool}: ${grams(u.grams)} g`).join(", ");
  const parts = [
    new Date(entry.time * 1000).toLocaleString([], { dateStyle: "short", timeStyle: "short" }),
    entry.job,
    t(entry.result, { n: entry.slot }),
    used || (entry.weights_known ? t("nothing_used") : t("unknown_weight")),
  ];
  if (entry.result === "ran_out") parts.push(t("runout_error", { grams: grams(entry.left_at_runout) }));
  return el("li", {}, parts.filter(Boolean).join(" · "));
}

function renderProfiles() {
  const { status, message, count, read, updating, renewed } = state.profiles;
  const off = status === "unavailable" || status === "not_configured";
  const line = [];
  if (read) {
    const time = new Date(read * 1000).toLocaleString([], { dateStyle: "short", timeStyle: "short" });
    line.push(t("profiles_read", { count, time }));
  } else if (!off) line.push(t("profiles_none"));
  if (renewed) {
    line.push(renewed.length ? t("profiles_renewed", { spools: renewed.join(", ") }) : t("profiles_same"));
  }
  $("profiles").textContent = line.join(" ");
  let problem = "";
  if (status === "unavailable") problem = t("profiles_unavailable");
  else if (status === "not_configured") problem = t("profiles_not_configured");
  else if (!updating && ["code_required", "expired", "error"].includes(status)) {
    problem = t("error", { reason: message });
  }
  $("profiles-problem").textContent = problem;
  $("profiles-problem").hidden = !problem;
  $("update-profiles").textContent = updating ? t("profiles_updating") : t("profiles_update");
  $("update-profiles").disabled = off || updating;
  clearTimeout(soon);
  if (updating) soon = setTimeout(refresh, UPDATING_MS);
}

function render() {
  const job = state.job;
  const line = job
    ? [t("printing", { name: job.name || "?", percent: job.percent ?? 0 })]
    : [t("idle", { state: state.printer || "?" })];
  if (job?.weights) line.push(t("print_weight", { grams: grams(job.weights) }));
  $("job").textContent = line.join(" · ");
  $("source").textContent = t("no_weights");
  $("source").hidden = !job || job.weights !== null;
  $("slots").replaceChildren(...state.slots.map(slotCard));
  const empty = state.spools.filter((s) => s.emptied !== null && !s.slot);
  const full = state.spools.filter((s) => !empty.includes(s));
  $("spools").replaceChildren(
    ...(full.length ? full.map(spoolCard) : [el("p", { class: "muted" }, t("no_spools"))]),
  );
  $("empty-spools").replaceChildren(...empty.map(spoolCard));
  $("empty-box").hidden = !empty.length;
  renderProfiles();
  $("history").replaceChildren(
    ...(state.history.length ? state.history.map(historyLine) : [el("li", { class: "muted" }, t("no_history"))]),
  );
  const purge = $("settings").elements.purge;
  if (document.activeElement !== purge) purge.value = state.purge;
}

// dialogs ----------------------------------------------------------------------------

function field(name, props = {}) {
  return el("label", {}, t(name), el("input", { name, ...props }));
}

function choice(name, options, value) {
  const select = el("select", { name }, ...options.map(([v, text]) => el("option", { value: v }, text)));
  select.value = value;
  return el("label", {}, t(name), select);
}

function openDialog(title, fields, submit) {
  $("form-title").textContent = title;
  $("form-error").textContent = "";
  $("fields").replaceChildren(...fields);
  onSubmit = submit;
  $("dialog").showModal();
}

const number = (step = "1") => ({ type: "number", min: 0, max: 20000, step });

function spoolDialog(spool) {
  const presets = state.presets; // the list may be updated while the dialog is open
  const usable = state.slots.filter((s) => s.tray && !s.tray.empty && s.tray.filament_id);
  const sources = [
    ["", t("source_none")],
    ...usable.map((s) => [`slot:${s.number}`, t("source_slot", { n: s.number, name: s.tray.name })]),
    ...presets.map((p, i) => [`preset:${i}`, p.name]),
  ];
  const picked = {
    filament_id: spool?.filament_id ?? "",
    temp_min: spool?.temp_min ?? null,
    temp_max: spool?.temp_max ?? null,
  };
  let taken = !spool; // whether the preset in "picked" goes with the name and material
  const fields = [
    choice("source_label", sources, ""),
    field("name", { required: true, maxLength: 60, value: spool?.name ?? "" }),
    el(
      "div",
      { class: "pair" },
      field("type", { maxLength: 20, value: spool?.type ?? "" }),
      field("color", { type: "color", value: spool?.color ? css(spool.color) : "#808080" }),
    ),
    el(
      "div",
      { class: "pair" },
      field("full", { ...number(), min: 1, required: true, value: spool?.full ?? 1000 }),
      field("remaining", { ...number("0.1"), required: true, value: spool?.remaining ?? 1000 }),
    ),
    field("tare", { ...number("0.1"), value: spool?.tare ?? "" }),
    field("note", { maxLength: 200, value: spool?.note ?? "" }),
  ];
  if (!spool) {
    const free = state.slots.map((s) => [String(s.number), t("slot", { n: s.number })]);
    fields.push(choice("in_which_slot", [["", t("no_slot")], ...free], ""));
  }
  openDialog(spool ? `${t("edit")}: ${spool.name}` : t("add"), fields, (data) => {
    // Without a new source the preset stays as it is; it may have been updated meanwhile.
    const values = taken ? { ...picked } : {};
    for (const key of ["name", "type", "color", "full", "tare", "note"]) values[key] = data.get(key);
    // An untouched estimate must not be saved as a weighed value.
    if (!spool || Number(data.get("remaining")) !== spool.remaining) values.remaining = data.get("remaining");
    if (spool) return send("api/spool/update", { id: spool.id, values });
    const slot = data.get("in_which_slot");
    return send("api/spool/add", { values, slot: slot ? Number(slot) : null });
  });
  const inputs = $("form").elements;
  inputs.source_label.addEventListener("change", () => {
    const [kind, key] = inputs.source_label.value.split(":");
    if (!kind) return;
    const from = kind === "slot" ? state.slots[Number(key) - 1].tray : presets[Number(key)];
    Object.assign(picked, { filament_id: from.filament_id, temp_min: from.temp_min, temp_max: from.temp_max });
    taken = true;
    inputs.name.value = from.name;
    inputs.type.value = from.type;
    if (kind === "slot") {
      if (from.color) inputs.color.value = css(from.color);
      if (inputs.in_which_slot) inputs.in_which_slot.value = key;
    }
  });
  if (!spool) {
    let own = false;
    inputs.remaining.addEventListener("input", () => (own = true));
    inputs.full.addEventListener("input", () => {
      if (!own) inputs.remaining.value = inputs.full.value;
    });
  }
}

function weighDialog(spool) {
  const fields = [
    field("gross", { ...number("0.1"), required: true, value: "" }),
    field("tare", { ...number("0.1"), required: true, value: spool.tare ?? "" }),
    el("p", { class: "muted" }, t("gross_help")),
  ];
  openDialog(`${t("weigh")}: ${spool.name}`, fields, (data) => {
    const tare = Number(data.get("tare"));
    const remaining = Math.max(0, Number(data.get("gross")) - tare);
    return send("api/spool/update", { id: spool.id, values: { tare, remaining } });
  });
}

function assignDialog(slot) {
  const spools = state.spools
    .filter((s) => s.emptied === null || s.id === slot.spool_id)
    .map((s) => [s.id, `#${s.id} ${s.name}, ${t("left", { grams: grams(s.remaining) })}`]);
  const fields = [
    choice("spool", [["", t("no_spool")], ...spools], slot.spool_id ?? ""),
    el("label", { class: "check" }, el("input", { type: "checkbox", name: "write", checked: true }), t("write")),
  ];
  openDialog(t("slot", { n: slot.number }), fields, (data) =>
    send("api/slot", { slot: slot.number, spool_id: data.get("spool") || null, write: data.has("write") }),
  );
}

function removeSpool(spool) {
  if (window.confirm(t("remove_question", { name: `#${spool.id} ${spool.name}` }))) {
    send("api/spool/remove", { id: spool.id });
  }
}

// start ------------------------------------------------------------------------------

async function refresh() {
  if (document.hidden || $("dialog").open) return;
  try {
    await request("api/state");
    render();
  } catch (error) {
    notice(t("error", { reason: error.message }));
  }
}

async function start() {
  const language = navigator.language.toLowerCase().startsWith("de") ? "de" : "en";
  words = await (await fetch(`lang/${language}.json`)).json();
  document.documentElement.lang = language;
  for (const node of document.querySelectorAll("[data-t]")) node.textContent = t(node.dataset.t);
  $("add").addEventListener("click", () => spoolDialog(null));
  $("update-profiles").addEventListener("click", () => send("api/profiles/update", {}));
  $("cancel").addEventListener("click", () => $("dialog").close());
  $("form").addEventListener("submit", async (event) => {
    event.preventDefault();
    $("submit").disabled = true;
    const ok = await onSubmit(new FormData($("form")));
    $("submit").disabled = false;
    if (ok) $("dialog").close();
  });
  $("settings").addEventListener("submit", (event) => {
    event.preventDefault();
    send("api/settings", { purge: $("settings").elements.purge.value });
  });
  startColdPull();
  await refresh();
  setInterval(refresh, REFRESH_MS);
}

start();
