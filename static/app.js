import { WebCall } from "/static/web-call.js";

const $ = (selector) => document.querySelector(selector);
const state = { config: null, agents: [], call: null, callId: null, lines: new Map(), editing: null, preview: null };

// ---------------------------------------------------------------------------- helpers
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value !== undefined && value !== null) node.setAttribute(key, value);
  }
  for (const child of children.flat()) node.append(child instanceof Node ? child : document.createTextNode(String(child ?? "")));
  return node;
}

async function api(path, options = {}) {
  const response = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
  if (response.status === 204) return null;
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof body.detail === "string" ? body.detail : `Request failed (${response.status})`);
  return body;
}

const campaignLabel = (key) => state.config?.campaigns.find((c) => c.key === key)?.label ?? key;
const describeVoice = (v) => `${v.label} (${v.gender}${v.accent && v.accent !== "American" ? `, ${v.accent} accent` : ""})`;
const voiceLabel = (id) => {
  const voice = state.config?.voices.find((v) => v.id === id);
  return voice ? describeVoice(voice) : id;
};

// ---------------------------------------------------------------------------- tabs
document.querySelectorAll(".tab-btn").forEach((button) =>
  button.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === button));
    document.querySelectorAll(".tab-panel").forEach((panel) => panel.classList.toggle("active", panel.id === `tab-${button.dataset.tab}`));
    if (button.dataset.tab === "history") loadCalls();
  }),
);

// ---------------------------------------------------------------------------- setup
async function init() {
  state.config = await api("/api/config");
  const warnings = [];
  if (state.config.missing_keys.length) warnings.push(`Calls are off until ${state.config.missing_keys.join(" and ")} is set (then restart the server).`);
  if (!state.config.storage_persistent) warnings.push("Agents and call history on this deployment are temporary: connect a Redis store (Vercel Storage → Upstash) to keep them.");
  if (warnings.length) {
    $("#keys-warning").textContent = warnings.join(" ");
    $("#keys-warning").hidden = false;
  }
  $("#lead-source").replaceChildren(...state.config.lead_sources.map((source) => el("option", { value: source }, source)));
  $("#lead-source").value = "Angi";
  $("#campaign").replaceChildren(...state.config.campaigns.map((c) => el("option", { value: c.key }, c.label)));
  $("#voice-select").replaceChildren(...state.config.voices.map((v) => el("option", { value: v.id }, describeVoice(v))));
  $("#campaign").addEventListener("change", () => {
    const request = $("#lead-form").elements.request;
    request.value = $("#campaign").value === "furnace_tune_up" ? "Past customer, furnace tune-up offer" : "Free estimate for a new AC and furnace";
    renderAgentSelect();
  });
  resetAgentForm();
  await loadAgents();
}

// ---------------------------------------------------------------------------- agents
async function loadAgents() {
  state.agents = await api("/api/agents");
  renderAgents();
  renderAgentSelect();
}

function renderAgentSelect() {
  const select = $("#agent-select");
  const current = select.value;
  const campaign = $("#campaign").value;
  const assigned = state.agents.filter((a) => a.active && a.campaigns.includes(campaign)).map((a) => a.name);
  const auto = assigned.length ? `Assigned agent (${assigned.join(", ")})` : "Any active agent";
  select.replaceChildren(
    el("option", { value: "" }, auto),
    ...state.agents.map((a) => el("option", { value: a.id }, `${a.name}${a.active ? "" : " (inactive)"}`)),
  );
  if ([...select.options].some((o) => o.value === current)) select.value = current;
}

function renderAgents() {
  const rows = state.agents.map((agent) =>
    el(
      "tr",
      {},
      el("td", {}, el("b", {}, agent.name)),
      el("td", {}, voiceLabel(agent.voice)),
      el("td", {}, agent.campaigns.length ? agent.campaigns.map((key) => el("span", { class: "chip" }, campaignLabel(key))) : el("span", { class: "muted" }, "None")),
      el(
        "td",
        {},
        el("input", {
          type: "checkbox",
          class: "switch",
          ...(agent.active ? { checked: "" } : {}),
          "aria-label": `${agent.name} active`,
          onchange: (event) => updateAgent(agent.id, { active: event.target.checked }),
        }),
      ),
      el(
        "td",
        {},
        el("button", { class: "link", type: "button", onclick: () => editAgent(agent) }, "Edit"),
        el("button", { class: "link danger", type: "button", onclick: () => deleteAgent(agent) }, "Delete"),
      ),
    ),
  );
  $("#agents-table tbody").replaceChildren(...rows);
}

function resetAgentForm() {
  state.editing = null;
  const form = $("#agent-form");
  form.reset();
  form.elements.id.value = "";
  $("#agent-form-title").textContent = "New agent";
  $("#agent-save").textContent = "Create agent";
  $("#agent-cancel").hidden = true;
  $("#agent-error").textContent = "";
  $("#campaign-checks").replaceChildren(
    ...state.config.campaigns.map((c) => el("label", {}, el("input", { type: "checkbox", name: "campaigns", value: c.key, checked: "" }), c.label)),
  );
}

