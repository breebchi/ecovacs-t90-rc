/* DEEBOT control UI.
 *
 * Deliberately dependency-free: no build step, no framework. The interesting logic lives
 * server-side (single writer, watchdog, throttling); this file is a view + an edge-triggered
 * input source. Keep it that way.
 */

const $ = (id) => document.getElementById(id);
const { fitMap, projectPoint, unprojectPoint, pointInBounds, roomAtPoint } = MapViewport;

let socket = null;
let retryMs = 800;
let isDriver = false;
let driverKnown = false;
let pendingStep = true;
let lastPosition = null;
let lastState = null;
// state.capabilities from the gateway, or null when it does not report one (an older
// gateway, or a disconnected robot). Null means "assume the pre-capability UI".
let capabilities = null;

let mapScene = null;
let mapLoading = false;
let mapRetryAt = 0;
let mapDrawQueued = false;
let mapTarget = null; // {x, y} in whole millimetres — Point mode, never sent until confirmed
let roomTargets = []; // room-layer entries — Room mode, multi-select, never sent until confirmed
let mapMode = "point"; // "point" | "room" — one tap means exactly one action
let mapHover = null;  // {x, y, screenX, screenY, inBounds} — preview only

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
    // The hub does not broadcast after close(), so the socket is the offline signal. Persist
    // it in lastState as well: the 1 s clock reads lastState and must not re-show stale timers.
    lastState = { ...(lastState || {}), connected: false };
    renderActivity(lastState);
    renderMissionPanel(lastState);
    renderSchedulesPanel(lastState);
    renderMissionClocks();
    clearSelection();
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
  // State frames carry is_driver every time; only react when the lease actually changes so a
  // banner (e.g. a dry-run result) is not wiped by the next frame.
  const changed = !driverKnown || value !== isDriver;
  driverKnown = true;
  isDriver = value;
  applyDrivePad();
  $("btn-panic").disabled = !value;
  updateTargetUi();
  updateChargeButton();
  if (!changed) return;
  if (!value) {
    showBanner("Read-only view — another tab is driving, or you have not taken control.", "info");
  } else {
    hideBanner();
  }
}

// ---------------------------------------------------------------------------------
// capabilities (state.capabilities) — what this robot can actually do
// ---------------------------------------------------------------------------------
/* The gateway describes the connected robot with a capability object. The UI uses it to
 * disable controls that this robot does not implement, instead of letting the command fail
 * (or, worse, be silently ignored). When the gateway reports no capabilities (an older
 * gateway, or a disconnected robot) every helper below returns the permissive answer, so
 * the pre-capability behaviour is kept exactly. */
const WORK_MODE_LABELS = {
  vacuum: "vacuum only",
  mop: "mop only",
  vacuumAndMop: "vacuum + mop",
  mopAfterVacuum: "mop after vacuum",
};
const TURN_ACTS = new Set(["turnLeft", "turnRight", "turnAround"]);

function capabilityObject() {
  return capabilities && typeof capabilities === "object" ? capabilities : null;
}

function driveCapabilities() {
  const caps = capabilityObject();
  const drive = caps && caps.drive;
  return drive && typeof drive === "object" ? drive : null;
}

function cleaningCapabilities() {
  const caps = capabilityObject();
  const cleaning = caps && caps.cleaning;
  return cleaning && typeof cleaning === "object" ? cleaning : null;
}

function turnCapabilities() {
  const drive = driveCapabilities();
  const turn = drive && drive.turn;
  return turn && typeof turn === "object" ? turn : null;
}

function driveActs() {
  const drive = driveCapabilities();
  return drive && Array.isArray(drive.acts) ? drive.acts : null;
}

function supportsDriveAct(act) {
  if (act === "stop") return true; // stopping is never optional
  const acts = driveActs();
  return acts === null ? true : acts.includes(act);
}

function turnsAvailable() {
  const turn = turnCapabilities();
  return turn === null ? true : turn.style !== "none";
}

function cleanTypes() {
  const cleaning = cleaningCapabilities();
  return cleaning && Array.isArray(cleaning.clean_types) ? cleaning.clean_types : null;
}

function supportsCleanType(cleanType) {
  const types = cleanTypes();
  return types === null ? true : types.includes(cleanType);
}

function roomCountMax() {
  const cleaning = cleaningCapabilities();
  const max = cleaning && Number(cleaning.room_count_max);
  return Number.isInteger(max) && max >= 1 ? max : 5;
}

function stationAvailable() {
  const caps = capabilityObject();
  const station = caps && caps.station;
  if (!station || typeof station !== "object") return true;
  return station.available !== false;
}

function rawCommandsAvailable() {
  const caps = capabilityObject();
  if (!caps || typeof caps.raw_commands !== "boolean") return true;
  return caps.raw_commands;
}

function mapCapabilities() {
  const caps = capabilityObject();
  const map = caps && caps.map;
  return map && typeof map === "object" ? map : null;
}

function mapAvailable() {
  const map = mapCapabilities();
  return map === null ? true : map.available !== false;
}

/* Point mode cleans a mapPoint (the "spot" clean type); Room mode a freeClean. */
function pointModeAvailable() {
  return mapAvailable() && supportsCleanType("spot");
}

function roomModeAvailable() {
  if (!mapAvailable() || !supportsCleanType("rooms")) return false;
  const map = mapCapabilities();
  return map === null ? true : map.rooms !== false;
}

/* Keep the original tooltip so capability gating can be undone. */
function rememberTitle(element) {
  if (element && element.dataset.originalTitle == null) {
    element.dataset.originalTitle = element.title || "";
  }
}

/* A control the capability alone owns: disabled means "this robot cannot do it". */
function gateControl(id, enabled, reason) {
  const element = $(id);
  if (!element) return;
  rememberTitle(element);
  element.disabled = !enabled;
  element.title = enabled ? element.dataset.originalTitle : reason;
}

/* A control some other rule also disables (lease, connected, selection): capability only
 * ever forces it off; when the capability exists, the original rule decides again. */
function gateSharedControl(id, enabled, reason) {
  const element = $(id);
  if (!element) return;
  rememberTitle(element);
  if (!enabled) {
    element.dataset.capabilityDisabled = "1";
    element.disabled = true;
    element.title = reason;
  } else if (element.dataset.capabilityDisabled === "1") {
    delete element.dataset.capabilityDisabled;
    element.title = element.dataset.originalTitle;
  }
}

function applyDrivePad() {
  document.querySelectorAll(".pad button").forEach((button) => {
    const act = button.dataset.act;
    if (!act) return;
    rememberTitle(button);
    let why = "";
    let capabilityOk = true;
    if (act !== "stop") {
      if (TURN_ACTS.has(act) && !turnsAvailable()) {
        capabilityOk = false;
        why = "this robot cannot turn by an angle";
      } else if (!supportsDriveAct(act)) {
        capabilityOk = false;
        why = 'this robot does not support "' + act + '"';
      }
    }
    button.disabled = !isDriver || !capabilityOk;
    button.title = capabilityOk ? button.dataset.originalTitle : why;
  });
}

/* Rebuild #turn-step from capabilities.drive.turn.steps_deg, keeping the selection when
 * it is still offered and defaulting to 45 degrees otherwise. No-op when the list is unchanged. */
function rebuildTurnSteps() {
  const select = $("turn-step");
  if (!select) return;
  const turn = turnCapabilities();
  if (!turn || !Array.isArray(turn.steps_deg)) return;
  const wanted = turn.steps_deg
    .map(Number)
    .filter((step) => Number.isFinite(step) && step > 0);
  if (!wanted.length) return;
  const existing = [...select.options].map((option) => Number(option.value));
  const same = existing.length === wanted.length && existing.every((step, index) => step === wanted[index]);
  if (same) return;
  const current = Number(select.value);
  const keep = wanted.includes(current) ? current : wanted.includes(45) ? 45 : wanted[0];
  select.innerHTML = "";
  for (const step of wanted) {
    const option = document.createElement("option");
    option.value = String(step);
    option.textContent = step + "°";
    option.selected = step === keep;
    select.appendChild(option);
  }
  syncTurnLabels();
}

/* Rebuild #mode-select from capabilities.cleaning.work_modes, keeping the selection while
 * it is still supported. Canonical order is preserved (the server returns it that way). */
function rebuildWorkModes() {
  const select = $("mode-select");
  if (!select) return;
  const cleaning = cleaningCapabilities();
  if (!cleaning || !Array.isArray(cleaning.work_modes)) return;
  const wanted = cleaning.work_modes.filter((mode) => WORK_MODE_LABELS[mode]);
  if (!wanted.length) return;
  const existing = [...select.options].map((option) => option.value);
  const same = existing.length === wanted.length && existing.every((mode, index) => mode === wanted[index]);
  if (same) return;
  const current = select.value;
  const keep = wanted.includes(current) ? current : wanted[0];
  select.innerHTML = "";
  for (const mode of wanted) {
    const option = document.createElement("option");
    option.value = mode;
    option.textContent = WORK_MODE_LABELS[mode];
    option.selected = mode === keep;
    select.appendChild(option);
  }
  select.value = keep;
}

function applyCapabilityControls() {
  const spotOk = supportsCleanType("spot");
  const roomsOk = supportsCleanType("rooms");
  const autoOk = supportsCleanType("auto");
  gateControl("btn-goto", spotOk, "this robot cannot drive to a point (no spot cleaning)");
  gateControl("btn-here", spotOk, "this robot cannot drive to a point (no spot cleaning)");
  gateControl("btn-rooms", roomsOk, 'this robot does not support "rooms" cleaning');
  gateControl("btn-clean", autoOk, "this robot cannot start an automatic clean");

  const rawOk = rawCommandsAvailable();
  gateControl("btn-raw", rawOk, "this robot has no raw-command escape hatch");
  for (const id of ["raw-rcp", "raw-body"]) {
    const input = $(id);
    if (!input) continue;
    rememberTitle(input);
    input.disabled = !rawOk;
    input.title = rawOk ? input.dataset.originalTitle : "this robot has no raw-command escape hatch";
  }

  gateControl(
    "map-mode-point",
    pointModeAvailable(),
    mapAvailable() ? "this robot cannot clean a point" : "this robot has no floorplan",
  );
  gateControl(
    "map-mode-room",
    roomModeAvailable(),
    !mapAvailable()
      ? "this robot has no floorplan"
      : !supportsCleanType("rooms")
        ? "this robot does not support room cleaning"
        : "this robot map has no room polygons",
  );
  gateSharedControl("btn-map-reload", mapAvailable(), "this robot has no floorplan");
  gateSharedControl("btn-map-confirm", mapAvailable(), "this robot has no floorplan");

  const count = $("rooms-count");
  if (count) {
    const max = roomCountMax();
    if (count.max !== String(max)) count.max = String(max);
  }
}

/* The pulse gap is a capability of the robot (T90: 5.5 s) unless the gateway overrides it
 * with the legacy limits.pulse_gap_ms. The element is optional. */
function applyPulseGap(state) {
  const pulseGap = $("pulse-gap");
  if (!pulseGap) return;
  const drive = driveCapabilities();
  const gap = drive && drive.pulse_gap_ms != null ? drive.pulse_gap_ms : state?.limits?.pulse_gap_ms;
  if (gap != null && gap !== "") pulseGap.textContent = String(gap);
}

/* One place, called from renderState, that turns the gateway's capability object into the
 * set of controls the page offers. Disconnected or capability-less frames mean "no
 * information", not "nothing supported": the page keeps its pre-capability behaviour. */
function applyCapabilities(state) {
  capabilities = capabilitiesFromState(state);
  applyDrivePad();
  rebuildTurnSteps();
  rebuildWorkModes();
  applyCapabilityControls();
  applyPulseGap(state);
  const modeOk = mapMode === "room" ? roomModeAvailable() : pointModeAvailable();
  if (!modeOk && (pointModeAvailable() || roomModeAvailable())) {
    mapMode = pointModeAvailable() ? "point" : "room";
    updateMapModeUi();
    if (mapTarget || roomTargets.length) clearSelection("Map controls changed — pick a new target or room.");
  } else if (!modeOk && (mapTarget || roomTargets.length)) {
    clearSelection();
  }
  updateChargeButton();
  updateTargetUi();
}

// ---------------------------------------------------------------------------------
// rendering
// ---------------------------------------------------------------------------------
function capabilitiesFromState(state) {
  return state?.connected && state.capabilities && typeof state.capabilities === "object"
    ? state.capabilities
    : null;
}

/* "name · brand model" when the gateway reports identity; the old "name · class" when
 * it does not, so an older gateway still renders the same header. */
