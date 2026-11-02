/* DEEBOT control UI.
 *
 * Deliberately dependency-free: no build step, no framework. The interesting logic lives
 * server-side (single writer, watchdog, throttling); this file is a view + an edge-triggered
 * input source. Keep it that way.
 */

const $ = (id) => document.getElementById(id);

let socket = null;
let retryMs = 800;
let isDriver = false;
let pendingStep = true;
let lastPosition = null;

// ---------------------------------------------------------------------------------
// websocket
// ---------------------------------------------------------------------------------
function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  socket = new WebSocket(`${proto}://${location.host}/ws`);

  socket.onopen = () => {
    retryMs = 800;
    setBadge("conn-badge", "connected", "ok");
  };

  socket.onclose = () => {
    setBadge("conn-badge", "offline", "bad");
    release();
    setTimeout(connect, retryMs);
    retryMs = Math.min(retryMs * 1.6, 8000);
  };

  socket.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    if (msg.type === "state") {
      if (typeof msg.is_driver === "boolean") setDriver(msg.is_driver);
      renderState(msg);
    } else if (msg.type === "lease") {
      setDriver(!!msg.is_driver);
    } else if (msg.type === "error") {
      showBanner(msg.detail, "err");
    } else if (msg.type === "reply") {
      showBanner("reply: " + JSON.stringify(msg.reply).slice(0, 300), "info");
    }
  };
}

function send(payload) {
  if (!socket || socket.readyState !== WebSocket.OPEN) {
    showBanner("not connected", "err");
    return;
  }
  socket.send(JSON.stringify(payload));
}

function setDriver(value) {
  isDriver = value;
  document.querySelectorAll(".pad button").forEach((b) => {
    b.disabled = !value;
  });
  $("btn-panic").disabled = !value;
  if (!value) {
    showBanner("Read-only view — another tab is driving, or you have not taken control.", "info");
  } else {
    hideBanner();
  }
}

// ---------------------------------------------------------------------------------
// rendering
// ---------------------------------------------------------------------------------
function renderState(s) {
  $("device-name").textContent = s.device?.name
    ? `${s.device.name} · ${s.device.class ?? "?"}`
    : "not connected";

  const connected = !!s.connected;
  setBadge("conn-badge", connected ? "online" : "offline", connected ? "ok" : "bad");

  const modeBadge = $("mode-badge");
  modeBadge.hidden = !s.simulated;
  if (s.simulated) {
    modeBadge.textContent = "SIMULATED";
    modeBadge.className = "badge warn";
  }

  $("st-battery").textContent = s.battery != null ? `${s.battery}%` : "—";
  $("st-state").textContent = s.state ?? "—";
  $("st-mode").textContent = s.work_mode ?? "—";
  $("st-driving").textContent = s.driving ?? "idle";
  $("st-rooms").textContent = (s.rooms ?? []).join(", ") || "—";
  $("st-pos").textContent = s.position
    ? `x=${Math.round(s.position.x)} y=${Math.round(s.position.y)} a=${Math.round(s.position.a)}°`
    : "—";
  if (s.limits?.watchdog_ms) $("wd-ms").textContent = s.limits.watchdog_ms;
  if (s.limits?.pulse_gap_ms) $("pulse-gap").textContent = s.limits.pulse_gap_ms;
  if (s.position) {
    if (pendingStep && lastPosition && (s.position.x !== lastPosition.x || s.position.y !== lastPosition.y)) {
      const dx = s.position.x - lastPosition.x;
      const dy = s.position.y - lastPosition.y;
      $("st-step").textContent = `Δx=${Math.round(dx)} Δy=${Math.round(dy)} units`;
      pendingStep = false;
    }
    lastPosition = s.position;
  }

  if (s.error) showBanner(s.error, "err");

  renderLog(s.log ?? []);
  $("btn-disconnect").disabled = !connected;
  $("btn-connect").disabled = connected;
}

function renderLog(entries) {
  const body = $("log-body");
  if (!entries.length) {
    body.innerHTML = '<tr><td colspan="5" style="color:#7d8f9e">no commands yet</td></tr>';
    return;
  }
  const rows = entries
    .slice()
    .reverse()
    .map((e) => {
      const time = new Date(e.ts * 1000).toLocaleTimeString([], { hour12: false });
      const code = e.code == null ? "—" : e.code;
      const cls = e.code === 0 ? "code-0" : e.code == null ? "" : "code-err";
      const bodyText = e.body == null ? "" : JSON.stringify(e.body);
      return `<tr><td>${time}</td><td>${e.rcp}</td>` +
        `<td class="body" title='${escapeAttr(bodyText)}'>${escapeHtml(bodyText)}</td>` +
        `<td class="${cls}">${code}</td><td>${e.rtt_ms} ms</td></tr>`;
    })
    .join("");
  body.innerHTML = rows;

  const rtts = entries.filter((e) => e.rcp === "move").map((e) => e.rtt_ms);
  if (rtts.length >= 3) {
    const sorted = [...rtts].sort((a, b) => a - b);
    const p50 = sorted[Math.floor(sorted.length / 2)];
    $("latency-hint").textContent =
      `move RTT over ${rtts.length} commands: p50 ${p50} ms, max ${Math.max(...rtts)} ms. ` +
      (p50 > 350 ? "That is why the pad is hold-to-move, not analog." : "");
  }
}