function editAgent(agent) {
  resetAgentForm();
  state.editing = agent.id;
  const form = $("#agent-form");
  form.elements.id.value = agent.id;
  form.elements.name.value = agent.name;
  form.elements.voice.value = agent.voice;
  form.querySelectorAll('input[name="campaigns"]').forEach((box) => (box.checked = agent.campaigns.includes(box.value)));
  $("#agent-form-title").textContent = `Edit ${agent.name}`;
  $("#agent-save").textContent = "Save changes";
  $("#agent-cancel").hidden = false;
  form.elements.name.focus();
}

async function updateAgent(id, changes) {
  try {
    await api(`/api/agents/${id}`, { method: "PATCH", body: JSON.stringify(changes) });
  } catch (error) {
    alert(error.message);
  }
  await loadAgents();
}

async function deleteAgent(agent) {
  if (!confirm(`Delete ${agent.name}?`)) return;
  try {
    await api(`/api/agents/${agent.id}`, { method: "DELETE" });
  } catch (error) {
    alert(error.message);
  }
  if (state.editing === agent.id) resetAgentForm();
  await loadAgents();
}

$("#agent-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const body = {
    name: form.elements.name.value.trim(),
    voice: form.elements.voice.value,
    campaigns: [...form.querySelectorAll('input[name="campaigns"]:checked')].map((box) => box.value),
  };
  try {
    if (state.editing) await api(`/api/agents/${state.editing}`, { method: "PATCH", body: JSON.stringify(body) });
    else await api("/api/agents", { method: "POST", body: JSON.stringify(body) });
    resetAgentForm();
    await loadAgents();
  } catch (error) {
    $("#agent-error").textContent = error.message;
  }
});
$("#agent-cancel").addEventListener("click", resetAgentForm);
$("#preview-btn").addEventListener("click", async () => {
  const form = $("#agent-form");
  const params = new URLSearchParams({ voice: form.elements.voice.value, name: form.elements.name.value || "Emily" });
  const button = $("#preview-btn");
  button.disabled = true;
  try {
    const response = await fetch(`/api/voices/preview?${params}`);
    if (!response.ok) throw new Error((await response.json().catch(() => ({}))).detail || "Preview failed");
    state.preview?.pause();
    state.preview = new Audio(URL.createObjectURL(await response.blob()));
    await state.preview.play();
  } catch (error) {
    $("#agent-error").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

// ---------------------------------------------------------------------------- the call
const STATUS = {
  connecting: ["Connecting…", "busy"],
  live: ["Live — you're the lead", "live"],
  speaking: ["Agent speaking", "live"],
  thinking: ["Agent thinking…", "busy"],
  listening: ["Listening", "live"],
  ended: ["Call ended", ""],
  error: ["Error", "error"],
};

function setStatus(key, detail) {
  const [text, cls] = STATUS[key] ?? [key, ""];
  $("#status-text").textContent = detail ? `${text}: ${detail}` : text;
  $("#status-dot").className = `dot ${cls}`;
}

function setCalling(on) {
  $("#call-btn").classList.toggle("live", on);
  $("#call-label").textContent = on ? "Hang up" : "Start call";
  $("#mute-btn").hidden = !on;
  $("#mute-btn").textContent = "Mute";
  $("#lead-form").querySelectorAll("input, select").forEach((input) => (input.disabled = on));
  if (!on) $("#level-bar").style.width = "0";
}

function addMessage(container, role, text, lineId) {
  container.querySelector(".empty")?.remove();
  const piece = el("span", { class: "text" }, text);
  if (lineId) state.lines.set(lineId, piece);
  const last = container.lastElementChild;
  if (last?.classList.contains("msg") && last.classList.contains(role)) {
    last.append(" ", piece); // the same speaker's next sentence joins their bubble
  } else {
    const who = role === "agent" ? state.agentName ?? "Agent" : "You";
    container.append(el("div", { class: `msg ${role}` }, el("span", { class: "who" }, who), piece));
  }
  container.scrollTop = container.scrollHeight;
}

function addSystemNote(container, text) {
  container.append(el("div", { class: "sys" }, text));
  container.scrollTop = container.scrollHeight;
}

const OUTCOME_TONE = {
  booked: "good", callback: "warn", still_deciding: "warn", will_call_back: "warn", asked_for_human: "warn",
  not_interested: "bad", do_not_call: "bad", already_handled: "neutral", wrong_number: "bad",
  no_answer: "neutral", no_outcome: "neutral", in_progress: "live",
};

function renderOutcome(target, outcome, actions) {
  const status = outcome?.status ?? "in_progress";
  const badge = target.badge;
  badge.textContent = state.config.outcomes[status] ?? status;
  badge.className = `badge ${OUTCOME_TONE[status] ?? "neutral"}`;
  const rows = [];
  const add = (label, value) => value && rows.push(el("dt", {}, label), el("dd", {}, value));
  if (outcome?.booking) {
    const b = outcome.booking;
    add("Visit", `${b.day}, ${b.arrival_window}`);
    add("Job type", b.job_type);
    add("Address", b.service_address);
    add("Notes", b.notes);
    const labels = { homeowner: "Owner", system_age: "System age", current_issue: "Issue", equipment_location: "Equipment", payment: "Payment", timeline: "Timeline", email: "Estimate email" };
    for (const [key, value] of Object.entries(b.details ?? {})) add(labels[key] ?? key, value);
  }
  if (outcome?.callback) add("Call back", outcome.callback.when + (outcome.callback.date ? ` (${outcome.callback.date})` : ""));
  if (outcome?.do_not_call) add("Do not call", "Yes");
  add("Reason", outcome?.reason);
  add("Notes", outcome?.notes);
  target.details.replaceChildren(...rows);
  target.actions.replaceChildren(...(actions ?? []).map((action) => el("li", {}, action)));
}

const liveOutcome = { badge: $("#outcome-status"), details: $("#outcome-details"), actions: $("#outcome-actions") };

async function startCall() {
  const form = $("#lead-form");
  const lead = Object.fromEntries(["name", "phone", "address", "source", "request"].map((key) => [key, form.elements[key].value]));
  const chosen = state.agents.find((a) => a.id === $("#agent-select").value);
  const start = { lead, campaign: $("#campaign").value, agent: chosen ? { id: chosen.id, name: chosen.name, voice: chosen.voice } : null };
  state.agentName = chosen?.name ?? "Agent";
  state.lines = new Map();
  $("#agent-tag").textContent = chosen ? `${chosen.name} · ${voiceLabel(chosen.voice)}` : "";
  const transcript = $("#transcript");
  transcript.replaceChildren();
  $("#partial").textContent = "";
  renderOutcome(liveOutcome, { status: "in_progress" }, []);
  state.callError = "";
  setCalling(true);

  const call = new WebCall(start, {
    onStatus: (status, detail) => {
      if (status === "ended" || status === "error") {
        setCalling(false);
        state.call = null;
        $("#partial").textContent = "";
      }
      if (status === "ended" && state.callError) setStatus("error", state.callError);
      else setStatus(status, detail);
    },
    onLevel: (level) => ($("#level-bar").style.width = `${Math.round(level * 100)}%`),
    onEvent: (message) => {
      switch (message.event) {
        case "agent":
          state.agentName = message.agent.name;
          $("#agent-tag").textContent = `${message.agent.name} · ${voiceLabel(message.agent.voice)}`;
          break;
        case "transcript":
          if (message.role === "caller") $("#partial").textContent = "";
          addMessage(transcript, message.role, message.text, message.line);
          break;
        case "transcript_update": {
          const piece = state.lines.get(message.line);
          if (piece) {
            piece.textContent = message.text;
            piece.classList.add("cut");
          }
          break;
        }
        case "caller_partial":
          $("#partial").textContent = message.text;
          break;
        case "state":
          setStatus(message.state);
          break;
        case "outcome":
          renderOutcome(liveOutcome, message.outcome, message.actions);
          break;
        case "hangup":
          addSystemNote(transcript, "The agent hung up.");
          break;
        case "error":
          state.callError = message.message;
          setStatus("error", message.message);
          break;
      }
    },
  });
  state.call = call;
  await call.start();
}

$("#call-btn").addEventListener("click", () => {
  if (state.call) {
    state.call.stop();
    addSystemNote($("#transcript"), "You hung up.");
  } else {
    startCall();
  }
});
$("#mute-btn").addEventListener("click", () => {
  if (!state.call) return;
  state.call.setMuted(!state.call.muted);
  $("#mute-btn").textContent = state.call.muted ? "Unmute" : "Mute";
});

// ---------------------------------------------------------------------------- history
async function loadCalls() {
  const calls = await api("/api/calls");
  $("#calls-empty").hidden = calls.length > 0;
  $("#calls-table tbody").replaceChildren(
    ...calls.map((call) => {
      const row = el(
        "tr",
        { onclick: () => showCall(call.id, row) },
        el("td", {}, new Date(call.started_at).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })),
        el("td", {}, call.lead || "—"),
        el("td", {}, call.agent || "—"),
        el("td", {}, call.outcome || "—"),
        el("td", {}, call.seconds ? `${Math.round(call.seconds)}s` : "—"),
      );
      return row;
    }),
  );
}

async function showCall(id, row) {
  document.querySelectorAll("#calls-table tr.selected").forEach((r) => r.classList.remove("selected"));
  row.classList.add("selected");
  const call = await api(`/api/calls/${id}`);
  const box = $("#call-detail");
  box.replaceChildren();
  const previous = state.agentName;
  state.agentName = call.agent?.name;
  const target = { badge: el("div", { class: "badge" }), details: el("dl", { class: "details" }), actions: el("ul", { class: "actions" }) };
  renderOutcome(target, call.outcome, call.actions);
  box.append(el("div", {}, target.badge, target.details, target.actions));
  for (const line of call.transcript ?? []) addMessage(box, line.role, line.text);
  if (!call.transcript?.length) addSystemNote(box, "Nothing was said on this call.");
  state.agentName = previous;
  box.scrollTop = 0;
}

init().catch((error) => setStatus("error", error.message));