function deviceLabel(state) {
  const device = state?.device || {};
  if (!device.name) return "not connected";
  const brand = device.brand ? String(device.brand) : "";
  const model = device.class || device.model || null;
  if (!brand) return device.name + " · " + (device.class ?? "?");
  return model ? device.name + " · " + brand + " " + model : device.name + " · " + brand;
}

/* state.device.profile* — which model generation the brand resolved for this robot.
 * Absent on an older gateway: the row then shows a dash, with no warning. */
function applyDeviceProfile(device) {
  const el = $("st-profile");
  if (!el) return;
  const profile = device || {};
  const label = profile.profile_label || profile.profile || "—";
  const notes = [];
  if (profile.profile_supported === false) notes.push("borrowed");
  if (profile.profile_verified === false) notes.push("unverified");
  const suffix = notes.length ? " (" + notes.join(", ") + ")" : "";
  el.textContent = label + suffix;
  el.classList.toggle("warn", notes.length > 0);
  const parts = [];
  if (profile.protocol) parts.push("protocol " + String(profile.protocol));
  if (profile.profile_label || profile.profile) parts.push("profile " + String(label));
  if (profile.profile_supported === false) {
    parts.push("no profile matched this device class, so a borrowed capability profile is in use — capabilities may be wrong");
  }
  if (profile.profile_verified === false) {
    parts.push("this profile was inferred, not measured on this hardware — treat its behaviour as unverified");
  }
  el.title = parts.length ? parts.join(" · ") : "the model profile this brand resolved for the robot";
}

function renderState(s) {
  lastState = s;
  capabilities = capabilitiesFromState(s);
  maybeLoadMap(s);
  renderActivity(s);
  renderMissionPanel(s);
  renderSchedulesPanel(s);
  renderMissionClocks();
  syncTraceOverlay(s);
  $("device-name").textContent = deviceLabel(s);
  applyDeviceProfile(s.device);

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
  applyCapabilities(s);
  scheduleMapDraw();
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
// current activity (view-only)
// ---------------------------------------------------------------------------------
/* The gateway adds an "activity" key to every state frame and to GET /api/state (see
 * .tmp/activity-contract.md). This panel only reads it: no controls, no new requests, and
 * no dependency on being the driver — an observer tab sees exactly the same view. */
const ACTIVITY_ROBOT_LABELS = {
  idle: "Idle",
  cleaning: "Cleaning",
  returning: "Returning to station",
  docked: "Docked",
  paused: "Paused",
  error: "Error",
  manual: "Manual drive",
  unknown: "Unknown",
};
const ACTIVITY_STATION_LABELS = {
  idle: "Idle",
  emptying_dustbin: "Emptying dust bin",
  washing_mop: "Washing mop",
  drying_mop: "Drying mop",
  unknown: "Unknown",
};
const ACTIVITY_MANUAL_TEXT = {
  forward: "moving forward",
  backward: "moving backward",
  turnLeft: "turning left",
  turnRight: "turning right",
  turnAround: "turning around",
};
const ACTIVITY_HISTORY_PHRASES = {
  idle: "idle",
  cleaning: "cleaning",
  returning: "returning to station",
  docked: "docked",
  paused: "paused",
  error: "error",
  manual: "manual drive",
  emptying_dustbin: "emptying dust bin",
  washing_mop: "washing mop",
  drying_mop: "drying mop",
  unknown: "unknown",
};

/* CSS class-safe token for a state name ("emptying_dustbin" stays valid in a selector). */
function activityStateToken(value) {
  const token = String(value ?? "unknown")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "");
  return token || "unknown";
}

/* Only states the contract defines are shown as-is; anything else is "unknown". */
function activityKnownState(states, value) {
  return typeof value === "string" && Object.prototype.hasOwnProperty.call(states, value)
    ? value
    : "unknown";
}

/* HH:MM:SS in the browser's local time, for the history rows. */
function activityClock(ts) {
  const seconds = Number(ts);
  if (!Number.isFinite(seconds)) return "--:--:--";
  const date = new Date(seconds * 1000);
  const pad = (value) => String(value).padStart(2, "0");
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

/* One decimal at most ("12.4", "4"), null for a non-numeric stat. */
function activityStatText(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return null;
  return String(Number(number.toFixed(1)));
}

/* StatsEvent.time is in seconds (deebot-client's HA sensor divides by 60 for its minute
 * sensor; measured: 1260 s = 21 min). The card shows minutes. */
function activityMinutesText(seconds) {
  const number = Number(seconds);
  if (!Number.isFinite(number)) return null;
  return String(Math.max(0, Math.round(number / 60)));
}

/* "for 12s" / "for 3m 05s" from an epoch-seconds "since"; null when since is unknown. */
function activityDurationText(since) {
  if (since == null) return null;
  const started = Number(since);
  if (!Number.isFinite(started)) return null;
  const elapsed = Math.max(0, Math.floor(Date.now() / 1000 - started));
  if (elapsed < 60) return `for ${elapsed}s`;
  const minutes = Math.floor(elapsed / 60);
  return `for ${minutes}m ${String(elapsed % 60).padStart(2, "0")}s`;
}

function activityDistanceMm(state) {
  const position = state?.position;
  const station = state?.station;
  if (!position || !station) return null;
  if (![position.x, position.y, station.x, station.y].every(Number.isFinite)) return null;
  return Math.hypot(position.x - station.x, position.y - station.y);
}

/* The room under the robot, using the same roomAtPoint() as the map readout. */
function activityRoomName(state) {
  const position = state?.position;
  if (!mapScene || !position) return null;
  if (!Number.isFinite(position.x) || !Number.isFinite(position.y)) return null;
  const room = roomAtPoint(mapScene, position.x, position.y);
  if (!room) return null;
  if (room.name) return room.name;
  return room.room_id != null ? `room ${room.room_id}` : null;
}

function activityRobotLabel(robotState, battery, atStation) {
  if (robotState === "docked") {
    if (atStation !== true) return "Docked";
    return Number(battery) === 100 ? "Fully charged" : "Charging";
  }
  return ACTIVITY_ROBOT_LABELS[robotState] || "Unknown";
}

function activityRobotDetail(state, robot, robotState) {
  const parts = [];
  const room = activityRoomName(state);
  switch (robotState) {
    case "cleaning": {
      if (state?.work_mode) parts.push(String(state.work_mode));
      const stats = robot.stats || null;
      if (stats) {
        const area = activityStatText(stats.area);
        if (area != null) parts.push(`${area} m²`);
        const minutes = activityMinutesText(stats.time);
        if (minutes != null) parts.push(`${minutes} min`);
      }
      if (room) parts.push(`in ${room}`);
      break;
    }
    case "returning": {
      const distance = activityDistanceMm(state);
      if (distance != null) parts.push(`${(distance / 1000).toFixed(1)} m to station`);
      break;
    }
    case "error": {
      const error = robot.error || null;
      if (error) {
        if (error.code != null) parts.push(`error ${error.code}`);
        if (error.description) parts.push(String(error.description));
      }
      break;
    }
    case "manual": {
      const act = robot.detail == null ? null : String(robot.detail);
      if (act) parts.push(ACTIVITY_MANUAL_TEXT[act] || `manual drive (${act})`);
      if (room) parts.push(`in ${room}`);
      break;
    }
    case "idle":
    case "docked":
    case "paused": {
      if (state?.battery != null) parts.push(`${state.battery}% battery`);
      if (room) parts.push(`in ${room}`);
      break;
    }
    default: {
      if (room) parts.push(`in ${room}`);
      break;
    }
  }
  return parts.length ? parts.join(" · ") : "-";
}

function activityStationDetail(state, activity) {
  const atStation = activity?.robot?.at_station;
  const distance = activityDistanceMm(state);
  if (atStation === true) return "robot docked";
  if (atStation === false) {
    return distance != null
      ? `robot away · ${(distance / 1000).toFixed(1)} m to station`
      : "robot away";
  }
  return "robot position unknown";
}

function applyActivityCardState(card, value) {
  if (!card) return;
  const token = activityStateToken(value);
  card.className = `activity-card state-${token}`;
  card.dataset.state = value == null ? "unknown" : String(value);
  if (token === "paused") card.classList.add("state-warn");
}

function setActivityBadge(id, text, value) {
  const el = $(id);
  if (!el) return;
  el.textContent = text;
  el.className = `badge activity-badge state-${activityStateToken(value)}`;
  el.dataset.state = value == null ? "unknown" : String(value);
}

function setActivityStatus(text, kind) {
  const el = $("activity-updated");
  if (!el) return;
  el.textContent = text;
  el.className = "badge activity-updated" + (kind ? ` ${kind}` : "");
}

function hideActivityTimer(id) {
  const el = $(id);
  if (!el) return;
  el.hidden = true;
  el.textContent = "";
}

function updateActivityTimer(id, since) {
  const text = activityDurationText(since);
  if (text == null) {
    hideActivityTimer(id);
    return;
  }
  const el = $(id);
  if (!el) return;
  el.hidden = false;
  el.textContent = text;
}

/* Called by the single 1 s interval and by renderActivity(); reads the last state frame,
 * never the network. Offline or unreachable means the last snapshot is stale, so no timer may
 * keep ticking as if it were live. */
function renderActivityClocks(state = lastState) {
  const activity = state?.activity || null;
  if (state?.connected === false || activity?.available === false) {
    hideActivityTimer("activity-robot-timer");
    hideActivityTimer("activity-station-timer");
    return;
  }
  updateActivityTimer("activity-robot-timer", activity?.robot?.since);
  updateActivityTimer("activity-station-timer", activity?.station?.since);
}

function activityHistoryText(entry) {
  const who = entry.who === "station" ? "Station" : "Robot";
  const rawState = entry.state == null ? "unknown" : String(entry.state);
  let phrase = ACTIVITY_HISTORY_PHRASES[rawState] || rawState.replace(/_/g, " ");
  if (rawState === "manual" && entry.detail) {
    const act = ACTIVITY_MANUAL_TEXT[String(entry.detail)] || String(entry.detail);
    phrase = `manual drive (${act})`;
  }
  return `${who} started ${phrase}`;
}

function renderActivityHistory(activity) {
  const list = $("activity-history");
  if (!list) return;
  list.textContent = "";
  const entries = Array.isArray(activity?.history) ? activity.history : [];
  const rows = entries
    .filter((entry) => entry && typeof entry === "object")
    .sort((a, b) => (Number(b.ts) || 0) - (Number(a.ts) || 0))
    .slice(0, 8); // newest first, max 8 rows (the gateway keeps 12)
  if (!rows.length) {
    const empty = document.createElement("li");
    empty.className = "activity-history-empty";
    empty.textContent = "No activity yet";
    list.appendChild(empty);
    return;
  }
  for (const entry of rows) {
    const row = document.createElement("li");
    row.className = "activity-history-row";
    const time = document.createElement("span");
    time.className = "activity-history-time";
    time.textContent = activityClock(entry.ts);
    const text = document.createElement("span");
    text.className = "activity-history-text";
    text.textContent = activityHistoryText(entry);
    row.append(time, " · ", text);
    list.appendChild(row);
  }
}

function renderActivityRobot(state, activity, card) {
  const robot = activity?.robot || null;
  const timer = $("activity-robot-timer");
  if (!robot) {
    applyActivityCardState(card, "unknown");
    setActivityBadge("activity-robot-badge", "-", "unknown");
    $("activity-robot-main").textContent = "-";
    $("activity-robot-detail").textContent = "-";
    timer.hidden = true;
    timer.textContent = "";
    return;
  }
  const robotState = activityKnownState(ACTIVITY_ROBOT_LABELS, robot.state);
  $("activity-robot-main").textContent =
    activityRobotLabel(robotState, state?.battery, robot.at_station);
  $("activity-robot-detail").textContent = activityRobotDetail(state, robot, robotState);
  applyActivityCardState(card, robotState);
  setActivityBadge("activity-robot-badge", robotState, robotState);
}

function renderActivityStation(state, activity, card) {
  const station = activity?.station || null;
  const timer = $("activity-station-timer");
  if (!station) {
    applyActivityCardState(card, "unknown");
    setActivityBadge("activity-station-badge", "-", "unknown");
    $("activity-station-main").textContent = "-";
    $("activity-station-detail").textContent = "-";
    timer.hidden = true;
    timer.textContent = "";
    return;
  }
  const stationState = activityKnownState(ACTIVITY_STATION_LABELS, station.state);
  $("activity-station-main").textContent = ACTIVITY_STATION_LABELS[stationState];
  $("activity-station-detail").textContent = activityStationDetail(state, activity);
  applyActivityCardState(card, stationState);
  setActivityBadge("activity-station-badge", stationState, stationState);
}

/* A disconnected socket or an unreachable robot means the last activity snapshot is stale:
 * say so on the cards instead of letting an old "Charging" and its timer look live. The
 * history stays, because those transitions did happen. */
function renderActivityUnavailableCards(robotCard, stationCard, main, kind, detail) {
  for (const [card, prefix] of [
    [robotCard, "activity-robot"],
    [stationCard, "activity-station"],
  ]) {
    applyActivityCardState(card, kind);
    setActivityBadge(`${prefix}-badge`, kind, kind);
    const mainEl = $(`${prefix}-main`);
    const detailEl = $(`${prefix}-detail`);
    if (mainEl) mainEl.textContent = main;
    if (detailEl) detailEl.textContent = detail;
    hideActivityTimer(`${prefix}-timer`);
  }
}

function renderActivity(s) {
  const state = s || {};
  const activity = state.activity || null;
  const available = activity && typeof activity.available === "boolean" ? activity.available : null;
  if (!state.connected) {
    setActivityStatus("offline", "bad");
  } else if (!activity) {
    setActivityStatus("-", "");
  } else if (available === false) {
    setActivityStatus("robot unreachable", "warn");
  } else {
    setActivityStatus("live", "ok");
  }
  const updated = $("activity-updated");
  if (updated) {
    updated.title = activity?.updated != null
      ? `last activity update ${activityClock(activity.updated)}`
      : "";
  }
  const robotCard = $("activity-robot-badge")?.closest(".activity-card") || null;
  const stationCard = $("activity-station-badge")?.closest(".activity-card") || null;
  if (!state.connected) {
    renderActivityUnavailableCards(
      robotCard, stationCard, "Offline", "offline", "no connection to the gateway",
    );
  } else if (available === false) {
    renderActivityUnavailableCards(
      robotCard, stationCard, "Unreachable", "unreachable",
      "the robot is not answering the gateway",
    );
  } else {
    renderActivityRobot(state, activity, robotCard);
    renderActivityStation(state, activity, stationCard);
  }
  renderActivityHistory(activity);
  renderActivityClocks(state);
}

// ---------------------------------------------------------------------------------
// current mission + schedules & plans (view-only, M6)
// ---------------------------------------------------------------------------------
/* Both panels read the gateway's `mission` and `automation` keys from the state frames
 * (see .tmp/m6-contract.md §4/§5). Nothing in this section sends a robot command: the only
 * new request is the read-only GET /api/trace, fetched only while a mission is active or
 * the cleaned-path overlay is switched on. An observer (read-only) tab renders exactly the
 * same panels, and every field degrades to "-" when the gateway does not report it. */
const TRACE_MAX_POINTS = 600; // polyline downsampling budget
const MISSION_DAY_ABBR = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MISSION_TIMELINE_SKIP = new Set(["manual"]); // not a mission phase
const MISSION_MON_FRI = [false, true, true, true, true, true, false];

let traceData = null;       // last /api/trace payload ({clean_id, mid, total, points, error})
let traceFetchInFlight = false;
let traceRequestAt = 0;     // Date.now() of the last trace request (5 s poll throttle)
let traceDrawStats = null;  // {total, drawn, segments} of the last overlay draw

// -- small DOM helpers ------------------------------------------------------------
function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text != null) element.textContent = String(text);
  return element;
}

