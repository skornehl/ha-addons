"use strict";

// The cold pull assistant. One view per step; app.js calls startColdPull() once the
// texts are loaded. Nothing here decides about the heater: the app does, this only asks.

const COLD_MS = 1500; // while the assistant is open
const COLD_IDLE_MS = 10000;
const COLD_RUNNING = ["heating", "pushing", "flow", "cooling", "pull", "stopping", "connection_lost"];
let cold = null; // the last answer
let coldOpen = false;
let coldShown = ""; // which step is on the page
let coldTimer = null;

async function coldRequest(action, body = {}) {
  const options = action
    ? {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...body, step: cold.step }),
      }
    : {};
  options.signal = AbortSignal.timeout(12000); // a phone without network must notice
  const response = await fetch(action ? `api/cold_pull/${action}` : "api/cold_pull", options);
  const answer = await response.json();
  if (!response.ok) throw new Error(answer.error || response.status);
  return answer;
}

async function coldSend(action, body) {
  $("cold-error").textContent = "";
  try {
    cold = await coldRequest(action, body);
    renderCold();
  } catch (error) {
    $("cold-error").textContent = t("error", { reason: t(error.message) });
    if (action === "abort") $("cold-contact").hidden = false;
  }
  coldLater();
}

async function coldRefresh() {
  try {
    cold = await coldRequest();
    $("cold-contact").hidden = true;
    renderCold();
  } catch {
    // Without an answer the page cannot know whether the heater is on.
    $("cold-contact").hidden = !cold || !COLD_RUNNING.includes(cold.phase);
  }
  coldLater();
}

function coldLater() {
  clearTimeout(coldTimer);
  if (cold && !cold.enabled && cold.phase === "idle") return; // switched off: never ask again
  const often = coldOpen || (cold && cold.phase !== "idle");
  coldTimer = setTimeout(coldRefresh, often ? COLD_MS : COLD_IDLE_MS);
}

const coldText = (key, props = {}, values = {}) => el("p", props, t(key, values));
const coldButton = (key, action, props = {}, values = {}) =>
  el("button", { type: "button", onclick: () => coldSend(action), ...props }, t(key, values));
const coldActions = (...buttons) => el("div", { class: "actions cold-actions" }, ...buttons);

function coldNumber(name) {
  const [min, max] = cold.limits[name];
  const input = el("input", { name, type: "number", min, max, step: 1, required: true, value: cold.settings[name] });
  return el("label", {}, t(`cp_set_${name}`), input);
}

function coldPrepare() {
  const form = el(
    "form",
    {
      onsubmit: (event) => {
        event.preventDefault();
        const settings = {};
        for (const name of Object.keys(cold.limits)) settings[name] = Number(form.elements[name].value);
        const confirmed = cold.confirmations.filter((name) => form.elements[name].checked);
        coldSend("start", { settings, confirmed });
      },
    },
    coldText("cp_material"),
    el("div", { class: "pair" }, coldNumber("melt"), coldNumber("pull")),
    el(
      "details",
      {},
      el("summary", {}, t("cp_more")),
      el("div", { class: "pair" }, coldNumber("push_speed"), coldNumber("nudge"), coldNumber("retract")),
    ),
    ...cold.confirmations.map((name) =>
      el("label", { class: "check" }, el("input", { type: "checkbox", name, required: true }), t(`cp_ok_${name}`)),
    ),
    el("p", { id: "cold-refusal", class: "hint" }),
    coldActions(
      el("button", { type: "submit", class: "primary", id: "cold-start" }, t("cp_start")),
      el(
        "button",
        {
          type: "button",
          onclick: () => {
            coldOpen = false;
            coldSend("close");
          },
        },
        t("cp_leave"),
      ),
    ),
  );
  return [cold.round > 1 ? coldText("cp_next_round", { class: "hint" }, { pull: cold.settings.pull }) : null, form];
}