function setBadge(id, text, kind) {
  const el = $(id);
  el.textContent = text;
  el.className = "badge " + (kind ?? "");
}

function showBanner(text, kind) {
  const el = $("banner");
  el.textContent = text;
  el.className = `banner show ${kind}`;
}

function hideBanner() {
  $("banner").className = "banner info";
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function escapeAttr(s) { return escapeHtml(s); }

// ---------------------------------------------------------------------------------
// edge-triggered driving
// ---------------------------------------------------------------------------------
/* One `move` is a discrete pulse (measured: ~1 m forward, ~0.45 m backward), and it
 * stops by itself. So a tap sends a fixed number of pulses — holding a button does not
 * mean "keep driving", and pretending otherwise would teach the wrong muscle memory. */
function pulse(act) {
  if (!isDriver) {
    showBanner("Take control first (read-only view).", "err");
    return;
  }
  if (act === "stop") {
    send({ type: "drive", act: "stop" });
    highlight(null);
    return;
  }
  const count = Math.max(1, Math.min(Number($("pulses").value) || 1, 10));
  pendingStep = true;
  highlight(act);
  send({ type: "drive", act, pulses: count });
  setTimeout(() => highlight(null), 400);
}

function turnBy(direction) {
  if (!isDriver) {
    showBanner("Take control first (read-only view).", "err");
    return;
  }
  pendingStep = true;
  highlight(direction === "left" ? "turnLeft" : "turnRight");
  send({ type: "turn", direction, degrees: turnStep() });
  setTimeout(() => highlight(null), 600);
}

function release() {
  send({ type: "drive", act: "stop" });
  highlight(null);
}

function highlight(act) {
  document.querySelectorAll(".pad button").forEach((b) => {
    b.classList.toggle("active", b.dataset.act === act);
  });
}

// pointer (mouse + touch)
document.querySelectorAll(".pad button").forEach((button) => {
  const act = button.dataset.act;
  button.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    if (act === "turnLeft") turnBy("left");
    else if (act === "turnRight") turnBy("right");
    else pulse(act);
  });
});

// keyboard
const TURN_KEYS = { a: "left", d: "right", arrowleft: "left", arrowright: "right" };
const MOVE_KEYS = { w: "forward", s: "backward", arrowup: "forward", arrowsdown: "backward" };

function turnStep() {
  return Number($("turn-step").value) || 45;
}

function syncTurnLabels() {
  const label = `${turnStep()}°`;
  $("turn-left-label").textContent = label;
  $("turn-right-label").textContent = label;
}
window.addEventListener("keydown", (e) => {
  if (e.target.matches("input, select, textarea")) return;
  const key = e.key.toLowerCase();
  if (key === " ") {
    e.preventDefault();
    send({ type: "stop" });
    highlight(null);
    return;
  }
  const move = MOVE_KEYS[key];
  const turn = TURN_KEYS[key];
  if (!move && !turn) return;
  e.preventDefault();
  if (e.repeat) return;
  if (move) pulse(move);
  else turnBy(turn);
});

// ---------------------------------------------------------------------------------
// buttons
// ---------------------------------------------------------------------------------
$("btn-connect").onclick = connect;
$("btn-disconnect").onclick = () => {
  fetch("/api/disconnect", { method: "POST" }).catch(() => {});
};
$("btn-panic").onclick = () => {
  release();
  send({ type: "stop" });
};
$("turn-step").onchange = syncTurnLabels;
$("btn-mode").onclick = () => send({ type: "mode", mode: $("mode-select").value });
$("btn-goto").onclick = () => {
  const x = Number($("goto-x").value);
  const y = Number($("goto-y").value);
  if (!Number.isFinite(x) || !Number.isFinite(y)) return showBanner("x and y must be numbers", "err");
  send({ type: "goto", x, y });
};
$("btn-here").onclick = async () => {
  const state = await fetch("/api/state").then((r) => r.json());
  if (!state.position) return showBanner("no position known yet", "err");
  $("goto-x").value = Math.round(state.position.x);
  $("goto-y").value = Math.round(state.position.y);
};
$("btn-rooms").onclick = () => {
  const rooms = $("rooms-input").value
    .split(/[,;\s]+/)
    .filter(Boolean)
    .map(Number)
    .filter((n) => Number.isInteger(n));
  if (!rooms.length) return showBanner("no room ids", "err");
  send({ type: "rooms", rooms, count: Number($("rooms-count").value) || 1 });
};
$("btn-clean").onclick = () => send({ type: "clean" });
$("btn-raw").onclick = () => {
  const rcp = $("raw-rcp").value.trim();
  if (!rcp) return showBanner("missing rcp name", "err");
  let body = null;
  const raw = $("raw-body").value.trim();
  if (raw) {
    try {
      body = JSON.parse(raw);
    } catch {
      return showBanner("body is not valid JSON", "err");
    }
  }
  send({ type: "raw", rcp, body });
};

syncTurnLabels();

// if the server already has a session, adopt it
(async () => {
  const state = await fetch("/api/state").then((r) => r.json()).catch(() => null);
  if (state?.connected) renderState(state);
  connect();
})();