function clearNode(element) {
  if (!element) return;
  while (element.firstChild) element.removeChild(element.firstChild);
}

function emptyItem(text, className = "list-empty") {
  return node("li", className, text);
}

// -- contract objects + capability gating -----------------------------------------
function missionObject(state = lastState) {
  const mission = state?.mission;
  return mission && typeof mission === "object" ? mission : null;
}

function automationObject(state = lastState) {
  const automation = state?.automation;
  return automation && typeof automation === "object" ? automation : null;
}

/* The capability object to trust for a frame: the frame's own when it has one, else the
 * cached one (renderState stores it on every frame). Null means "no information". */
function capabilitiesFor(state) {
  const caps = state?.capabilities;
  if (caps && typeof caps === "object") return caps;
  return capabilityObject();
}

/* "ok" | "unsupported" | "unknown" | "offline" — the contract's automation capability. */
function automationSupport(state = lastState) {
  const frame = state || lastState || {};
  if (!frame.connected) return "offline";
  const caps = capabilitiesFor(frame);
  if (!caps) return "unknown"; // an older gateway: try the data, do not claim "unsupported"
  const automation = caps.automation;
  if (automation == null || automation === false || typeof automation !== "object") {
    return "unsupported";
  }
  return automation.schedules === true || automation.plans === true || automation.trace === true
    ? "ok"
    : "unsupported";
}

function traceCapabilityAvailable(state = lastState) {
  const caps = capabilitiesFor(state || lastState || {});
  if (!caps) return true; // unknown gateway: let the read-only endpoint answer
  const automation = caps.automation;
  if (!automation || typeof automation !== "object") return false;
  return automation.trace !== false;
}

function missionActive(state = lastState) {
  return missionObject(state)?.active === true;
}

// -- schedule formatting ----------------------------------------------------------
function scheduleTimeText(schedule) {
  const hour = Number(schedule?.hour);
  const minute = Number(schedule?.minute);
  if (!Number.isInteger(hour) || !Number.isInteger(minute)) return "—";
  return `${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}`;
}

/* repeat bitmap is Sunday-first; "0111110" = Mon-Fri (contract §1.1). */
function scheduleDaysText(schedule) {
  if (schedule?.only_once) return "once";
  const weekdays = schedule?.weekdays;
  if (!Array.isArray(weekdays) || weekdays.length !== 7) return "—";
  const flags = weekdays.map((day) => !!day);
  const count = flags.filter(Boolean).length;
  if (!count) return "no days";
  if (count === 7) return "Every day";
  if (flags.every((day, index) => day === MISSION_MON_FRI[index])) return "Mon-Fri";
  if (count === 2 && flags[0] && flags[6]) return "Sat-Sun";
  return flags.reduce((parts, day, index) => {
    if (day) parts.push(MISSION_DAY_ABBR[index]);
    return parts;
  }, []).join(", ");
}

/* The gateway's next_run_text is "<days> HH:MM"; fall back to the raw fields. */
function scheduleWhenText(schedule) {
  const published = schedule?.next_run_text;
  if (typeof published === "string" && published.trim()) return published.trim();
  const days = scheduleDaysText(schedule);
  const time = scheduleTimeText(schedule);
  if (days === "—" || time === "—") return "—";
  return `${days} ${time}`;
}

/* Relative "next run" text: "now" <= 1 min, "in 20h" < 24 h, "in 3d 2h" beyond. */
function relativeNextText(nextRun, nowMs = Date.now()) {
  const target = Number(nextRun);
  if (!Number.isFinite(target)) return null;
  const delta = target - nowMs / 1000;
  if (delta <= 60) return "now";
  if (delta < 24 * 3600) {
    const hours = Math.floor(delta / 3600);
    if (hours >= 1) return `in ${hours}h`;
    return `in ${Math.max(1, Math.floor(delta / 60))}m`;
  }
  const days = Math.floor(delta / 86400);
  const hours = Math.floor((delta - days * 86400) / 3600);
  return `in ${days}d ${hours}h`;
}

function scheduleById(sid, state = lastState) {
  if (sid == null) return null;
  const schedules = automationObject(state)?.schedules;
  if (!Array.isArray(schedules)) return null;
  return schedules.find((schedule) => schedule && String(schedule.sid) === String(sid)) || null;
}

function scheduleSortNumber(schedule) {
  const next = Number(schedule?.next_run);
  if (Number.isFinite(next)) return next;
  const hour = Number(schedule?.hour);
  const minute = Number(schedule?.minute);
  if (Number.isFinite(hour) && Number.isFinite(minute)) return hour * 60 + minute;
  return Infinity;
}

function sortedSchedules(schedules) {
  return (Array.isArray(schedules) ? schedules : [])
    .filter((schedule) => schedule && typeof schedule === "object")
    .slice()
    .sort((a, b) => {
      const aEnabled = a.enabled !== false;
      const bEnabled = b.enabled !== false;
      if (aEnabled !== bEnabled) return aEnabled ? -1 : 1;
      const aNext = scheduleSortNumber(a);
      const bNext = scheduleSortNumber(b);
      if (aNext !== bNext) return aNext - bNext;
      return String(a.sid ?? "").localeCompare(String(b.sid ?? ""));
    });
}

// -- mission formatting -----------------------------------------------------------
function sceneRoomName(roomId) {
  const id = Number(roomId);
  if (!Number.isFinite(id)) return null;
  for (const room of mapScene?.rooms ?? []) {
    if (Number(room.id) === id) return room.name || `room ${id}`;
  }
  return null;
}

function missionRoomName(room) {
  if (!room || typeof room !== "object") return null;
  if (room.name) return String(room.name);
  const id = room.id ?? room.room_id;
  if (id == null || !Number.isFinite(Number(id))) return null;
  return sceneRoomName(id) || `room ${id}`;
}

/* Contract title: plan name → source fallbacks → "No mission yet". */
function missionTitle(mission) {
  const plan = mission?.plan;
  if (plan && typeof plan === "object") {
    if (plan.name) return String(plan.name);
    if (plan.qcid != null) return "Saved plan";
  }
  const source = mission?.source;
  if (source === "schedule") return "Scheduled clean";
  if (source === "plan") return "Saved plan";
  if (source === "app") return "App-started clean";
  if (mission?.active === true) return "Manual run";
  if (mission && (mission.clean_id != null || mission.started != null)) return "Last session";
  return "No mission yet";
}

/* Contract badge: "Scheduled · Mon-Fri 09:30" / "Matched saved plan" / "App-started" /
 * "Not reported". Returns {text, kind} where kind feeds the badge colour classes. */
function missionSourceBadge(mission) {
  const attribution = mission?.attribution;
  if (attribution && typeof attribution === "object" && attribution.kind === "schedule") {
    if (attribution.confidence === "exact") {
      const schedule = scheduleById(attribution.sid);
      const when = schedule ? scheduleWhenText(schedule) : "—";
      return { text: when === "—" ? "Scheduled" : `Scheduled · ${when}`, kind: "ok" };
    }
    return { text: "Scheduled", kind: "warn" };
  }
  if (attribution && typeof attribution === "object" && attribution.kind === "plan") {
    return attribution.confidence === "inferred"
      ? { text: "Matched saved plan", kind: "warn" }
      : { text: "Saved plan", kind: "ok" };
  }
  if (mission?.source === "app") return { text: "App-started", kind: "" };
  if (mission?.source === "schedule") return { text: "Scheduled", kind: "warn" };
  if (mission?.source === "plan") return { text: "Saved plan", kind: "" };
  return { text: "Not reported", kind: "" };
}

function missionSessionExists(mission) {
  return !!mission && (
    mission.active === true || mission.clean_id != null || mission.started != null
  );
}

function missionElapsedText(mission, state = lastState) {
  if (!mission) return "—";
  if (mission.active === true) {
    if (state?.connected === false) return "—"; // stale frames must not tick
    const started = Number(mission.started);
    if (!Number.isFinite(started)) return "—";
    return missionDurationText(Math.max(0, Date.now() / 1000 - started));
  }
  const timeSeconds = Number(mission.stats?.time_s);
  if (Number.isFinite(timeSeconds)) return missionDurationText(timeSeconds);
  const started = Number(mission.started);
  if (!Number.isFinite(started)) return "—";
  return missionDurationText(Math.max(0, Number(mission.updated) - started || 0));
}

function missionDurationText(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds)));
  if (!Number.isFinite(total)) return "—";
  if (total < 60) return `${total}s`;
  const minutes = Math.floor(total / 60);
  if (total < 3600) return `${minutes}m ${String(total % 60).padStart(2, "0")}s`;
  const hours = Math.floor(total / 3600);
  return `${hours}h ${String(minutes % 60).padStart(2, "0")}m`;
}

/* Ordered chips: plan rooms when attributed, else the executed room order. */
function missionRoomEntries(mission) {
  const planRooms = Array.isArray(mission?.plan?.rooms) ? mission.plan.rooms : [];
  if (planRooms.length) {
    return planRooms.map((room) => {
      const rawState = room?.state;
      const state = rawState === "done" || rawState === "current" || rawState === "pending"
        ? rawState
        : "pending";
      const count = Number(room?.count);
      return {
        id: room?.id ?? null,
        name: missionRoomName(room) || (room?.id != null ? `room ${room.id}` : "room"),
        count: Number.isFinite(count) && count > 1 ? count : null,
        state,
      };
    });
  }
  const executed = Array.isArray(mission?.executed_rooms) ? mission.executed_rooms : [];
  const currentId = mission?.current_room?.id ?? null;
  return executed.map((roomId) => {
    const current = currentId != null && Number(currentId) === Number(roomId);
    return {
      id: roomId,
      name: (current ? mission?.current_room?.name : null) || sceneRoomName(roomId) || `room ${roomId}`,
      count: null,
      state: "done",
    };
  });
}