const COLD_STEPS = {
  heating: () => [coldText("cp_heating_help")],
  pushing: () => [coldText("cp_pushing_help")],
  flow: () => [
    coldText("cp_flow_help"),
    coldActions(
      coldButton("cp_flow_yes", "flow_yes", { class: "primary" }),
      cold.may_push_again ? coldButton("cp_flow_again", "flow_again") : null,
    ),
  ],
  cooling: () => [
    coldText("cp_cooling_help"),
    coldActions(coldButton("cp_nudge_stop", "nudge_stop", { id: "cold-nudge" })),
  ],
  pull: () => [
    coldText("cp_pull_help"),
    coldActions(
      coldButton("cp_retract", "retract", { id: "cold-retract" }, { mm: cold.settings.retract }),
      coldButton("cp_pulled", "pulled", { class: "primary" }),
    ),
    coldText("cp_retract_help", { class: "muted" }),
  ],
  stopping: () => [coldText("cp_stopping_help")],
  result: () => [
    coldText("cp_result_help"),
    coldActions(
      coldButton("cp_clean", "clean", { class: "primary" }),
      cold.round < cold.max_rounds ? coldButton("cp_again", "again") : null,
      cold.round < cold.max_rounds ? coldButton("cp_torn", "torn") : null,
    ),
    cold.round < cold.max_rounds ? null : coldText("cp_last_round", { class: "hint" }),
  ],
  connection_lost: () => [coldText("cp_lost_help", { class: "notice warn" })],
  print_started: () => [coldText("cp_print_help", { class: "notice warn" })],
};

function coldEnd() {
  return [
    coldText(`cp_reason_${cold.outcome}`, cold.outcome === "success" ? {} : { class: "notice warn" }),
    coldText("cp_reassemble"),
    coldActions(
      el(
        "button",
        {
          type: "button",
          class: "primary",
          onclick: () => {
            coldOpen = false;
            coldSend("close");
          },
        },
        t("cp_done"),
      ),
    ),
  ];
}

function renderCold() {
  const idle = cold.phase === "idle";
  $("cold").hidden = !cold.enabled && idle;
  if ($("cold").hidden) return;
  const closed = idle && !coldOpen && !cold.outcome && cold.round === 1;
  $("cold-open").hidden = !closed;
  $("cold-box").hidden = closed;
  if (closed) {
    coldShown = "";
    return;
  }
  const shown = `${cold.phase} ${cold.step}`;
  if (shown !== coldShown) {
    coldShown = shown;
    $("cold-error").textContent = "";
    $("cold-title").textContent = t(idle ? (cold.outcome ? "cp_end" : "cp_prepare") : `cp_${cold.phase}`);
    const view = idle ? (cold.outcome ? coldEnd() : coldPrepare()) : COLD_STEPS[cold.phase]();
    $("cold-step").replaceChildren(...view.filter(Boolean));
    $("cold-box").scrollIntoView({ block: "start" });
  }
  $("cold-abort").hidden = !COLD_RUNNING.includes(cold.phase);
  $("cold-round").textContent = t("cp_round", { n: cold.round, max: cold.max_rounds });
  const degrees = (value) => (value === null || !cold.connected ? "?" : Math.round(value));
  $("cold-nozzle").textContent = `${degrees(cold.nozzle)} °C`;
  const facts = [t("cp_target", { target: degrees(cold.target) })];
  if (cold.fed && !idle) facts.push(t("cp_fed", { mm: cold.fed }));
  if (cold.phase === "pushing") facts.push(t("cp_pushes", { n: cold.pushes, max: cold.max_pushes }));
  if (cold.seconds_left !== null) {
    const left = cold.seconds_left;
    facts.push(t("cp_left", { time: `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}` }));
  }
  $("cold-facts").textContent = facts.join(" · ");
  if ($("cold-start")) {
    $("cold-start").disabled = Boolean(cold.refusal) && !cold.may_ask;
    $("cold-refusal").textContent = cold.refusal ? t("cp_refused", { reason: t(cold.refusal) }) : "";
  }
  if ($("cold-nudge")) $("cold-nudge").disabled = !cold.nudging;
  if ($("cold-retract")) $("cold-retract").disabled = !cold.can_retract;
}

function startColdPull() {
  $("cold-open").addEventListener("click", () => {
    coldOpen = true;
    coldRefresh();
  });
  $("cold-abort").addEventListener("click", () => coldSend("abort"));
  coldRefresh();
}