/* "1/8 rooms · 47 m² · 73 min" — the contract's progress line. */
function missionStatsText(mission, rooms) {
  const progress = mission?.progress && typeof mission.progress === "object" ? mission.progress : {};
  const stats = mission?.stats && typeof mission.stats === "object" ? mission.stats : {};
  const total = Number(progress.rooms_total);
  const done = Number(progress.rooms_done);
  const parts = [];
  if (Number.isFinite(total) && total > 0) {
    parts.push(`${Number.isFinite(done) ? Math.max(0, done) : 0}/${total} rooms`);
  } else if (rooms.length) {
    parts.push(`${rooms.length} room${rooms.length === 1 ? "" : "s"}`);
  }
  const area = activityStatText(stats.area);
  if (area != null) parts.push(`${area} m²`);
  const minutes = activityMinutesText(stats.time_s);
  if (minutes != null) parts.push(`${minutes} min`);
  return parts.length ? parts.join(" · ") : "—";
}

// -- mission rendering ------------------------------------------------------------
function renderMissionPanel(frame) {
  const state = frame || lastState || {};
  const panel = $("mission-panel");
  if (!panel) return;
  const mission = missionObject(state);
  const support = automationSupport(state);
  const session = missionSessionExists(mission);
  const showBody = session && state.connected !== false;

  panel.dataset.active = mission?.active === true ? "true" : "false";
  panel.dataset.source = mission?.source == null ? "" : String(mission.source);
  panel.classList.toggle("is-active", mission?.active === true);
  panel.classList.toggle("is-stale", state.connected === false);

  const emptyEl = $("mission-empty");
  const bodyEl = $("mission-body");
  let emptyText = "";
  if (!state.connected) {
    emptyText = "Offline — reconnect to see the current mission.";
  } else if (support === "unsupported") {
    emptyText = "This robot does not report mission data (no automation capability).";
  } else if (!session) {
    emptyText = "No mission yet — start a clean to see its plan and progress here.";
  }
  if (emptyEl) {
    emptyEl.hidden = showBody;
    if (!showBody) emptyEl.textContent = emptyText || "No mission data reported.";
  }
  if (bodyEl) bodyEl.hidden = !showBody;

  const titleEl = $("mission-title");
  if (titleEl) {
    titleEl.textContent = session ? missionTitle(mission) : "No mission yet";
    const qcid = mission?.plan?.qcid;
    titleEl.title = qcid != null ? `saved plan ${qcid}` : (session ? "mission reported by the gateway" : "");
  }
  const badge = missionSourceBadge(session ? mission : null);
  const badgeEl = $("mission-source");
  if (badgeEl) {
    badgeEl.textContent = badge.text;
    badgeEl.className = "badge mission-source" + (badge.kind ? ` ${badge.kind}` : "");
  }
  const startedEl = $("mission-started");
  if (startedEl) {
    if (showBody && Number.isFinite(Number(mission.started))) {
      startedEl.textContent = activityClock(mission.started);
      startedEl.title = new Date(Number(mission.started) * 1000).toLocaleString();
    } else {
      startedEl.textContent = "—";
      startedEl.title = "";
    }
  }
  const elapsedEl = $("mission-elapsed");
  if (elapsedEl) elapsedEl.textContent = showBody ? missionElapsedText(mission, state) : "—";

  if (!showBody) {
    clearNode($("mission-rooms"));
    clearNode($("mission-timeline"));
    const statsEl = $("mission-stats");
    if (statsEl) statsEl.textContent = "—";
    const currentEl = $("mission-current-room");
    if (currentEl) {
      currentEl.textContent = "current room —";
      currentEl.classList.remove("has-room");
    }
    const bar = $("mission-progress-bar");
    if (bar) bar.style.width = "0%";
    const progressEl = $("mission-progress");
    if (progressEl) {
      delete progressEl.dataset.fraction;
      progressEl.setAttribute("aria-valuenow", "0");
    }
    drawMissionCurve(null);
    return;
  }

  const rooms = missionRoomEntries(mission);
  renderMissionRooms(rooms);
  renderMissionTimeline(mission, state);
  renderMissionCurrentRoom(mission, state);

  const statsEl = $("mission-stats");
  if (statsEl) statsEl.textContent = missionStatsText(mission, rooms);
  const fraction = Number(mission?.progress?.fraction);
  const progressEl = $("mission-progress");
  const bar = $("mission-progress-bar");
  const percent = Number.isFinite(fraction) ? Math.min(1, Math.max(0, fraction)) * 100 : 0;
  if (bar) bar.style.width = `${percent.toFixed(1)}%`;
  if (progressEl) {
    if (Number.isFinite(fraction)) {
      progressEl.dataset.fraction = String(fraction);
      progressEl.setAttribute("aria-valuenow", String(Math.round(percent)));
    } else {
      delete progressEl.dataset.fraction;
      progressEl.setAttribute("aria-valuenow", "0");
    }
    progressEl.dataset.active = mission?.active === true ? "true" : "false";
    const progress = mission?.progress || {};
    progressEl.title = Number.isFinite(Number(progress.rooms_total))
      ? `${Number(progress.rooms_done) || 0}/${Number(progress.rooms_total)} rooms`
      : "no plan attributed — showing the executed room order";
  }
  drawMissionCurve(mission);
}

function renderMissionRooms(rooms) {
  const list = $("mission-rooms");
  if (!list) return;
  clearNode(list);
  if (!rooms.length) {
    list.appendChild(emptyItem("no room order reported"));
    return;
  }
  rooms.forEach((room) => {
    const chip = node("li", `room ${room.state}`);
    chip.dataset.roomId = room.id == null ? "" : String(room.id);
    chip.dataset.state = room.state;
    chip.title = room.id == null
      ? `${room.name} — ${room.state}`
      : `${room.name} (room ${room.id}) — ${room.state}`;
    chip.appendChild(node("span", "room-name", room.name));
    if (room.count != null) chip.appendChild(node("span", "room-count", `×${room.count}`));
    list.appendChild(chip);
  });
}

function renderMissionCurrentRoom(mission, state) {
  const element = $("mission-current-room");
  if (!element) return;
  const current = mission?.current_room;
  // An explicitly null current_room is a fact (e.g. the robot parked outside every room at
  // the end of a plan), not missing data: only fall back when the gateway omits the key.
  const hasCurrentKey = !!mission && Object.prototype.hasOwnProperty.call(mission, "current_room");
  let name = null;
  let id = null;
  if (current && typeof current === "object") {
    id = current.id ?? null;
    name = current.name || null;
    if (!name && id != null) name = sceneRoomName(id);
    if (!name && id != null) name = `room ${id}`;
  }
  if (!name && !hasCurrentKey) {
    // older gateway: fall back to the latest executed room for a meaningful readout
    const executed = Array.isArray(mission?.executed_rooms) ? mission.executed_rooms : [];
    if (executed.length) {
      id = executed[executed.length - 1];
      name = sceneRoomName(id) || `room ${id}`;
    }
  }
  if (name) {
    element.textContent = `current: ${name}${id != null ? ` (room ${id})` : ""}`;
    element.classList.add("has-room");
    element.title = state?.connected === false ? "stale — the gateway is offline" : "";
  } else {
    element.textContent = "current room —";
    element.classList.remove("has-room");
    element.title = "";
  }
}

function renderMissionTimeline(mission, state) {
  const list = $("mission-timeline");
  if (!list) return;
  clearNode(list);
  const history = Array.isArray(state?.activity?.history) ? state.activity.history : [];
  const started = Number(mission?.started);
  const rows = history
    .filter((entry) => entry && typeof entry === "object")
    .filter((entry) => !MISSION_TIMELINE_SKIP.has(String(entry.state ?? "")))
    // A second of tolerance: stats.start is the robot's frame, the history entry is stamped
    // when the hub received the transition (they can differ by a fraction of a second).
    .filter((entry) => !Number.isFinite(started) || Number(entry.ts) >= started - 2)
    .map((entry) => ({ entry, ts: Number(entry.ts) }))
    .filter((row) => Number.isFinite(row.ts))
    .sort((a, b) => a.ts - b.ts)
    .slice(-6);
  if (!rows.length) {
    list.appendChild(emptyItem("No session transitions yet"));
    return;
  }
  for (const { entry } of rows) {
    const row = node("li", "mission-timeline-row");
    row.dataset.state = entry.state == null ? "unknown" : String(entry.state);
    row.appendChild(node("span", "mission-timeline-time", activityClock(entry.ts)));
    row.appendChild(node("span", "mission-timeline-text", activityHistoryText(entry)));
    list.appendChild(row);
  }
}

/* Optional small area/time curve from mission.samples: area (m², accent) and cleaning
 * minutes (blue) over the sample index. Purely decorative — no data is inferred from it. */
function drawMissionCurve(mission) {
  const canvas = $("mission-curve");
  if (!canvas || !canvas.getContext) return;
  const rect = canvas.getBoundingClientRect();
  const width = rect.width || canvas.width || 480;
  const height = rect.height || 64;
  const dpr = window.devicePixelRatio || 1;
  const pixelWidth = Math.max(1, Math.round(width * dpr));
  const pixelHeight = Math.max(1, Math.round(height * dpr));
  if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
    canvas.width = pixelWidth;
    canvas.height = pixelHeight;
  }
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, width, height);

  const samples = Array.isArray(mission?.samples)
    ? mission.samples.filter((sample) => sample && typeof sample === "object")
    : [];
  const points = samples
    .map((sample) => ({
      area: Number(sample.area),
      minutes: Number(sample.time_s) / 60,
    }))
    .filter((point) => Number.isFinite(point.area) || Number.isFinite(point.minutes));
  const padding = 4;
  ctx.strokeStyle = "rgba(255,255,255,.06)";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(0, height - padding + 0.5);
  ctx.lineTo(width, height - padding + 0.5);
  ctx.stroke();
  if (points.length < 2) {
    ctx.fillStyle = "rgba(125,143,158,.8)";
    ctx.font = "10px ui-monospace, monospace";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText("stats samples appear during a run", width / 2, height / 2);
    return;
  }
  const areaMax = Math.max(1, ...points.map((point) => (Number.isFinite(point.area) ? point.area : 0)));
  const timeMax = Math.max(1, ...points.map((point) => (Number.isFinite(point.minutes) ? point.minutes : 0)));
  const xAt = (index) => (index / (points.length - 1)) * (width - 2 * padding) + padding;
  const yAt = (value, max) => height - padding - (value / max) * (height - 2 * padding);
  const drawSeries = (key, max, colour, fill) => {
    ctx.beginPath();
    points.forEach((point, index) => {
      const value = Number.isFinite(point[key]) ? point[key] : 0;
      const x = xAt(index);
      const y = yAt(value, max);
      if (index === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    if (fill) {
      ctx.lineTo(xAt(points.length - 1), height - padding);
      ctx.lineTo(xAt(0), height - padding);
      ctx.closePath();
      ctx.fillStyle = fill;
      ctx.fill();
    }
    ctx.strokeStyle = colour;
    ctx.lineWidth = 1.5;
    ctx.stroke();
  };
  drawSeries("area", areaMax, "rgba(53,208,186,.95)", "rgba(53,208,186,.12)");
  drawSeries("minutes", timeMax, "rgba(139,185,232,.9)", null);
  ctx.fillStyle = "rgba(125,143,158,.9)";
  ctx.font = "10px ui-monospace, monospace";
  ctx.textAlign = "left";
  ctx.textBaseline = "top";
  ctx.fillText(`area ${areaMax.toFixed(1)} m²`, 5, 3);
  ctx.fillStyle = "rgba(139,185,232,.9)";
  ctx.textAlign = "right";
  ctx.fillText(`${timeMax.toFixed(0)} min`, width - 5, 3);
}

// -- schedules & plans rendering --------------------------------------------------
function visiblePlans(plans) {
  const activeMid = lastState?.map?.mid;
  if (activeMid == null || activeMid === "") return plans;
  return plans.filter((plan) => plan && (plan.mid == null || String(plan.mid) === String(activeMid)));
}

function planRoomNames(plan) {
  const rooms = Array.isArray(plan?.rooms) ? plan.rooms : [];
  return rooms.map((room) => missionRoomName(room) || "—");
}

function renderSchedulesPanel(frame) {
  const state = frame || lastState || {};
  const support = automationSupport(state);
  const automation = automationObject(state);
  const schedules = Array.isArray(automation?.schedules) ? automation.schedules : [];
  const plans = Array.isArray(automation?.plans) ? automation.plans : [];
  const listEl = $("schedule-list");
  const planEl = $("plan-list");
  const noteEl = $("schedule-note");
  const countEl = $("schedule-count");
  const nextEl = $("schedule-next");
  if (!listEl || !planEl || !noteEl) return;

  const error = automation?.error == null ? "" : String(automation.error);
  let note = "";
  let noteKind = "";
  if (!state.connected) {
    note = "Offline — reconnect to read the robot's schedules and saved plans.";
  } else if (support === "unsupported") {
    note = "This robot does not report schedules, saved plans or a cleaned path (read-only).";
    noteKind = "warn";
  } else if (support === "unknown" && !automation) {
    note = "This gateway does not report schedule or plan data.";
  } else if (error) {
    note = `Schedules unavailable: ${error}`;
    noteKind = "warn";
  }
  noteEl.hidden = !note;
  noteEl.textContent = note;
  noteEl.className = "schedule-note" + (noteKind ? ` ${noteKind}` : "");

  const robotDataUsable = state.connected && support !== "unsupported";
  const sorted = robotDataUsable ? sortedSchedules(schedules) : [];
  const enabledCount = sorted.filter((schedule) => schedule.enabled !== false).length;
  if (countEl) {
    countEl.textContent = robotDataUsable
      ? `${schedules.length} schedule${schedules.length === 1 ? "" : "s"} (${enabledCount} enabled) · ` +
        `${plans.length} plan${plans.length === 1 ? "" : "s"}`
      : "—";
  }

  clearNode(listEl);
  if (!robotDataUsable) {
    listEl.appendChild(emptyItem(state.connected ? "no robot data" : "offline"));
  } else if (!sorted.length) {
    listEl.appendChild(emptyItem("No scheduled tasks reported"));
  } else {
    for (const schedule of sorted) {
      listEl.appendChild(scheduleRow(schedule));
    }
  }

  const soonest = robotDataUsable
    ? sorted.find((schedule) => schedule.enabled !== false && Number.isFinite(Number(schedule.next_run)))
    : null;
  if (nextEl) {
    if (soonest) {
      const when = scheduleWhenText(soonest);
      const relative = relativeNextText(soonest.next_run);
      const name = soonest.plan_name ? ` · ${soonest.plan_name}` : "";
      nextEl.textContent = `next: ${when}${name}${relative ? ` · ${relative}` : ""}`;
      nextEl.title = soonest.next_run_text ? `robot timezone: ${soonest.next_run_text}` : "";
    } else if (robotDataUsable && sorted.some((schedule) => schedule.enabled !== false)) {
      nextEl.textContent = "next: no upcoming run";
      nextEl.title = "";
    } else {
      nextEl.textContent = "next: —";
      nextEl.title = "";
    }
  }

  clearNode(planEl);
  if (!robotDataUsable) {
    planEl.appendChild(emptyItem(state.connected ? "no robot data" : "offline"));
    return;
  }
  const activePlans = visiblePlans(plans);
  if (!activePlans.length) {
    planEl.appendChild(emptyItem(plans.length ? "no saved plans for the active map" : "No saved plans reported"));
    return;
  }
  for (const plan of activePlans) {
    planEl.appendChild(planRow(plan));
  }
}

function scheduleRow(schedule) {
  const enabled = schedule.enabled !== false;
  const row = node("li", "schedule-row" + (enabled ? "" : " disabled"));
  row.dataset.sid = schedule.sid == null ? "" : String(schedule.sid);
  row.dataset.enabled = enabled ? "true" : "false";

  row.appendChild(node("span", "schedule-time", scheduleTimeText(schedule)));
  row.appendChild(node("span", "schedule-days", scheduleDaysText(schedule)));
  const planName = schedule.plan_name || (schedule.plan_qcid != null ? `plan ${schedule.plan_qcid}` : "—");
  row.appendChild(node("span", "schedule-plan", planName));
  const badge = node("span", `badge schedule-badge ${enabled ? "ok" : ""}`, enabled ? "enabled" : "paused");
  row.appendChild(badge);
  if (enabled) {
    const relative = relativeNextText(schedule.next_run);
    const nextText = relative || "no upcoming run";
    const next = node("span", "schedule-next-run", nextText);
    if (schedule.next_run_text) next.title = schedule.next_run_text;
    row.appendChild(next);
  } else {
    row.appendChild(node("span", "schedule-next-run", "—"));
  }
  return row;
}

function planRow(plan) {
  const order = planRoomNames(plan);
  const label = plan.name || (plan.qcid != null ? `plan ${plan.qcid}` : "plan");
  const row = node("li", "plan-row");
  row.dataset.qcid = plan.qcid == null ? "" : String(plan.qcid);
  row.appendChild(node("span", "plan-name", label));
  const count = order.length;
  row.appendChild(node("span", "plan-count", `${count} room${count === 1 ? "" : "s"}`));
  const rooms = node("span", "plan-rooms", order.length ? order.join(" → ") : "no rooms");
  rooms.title = order.join(" → ");
  row.appendChild(rooms);
  return row;
}

// -- cleaned-path trace overlay (read-only GET /api/trace) -------------------------
function traceOverlayEnabled() {
  return !!$("trace-overlay")?.checked;
}

function traceStatusText(text, kind = "") {
  const element = $("trace-status");
  if (!element) return;
  element.textContent = text;
  element.className = "sub" + (kind ? ` ${kind}` : "");
}

function updateTraceStatus() {
  if (!traceOverlayEnabled()) {
    traceStatusText("");
    return;
  }
  if (!traceData) {
    traceStatusText("cleaned path —");
    return;
  }
  if (traceData.error) {
    traceStatusText("cleaned path unavailable", "warn");
    return;
  }
  const total = Array.isArray(traceData.points) ? traceData.points.length : 0;
  if (!total) {
    traceStatusText("no cleaned path yet");
    return;
  }
  const sampled = traceDrawStats && traceDrawStats.total === total ? traceDrawStats : null;
  const drawn = sampled && sampled.drawn < total ? ` → ${sampled.drawn} drawn` : "";
  const breaks = sampled && sampled.segments > 1 ? ` · ${sampled.segments} legs` : "";
  traceStatusText(`cleaned path: ${total} pts${drawn}${breaks}`);
}

function tracePollNeeded(state = lastState) {
  return !!state?.connected && (missionActive(state) || traceOverlayEnabled());
}

function requestTrace(force = false) {
  if (!lastState?.connected) return;
  if (traceFetchInFlight) return;
  const now = Date.now();
  if (!force && now - traceRequestAt < 4000) return;
  traceRequestAt = now;
  fetchTrace(force);
}

/* GET /api/trace — read-only, served from the hub cache; ?refresh=1 asks the hub for one
 * fresh getMapTrace read. Failures are status text only: the panel never throws. */
async function fetchTrace(force) {
  if (traceFetchInFlight) return;
  traceFetchInFlight = true;
  try {
    const response = await fetch(`/api/trace${force ? "?refresh=1" : ""}`, { cache: "no-store" });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok || payload.error) {
      traceData = {
        ...(traceData || {}),
        error: String(payload.error || `trace unavailable (${response.status})`),
        points: [],
      };
    } else {
      traceData = payload;
    }
  } catch (error) {
    traceData = {
      ...(traceData || {}),
      error: String(error?.message || error),
      points: [],
    };
  } finally {
    traceFetchInFlight = false;
    updateTraceStatus();
    scheduleMapDraw();
  }
}

/* Called from renderState: capability gating for the toggle + first look at a new run. */
function syncTraceOverlay(state) {
  const input = $("trace-overlay");
  const supported = traceCapabilityAvailable(state);
  if (input) {
    input.disabled = !supported;
    if (!supported && input.checked) input.checked = false;
    if (!supported) traceStatusText("no cleaned path on this robot", "warn");
    else if (traceOverlayEnabled()) updateTraceStatus();
  }
  if (!supported || !state?.connected) return;
  if (!tracePollNeeded(state)) return;
  const mission = missionObject(state);
  const cleanId = mission?.clean_id == null ? null : String(mission.clean_id);
  const cachedId = traceData?.clean_id == null ? null : String(traceData.clean_id);
  if (!traceData || cachedId !== cleanId) requestTrace(false); // first look at a new run
}

function traceSegments(points) {
  // points[i] = [x, y, connected]; connected 1 = the line continues, 0 = pen-up here.
  const segments = [];
  let current = [];
  for (const point of points) {
    if (!Array.isArray(point) || point.length < 2) continue;
    const x = Number(point[0]);
    const y = Number(point[1]);
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    current.push([x, y]);
    if (!Number(point[2])) { // pen-up: the next point starts a new sub-path
      if (current.length > 1) segments.push(current);
      current = [];
    }
  }
  if (current.length > 1) segments.push(current);
  return segments;
}

/* Keep the polyline under TRACE_MAX_POINTS while preserving every sub-path's ends. */
function downsampleSegments(segments, maxPoints) {
  const total = segments.reduce((sum, segment) => sum + segment.length, 0);
  if (total <= maxPoints) return { segments, drawn: total };
  const sample = (stride) => {
    const kept = [];
    let drawn = 0;
    for (const segment of segments) {
      const points = [];
      for (let index = 0; index < segment.length; index += stride) points.push(segment[index]);
      if (points[points.length - 1] !== segment[segment.length - 1]) {
        points.push(segment[segment.length - 1]);
      }
      if (points.length < 2) continue;
      kept.push(points);
      drawn += points.length;
    }
    return { segments: kept, drawn };
  };
  let stride = Math.max(1, Math.ceil(total / maxPoints));
  let sampled = sample(stride);
  while (sampled.drawn > maxPoints && stride < total) {
    stride += 1;
    sampled = sample(stride);
  }
  return sampled;
}

function drawTraceOverlay(view) {
  if (!traceOverlayEnabled() || !traceData || traceData.error) return;
  if (!mapScene || !view) return;
  const traceMid = traceData.mid == null ? null : String(traceData.mid);
  const sceneMid = mapScene.mid == null ? null : String(mapScene.mid);
  if (traceMid && sceneMid && traceMid !== sceneMid) {
    traceStatusText("cleaned path is for another map", "warn");
    return;
  }
  const points = Array.isArray(traceData.points) ? traceData.points : [];
  if (!points.length) {
    traceDrawStats = { total: 0, drawn: 0, segments: 0 };
    updateTraceStatus();
    return;
  }
  const sampled = downsampleSegments(traceSegments(points), TRACE_MAX_POINTS);
  traceDrawStats = { total: points.length, drawn: sampled.drawn, segments: sampled.segments.length };
  if (!sampled.segments.length) {
    updateTraceStatus();
    return;
  }
  mapCtx.save();
  mapCtx.strokeStyle = "rgba(232,134,60,.92)";
  mapCtx.lineWidth = 1.6;
  mapCtx.lineJoin = "round";
  mapCtx.lineCap = "round";
  for (const segment of sampled.segments) {
    mapCtx.beginPath();
    tracePath(view, segment, false);
    mapCtx.stroke();
  }
  mapCtx.restore();
  updateTraceStatus();
}

// -- 1 s elapsed clock (reads the last frame, no network) --------------------------
function renderMissionClocks() {
  const elapsedEl = $("mission-elapsed");
  if (!elapsedEl) return;
  const bodyEl = $("mission-body");
  const mission = missionObject();
  if (!bodyEl || bodyEl.hidden || !mission || !lastState?.connected) {
    elapsedEl.textContent = "—";
    return;
  }
  elapsedEl.textContent = missionElapsedText(mission, lastState);
}

// ---------------------------------------------------------------------------------
// map
// ---------------------------------------------------------------------------------
const mapCanvas = $("map-canvas");
const mapCtx = mapCanvas.getContext("2d");
const ROOM_FILLS = [
  "rgba(53,208,186,.14)",
  "rgba(80,150,220,.14)",
  "rgba(232,134,60,.13)",
  "rgba(180,120,220,.13)",
  "rgba(78,201,123,.13)",
  "rgba(220,120,160,.13)",
];

function maybeLoadMap(state) {
  if (!state.connected) {
    if (mapScene) {
      mapScene = null;
      mapHover = null;
      clearSelection();
      updateHoverUi();
      updateMapMeta();
      scheduleMapDraw();
    }
    if (!mapLoading) {
      $("map-empty").hidden = false;
      $("map-empty").textContent = "Connect to load the floorplan.";
      $("map-meta").textContent = "not loaded";
      $("btn-map-reload").disabled = true;
    }
    return;
  }
  if (!mapAvailable()) {
    if (mapScene) {
      mapScene = null;
      mapHover = null;
      clearSelection();
      updateHoverUi();
      updateMapMeta();
      scheduleMapDraw();
    }
    $("map-empty").hidden = false;
    $("map-empty").textContent = "This robot has no floorplan — the map controls are disabled.";
    $("map-meta").textContent = "no floorplan";
    return;
  }
  const summary = state.map || {};
  const stale = mapScene && summary.mid && mapScene.mid !== summary.mid;
  if (stale && (mapTarget || roomTargets.length)) {
    clearSelection("Map changed — pick a new target or room.");
  }
  const needs = !mapScene || stale || summary.loaded === false;
  if (!needs || mapLoading || Date.now() < mapRetryAt) return;
  loadMap(false);
}

async function loadMap(force = false) {
  if (mapLoading) return;
  mapLoading = true;
  $("btn-map-reload").disabled = true;
  if (!mapScene) {
    $("map-meta").textContent = "loading…";
    $("map-empty").hidden = false;
    $("map-empty").textContent = "Loading floorplan…";
  }
  try {
    const response = await fetch(`/api/map${force ? "?refresh=1" : ""}`, { cache: "no-store" });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok || !payload.map) {
      throw new Error(payload.error || `map request failed (${response.status})`);
    }
    if (!lastState?.connected) return;  // disconnected while the request was in flight
    const hadSelection = !!mapTarget || roomTargets.length > 0;
    mapScene = payload.map;
    mapHover = null;
    mapRetryAt = 0;
    // A reload can change the floorplan geometry or map id underneath a pending selection.
    if (hadSelection) clearSelection("Map reloaded — pick a new target or room.");
    $("map-empty").hidden = true;
    $("btn-map-reload").disabled = false;
    updateHoverUi();
    updateMapMeta();
    renderActivity(lastState); // room name in the activity detail needs the loaded map
    renderMissionPanel(lastState); // fall back to map room names for executed rooms
    renderSchedulesPanel(lastState);
    scheduleMapDraw();
  } catch (error) {
    if (!lastState?.connected) return;
    mapRetryAt = Date.now() + 4000;
    $("map-meta").textContent = "map unavailable";
    $("map-empty").hidden = false;
    $("map-empty").textContent = `Map unavailable: ${error.message}. Retrying…`;
    $("btn-map-reload").disabled = false;
  } finally {
    mapLoading = false;
  }
}

function updateMapMeta() {
  if (!mapScene) {
    $("map-meta").textContent = "not loaded";
    return;
  }
  const bounds = mapScene.bounds || {};
  const size = bounds.width && bounds.height
    ? ` · ${(bounds.width / 1000).toFixed(2)} × ${(bounds.height / 1000).toFixed(2)} m`
    : "";
  const source = mapScene.source ? ` · ${mapScene.source === "live" ? "live" : "cached"}` : "";
  $("map-meta").textContent =
    `${mapScene.name || mapScene.mid} · ${(mapScene.rooms ?? []).length} rooms${size}${source}`;
}

function scheduleMapDraw() {
  if (mapDrawQueued) return;
  mapDrawQueued = true;
  requestAnimationFrame(() => {
    mapDrawQueued = false;
    drawMap();
  });
}

// -- map selection (M3 point / M4 room) ---------------------------------------------
// A tap only *selects*. In Point mode it selects a millimetre target; in Room mode it
// selects the room polygon under the finger. The only sends are confirmTarget() /
// confirmRoom(), behind the confirmation bar and the dry-run switch. (The manual
// Go-to-point and Rooms fields in Spot cleaning remain separate escape hatches.)

function canvasGeometry() {
  if (!mapScene) return null;
  const rect = mapCanvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return null;
  const view = fitMap(mapScene, rect.width, rect.height);
  if (!view || !(view.scale > 0)) return null;
  return { rect, view };
}

function mapPointAtEvent(event, geometry) {
  const screenX = event.clientX - geometry.rect.left;
  const screenY = event.clientY - geometry.rect.top;
  const [x, y] = unprojectPoint(geometry.view, screenX, screenY);
  return { x: Math.round(x), y: Math.round(y), screenX, screenY };
}

function mapPointPayload(x, y) {
  return { act: "start", content: { type: "mapPoint", value: `${x},${y}` } };
}

/* freeClean carries one "<count>,<room>" pair per room, separated by semicolons. */
function roomCleanValue(count, roomIds) {
  return roomIds.map((roomId) => `${count},${roomId}`).join(";");
}

function roomCleanPayload(count, roomIds) {
  return { act: "start", content: { type: "freeClean", value: roomCleanValue(count, roomIds) } };
}

function roomIdOf(room) {
  const id = Number(room?.room_id);
  return Number.isInteger(id) ? id : null;
}

function roomLabel(room) {
  if (room?.name) return room.name;
  const id = roomIdOf(room);
  return id == null ? "room" : `room ${id}`;
}

/* The robot does not care about tap order and a stable payload is easier to preview, so
 * selected rooms are displayed and sent in ascending room-id order. */
function selectedRoomEntries() {
  return [...roomTargets].sort((a, b) => (roomIdOf(a) ?? 0) - (roomIdOf(b) ?? 0));
}

function roomSelectionList(rooms) {
  return rooms.map((room) => `${roomLabel(room)} (room ${roomIdOf(room)})`).join(", ");
}

function roomSelectionLine(rooms, count, workMode) {
  const countText = count == null ? "invalid" : String(count);
  if (rooms.length === 1) {
    return `Clean ${roomLabel(rooms[0])} (room ${roomIdOf(rooms[0])}) · count ${countText} · ` +
      `work mode ${workMode ?? "unknown"}`;
  }
  return `Clean ${rooms.length} rooms: ${roomSelectionList(rooms)} · count ${countText} each · ` +
    `work mode ${workMode ?? "unknown"}`;
}

/* The count control in Spot cleaning is the single source of truth for both the manual
 * Rooms escape hatch and a room clean. Do not add a second one here. */
function roomCount() {
  const raw = Number($("rooms-count").value);
  return Number.isInteger(raw) && raw >= 1 && raw <= roomCountMax() ? raw : null;
}

function currentWorkMode() {
  const value = lastState?.work_mode;
  return value == null || value === "" ? null : String(value);
}

function targetRoom() {
  return mapTarget && mapScene ? roomAtPoint(mapScene, mapTarget.x, mapTarget.y) : null;
}

function targetDistanceMm() {
  const position = lastState?.position;
  if (!mapTarget || !position) return null;
  return Math.hypot(mapTarget.x - position.x, mapTarget.y - position.y);
}

function stationDistanceMm() {
  const position = lastState?.position;
  const station = lastState?.station;
  if (!position || !station) return null;
  if (![position.x, position.y, station.x, station.y].every(Number.isFinite)) return null;
  return Math.hypot(position.x - station.x, position.y - station.y);
}

function updateChargeButton() {
  const button = $("btn-charge");
  const connected = !!lastState?.connected;
  const noStation = !stationAvailable();
  const distance = stationDistanceMm();
  const atStation = distance != null && distance < 75;
  button.disabled = !isDriver || !connected || atStation || noStation;
  if (noStation) button.title = "this robot reports no charging station";
  else if (!isDriver) button.title = "take control first (read-only view)";
  else if (!connected) button.title = "not connected";
  else if (atStation) button.title = "already at the charging station";
  else button.title = 'send charge {"act":"go"} — return to the charging station';
}

function updateMapModeUi() {
  document.querySelectorAll("[data-map-mode]").forEach((button) => {
    const active = button.dataset.mapMode === mapMode;
    button.classList.toggle("is-active", active);
    button.setAttribute("aria-pressed", active ? "true" : "false");
  });
  mapCanvas.classList.toggle("room-mode", mapMode === "room");
  mapCanvas.setAttribute(
    "aria-label",
    mapMode === "room" ? "Floorplan — tap rooms to select them" : "Floorplan — click to select a target",
  );
}

function setMapMode(mode) {
  if (mode !== "point" && mode !== "room") return;
  if (mode === "room" && !roomModeAvailable()) return;
  if (mode === "point" && !pointModeAvailable()) return;
  if (mode === mapMode) return;
  mapMode = mode;
  clearSelection(); // a tap must never carry a target across modes
  updateMapModeUi();
  updateHoverUi();
  updateTargetUi();
  scheduleMapDraw();
  showBanner(
    mode === "room"
      ? "Room mode — hover a room, tap to add/remove it, then confirm. Taps never send."
      : "Point mode — hover the map, click to select, then confirm. Clicks never send.",
    "info",
  );
}

function updateHoverUi() {
  const el = $("map-hover");
  if (!mapScene) {
    el.textContent = "no map";
    el.classList.remove("warn");
    return;
  }
  if (!mapHover) {
    el.textContent = mapMode === "room" ? "move over a room" : "move over the map";
    el.classList.remove("warn");
    return;
  }
  if (mapMode === "room") {
    const room = mapHover.inBounds ? roomAtPoint(mapScene, mapHover.x, mapHover.y) : null;
    const where = !mapHover.inBounds
      ? "outside bounds"
      : room
        ? `${roomLabel(room)} (room ${roomIdOf(room)})`
        : "no room here";
    el.textContent = `x=${mapHover.x} y=${mapHover.y} · ${where}`;
    el.classList.toggle("warn", !mapHover.inBounds || !room);
    return;
  }
  const room = roomAtPoint(mapScene, mapHover.x, mapHover.y);
  const where = !mapHover.inBounds
    ? "outside bounds"
    : room
      ? (room.name || `room ${room.room_id}`)
      : "outside rooms";
  el.textContent = `x=${mapHover.x} y=${mapHover.y} · ${where}`;
  el.classList.toggle("warn", !mapHover.inBounds);
}

function updateTargetUi() {
  if (mapMode === "room") updateRoomUi();
  else updatePointUi();
}

function updatePointUi() {
  $("map-target-key").textContent = "target";
  $("map-distance-key").textContent = "distance";
  $("map-room-key").textContent = "room";

  const hasTarget = !!mapTarget;
  const room = targetRoom();
  const distance = targetDistanceMm();

  $("map-target-xy").textContent = hasTarget ? `x=${mapTarget.x}, y=${mapTarget.y}` : "click the map to select";
  $("map-target-dist").textContent = distance == null ? "—" : `${(distance / 1000).toFixed(2)} m`;
  $("map-target-room").textContent = !hasTarget
    ? "—"
    : room
      ? `inside ${room.name || `room ${room.room_id}`}`
      : "outside every room";
  $("map-target-room").classList.toggle("warn", hasTarget && !room);
  $("map-target-dist").classList.remove("warn");

  const bar = $("map-confirm");
  if (!hasTarget) {
    bar.hidden = true;
    return;
  }
  const dryRun = $("map-dry-run").checked;
  const payload = mapPointPayload(mapTarget.x, mapTarget.y);
  bar.hidden = false;
  bar.classList.toggle("dry", dryRun);
  $("map-confirm-title").textContent = dryRun ? "Dry run target" : "Confirm target";
  $("map-confirm-value").textContent = `mapPoint x=${mapTarget.x}, y=${mapTarget.y}`;
  $("map-confirm-payload").textContent = `clean_V2 ${JSON.stringify(payload)}`;
  $("map-confirm-warn").hidden = !!room;
  $("map-confirm-warn").textContent = room
    ? ""
    : "Warning: this point is outside every room polygon — the robot may not be able to reach it.";
  $("map-confirm-ro").hidden = isDriver;
  const inBounds = !!mapScene && pointInBounds(mapScene.bounds, mapTarget.x, mapTarget.y);
  $("btn-map-confirm").disabled = !isDriver || !inBounds || !lastState?.position;
  $("btn-map-confirm").textContent = dryRun ? "Confirm — dry run (print only)" : "Confirm — send robot";
}

function updateRoomUi() {
  const rooms = selectedRoomEntries();
  $("map-target-key").textContent = rooms.length > 1 ? "rooms" : "room";
  $("map-room-key").textContent = "work mode";

  const roomIds = rooms.map(roomIdOf);
  const count = roomCount();
  const workMode = currentWorkMode();
  const valid = rooms.length > 0 && roomIds.every((id) => id != null) && count != null;

  $("map-distance-key").textContent = rooms.length > 1 ? "count each" : "count";
  $("map-target-xy").textContent = !rooms.length
    ? "tap a room to select"
    : rooms.length === 1
      ? `${roomLabel(rooms[0])} (room ${roomIds[0]})`
      : `${rooms.length} rooms: ${roomSelectionList(rooms)}`;
  $("map-target-dist").textContent = !rooms.length ? "—" : count == null ? "invalid" : String(count);
  $("map-target-room").textContent = !rooms.length ? "—" : workMode ?? "unknown";
  $("map-target-dist").classList.toggle("warn", rooms.length > 0 && count == null);
  $("map-target-room").classList.toggle("warn", rooms.length > 0 && !workMode);

  const bar = $("map-confirm");
  if (!rooms.length) {
    bar.hidden = true;
    return;
  }
  const dryRun = $("map-dry-run").checked;
  const value = valid ? roomCleanValue(count, roomIds) : null;
  const payload = valid ? roomCleanPayload(count, roomIds) : null;
  const line = roomSelectionLine(rooms, count, workMode);

  bar.hidden = false;
  bar.classList.toggle("dry", dryRun);
  $("map-confirm-title").textContent = dryRun
    ? "Dry run room clean"
    : rooms.length > 1
      ? `Confirm room clean (${rooms.length} rooms)`
      : "Confirm room clean";
  $("map-confirm-value").textContent = line;
  $("map-confirm-payload").textContent = valid
    ? `freeClean "${value}"\nclean_V2 ${JSON.stringify(payload)}`
    : "—";

  const warns = [];
  if (!workMode) {
    warns.push("The robot has not reported its work mode. It applies its current mode; check the State panel before cleaning.");
  }
  if (roomIds.some((id) => id == null)) {
    warns.push("A selected room polygon has no numeric room id — not selectable.");
  }
  if (count == null) warns.push("Count must be a whole number from 1 to " + roomCountMax() + ".");
  if (lastState?.driving != null) {
    warns.push("A manual pulse or turn is still running — wait for it to finish before cleaning rooms.");
  }
  const picker = $("mode-select")?.value;
  if (workMode && picker && picker !== workMode) {
    warns.push(
      `The mode picker is set to "${picker}", but the robot's current work mode is ` +
      `"${workMode}". Click Apply in Spot cleaning first if you want "${picker}".`,
    );
  }
  if (!lastState?.connected) warns.push("Not connected — nothing can be sent.");
  $("map-confirm-warn").hidden = !warns.length;
  $("map-confirm-warn").textContent = warns.join(" ");

  $("map-confirm-ro").hidden = isDriver;
  $("btn-map-confirm").disabled =
    !isDriver || !lastState?.connected || lastState?.driving != null || !valid;
  $("btn-map-confirm").textContent = dryRun
    ? "Confirm — dry run (print only)"
    : rooms.length > 1
      ? `Confirm — clean ${rooms.length} rooms`
      : "Confirm — clean room";
}

function clearSelection(notice = "") {
  const hadSelection = !!mapTarget || roomTargets.length > 0;
  mapTarget = null;
  roomTargets = [];
  updateTargetUi();
  scheduleMapDraw();
  if (hadSelection && notice) showBanner(notice, "info");
}

function onMapPointerMove(event) {
  const geometry = canvasGeometry();
  if (!geometry) {
    mapHover = null;
    updateHoverUi();
    return;
  }
  const point = mapPointAtEvent(event, geometry);
  mapHover = { ...point, inBounds: pointInBounds(mapScene.bounds, point.x, point.y) };
  updateHoverUi();
  scheduleMapDraw();
}

function onMapPointerLeave() {
  mapHover = null;
  updateHoverUi();
  scheduleMapDraw();
}

function toggleRoomAtPoint(point) {
  if (!pointInBounds(mapScene.bounds, point.x, point.y)) {
    clearSelection();
    showBanner(`x=${point.x}, y=${point.y} is outside the floorplan bounds — no room here.`, "err");
    return;
  }
  const room = roomAtPoint(mapScene, point.x, point.y);
  if (!room) {
    clearSelection();
    showBanner(`No room here — x=${point.x}, y=${point.y} is outside every room polygon.`, "warn");
    return;
  }
  const roomId = roomIdOf(room);
  if (roomId == null) {
    showBanner("This room polygon has no numeric room id — not selectable.", "err");
    return;
  }
  mapTarget = null; // Room mode never draws the point marker/line
  const selectedIndex = roomTargets.findIndex((entry) => roomIdOf(entry) === roomId);
  if (selectedIndex >= 0) roomTargets.splice(selectedIndex, 1);
  else roomTargets.push(room);
  updateTargetUi();
  scheduleMapDraw();
}

function onMapClick(event) {
  if (!mapScene || !lastState?.connected) return;
  if (mapMode === "room" && !roomModeAvailable()) return;
  if (mapMode === "point" && !pointModeAvailable()) return;
  const geometry = canvasGeometry();
  if (!geometry) return;
  const point = mapPointAtEvent(event, geometry);
  if (mapMode === "room") {
    toggleRoomAtPoint(point);
    return;
  }
  if (!pointInBounds(mapScene.bounds, point.x, point.y)) {
    clearSelection();
    showBanner(`x=${point.x}, y=${point.y} is outside the floorplan bounds — not selectable.`, "err");
    return;
  }
  if (!lastState?.position) {
    showBanner("No robot position yet — cannot select a target.", "err");
    return;
  }
  roomTargets = [];
  mapTarget = { x: point.x, y: point.y };
  updateTargetUi();
  scheduleMapDraw();
}

function confirmTarget() {
  if (!mapTarget) return;
  const { x, y } = mapTarget;
  const line = `mapPoint x=${x}, y=${y}`;
  const payload = mapPointPayload(x, y);

  if ($("map-dry-run").checked) {
    const message =
      `DRY RUN — would send ${line} (clean_V2 ${JSON.stringify(payload)}). The robot was NOT commanded.`;
    console.info("[mapPoint dry run] " + line, JSON.stringify(payload));
    showBanner(message, "warn");
    return; // keep the target selected so dry-run can be switched off and sent for real
  }
  if (!isDriver) {
    showBanner("Read-only view — take control first.", "err");
    return;
  }
  if (!mapScene || !pointInBounds(mapScene.bounds, x, y) || !lastState?.position) {
    showBanner("Target is no longer valid — not sent.", "err");
    clearSelection();
    return;
  }
  if (!socket || socket.readyState !== WebSocket.OPEN) {
    showBanner("not connected — nothing was sent", "err");
    return;
  }
  send({ type: "goto", x, y });
  console.info("[mapPoint sent] " + line, JSON.stringify(payload));
  showBanner(`Sent ${line} (value "${x},${y}") — the robot should move there.`, "info");
  clearSelection();
}

function confirmRoom() {
  const rooms = selectedRoomEntries();
  if (!rooms.length) return;
  const roomIds = rooms.map(roomIdOf);
  const count = roomCount();
  const workMode = currentWorkMode();
  if (roomIds.some((id) => id == null)) {
    showBanner("A selected room polygon has no numeric room id — nothing was sent.", "err");
    return;
  }
  if (count == null) {
    showBanner("Count must be a whole number from 1 to " + roomCountMax() + " — nothing was sent.", "err");
    return;
  }
  const value = roomCleanValue(count, roomIds);
  const payload = roomCleanPayload(count, roomIds);
  const line = roomSelectionLine(rooms, count, workMode);

  if ($("map-dry-run").checked) {
    const message =
      `DRY RUN — would send ${line}: freeClean "${value}" ` +
      `(clean_V2 ${JSON.stringify(payload)}). The robot was NOT commanded.`;
    console.info(`[freeClean dry run] ${line}: freeClean "${value}"`, JSON.stringify(payload));
    showBanner(message, "warn");
    return; // keep the rooms selected so dry-run can be switched off and sent for real
  }
  if (!isDriver) {
    showBanner("Read-only view — take control first.", "err");
    return;
  }
  if (lastState?.driving != null) {
    showBanner("A manual pulse or turn is still running — wait for it to finish. Nothing was sent.", "err");
    return;
  }
  if (!mapScene || !lastState?.connected) {
    showBanner("Not connected — nothing was sent.", "err");
    clearSelection();
    return;
  }
  if (!socket || socket.readyState !== WebSocket.OPEN) {
    showBanner("not connected — nothing was sent", "err");
    return;
  }
  send({ type: "rooms", rooms: roomIds, count });
  console.info(`[freeClean sent] ${line}: freeClean "${value}"`, JSON.stringify(payload));
  showBanner(`Sent ${line} — freeClean "${value}" (clean_V2 ${JSON.stringify(payload)}).`, "info");
  clearSelection();
}

function confirmSelection() {
  if (mapMode === "room") confirmRoom();
  else confirmTarget();
}

function drawStation(view) {
  const station = lastState?.station;
  if (!station || !Number.isFinite(station.x) || !Number.isFinite(station.y)) return;
  const [sx, sy] = projectPoint(view, station.x, station.y);
  mapCtx.save();
  mapCtx.strokeStyle = "#8bb9e8";
  mapCtx.fillStyle = "rgba(12,17,22,.82)";
  mapCtx.lineWidth = 2;

  // A small house: roof and base, with a door/charging slot.
  mapCtx.beginPath();
  mapCtx.moveTo(sx - 10, sy - 2);
  mapCtx.lineTo(sx, sy - 11);
  mapCtx.lineTo(sx + 10, sy - 2);
  mapCtx.stroke();
  mapCtx.beginPath();
  mapCtx.rect(sx - 7.5, sy - 2, 15, 11);
  mapCtx.fill();
  mapCtx.stroke();
  mapCtx.lineWidth = 1.5;
  mapCtx.beginPath();
  mapCtx.moveTo(sx - 3, sy + 9);
  mapCtx.lineTo(sx - 3, sy + 3);
  mapCtx.lineTo(sx + 3, sy + 3);
  mapCtx.lineTo(sx + 3, sy + 9);
  mapCtx.stroke();

  const label = "station";
  mapCtx.font = "600 11px system-ui, -apple-system, sans-serif";
  mapCtx.textAlign = "center";
  mapCtx.textBaseline = "middle";
  const labelWidth = mapCtx.measureText(label).width;
  const labelY = Math.max(12, sy - 24);
  mapCtx.fillStyle = "rgba(12,17,22,.82)";
  mapCtx.fillRect(sx - labelWidth / 2 - 5, labelY - 8, labelWidth + 10, 16);
  mapCtx.fillStyle = "#8bb9e8";
  mapCtx.fillText(label, sx, labelY);
  mapCtx.restore();
}

function drawTargetLine(view) {
  const position = lastState?.position;
  if (!mapTarget || !position) return;
  const [sx, sy] = projectPoint(view, position.x, position.y);
  const [tx, ty] = projectPoint(view, mapTarget.x, mapTarget.y);
  mapCtx.save();
  mapCtx.setLineDash([6, 5]);
  mapCtx.lineWidth = 1.5;
  mapCtx.strokeStyle = "rgba(232,184,74,.85)";
  mapCtx.beginPath();
  mapCtx.moveTo(sx, sy);
  mapCtx.lineTo(tx, ty);
  mapCtx.stroke();
  mapCtx.restore();
}

function drawTargetMarker(view, width) {
  if (!mapTarget) return;
  const [tx, ty] = projectPoint(view, mapTarget.x, mapTarget.y);
  mapCtx.save();
  mapCtx.strokeStyle = "#e8b84a";
  mapCtx.lineWidth = 2;
  mapCtx.beginPath();
  mapCtx.arc(tx, ty, 9, 0, Math.PI * 2);
  mapCtx.stroke();
  mapCtx.beginPath();
  mapCtx.moveTo(tx - 14, ty); mapCtx.lineTo(tx - 4, ty);
  mapCtx.moveTo(tx + 4, ty); mapCtx.lineTo(tx + 14, ty);
  mapCtx.moveTo(tx, ty - 14); mapCtx.lineTo(tx, ty - 4);
  mapCtx.moveTo(tx, ty + 4); mapCtx.lineTo(tx, ty + 14);
  mapCtx.stroke();

  const label = `target ${mapTarget.x}, ${mapTarget.y}`;
  mapCtx.font = "600 11px system-ui, -apple-system, sans-serif";
  mapCtx.textAlign = "center";
  mapCtx.textBaseline = "middle";
  const labelWidth = mapCtx.measureText(label).width;
  const labelX = Math.min(Math.max(tx, labelWidth / 2 + 6), width - labelWidth / 2 - 6);
  const labelY = Math.max(12, ty - 26);
  mapCtx.fillStyle = "rgba(12,17,22,.85)";
  mapCtx.fillRect(labelX - labelWidth / 2 - 5, labelY - 8, labelWidth + 10, 16);
  mapCtx.fillStyle = "#e8b84a";
  mapCtx.fillText(label, labelX, labelY);
  mapCtx.restore();
}

function sameRoom(a, b) {
  if (!a || !b) return false;
  if (a === b) return true;
  const aId = roomIdOf(a);
  const bId = roomIdOf(b);
  return aId != null && aId === bId;
}

function hoveredRoomEntry() {
  if (mapMode !== "room" || !mapHover?.inBounds || !mapScene) return null;
  return roomAtPoint(mapScene, mapHover.x, mapHover.y);
}

function drawHoverCrosshair() {
  if (mapMode === "room" || !mapHover) return; // the room highlight is the hover cue
  const { screenX, screenY, inBounds } = mapHover;
  mapCtx.save();
  mapCtx.strokeStyle = inBounds ? "rgba(215,224,232,.55)" : "rgba(229,80,63,.9)";
  mapCtx.lineWidth = 1;
  mapCtx.beginPath();
  mapCtx.moveTo(screenX - 9, screenY); mapCtx.lineTo(screenX + 9, screenY);
  mapCtx.moveTo(screenX, screenY - 9); mapCtx.lineTo(screenX, screenY + 9);
  mapCtx.stroke();
  mapCtx.beginPath();
  mapCtx.arc(screenX, screenY, 3, 0, Math.PI * 2);
  mapCtx.stroke();
  mapCtx.restore();
}

function splitOutline(entry) {
  const breaks = new Set(entry.break_at ?? []);
  const paths = [];
  let current = [];
  entry.points.forEach((point, index) => {
    if (breaks.has(index) && current.length) {
      paths.push(current);
      current = [];
    }
    current.push(point);
  });
  if (current.length) paths.push(current);
  return paths;
}

function tracePath(view, points, close) {
  points.forEach(([x, y], index) => {
    const [sx, sy] = projectPoint(view, x, y);
    if (index === 0) mapCtx.moveTo(sx, sy);
    else mapCtx.lineTo(sx, sy);
  });
  if (close) mapCtx.closePath();
}

function drawMap() {
  const rect = mapCanvas.getBoundingClientRect();
  if (!mapCtx || !rect.width || !rect.height) return;
  const dpr = window.devicePixelRatio || 1;
  const pixelWidth = Math.max(1, Math.round(rect.width * dpr));
  const pixelHeight = Math.max(1, Math.round(rect.height * dpr));
  if (mapCanvas.width !== pixelWidth || mapCanvas.height !== pixelHeight) {
    mapCanvas.width = pixelWidth;
    mapCanvas.height = pixelHeight;
  }
  mapCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  mapCtx.clearRect(0, 0, rect.width, rect.height);

  mapCtx.strokeStyle = "rgba(255,255,255,.025)";
  mapCtx.lineWidth = 1;
  for (let x = 0; x < rect.width; x += 48) {
    mapCtx.beginPath();
    mapCtx.moveTo(x, 0);
    mapCtx.lineTo(x, rect.height);
    mapCtx.stroke();
  }
  for (let y = 0; y < rect.height; y += 48) {
    mapCtx.beginPath();
    mapCtx.moveTo(0, y);
    mapCtx.lineTo(rect.width, y);
    mapCtx.stroke();
  }
  if (!mapScene) return;

  const view = fitMap(mapScene, rect.width, rect.height);
  if (!view) return;

  // Obstacles/block lines first, then the room fill, then the outline.
  if (mapScene.layers?.blockline?.length) {
    mapCtx.strokeStyle = "rgba(232,134,60,.38)";
    mapCtx.lineWidth = 1;
    mapCtx.setLineDash([4, 4]);
    mapScene.layers.blockline.forEach((entry) => {
      mapCtx.beginPath();
      tracePath(view, entry.points ?? [], true);
      mapCtx.stroke();
    });
    mapCtx.setLineDash([]);
  }

  const hoveredRoom = hoveredRoomEntry();
  const selectedRooms = mapMode === "room" ? roomTargets : [];
  (mapScene.layers?.room ?? []).forEach((entry, index) => {
    const selected = selectedRooms.some((room) => sameRoom(entry, room));
    const hovered = sameRoom(entry, hoveredRoom);
    mapCtx.beginPath();
    tracePath(view, entry.points ?? [], true);
    mapCtx.fillStyle = selected
      ? "rgba(53,208,186,.38)"
      : hovered
        ? "rgba(53,208,186,.23)"
        : ROOM_FILLS[index % ROOM_FILLS.length];
    mapCtx.fill();
    mapCtx.strokeStyle = selected
      ? "#35d0ba"
      : hovered
        ? "rgba(53,208,186,.95)"
        : "rgba(53,208,186,.55)";
    mapCtx.lineWidth = selected ? 2.5 : hovered ? 1.75 : 1.25;
    mapCtx.stroke();
  });

  mapCtx.strokeStyle = "#4a6275";
  mapCtx.lineWidth = 2;
  mapCtx.lineJoin = "round";
  mapCtx.lineCap = "round";
  (mapScene.layers?.outline ?? []).forEach((entry) => {
    for (const path of splitOutline(entry)) {
      if (path.length < 2) continue;
      mapCtx.beginPath();
      tracePath(view, path, false);
      mapCtx.stroke();
    }
  });

  drawTraceOverlay(view); // M6 cleaned path, drawn under the station/robot markers

  drawStation(view);
  if (mapMode === "point") drawTargetLine(view);

  mapCtx.font = "600 11px system-ui, -apple-system, sans-serif";
  mapCtx.textAlign = "center";
  mapCtx.textBaseline = "middle";
  for (const room of mapScene.rooms ?? []) {
    if (!Number.isFinite(room.center_x_mm) || !Number.isFinite(room.center_y_mm)) continue;
    const [sx, sy] = projectPoint(view, room.center_x_mm, room.center_y_mm);
    if (sx < 0 || sy < 0 || sx > rect.width || sy > rect.height) continue;
    const label = room.name || `Room ${room.id}`;
    const labelY = sy - 14;
    const labelWidth = mapCtx.measureText(label).width;
    mapCtx.fillStyle = "rgba(12,17,22,.72)";
    mapCtx.fillRect(sx - labelWidth / 2 - 4, labelY - 8, labelWidth + 8, 16);
    mapCtx.fillStyle = "#a9bccb";
    mapCtx.fillText(label, sx, labelY);
  }

  const position = lastState?.position;
  if (position) {
    const [sx, sy] = projectPoint(view, position.x, position.y);
    const radians = (Number(position.a) || 0) * Math.PI / 180;
    const [ex, ey] = projectPoint(
      view,
      position.x + 700 * Math.cos(radians),
      position.y + 700 * Math.sin(radians),
    );
    mapCtx.strokeStyle = "#35d0ba";
    mapCtx.lineWidth = 3;
    mapCtx.beginPath();
    mapCtx.moveTo(sx, sy);
    mapCtx.lineTo(ex, ey);
    mapCtx.stroke();
    mapCtx.beginPath();
    mapCtx.arc(sx, sy, 8, 0, Math.PI * 2);
    mapCtx.fillStyle = "#35d0ba";
    mapCtx.fill();
    mapCtx.strokeStyle = "#0f1419";
    mapCtx.lineWidth = 2;
    mapCtx.stroke();
  }

  if (mapMode === "point") drawTargetMarker(view, rect.width);
  drawHoverCrosshair();

  // Scale bar: largest 1/2/5/10/20 m bar that fits in 25% of the canvas.
  let metres = 1;
  for (const candidate of [1, 2, 5, 10, 20]) {
    if (candidate * 1000 * view.scale <= rect.width * 0.25) metres = candidate;
  }
  const bar = metres * 1000 * view.scale;
  const left = 16;
  const bottom = rect.height - 16;
  mapCtx.strokeStyle = "#7d8f9e";
  mapCtx.lineWidth = 1.5;
  mapCtx.beginPath();
  mapCtx.moveTo(left, bottom);
  mapCtx.lineTo(left + bar, bottom);
  mapCtx.moveTo(left, bottom - 4);
  mapCtx.lineTo(left, bottom + 4);
  mapCtx.moveTo(left + bar, bottom - 4);
  mapCtx.lineTo(left + bar, bottom + 4);
  mapCtx.stroke();
  mapCtx.fillStyle = "#7d8f9e";
  mapCtx.font = "11px ui-monospace, monospace";
  mapCtx.textAlign = "left";
  mapCtx.textBaseline = "bottom";
  mapCtx.fillText(`${metres} m`, left, bottom - 6);
}

if ("ResizeObserver" in window) {
  new ResizeObserver(scheduleMapDraw).observe($("map-wrap"));
} else {
  window.addEventListener("resize", scheduleMapDraw);
}
$("btn-map-reload").onclick = () => loadMap(true);
$("btn-charge").onclick = () => {
  if (!isDriver) return showBanner("Take control first (read-only view).", "err");
  if (!lastState?.connected) return showBanner("not connected", "err");
  const station = lastState?.station;
  if (mapTarget || roomTargets.length) clearSelection(); // returning must not leave rooms pending
  send({ type: "charge" });
  const where = station
    ? ` — station x=${Math.round(station.x)}, y=${Math.round(station.y)}`
    : "";
  showBanner(`Return-to-station command sent (charge {"act":"go"})${where}.`, "info");
};
document.querySelectorAll("[data-map-mode]").forEach((button) => {
  button.onclick = () => setMapMode(button.dataset.mapMode);
});
mapCanvas.addEventListener("pointermove", onMapPointerMove);
mapCanvas.addEventListener("pointerleave", onMapPointerLeave);
mapCanvas.addEventListener("pointercancel", onMapPointerLeave);
mapCanvas.addEventListener("click", onMapClick);
$("map-dry-run").addEventListener("change", updateTargetUi);
$("btn-map-confirm").onclick = confirmSelection;
$("btn-map-cancel").onclick = () =>
  clearSelection(mapMode === "room" ? "Room selection cleared." : "Target cleared.");
$("btn-map-claim").onclick = () => {
  send({ type: "claim" });
  showBanner("Requesting drive control…", "info");
};
// The count and mode picker live in Spot cleaning; keep the room preview honest when they
// change. Changing the picker does NOT change the robot's mode until Apply is pressed.
$("rooms-count").addEventListener("input", updateTargetUi);
$("rooms-count").addEventListener("change", updateTargetUi);
$("mode-select").addEventListener("change", updateTargetUi);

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
  if (!supportsDriveAct(act)) {
    showBanner('This robot does not support "' + act + "\".", "err");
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
  if (!turnsAvailable()) {
    showBanner("This robot cannot turn by an angle.", "err");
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
  const label = turnsAvailable() ? turnStep() + "°" : "—";
  $("turn-left-label").textContent = label;
  $("turn-right-label").textContent = label;
}
window.addEventListener("keydown", (e) => {
  if (e.target.matches("input, select, textarea")) return;
  const key = e.key.toLowerCase();
  if (key === "escape" && (mapTarget || roomTargets.length)) {
    clearSelection(mapMode === "room" ? "Room selection cleared." : "Target cleared.");
    return;
  }
  if (key === " ") {
    e.preventDefault();
    send({ type: "stop" });
    highlight(null);
    return;
  }
  const move = MOVE_KEYS[key];
  const turn = TURN_KEYS[key];
  if (!move && !turn) return;
  if ((move && !supportsDriveAct(move)) || (turn && !turnsAvailable())) return;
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
  clearSelection(); // a disconnected gateway must not leave a room/point armed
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
updateMapModeUi();
updateHoverUi();
updateTargetUi();
updateChargeButton();

// M6: the cleaned-path overlay is a pure view toggle. Switching it on allows one fresh
// read-only trace read (?refresh=1, getMapTrace only); polling then uses the hub cache.
$("trace-overlay").addEventListener("change", () => {
  if (!traceOverlayEnabled()) {
    traceStatusText("");
    scheduleMapDraw();
    return;
  }
  if (!lastState?.connected) {
    traceStatusText("cleaned path unavailable (offline)", "warn");
    return;
  }
  traceRequestAt = 0;
  requestTrace(true);
});

// One clock for every "for 12s" / "for 3m 05s" timer in the activity panel and the mission
// elapsed time. It only reads the last state frame; there is no polling request.
setInterval(() => {
  renderActivityClocks();
  renderMissionClocks();
}, 1000);

// M6 mission trace: read-only GET /api/trace, only while a mission is active or the overlay
// is enabled (contract §4.3). Served from the hub cache; the interval is the 5 s poll.
setInterval(() => {
  if (tracePollNeeded()) requestTrace(false);
}, 5000);

// if the server already has a session, adopt it
(async () => {
  const state = await fetch("/api/state").then((r) => r.json()).catch(() => null);
  if (state?.connected) renderState(state);
  else if (state) {
    renderActivity(state); // render the offline header without a state frame
    renderMissionPanel(state);
    renderSchedulesPanel(state);
  }
  connect();
})();
