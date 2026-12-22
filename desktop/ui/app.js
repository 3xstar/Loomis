const byId = (id) => document.getElementById(id);
const all = (selector) => document.querySelectorAll(selector);

const sessionKey = "loomis-token";
const refreshKey = "loomis-refresh-token";
const homeLighterKey = "loomis_home_lighter_open";
const interfaceScaleKey = "loomis-interface-scale";
let interfaceScale = 1;
const desktopWindowExpected = new URLSearchParams(location.search).get("desktop") === "1";
const desktopSessionAPI = window.pywebview?.api?.load_session
  ? Promise.resolve(window.pywebview.api)
  : window.pywebview || desktopWindowExpected
    ? new Promise(resolve => {
      const ready = () => {
        clearTimeout(timeout);
        window.removeEventListener("pywebviewready", ready);
        resolve(window.pywebview?.api);
      };
      const timeout = setTimeout(ready, 4000);
      window.addEventListener("pywebviewready", ready, {once: true});
    })
    : Promise.resolve();
let sessionWrite = Promise.resolve();
let preferencesWrite = Promise.resolve();
let desktopPreferences = {};
let token = null;
let refreshToken = null;
let refreshInFlight;
let refreshTimer;
const sessionTokens = new Set();

function sameSession(accessToken) {
  return accessToken ? sessionTokens.has(accessToken) : token === accessToken;
}

function saveTokenPair(pair) {
  token = pair.access_token;
  refreshToken = pair.refresh_token || null;
  sessionTokens.add(token);
  localStorage.setItem(sessionKey, token);
  if (refreshToken) localStorage.setItem(refreshKey, refreshToken);
  else localStorage.removeItem(refreshKey);
  scheduleTokenRefresh();
  return writeDesktopSession(token, refreshToken);
}

function accessExpiresAt() {
  try {
    const payload = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    return JSON.parse(atob(payload)).exp * 1000;
  } catch {
    return NaN;
  }
}

function scheduleTokenRefresh(delay = accessExpiresAt() - Date.now() - 60_000) {
  clearTimeout(refreshTimer);
  if (!refreshToken || !Number.isFinite(delay)) return;
  const session = token;
  refreshTimer = setTimeout(() => {
    void refreshAccessToken().catch(() => {
      if (session === token) scheduleTokenRefresh(30_000);
    });
  }, Math.max(0, delay));
}

function refreshAccessToken() {
  if (refreshInFlight) return refreshInFlight;
  const expected = refreshToken;
  const access = token;
  if (!expected) {
    void clearSession();
    return Promise.resolve(false);
  }
  const flight = (async () => {
    try {
      const pair = await api("auth/refresh", {refresh_token: expected}, null);
      if (refreshToken !== expected || token !== access) return false;
      if (!pair?.access_token || !pair.refresh_token) {
        throw new Error("Сервер вернул некорректный ответ. Повторите попытку.");
      }
      void saveTokenPair(pair);
      return true;
    } catch (error) {
      if (![401, 410].includes(error.status)) throw error;
      if (refreshToken === expected && token === access) void clearSession();
      return false;
    } finally {
      if (refreshInFlight === flight) refreshInFlight = undefined;
    }
  })();
  refreshInFlight = flight;
  return flight;
}
let hubChat = null;
const hubChatClearMarkers = new Map();
let environmentPreflight;

function saveDesktopPreferences(changes) {
  Object.assign(desktopPreferences, changes);
  preferencesWrite = preferencesWrite.then(async () => {
    const bridge = await desktopSessionAPI;
    await bridge?.save_preferences(changes);
    return true;
  }).catch(error => {
    notify(error.message);
    return false;
  });
  return preferencesWrite;
}

function writeDesktopSession(accessToken, refreshToken) {
  sessionWrite = sessionWrite.then(async () => {
    const bridge = await desktopSessionAPI;
    if (accessToken) await bridge?.save_session(accessToken, refreshToken);
    else await bridge?.clear_session();
  }).catch(error => notify(error.message));
  return sessionWrite;
}
let project, socket, authPollTimer;
let workspaceShelf = "home";
let selection = 0;
let authAttempt = 0;
let statusRevision = 0;
let specLoading = false;
let specFilePicking = null;
let actionBusy = null;
let specEdit;

const projectDrafts = new Map();
const hubChatDrafts = new Map();
let projectDraftState;
let teamComposer = {attachments: []};
let telegramLogsEnabled = false;
let githubUsername = null;
let defaultProjectsDir = "";
let customProjectPath = false;
let telegramId = null;
let telegramCodeTimer;
let telegramLinkAttempt;
let githubDeviceTimer;
let githubDeviceFlow;
let integrationsTimer;
let integrationUpdatePending = false;
let integrationsRevision = 0;
const historyPages = new Map();
let projectHistoryLoaded = false;
let activeProjectKey;
const deletedAgents = new Set();

const icon = (paths) => `<svg viewBox="0 0 24 24" aria-hidden="true">${paths}</svg>`;

async function apiFetch(path, options = {}, accessToken = token, mayRetryAuth = () => true) {
  const send = async (bearer) => {
    const headers = new Headers(options.headers);
    headers.set("Accept-Language", LoomisI18n.language);
    if (bearer) headers.set("Authorization", "Bearer " + bearer);
    try {
      return await fetch("/api/" + path, {...options, headers});
    } catch {
      if (options.signal?.reason?.name === "TimeoutError") {
        throw new Error("Истекло время ожидания ответа модели.");
      }
      throw new Error("Не удалось подключиться к серверу. Повторите попытку.");
    }
  };

  const authenticated = accessToken && sameSession(accessToken);
  const sentToken = authenticated ? token : accessToken;
  const response = await send(sentToken);
  if (response.status === 401 && authenticated && sameSession(sentToken) && mayRetryAuth()
      && !["auth/refresh", "auth/logout"].includes(path)) {
    if (token === sentToken) await refreshAccessToken();
    if (token !== sentToken && sameSession(sentToken) && mayRetryAuth()) return send(token);
  }
  return response;
}

async function api(path, body, accessToken = token, method = body === undefined ? "GET" : "POST", signal, mayRetryAuth, onResponse) {
  const multipart = body instanceof FormData;
  const headers = body !== undefined && !multipart ? {"Content-Type": "application/json"} : {};
  const response = await apiFetch(path, {
    headers, method, signal, body: multipart ? body : JSON.stringify(body),
  }, accessToken, mayRetryAuth);
  onResponse?.(response);
  if (response.status === 204) return;
  const data = await response.json().catch(() => {
    if (signal?.reason?.name === "TimeoutError") {
      throw new Error("Истекло время ожидания ответа модели.");
    }
    throw new Error("Сервер вернул некорректный ответ. Повторите попытку.");
  });
  if (!response.ok) {
    const error = new Error(Array.isArray(data.detail) ? data.detail.map((item) => item.msg.replace(/^Value error, /, "")).join("\n") : data.detail || "Ошибка запроса");
    error.status = response.status;
    error.detail = data.detail;
    error.field = response.headers.get("X-Loomis-Field");
    error.probeTimeout = Number(response.headers.get("X-Loomis-Probe-Timeout"));
    error.retryAfter = Number(response.headers.get("Retry-After"));
    throw error;
  }
  return data;
}

function afterFeedbackExit(node, finish) {
  node.classList.add("feedback-exiting");
  const transitions = node.getAnimations();
  Promise.allSettled(transitions.map(({finished}) => finished)).then(finish);
}

const feedbackExits = new WeakMap();

function setInlineFeedback(node, message = "") {
  node.classList.add("inline-feedback");
  if (message) {
    feedbackExits.delete(node);
    node.classList.remove("feedback-exiting");
    node.removeAttribute("aria-hidden");
    LoomisI18n.setMessage(node, message);
  } else if (node.textContent && !node.classList.contains("feedback-exiting")) {
    const exit = {};
    feedbackExits.set(node, exit);
    node.setAttribute("aria-hidden", "true");
    afterFeedbackExit(node, () => {
      if (feedbackExits.get(node) !== exit) return;
      feedbackExits.delete(node);
      LoomisI18n.setMessage(node, "");
      node.classList.remove("feedback-exiting");
      node.removeAttribute("aria-hidden");
    });
  }
}

function notify(message, duration = 4500, kind) {
  const toast = document.createElement("div");
  toast.className = "toast glass-panel";
  if (kind) toast.classList.add(kind);
  LoomisI18n.setMessage(toast, message);
  byId("toasts").append(toast);
  setTimeout(() => afterFeedbackExit(toast, () => toast.remove()), duration);
}

function showCursorToast(message, event) {
  const target = event?.submitter || event?.currentTarget || event?.target;
  const doc = target?.ownerDocument || document;
  const viewport = doc.defaultView;
  const container = doc.getElementById("toasts");
  container.querySelector(".cursor-toast:not(.feedback-exiting)")?.dismiss();
  const toast = doc.createElement("div");
  toast.className = "toast cursor-toast glass-panel";
  LoomisI18n.setMessage(toast, message);
  container.append(toast);

  const anchor = target?.getBoundingClientRect?.();
  const hasCoordinates = Number.isFinite(event?.clientX) && Number.isFinite(event?.clientY)
    && (event.detail || event.clientX || event.clientY);
  const x = hasCoordinates ? event.clientX : anchor?.left ?? 8;
  const y = hasCoordinates ? event.clientY : anchor?.bottom ?? 8;
  toast.style.left = Math.max(8, Math.min(x / interfaceScale, viewport.innerWidth / interfaceScale - toast.offsetWidth - 8)) + "px";
  toast.style.top = Math.max(8, Math.min(y / interfaceScale, viewport.innerHeight / interfaceScale - toast.offsetHeight - 8)) + "px";

  toast.dismiss = () => {
    clearTimeout(timeout);
    doc.removeEventListener("click", toast.dismiss, true);
    afterFeedbackExit(toast, () => toast.remove());
  };
  const timeout = setTimeout(toast.dismiss, 2500);
  doc.addEventListener("click", toast.dismiss, {capture: true, once: true});
}

function createAuthCRT() {
  const canvas = byId("auth-crt-canvas");
  const screen = byId("auth-screen");
  const output = canvas.getContext("2d", {alpha: false});
  if (!output) return () => {};

  const scene = document.createElement("canvas").getContext("2d", {alpha: false});
  const fire = document.createElement("canvas").getContext("2d");
  const glyphs = document.createElement("canvas").getContext("2d");
  const noise = document.createElement("canvas").getContext("2d");
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  const random = Math.random;
  const clamp = (value, low, high) => Math.max(low, Math.min(high, value));
  const pixel = 3;
  const switchDuration = 320;
  const codeMargin = 100;
  const pointer = {x: null, y: null, lastX: null, lastY: null};
  const spotlight = {x: 0, y: 0, strength: 0};
  const tokens = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789#$%&*+-/=<>?@[]{}()|~^:;_";
  const ribbons = [
    {phase: 0.3, strands: 20, speed: 0.12},
    {phase: 2.1, strands: 24, speed: -0.15},
    {phase: 4.5, strands: 22, speed: 0.09},
  ];
  const streams = [];
  let width, height, columns, rows, heat, nextHeat, firePixels, cellCount;
  let foreground, background, light;
  let frame = null;
  let channel = 0;
  let switchedAt = -Infinity;
  let switchPending = false;
  let lastTime = null;
  let clock = 0;
  let fireStep = 0;
  let clear = true;

  glyphs.canvas.width = tokens.length * 8;
  glyphs.canvas.height = 8;
  noise.canvas.width = 128;
  noise.canvas.height = 96;
  const noisePixels = noise.createImageData(128, 96);

  function resize() {
    const scale = channel === 0
      ? Math.max(3, innerWidth / 648, innerHeight / 384)
      : Math.max(1.5, innerWidth / 1280, innerHeight / 768);
    const nextWidth = Math.max(pixel, Math.ceil(innerWidth / scale / pixel) * pixel);
    const nextHeight = Math.max(pixel, Math.ceil(innerHeight / scale / pixel) * pixel);
    const resizeFire = channel === 0 && (columns !== nextWidth / pixel || rows !== nextHeight / pixel);
    if (width === nextWidth && height === nextHeight && !resizeFire) return;
    resetPointer();
    spotlight.strength = 0;
    width = nextWidth;
    height = nextHeight;
    // Give displaced glyphs room to remain visible beyond the first and last rows.
    cellCount = Math.max(128, Math.ceil(height / 20) + 2 * codeMargin / 20);
    streams.length = 0;
    for (let x = 2; x < width; x += 18) {
      streams.push({
        speed: 20 + random() * 40,
        offset: random() * 240,
        length: 9 + random() * 20,
        cells: Array.from({length: cellCount}, () => ({
          token: Math.floor(random() * tokens.length), dx: 0, dy: 0, vx: 0, vy: 0, glow: 0,
        })),
      });
    }
    canvas.width = scene.canvas.width = width;
    canvas.height = scene.canvas.height = height;
    output.imageSmoothingEnabled = false;
    scene.imageSmoothingEnabled = false;
    if (resizeFire) {
      columns = fire.canvas.width = width / pixel;
      rows = fire.canvas.height = height / pixel;
      heat = new Float32Array(columns * rows);
      nextHeat = new Float32Array(heat.length);
      firePixels = fire.createImageData(columns, rows);
      for (let i = Math.ceil(rows * 0.65); i > 0; i--) advanceFire(clock - i / 60);
    }
    clear = true;
    return true;
  }

  function updatePalette() {
    light = document.documentElement.dataset.theme === "light";
    foreground = light ? "#242424" : "#f5f5f5";
    background = light ? "#eaeaea" : "#101010";
    const value = light ? 36 : 245;
    if (firePixels) {
      for (let i = 0; i < firePixels.data.length; i += 4) {
        firePixels.data.fill(value, i, i + 3);
      }
    }
    glyphs.clearRect(0, 0, glyphs.canvas.width, 8);
    glyphs.fillStyle = foreground;
    glyphs.font = "8px Consolas, monospace";
    glyphs.textBaseline = "alphabetic";
    for (let index = 0; index < tokens.length; index++) {
      glyphs.fillText(tokens[index], index * 8 + 1, 6);
    }
  }

  function advanceFire(time) {
    const px = pointer.x / pixel;
    const py = pointer.y / pixel;
    const radius = 4;
    const base = (rows - 1) * columns;
    for (let x = 0; x < columns; x++) {
      const pulse = Math.sin(x * 0.32 - time * 2.4) + 0.65 * Math.sin(x * 0.71 + time * 3.6);
      nextHeat[base + x] = 0.25 + Math.max(0, pulse + 0.35) * 0.38 + random() * 0.30;
    }
    for (let y = rows - 2; y >= 0; y--) {
      const dy = y - py;
      const belowRow = (y + 1) * columns;
      const drift = Math.sin(y * 0.19 + time * 2.1) * 0.62;
      for (let x = 0; x < columns; x++) {
        const dx = x - px;
        const distance = dx * dx + dy * dy;
        const edge = clamp(1 - distance / (radius * radius * 4), 0, 1);
        const sourceX = clamp(x - drift - Math.sign(dx) * edge * 2, 0, columns - 1);
        const left = Math.floor(sourceX);
        const blend = sourceX - left;
        const below = belowRow + left;
        const advected = heat[below] * (1 - blend) + heat[belowRow + Math.min(left + 1, columns - 1)] * blend;
        const obstacle = clamp((distance - radius * radius * 0.5) / (radius * radius * 0.5), 0, 1);
        const flicker = Math.sin(x * 0.52 + y * 0.23 - time * 7) * 0.008;
        const index = y * columns + x;
        nextHeat[index] = Math.max(0, (advected * 0.91 + heat[index] * 0.09 - 1.25 / rows + flicker) * obstacle);
      }
    }
    [heat, nextHeat] = [nextHeat, heat];
  }

  function drawFire(delta) {
    fireStep += delta;
    while (fireStep >= 1 / 60) {
      advanceFire(clock - fireStep);
      fireStep -= 1 / 60;
    }
    for (let i = 0; i < heat.length; i++) {
      firePixels.data[i * 4 + 3] = Math.min(235, Math.max(0, Math.round((heat[i] - 0.05) * 20) * 13));
    }
    fire.putImageData(firePixels, 0, 0);
    scene.globalAlpha = 0.4;
    scene.filter = "blur(3px)";
    scene.drawImage(fire.canvas, 0, 0, width, height);
    scene.filter = "none";
    scene.globalAlpha = 1;
    scene.drawImage(fire.canvas, 0, 0, width, height);
  }

  function drawFibers(delta) {
    const fiberPixel = 2;
    const tracking = pointer.x !== null;
    if (tracking) {
      const blend = 1 - Math.exp(-delta * 18);
      if (spotlight.strength < 0.001) {
        spotlight.x = pointer.x;
        spotlight.y = pointer.y;
      }
      spotlight.x += (pointer.x - spotlight.x) * blend;
      spotlight.y += (pointer.y - spotlight.y) * blend;
    }
    spotlight.strength += ((tracking ? 1 : 0) - spotlight.strength) * (1 - Math.exp(-delta * 5));
    const radius = 32;
    const radiusSquared = radius * radius;
    scene.fillStyle = foreground;
    for (const [index, ribbon] of ribbons.entries()) {
      const phase = ribbon.phase;
      const base = height * (0.24 + index * 0.26);
      const centerAt = (u) => base + height * (
        Math.sin(u * 7.8 + phase + clock * 0.72) * 0.107
        + Math.sin(u * 17 - phase - clock * 0.49) * 0.038
      );
      const halfWidth = clamp(height * 0.076, 12, 52);
      for (let x = 0; x < width; x += fiberPixel) {
        const u = x / width;
        const center = centerAt(u);
        const twist = u * (13 + index * 2) + phase - clock * (0.8 + index * 0.16);
        const spread = Math.cos(twist);
        const knot = (1 - Math.abs(spread)) ** 5;
        const shimmer = 0.5 + 0.5 * Math.sin(u * 8 - clock * ribbon.speed + phase);
        const dx = x - spotlight.x;
        const nearSpotlight = spotlight.strength >= 0.001 && Math.abs(dx) < radius;
        for (let strand = 0; strand < ribbon.strands; strand++) {
          const across = 2 * strand / (ribbon.strands - 1) - 1;
          const depth = across * Math.sin(twist);
          const y = center + across * halfWidth * spread + depth ** 2 * halfWidth * 0.22;
          const pixelY = Math.round(y / fiberPixel) * fiberPixel;
          const dy = pixelY - spotlight.y;
          const proximity = nearSpotlight ? Math.max(0, 1 - (dx * dx + dy * dy) / radiusSquared) : 0;
          const grain = 0.68 + 0.32 * Math.sin(x * 0.81 + strand * 2.4);
          scene.globalAlpha = 0.035 + grain * (0.15 + depth * 0.055 + knot * 0.11)
            + shimmer * 0.035 + proximity ** 2 * spotlight.strength * 0.22;
          scene.fillRect(x, pixelY, fiberPixel, fiberPixel);
        }
      }
    }
  }

  function drawCode(delta) {
    // Apply the pointer's motion along the entire segment sampled since the last frame.
    const endX = pointer.x ?? -1000;
    const endY = pointer.y ?? -1000;
    const startX = pointer.lastX ?? endX;
    const startY = pointer.lastY ?? endY;
    const motionX = endX - startX;
    const motionY = endY - startY;
    const motionSquared = motionX ** 2 + motionY ** 2;
    const motion = Math.sqrt(motionSquared);
    const impulse = Math.min(70, motion * 4.5);
    const radius = 46;
    const recoveryDelta = 2 * delta;
    const drag = Math.exp(-4.8 * recoveryDelta);
    const fade = Math.exp(-3.1 * delta);
    for (let x = 2, column = 0; x < width; x += 18, column++) {
      const stream = streams[column];
      const travel = clock * stream.speed + stream.offset;
      const shift = Math.floor(travel / 20);
      const offset = Math.floor(travel % 20);
      for (let row = -codeMargin / 20; row * 20 < height + codeMargin; row++) {
        const y = row * 20 + offset;
        const index = ((row - shift) % cellCount + cellCount) % cellCount;
        const cell = stream.cells[index];
        if (motionSquared) {
          const cx = x + 8 + cell.dx - startX;
          const cy = y + 8 + cell.dy - startY;
          const along = clamp((cx * motionX + cy * motionY) / motionSquared, 0, 1);
          const gapX = cx - motionX * along;
          const gapY = cy - motionY * along;
          const distance = Math.hypot(gapX, gapY);
          const push = Math.max(0, 1 - distance / radius) ** 2;
          const side = Math.sign(motionX * gapY - motionY * gapX) || (index % 2 ? 1 : -1);
          cell.vx += (motionX * 0.28 - motionY * side) / motion * impulse * push;
          cell.vy += (motionY * 0.28 + motionX * side) / motion * impulse * push;
          cell.glow = Math.max(cell.glow, push * Math.min(1, motion / 3));
        }
        cell.vx = clamp((cell.vx - cell.dx * 9 * recoveryDelta) * drag, -170, 170);
        cell.vy = clamp((cell.vy - cell.dy * 9 * recoveryDelta) * drag, -170, 170);
        cell.dx += cell.vx * recoveryDelta;
        cell.dy += cell.vy * recoveryDelta;
        cell.glow *= fade;
        const depth = clamp(1 - y / height, 0, 1);
        const tail = (1 - (cellCount - 1 - index) % stream.length / stream.length) ** 3;
        const token = cell.glow > 0.08
          ? (cell.token + Math.floor(clock * 23) + column) % tokens.length : cell.token;
        const brightness = (0.11 + depth * 0.68) * (0.62 + tail * 0.38);
        scene.globalAlpha = Math.min(1, brightness + cell.glow * 0.70);
        scene.drawImage(glyphs.canvas, token * 8, 0, 8, 8,
          x + Math.round(cell.dx), y + Math.round(cell.dy), 16, 16);
      }
    }
  }

  function drawScreen(interference) {
    if (channel !== 2 && !interference) {
      output.drawImage(scene.canvas, 0, 0);
      return;
    }
    output.fillStyle = background;
    output.fillRect(0, 0, width, height);
    const tear = Math.floor((1 - interference) * height);
    for (let y = 0; y < height; y += pixel) {
      // Bend the scan raster progressively toward the outer rows.
      const edge = (2 * (y + pixel / 2) / height - 1) ** 2;
      const inset = channel === 2 ? Math.round(edge * width * 0.018) : 0;
      const sync = interference && Math.abs(y - tear) < height * 0.19
        ? Math.round((random() - 0.5) * width * 0.2 * interference)
        : 0;
      output.drawImage(scene.canvas, 0, y, width, pixel, inset + sync, y, width - 2 * inset, pixel);
    }
    if (!interference) return;

    const data = noisePixels.data;
    for (let i = 0; i < data.length; i += 4) {
      const value = random() < 0.5 ? 255 : 0;
      data[i] = data[i + 1] = data[i + 2] = value;
      data[i + 3] = 255;
    }
    noise.putImageData(noisePixels, 0, 0);
    output.globalAlpha = interference * 0.28;
    output.drawImage(noise.canvas, 0, 0, width, height);
    output.globalAlpha = interference * 0.55;
    for (let band = 0; band < 5; band++) {
      const y = Math.floor(random() * height);
      output.drawImage(noise.canvas, 0, band * 11, 128, 4, 0, y, width, 3 + random() * 7);
    }
    output.fillStyle = "#fff";
    output.globalAlpha = interference * 0.22;
    output.fillRect(0, tear, width, pixel * 2);
    output.globalAlpha = 1;
  }

  function active() {
    return !document.hidden && !screen.inert && screen.hasAttribute("data-session-checked");
  }

  function render(now) {
    frame = null;
    if (!active()) return;
    const delta = lastTime === null ? 1 / 60 : clamp((now - lastTime) / 1000, 0, 0.05);
    lastTime = now;
    clock += delta;
    const elapsed = now - switchedAt;
    if (elapsed >= switchDuration / 2 && switchPending) {
      channel = (channel + 1) % 3;
      switchPending = false;
      clear = true;
    }
    if (resize()) updatePalette();
    screen.classList.toggle("auth-crt-curved", channel === 2);
    scene.globalAlpha = clear ? 1 : 1 - Math.exp(-delta * 29);
    scene.fillStyle = background;
    scene.fillRect(0, 0, width, height);
    scene.globalAlpha = 1;
    clear = false;
    if (channel === 0) drawFire(delta);
    else if (channel === 1) drawFibers(delta);
    else drawCode(delta);
    pointer.lastX = pointer.x;
    pointer.lastY = pointer.y;
    scene.globalAlpha = 1;
    drawScreen(elapsed < switchDuration ? Math.sin(Math.PI * elapsed / switchDuration) : 0);
    if (!reducedMotion.matches) frame = requestAnimationFrame(render);
  }

  function refresh() {
    if (frame !== null) cancelAnimationFrame(frame);
    frame = null;
    lastTime = null;
    switchedAt = -Infinity;
    if (switchPending) channel = (channel + 1) % 3;
    switchPending = false;
    clear = true;
    resetPointer();
    spotlight.strength = 0;
    if (!active()) return;
    resize();
    updatePalette();
    render(performance.now());
  }

  canvas.addEventListener("pointermove", (event) => {
    if (reducedMotion.matches) return;
    const y = event.clientY * height / innerHeight;
    const inset = channel === 2 ? width * 0.018 * (2 * y / height - 1) ** 2 : 0;
    const x = (event.clientX * width / innerWidth - inset) * width / (width - 2 * inset);
    pointer.lastX ??= x;
    pointer.lastY ??= y;
    pointer.x = x;
    pointer.y = y;
  });
  function resetPointer() {
    pointer.x = pointer.y = pointer.lastX = pointer.lastY = null;
  }
  canvas.addEventListener("pointerleave", resetPointer);
  canvas.addEventListener("click", () => {
    if (reducedMotion.matches) {
      channel = (channel + 1) % 3;
      clear = true;
      render(performance.now());
    } else {
      // Complete an interrupted switch before starting the next one.
      if (switchPending) {
        channel = (channel + 1) % 3;
        clear = true;
      }
      switchedAt = performance.now();
      switchPending = true;
    }
  });
  window.addEventListener("resize", refresh);
  document.addEventListener("visibilitychange", refresh);
  reducedMotion.addEventListener("change", refresh);
  return refresh;
}

const refreshAuthCRT = createAuthCRT();
const themeButtons = all("#settings-theme [data-theme-choice]");

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("loomis-theme", theme);
  for (const button of themeButtons) {
    button.setAttribute("aria-pressed", button.dataset.themeChoice === theme);
  }
  byId("auth-theme").querySelector("span").textContent = theme === "light" ? "Светлая тема" : "Тёмная тема";
  refreshAuthCRT();
}
byId("auth-theme").onclick = () => {
  const theme = document.documentElement.dataset.theme === "light" ? "dark" : "light";
  setTheme(theme);
  saveDesktopPreferences({theme});
};
for (const button of themeButtons) {
  button.onclick = () => {
    const theme = button.dataset.themeChoice;
    setTheme(theme);
    saveDesktopPreferences({theme});
  };
}
setTheme(localStorage.getItem("loomis-theme") === "light" ? "light" : "dark");
const homeLighterToggle = byId("lighter-toggle");
homeLighterToggle.setAttribute("aria-expanded", String(localStorage.getItem(homeLighterKey) === "true"));
homeLighterToggle.addEventListener("lighterchange", ({detail: open}) => {
  localStorage.setItem(homeLighterKey, String(open));
  saveDesktopPreferences({homeLighterOpen: open});
});

function showWorkspace(visible) {
  const auth = byId("auth-screen");
  const workspace = byId("app-screen");
  if (!visible) {
    byId("starter-guide").close();
    byId("component-dialog").close();
    if (["rename-modal", "delete-modal"].some(id => !byId(id).classList.contains("hidden"))) showModal();
    byId("rename-name").value = "";
    byId("delete-local-path").textContent = "";
  }
  auth.inert = visible;
  workspace.inert = !visible;
  auth.classList.toggle("hidden", visible);
  workspace.classList.toggle("hidden", !visible);
  if (!visible) {
    showHubPage(false, "home");
    projectsSnapshot = null;
    renderHomeActions();
    projectLibrarySearch.reset();
    renderProjectCollections();
    byId("project-library-status").textContent = "";
    workspace.dispatchEvent(new Event("loomis-workspace-locked"));
  }
  refreshAuthCRT();
}

let accountHasPassword = false;
let accountEmail = "";
let accountUsername = "";
let accountPanelRevision = 0;

function renderAccountName(user) {
  accountHasPassword = user.has_password;
  accountEmail = user.email || "";
  byId("user-name").dataset.userContent = "";
  byId("user-name").textContent = user.username || "Loomis";
  byId("user-avatar").textContent = byId("user-name").textContent[0].toUpperCase();
  accountUsername = user.username || "";
  byId("account-current-username").textContent = accountUsername;
  byId("account-no-username").hidden = Boolean(accountUsername);
  byId("account-current-email").textContent = accountEmail;
  byId("account-no-email").hidden = Boolean(accountEmail);
  byId("account-old-password-field").hidden = !accountHasPassword;
  byId("account-forgot").hidden = !accountHasPassword;
}

async function signIn(pair, isCurrent = () => true) {
  if (!isCurrent()) return;
  refreshInFlight = undefined;
  sessionTokens.clear();
  hubChatClearMarkers.clear();
  const saved = saveTokenPair(pair);
  const accessToken = pair.access_token;
  const user = await api("auth/me", undefined, accessToken);
  await saved;
  if (!isCurrent() || !sameSession(accessToken)) return;
  activeProjectKey = "loomis-project:" + user.id;
  const pendingLanguage = localStorage.getItem(pendingLanguageKey());
  applyLanguage(pendingLanguage || user.language);
  if (pendingLanguage) void saveLanguage();
  if (user.language_sync_pending) scheduleLanguageSync(accessToken);
  telegramLogsEnabled = user.tg_logs_enabled;
  renderIntegrations(user);
  defaultProjectsDir = typeof user.default_projects_dir === "string" ? user.default_projects_dir : "";
  renderTelegramLogs();
  showWorkspace(true);
  loadHubModels();
  try {
    await loadProjects(Number(localStorage.getItem(activeProjectKey)));
    const born = user.created_at && Date.parse(/[Zz]|[+-]\d\d:\d\d$/.test(user.created_at)
      ? user.created_at : user.created_at + "Z");
    if (sameSession(accessToken) && born && Date.now() - born < 7 * 86400000 && !projectsSnapshot?.length &&
        !localStorage.getItem(activeProjectKey + ":guide") && workspaceShelf === "home") {
      setTimeout(() => {
        if (sameSession(accessToken) && workspaceShelf === "home" && !byId("home-page").classList.contains("hidden")
            && !document.querySelector("dialog[open]")) openStarterGuide();
      }, 300);
    }
  } catch (error) {
    if (sameSession(accessToken)) notify(error.message);
  }
}

const passwordErrors = {
  length: "Пароль должен содержать от 10 до 64 символов.",
  common: "Пароль не должен содержать распространённые пароли или слова из списка запрещённых.",
  sequence: "Пароль не должен содержать простые последовательности (например, 1234 или qwerty).",
  repeat: "Пароль не должен содержать три одинаковых символа подряд.",
  personal: "Пароль не должен содержать логин или часть Email до знака @.",
  groups: "Пароль длиной 10–14 символов должен включать минимум три группы: строчные буквы, заглавные буквы, цифры и спецсимволы.",
  letter: "Пароль длиной от 15 символов должен содержать хотя бы одну букву.",
};

const passwordBlocklist = "password admin welcome letmein master dragon monkey loomis 1234567890".split(" ");
const passwordSequenceRows = [
  "0123456789",
  "abcdefghijklmnopqrstuvwxyz",
  "абвгдежзийклмнопрстуфхцчшщъыьэюя",
  "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
  "qwertyuiop",
  "asdfghjkl",
  "zxcvbnm",
  "йцукенгшщзхъ",
  "фывапролджэ",
  "ячсмитьбю",
  "!@#$%^&*()",
];
const passwordSequences = new Set();
for (const row of passwordSequenceRows) {
  for (const sequence of [row, Array.from(row).reverse().join("")]) {
    for (let index = 0; index <= sequence.length - 4; index++) {
      passwordSequences.add(sequence.slice(index, index + 4));
    }
  }
}

const passwordLowercase = value => Array.from(value, char => char.toLowerCase()).join("");

function validate_password_strength(password, username = "", email = "") {
  const length = Array.from(password).length;
  if (length < 10 || length > 64) throw new Error(passwordErrors.length);
  const lowered = passwordLowercase(password);
  if (passwordBlocklist.some(word => lowered.includes(word))) throw new Error(passwordErrors.common);
  for (let index = 0; index <= lowered.length - 4; index++) {
    if (passwordSequences.has(lowered.slice(index, index + 4))) throw new Error(passwordErrors.sequence);
  }
  if (/(.)\1\1/su.test(lowered)) throw new Error(passwordErrors.repeat);
  const emailSeparator = email.lastIndexOf("@");
  const emailLocal = emailSeparator < 0 ? email : email.slice(0, emailSeparator);
  if ([username, emailLocal].some(value => value && lowered.includes(passwordLowercase(value)))) {
    throw new Error(passwordErrors.personal);
  }
  if (length >= 15) {
    if (!/\p{L}/u.test(password)) throw new Error(passwordErrors.letter);
  } else {
    const groups = [/\p{Ll}/u, /[\p{Lu}\p{Lt}]/u, /\p{Nd}/u, /[\p{P}\p{S}]/u];
    if (groups.filter(pattern => pattern.test(password)).length < 3) throw new Error(passwordErrors.groups);
  }
  return length >= 15 ? 3 : 2;
}

function recoveryPasswordIdentity(attempt) {
  if (attempt?.account) return [accountUsername, accountEmail];
  const identifier = attempt?.identifier || "";
  return identifier.includes("@") ? ["", identifier] : [identifier];
}

for (const [id, identity] of [
  ["auth-password-input", () => [byId("auth-username").value.trim(), registering ? byId("auth-email").value.trim() : ""]],
  ["recovery-password", () => recoveryPasswordIdentity(recovery)],
  ["account-password", () => [accountUsername, accountEmail]],
]) {
  const input = byId(id);
  const meter = byId(id + "-strength");
  const label = meter.querySelector(".password-strength-label");

  function updateMeter() {
    meter.hidden = input.autocomplete !== "new-password" || document.activeElement !== input || !input.value;
    if (meter.hidden) return;
    let level;
    try {
      level = validate_password_strength(input.value, ...identity());
    } catch {
      level = 1;
    }
    meter.dataset.level = level;
    label.textContent = ["Слабый", "Хороший", "Надёжный"][level - 1];
  }

  input.addEventListener("input", updateMeter);
  input.addEventListener("focus", updateMeter);
  const hideMeter = () => { meter.hidden = true; };
  input.addEventListener("blur", ({relatedTarget}) => {
    if (relatedTarget?.type === "submit" && relatedTarget.form === input.form) {
      relatedTarget.addEventListener("blur", hideMeter, {once: true});
    } else hideMeter();
  });
  input.form.addEventListener("submit", hideMeter);
  input.form.addEventListener("reset", hideMeter);
  input.form.addEventListener("reset", () => { meter.hidden = true; });
}

const emailPattern = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;

function validatedEmail(value) {
  const email = value.trim();
  if (email.length > 254 || !emailPattern.test(email)) {
    throw new Error("Введите корректный адрес электронной почты.");
  }
  return email;
}

function validatedUsername(value) {
  const username = value.trim();
  if (!/^[A-Za-z0-9_]{3,24}$/.test(username) || !/[A-Za-z]/.test(username)) {
    throw new Error("Логин должен содержать от 3 до 24 латинских букв, цифр или подчёркиваний и хотя бы одну букву.");
  }
  return username;
}

function validatedIdentifier(value) {
  const identifier = value.trim();
  if (!identifier) throw new Error("Введите логин или Email.");
  return identifier.includes("@") ? validatedEmail(identifier) : identifier;
}

function validatedCode(value) {
  const code = value.trim();
  if (!/^[0-9]{6}$/.test(code)) throw new Error("Введите 6-значный код.");
  return code;
}

const authFormFields = {
  "password-form": {username: "auth-username", email: "auth-email", password: "auth-password-input",
    password_confirm: "auth-confirm"},
  "signup-code-form": {code: "signup-code"},
  "recovery-start": {identifier: "recovery-identifier"},
  "recovery-code-form": {code: "recovery-code"},
  "recovery-password-form": {password: "recovery-password"},
  "account-username-form": {username: "account-username"},
  "account-password-form": {old_password: "account-old-password", password: "account-password"},
  "email-link-form": {email: "email-link-address"},
  "email-code-form": {code: "email-link-code"},
  "unlink-form": {password: "unlink-proof"},
};

const fieldErrorTimers = new WeakMap();

function setFieldError(input, message = "") {
  const text = byId(input.id + "-error");
  clearTimeout(fieldErrorTimers.get(input));
  if (message) {
    input.setAttribute("aria-invalid", "true");
    LoomisI18n.setMessage(text, message);
  } else {
    input.removeAttribute("aria-invalid");
    fieldErrorTimers.set(input, setTimeout(() => { text.textContent = ""; }, 200));
  }
}

function clearFieldErrors(form) {
  form.querySelectorAll("input[aria-invalid]").forEach(input => setFieldError(input));
}

for (const formId of Object.keys(authFormFields)) {
  const form = byId(formId);
  form.addEventListener("input", ({target}) => {
    if (target.matches("input[aria-invalid]")) setFieldError(target);
    if (target.id === "auth-password-input" && byId("auth-confirm").hasAttribute("aria-invalid")) {
      setFieldError(byId("auth-confirm"));
    }
    if (target.id === "auth-username" && !registering &&
        byId("auth-password-input-error").textContent === LoomisI18n.translate("Неверный логин, Email или пароль.")) {
      setFieldError(byId("auth-password-input"));
    }
  });
  for (const event of ["submit", "reset"]) {
    form.addEventListener(event, () => clearFieldErrors(form));
  }
}

function validateField(id, validator, ...args) {
  try {
    return validator(...args);
  } catch (error) {
    error.inputId = id;
    throw error;
  }
}

function invalidField(id, message) {
  return Object.assign(new Error(message), {inputId: id});
}

const authErrorFields = new Map([
  ["Логин уже занят.", "username"],
  ["Этот логин уже занят.", "username"],
  ["Логин слишком длинный.", "username"],
  ["Эта электронная почта уже привязана.", "email"],
  ["Неверный старый пароль.", "old_password"],
  ["Неверный текущий пароль.", "password"],
  ["Неверный логин, Email или пароль.", "password"],
  ["Неверный логин или пароль", "password"],
  ["Неверные учётные данные.", "password"],
  ["Код неверен, истёк или исчерпаны попытки. Запросите новый код при необходимости.", "code"],
]);

function showAuthError(form, alert, error) {
  const fields = authFormFields[form.id];
  const inputId = error.inputId || fields[error.field || authErrorFields.get(LoomisI18n.russianMessage(error.message))];
  const details = Array.isArray(error.detail) ? error.detail : [];
  const messages = new Map();
  const general = [];
  if (inputId && !byId(inputId).closest("[hidden], .hidden")) messages.set(inputId, error.message);
  else if (details.length) {
    for (const item of details) {
      const id = fields[item.loc?.at(-1)];
      const message = item.msg.replace(/^Value error, /, "");
      if (!id || byId(id).closest("[hidden], .hidden")) general.push(message);
      else messages.set(id, message);
    }
  } else general.push(error.message);
  for (const [id, message] of messages) setFieldError(byId(id), message);
  setInlineFeedback(alert, general.join("\n"));
}

let registering = false;
let pendingOAuth;
let passwordCodeLogin = false;
let linkedProviderCount = 0;
const lastProviderError = "Нельзя отвязать последний способ входа. Сначала привяжите другой.";
let signupKey;
let emailFlow;
let recovery = null;
let recoveryTimer;

const codeCopyTimers = new WeakMap();

function resetCodeCopy(button) {
  clearTimeout(codeCopyTimers.get(button));
  button.classList.remove("copied");
  button.title = "Нажмите, чтобы скопировать";
}

function setConfirmationCode(id, value) {
  const code = byId(id);
  resetCodeCopy(code.parentElement);
  code.textContent = value;
}

async function copyConfirmationCode(button) {
  const code = button.querySelector("code");
  const value = code.textContent;
  if (!value) return;
  try {
    try {
      await navigator.clipboard.writeText(value);
    } catch {
      const field = document.createElement("textarea");
      field.className = "clipboard-field";
      field.value = value;
      field.readOnly = true;
      const focused = document.activeElement;
      button.parentElement.append(field);
      try {
        field.select();
        if (!document.execCommand("copy")) throw new Error();
      } finally {
        field.remove();
        focused?.focus({preventScroll: true});
      }
    }
  } catch {
    notify("Не удалось скопировать код.", 1500);
    return;
  }
  if (code.textContent !== value) return;
  resetCodeCopy(button);
  button.classList.add("copied");
  button.title = "Скопировано";
  codeCopyTimers.set(button, setTimeout(() => resetCodeCopy(button), 1500));
  notify("Скопировано", 1500);
}

for (const button of document.querySelectorAll(".code-copy")) {
  button.onclick = () => copyConfirmationCode(button);
}
for (const link of [byId("auth-provider-link"), byId("github-device-link"), byId("recovery-github-link")]) {
  link.onclick = async (event) => {
    if (link.hostname !== "github.com") return;
    event.preventDefault();
    const url = link.href;
    await copyConfirmationCode(link.parentElement.querySelector(".code-copy"));
    window.open(url, "_blank", "noopener,noreferrer");
  };
}

const authScreen = byId("auth-screen");
const authCard = authScreen.querySelector(".auth-card");
const authReducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
let authAnimations = [];
let updatingAuth = false;

function transitionAuth(update) {
  if (updatingAuth || authScreen.inert || !authScreen.hasAttribute("data-session-checked")) {
    update();
    return;
  }

  // Start from the current height so a second action can interrupt the animation smoothly.
  const from = getComputedStyle(authCard).height;
  authAnimations.forEach((animation) => animation.cancel());
  authAnimations = [];
  updatingAuth = true;
  try {
    update();
  } finally {
    updatingAuth = false;
  }
  if (authReducedMotion.matches) return;

  const style = getComputedStyle(authCard);
  const timing = {duration: parseFloat(style.getPropertyValue("--auth-motion")),
    easing: style.getPropertyValue("--spring").trim()};
  const to = style.height;
  if (from !== to) {
    authAnimations.push(authCard.animate([
      {height: from, overflow: "clip"}, {height: to, overflow: "clip"},
    ], timing));
  }
  for (const panel of authCard.querySelectorAll(
    ":scope > :not(.auth-brand, #auth-recovery-slot), #auth-recovery-slot > section",
  )) {
    if (!panel.offsetHeight) continue;
    authAnimations.push(panel.animate([
      {opacity: .65, translate: "0 5px"}, {opacity: 1, translate: "0 0"},
    ], timing));
  }
}

authReducedMotion.addEventListener("change", () => {
  if (authReducedMotion.matches) authAnimations.forEach((animation) => animation.cancel());
});

function renderAuthForm() {
  const creating = registering || Boolean(pendingOAuth);
  byId("auth-username-label").textContent = creating ? "Логин" : "Логин или Email";
  byId("auth-email-field").hidden = !registering;
  byId("auth-email").required = registering;
  byId("auth-confirm-field").hidden = !creating;
  byId("auth-confirm").required = creating;
  byId("auth-forgot").hidden = creating;
  byId("auth-mode-toggle").hidden = Boolean(pendingOAuth);
  byId("auth-submit").textContent = creating ? "Создать аккаунт" : "Войти в Loomis";
  byId("auth-mode-toggle").textContent = registering
    ? "Уже есть аккаунт? Войти" : "Нет аккаунта? Зарегистрироваться";
  byId("auth-password-input").autocomplete = creating ? "new-password" : "current-password";
  byId("auth-password-input-strength").hidden = true;
}

function stopProviderAuth() {
  authAttempt++;
  pendingOAuth = undefined;
  clearTimeout(authPollTimer);
  byId("auth-provider-link").removeAttribute("href");
  setConfirmationCode("auth-provider-code", "");
  byId("password-form").classList.remove("hidden");
  byId("auth-providers").classList.remove("hidden");
  byId("auth-provider-status").classList.add("hidden");
  byId("auth-provider-cancel").classList.add("hidden");
  renderAuthForm();
}

byId("auth-provider-cancel").onclick = () => transitionAuth(() => {
  setInlineFeedback(byId("auth-error-hint"), "");
  setInlineFeedback(byId("auth-error"));
  byId("password-form").reset();
  stopProviderAuth();
});
byId("auth-mode-toggle").onclick = () => transitionAuth(() => {
  registering = !registering;
  clearFieldErrors(byId("password-form"));
  byId("auth-password-input").value = "";
  byId("auth-confirm").value = "";
  setInlineFeedback(byId("auth-error-hint"), "");
  setInlineFeedback(byId("auth-error"));
  renderAuthForm();
});
byId("password-form").onsubmit = async (event) => {
  event.preventDefault();
  const controls = ["auth-submit", "auth-mode-toggle", "auth-github", "auth-telegram", "auth-provider-cancel", "auth-forgot"];
  controls.forEach((id) => byId(id).disabled = true);
  setInlineFeedback(byId("auth-error-hint"), "");
  setInlineFeedback(byId("auth-error"));
  try {
    const creating = registering || Boolean(pendingOAuth);
    const rawUsername = byId("auth-username").value;
    const username = validateField("auth-username", creating ? validatedUsername : validatedIdentifier, rawUsername);
    const credentials = {username, password: byId("auth-password-input").value};
    if (!credentials.password && !creating) throw invalidField("auth-password-input", "Введите пароль.");
    if (creating) {
      const email = pendingOAuth ? undefined : validateField("auth-email", validatedEmail, byId("auth-email").value);
      validateField("auth-password-input", validate_password_strength, credentials.password, username, email);
      credentials.password_confirm = byId("auth-confirm").value;
      if (credentials.password !== credentials.password_confirm) throw invalidField("auth-confirm", "Пароли не совпадают.");
      if (pendingOAuth) {
        const result = await api("auth/complete-oauth", {...credentials, pending_token: pendingOAuth});
        event.target.reset();
        await signIn(result);
        stopProviderAuth();
        return;
      }
      const result = await api("auth/register", {
        ...credentials, email, language: LoomisI18n.language,
      });
      byId("auth-password-input").value = "";
      byId("auth-confirm").value = "";
      transitionAuth(() => showAuthCode(result, false));
      return;
    }
    const result = await api("auth/login", credentials);
    byId("auth-password-input").value = "";
    if (result.otp_required) {
      transitionAuth(() => showAuthCode(result, !result.legacy_registration));
      return;
    }
    await signIn(result);
    if (!byId("email-alert").hidden) notify("Привяжите Email в настройках аккаунта.");
    event.target.reset();
    registering = false;
    stopProviderAuth();
  } catch (error) {
    showAuthError(byId("password-form"), byId("auth-error"), error);
  } finally {
    controls.forEach((id) => byId(id).disabled = false);
  }
};

function emailResend(formId, errorId) {
  const form = byId(formId);
  const button = form.querySelector(".otp-resend");
  const submit = form.querySelector('button[type="submit"]');
  const input = form.querySelector("input");
  const errorText = byId(errorId);
  const hint = byId(errorId + "-hint");
  let timer;
  let flow;

  function start(next) {
    flow = next;
    countDown(60);
  }

  function countDown(seconds) {
    clearTimeout(timer);
    const deadline = Date.now() + seconds * 1000;
    function tick() {
      const remaining = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
      button.disabled = remaining > 0;
      button.textContent = remaining ? `Отправить код снова (${remaining}с)` : "Отправить код снова";
      if (remaining) timer = setTimeout(tick, Math.max(1, deadline - Date.now() - (remaining - 1) * 1000));
    }
    tick();
  }

  button.onclick = async () => {
    const current = flow;
    if (!current || (submit ? submit.disabled : input.readOnly) || !current.active()) return;
    button.disabled = true;
    if (submit) submit.disabled = true;
    else input.readOnly = true;
    clearFieldErrors(form);
    setInlineFeedback(hint);
    setInlineFeedback(errorText);
    try {
      const result = await api("auth/email/resend", {key: current.key()}, current.session);
      if (current !== flow || !current.active()) return;
      current.replace(result.key);
      input.value = "";
      if (!submit) input.dispatchEvent(new Event("input", {bubbles: true}));
      input.focus();
      setInlineFeedback(hint, result.hint || "");
      countDown(60);
    } catch (error) {
      if (current !== flow || !current.active()) return;
      setInlineFeedback(errorText, error.message);
      countDown(error.status === 429 ? error.retryAfter || 55 : 0);
    } finally {
      if (submit) submit.disabled = false;
      else if (current === flow) input.readOnly = false;
    }
  };

  function stop() {
    clearTimeout(timer);
    flow = undefined;
    button.disabled = true;
  }

  return {start, stop};
}

const signupResend = emailResend("signup-code-form", "auth-error");
const recoveryResend = emailResend("recovery-code-form", "recovery-error");
const settingsResend = emailResend("email-code-form", "email-link-error");

const signupCodeForm = byId("signup-code-form");
const signupCodeInput = byId("signup-code");
const signupCodeCells = [...signupCodeForm.querySelectorAll(".auth-otp-cells span")];
let signupCodeRequest;

function renderSignupCode() {
  const {value, selectionStart: start, selectionEnd: end} = signupCodeInput;
  for (const [index, cell] of signupCodeCells.entries()) {
    cell.textContent = value[index] || "";
    cell.toggleAttribute("data-cursor", start === end && index === Math.min(start, 5));
    cell.toggleAttribute("data-selected", index >= start && index < end);
  }
}

function showAuthCode(result, passwordLogin) {
  signupKey = result.key;
  passwordCodeLogin = passwordLogin;
  signupResend.start({
    key: () => signupKey, replace: (key) => { signupKey = key; },
    active: () => Boolean(signupKey),
  });
  byId("auth-provider-cancel").classList.add("hidden");
  byId("password-form").classList.add("hidden");
  byId("auth-providers").classList.add("hidden");
  signupCodeForm.hidden = false;
  setInlineFeedback(byId("auth-error-hint"), result.hint || "");
  signupCodeInput.focus();
  renderSignupCode();
}

function closeSignupCode() {
  signupResend.stop();
  signupKey = undefined;
  signupCodeRequest?.abort();
  signupCodeRequest = undefined;
  signupCodeForm.reset();
  signupCodeForm.hidden = true;
  signupCodeInput.readOnly = false;
  byId("signup-code-back").disabled = false;
  signupCodeInput.removeAttribute("aria-busy");
  byId("signup-code-status").textContent = "";
  renderSignupCode();
  setInlineFeedback(byId("auth-error-hint"), "");
  setInlineFeedback(byId("auth-error"), "");
  stopProviderAuth();
}

byId("signup-code-back").onclick = () => transitionAuth(closeSignupCode);
signupCodeForm.onsubmit = (event) => {
  event.preventDefault();
  void verifySignupCode();
};

signupCodeInput.addEventListener("input", (event) => {
  if (event.isComposing) return;
  const original = signupCodeInput.value;
  const start = signupCodeInput.selectionStart;
  const end = signupCodeInput.selectionEnd;
  const clean = (text) => text.replace(/[^0-9]/g, "").slice(0, 6);
  const code = clean(original);
  if (original !== code) {
    signupCodeInput.value = code;
    signupCodeInput.setSelectionRange(clean(original.slice(0, start)).length, clean(original.slice(0, end)).length);
  }
  setInlineFeedback(byId("auth-error"), "");
  renderSignupCode();
  if (original.replace(/[^0-9]/g, "").length <= 6) void verifySignupCode();
});
signupCodeInput.addEventListener("compositionend", () => {
  signupCodeInput.dispatchEvent(new Event("input", {bubbles: true}));
});
signupCodeInput.addEventListener("paste", (event) => {
  const raw = event.clipboardData?.getData("text") || "";
  const code = raw.replace(/[\s-]/g, "");
  event.preventDefault();
  if (signupCodeInput.readOnly || !/^[0-9]{1,6}$/.test(code)) return;
  if (code.length === 6) signupCodeInput.value = code;
  else {
    const {value, selectionStart: start, selectionEnd: end} = signupCodeInput;
    if (value.length - (end - start) + code.length > 6) return;
    signupCodeInput.setRangeText(code, start, end, "end");
  }
  signupCodeInput.dispatchEvent(new Event("input", {bubbles: true}));
});
for (const event of ["focus", "select", "keyup"]) signupCodeInput.addEventListener(event, renderSignupCode);
signupCodeInput.addEventListener("click", (event) => {
  if (event.detail !== 1 || signupCodeInput.readOnly || signupCodeInput.selectionStart !== signupCodeInput.selectionEnd) return;
  const index = signupCodeCells.findIndex((cell) => event.clientX <= cell.getBoundingClientRect().right);
  const offset = index < 0 ? signupCodeInput.value.length : Math.min(index, signupCodeInput.value.length);
  signupCodeInput.setSelectionRange(offset, offset);
  renderSignupCode();
});

async function verifySignupCode() {
  const key = signupKey;
  const code = signupCodeInput.value;
  if (!key || signupCodeForm.hidden || signupCodeInput.readOnly || signupCodeRequest || !/^[0-9]{6}$/.test(code)) return;
  const request = new AbortController();
  signupCodeRequest = request;
  const current = () => signupCodeRequest === request && signupKey === key;
  signupCodeInput.readOnly = true;
  signupCodeInput.setAttribute("aria-busy", "true");
  LoomisI18n.setMessage(byId("signup-code-status"), "Проверяем код…");
  clearFieldErrors(signupCodeForm);
  setInlineFeedback(byId("auth-error-hint"), "");
  setInlineFeedback(byId("auth-error"), "");
  let codeAccepted = false;
  try {
    const path = passwordCodeLogin ? "auth/login/verify" : "auth/register/verify";
    const result = await api(path, {key, code}, undefined, "POST", request.signal);
    if (!current()) return;
    codeAccepted = true;
    byId("signup-code-back").disabled = true;
    await signIn(result, current);
    if (!current()) return;
    byId("password-form").reset();
    registering = false;
    closeSignupCode();
  } catch (error) {
    if (!current()) return;
    if (!codeAccepted && (error.status === 400 || error.status === 410)) {
      setFieldError(signupCodeInput, error.message);
    } else {
      setInlineFeedback(byId("auth-error"), error.message);
    }
    if (document.activeElement === signupCodeInput) signupCodeInput.select();
    renderSignupCode();
  } finally {
    if (current()) {
      signupCodeRequest = undefined;
      signupCodeInput.readOnly = false;
      byId("signup-code-back").disabled = false;
      signupCodeInput.removeAttribute("aria-busy");
      byId("signup-code-status").textContent = "";
    }
  }
}

function showRecoveryStep(step) {
  const update = () => {
    if (step !== "recovery-code-form") recoveryResend.stop();
    for (const id of ["recovery-methods", "recovery-start", "recovery-code-form", "recovery-provider", "recovery-password-form"]) {
      byId(id).hidden = id !== step;
    }
    const input = byId(step)?.querySelector("input:not(:disabled)");
    if (input && !input.closest("[hidden]")) input.focus();
  };
  if (recovery.account) update();
  else transitionAuth(update);
}

function openRecovery(account) {
  recovery = {account, session: account ? token : undefined};
  byId(account ? "account-recovery-slot" : "auth-recovery-slot").append(byId("password-recovery"));
  byId("password-recovery").hidden = false;
  byId("recovery-identifier-field").hidden = account;
  byId("recovery-identifier").disabled = account;
  byId("recovery-start").reset();
  byId("recovery-identifier").value = account ? "" : byId("auth-username").value;
  if (account) {
    byId("account-password-form").reset();
    setInlineFeedback(byId("account-password-form").querySelector(".form-error"));
    byId("account-password-disclosure").inert = true;
  } else {
    byId("auth-password-input").value = "";
    setInlineFeedback(byId("auth-error-hint"), "");
    setInlineFeedback(byId("auth-error"));
    byId("password-form").classList.add("hidden");
    byId("auth-providers").classList.add("hidden");
  }
  showRecoveryStep("recovery-methods");
  byId("recovery-methods").querySelector("button").focus();
}

function closeRecovery() {
  if (!recovery) return;
  const {account} = recovery;
  recovery = null;
  recoveryResend.stop();
  clearTimeout(recoveryTimer);
  byId("password-recovery").hidden = true;
  setInlineFeedback(byId("recovery-error-hint"), "");
  setInlineFeedback(byId("recovery-error"));
  byId("recovery-code-form").reset();
  byId("recovery-password-form").reset();
  if (account) {
    byId("account-password-disclosure").inert = false;
  } else {
    stopProviderAuth();
  }
}

async function startRecovery(method = recovery?.method) {
  const attempt = recovery;
  if (!attempt || attempt.starting) return;
  attempt.starting = true;
  clearFieldErrors(byId("recovery-start"));
  const githubButton = byId("recovery-use-github");
  const submit = byId("recovery-start").querySelector("button");
  submit.disabled = githubButton.disabled = true;
  setInlineFeedback(byId("recovery-error-hint"), "");
  setInlineFeedback(byId("recovery-error"));
  try {
    const path = attempt.account ? "auth/recovery/account/start" : "auth/recovery/start";
    const body = {method};
    if (!attempt.account) {
      const value = byId("recovery-identifier").value;
      body.identifier = validateField("recovery-identifier", method === "email" ? validatedEmail : validatedIdentifier, value);
    }
    const flow = await api(path, body, attempt.session);
    if (attempt !== recovery) return;
    clearTimeout(recoveryTimer);
    attempt.flow = flow;
    attempt.identifier = body.identifier;
    if (flow.method === "email") {
      recoveryResend.start({
        key: () => attempt.flow.key, replace: (key) => { attempt.flow.key = key; },
        session: attempt.session, active: () => attempt === recovery && attempt.flow === flow,
      });
      const update = () => {
        showRecoveryStep("recovery-code-form");
        setInlineFeedback(byId("recovery-error-hint"), flow.hint || "");
      };
      if (attempt.account) update();
      else transitionAuth(update);
      return;
    }
    const github = flow.method === "github";
    byId("recovery-provider-text").textContent = github
      ? "Введите код на GitHub." : "Подтвердите сброс в привязанном Telegram.";
    byId("recovery-github-code").textContent = github ? flow.user_code : "";
    byId("recovery-github-code").hidden = byId("recovery-github-link").hidden = !github;
    githubButton.hidden = !flow.github_available;
    showRecoveryStep("recovery-provider");
    pollRecovery(attempt, flow);
  } catch (error) {
    if (attempt === recovery) showAuthError(byId("recovery-start"), byId("recovery-error"), error);
  } finally {
    attempt.starting = false;
    submit.disabled = githubButton.disabled = false;
  }
}

function pollRecovery(attempt, flow) {
  const github = flow.method === "github";
  const path = github ? "auth/recovery/github/poll" : "auth/recovery/poll";
  const body = github ? {key: flow.key, device_code: flow.device_code,
    expires_at: flow.expires_at, signature: flow.signature} : {key: flow.key};
  let interval = github ? flow.interval : 2;
  const current = () => attempt === recovery && attempt.flow === flow;
  const poll = async () => {
    if (!current()) return;
    try {
      const result = await api(path, body, attempt.session);
      if (!current()) return;
      if (result.status === "authorized") {
        attempt.grant = result.key || flow.key;
        showRecoveryStep("recovery-password-form");
        return;
      }
      if (result.status === "slow_down") interval = Math.max(interval + 5, result.interval || 0);
      else if (!["pending", "authorization_pending"].includes(result.status)) {
        throw new Error("Подтверждение недоступно или истекло. Начните заново.");
      }
      recoveryTimer = setTimeout(poll, interval * 1000);
    } catch (error) {
      if (current()) setInlineFeedback(byId("recovery-error"), error.message);
    }
  };
  recoveryTimer = setTimeout(poll, interval * 1000);
}

byId("auth-forgot").onclick = () => transitionAuth(() => openRecovery(false));
byId("account-forgot").onclick = () => openRecovery(true);
byId("recovery-back").onclick = () => {
  if (!recovery?.method) {
    const account = recovery?.account;
    if (account) closeRecovery();
    else transitionAuth(closeRecovery);
    if (account) byId("account-forgot").focus();
    return;
  }
  clearTimeout(recoveryTimer);
  recovery = {account: recovery.account, session: recovery.session};
  byId("recovery-code-form").reset();
  byId("recovery-password-form").reset();
  setInlineFeedback(byId("recovery-error-hint"), "");
  setInlineFeedback(byId("recovery-error"));
  showRecoveryStep("recovery-methods");
  byId("recovery-methods").querySelector("button").focus();
};
for (const card of all("[data-recovery-method]")) {
  card.onclick = () => {
    const method = card.dataset.recoveryMethod;
    recovery.method = method;
    if (recovery.account) {
      showRecoveryStep();
      void startRecovery();
      return;
    }
    const email = method === "email";
    const input = byId("recovery-identifier");
    input.type = email ? "email" : "text";
    input.autocomplete = email ? "email" : "username";
    byId("recovery-identifier-label").textContent = email ? "Адрес электронной почты" : "Электронная почта или логин";
    input.value = byId("auth-username").value;
    showRecoveryStep("recovery-start");
    input.focus();
  };
}
byId("recovery-use-github").onclick = () => startRecovery("github");
byId("recovery-start").onsubmit = (event) => {
  event.preventDefault();
  startRecovery();
};
byId("recovery-code-form").onsubmit = async (event) => {
  event.preventDefault();
  if (!event.submitter || event.submitter.disabled) return;
  const attempt = recovery;
  if (!attempt) return;
  event.submitter.disabled = true;
  setInlineFeedback(byId("recovery-error-hint"), "");
  setInlineFeedback(byId("recovery-error"));
  try {
    const result = await api("auth/recovery/verify", {
      key: attempt.flow.key, code: validateField("recovery-code", validatedCode, byId("recovery-code").value),
    }, attempt.session);
    if (attempt !== recovery) return;
    attempt.grant = result.key;
    event.target.reset();
    showRecoveryStep("recovery-password-form");
  } catch (error) {
    if (attempt === recovery) showAuthError(event.target, byId("recovery-error"), error);
  } finally {
    event.submitter.disabled = false;
  }
};
byId("recovery-password-form").onsubmit = async (event) => {
  event.preventDefault();
  const attempt = recovery;
  if (!attempt) return;
  const current = () => attempt === recovery && (!attempt.account || sameSession(attempt.session));
  event.submitter.disabled = true;
  setInlineFeedback(byId("recovery-error-hint"), "");
  setInlineFeedback(byId("recovery-error"));
  try {
    const body = {key: attempt.grant, password: byId("recovery-password").value};
    validateField("recovery-password", validate_password_strength, body.password, ...recoveryPasswordIdentity(attempt));
    const path = attempt.account ? "auth/recovery/account/finish" : "auth/recovery/finish";
    const result = await api(path, body, attempt.session);
    if (!current()) return;
    if (attempt.account) {
      integrationsRevision++;
      if (result.access_token) void saveTokenPair(result);
      renderAccountName(result);
      setAccountForm();
      byId("account-edit-password").focus();
      notify("Пароль изменён.");
    } else {
      await signIn(result, current);
      if (current()) closeRecovery();
    }
  } catch (error) {
    if (current()) showAuthError(event.target, byId("recovery-error"), error);
  } finally {
    event.submitter.disabled = false;
  }
};

function resetEmailLink(keepOpen = false) {
  settingsResend.stop();
  emailFlow = undefined;
  byId("email-forms").inert = !keepOpen;
  byId("email-toggle").setAttribute("aria-expanded", keepOpen);
  byId("email-code-form").reset();
  byId("email-code-form").hidden = true;
  byId("email-link-form").hidden = false;
  setInlineFeedback(byId("email-link-error-hint"), "");
  setInlineFeedback(byId("email-link-error"));
  clearFieldErrors(byId("email-link-form"));
  if (!keepOpen) byId("email-link-form").reset();
}

byId("email-toggle").onclick = () => {
  const opening = byId("email-forms").inert;
  resetEmailLink(opening);
  if (!opening) return;
  const field = byId("email-address-field").hidden
    ? byId("email-link-form").querySelector("button")
    : byId("email-link-address");
  field.focus();
};
byId("email-link-back").onclick = () => {
  resetEmailLink(true);
  byId("email-link-address").focus();
};
byId("email-link-form").onsubmit = async (event) => {
  event.preventDefault();
  const session = token;
  const unlink = !byId("email-status").hidden;
  if (unlink && linkedProviderCount < 2) {
    setInlineFeedback(byId("email-link-error"), lastProviderError);
    return;
  }
  const flow = {unlink};
  emailFlow = flow;
  event.submitter.disabled = true;
  setInlineFeedback(byId("email-link-error-hint"), "");
  setInlineFeedback(byId("email-link-error"));
  try {
    const path = unlink ? "auth/email/unlink/start" : "auth/email/start";
    const body = unlink ? {} : {email: validateField("email-link-address", validatedEmail, byId("email-link-address").value)};
    const result = await api(path, body, session);
    if (!sameSession(session) || emailFlow !== flow) return;
    flow.key = result.key;
    settingsResend.start({
      key: () => flow.key, replace: (key) => { flow.key = key; },
      session, active: () => sameSession(session) && emailFlow === flow,
    });
    event.target.hidden = true;
    byId("email-code-form").hidden = false;
    setInlineFeedback(byId("email-link-error-hint"), result.hint || "");
    byId("email-link-code").focus();
  } catch (error) {
    if (sameSession(session) && emailFlow === flow) showAuthError(event.target, byId("email-link-error"), error);
  } finally {
    event.submitter.disabled = false;
  }
};
byId("email-code-form").onsubmit = async (event) => {
  event.preventDefault();
  if (!event.submitter || event.submitter.disabled) return;
  const session = token;
  const flow = emailFlow;
  if (!flow?.key) return;
  event.submitter.disabled = true;
  byId("email-toggle").disabled = true;
  byId("email-link-back").disabled = true;
  setInlineFeedback(byId("email-link-error-hint"), "");
  setInlineFeedback(byId("email-link-error"));
  try {
    const path = flow.unlink ? "auth/email/unlink/verify" : "auth/email/verify";
    const user = await api(path, {key: flow.key, code: validateField("email-link-code", validatedCode, byId("email-link-code").value)}, session);
    if (!sameSession(session)) return;
    integrationsRevision++;
    renderIntegrations(user);
    notify(flow.unlink ? "Электронная почта отвязана." : "Электронная почта подтверждена.");
    if (!byId("account-panel").hidden && !byId("settings-modal").inert) {
      byId("email-toggle").disabled = false;
      byId("email-toggle").focus();
    }
  } catch (error) {
    if (sameSession(session) && emailFlow === flow) showAuthError(event.target, byId("email-link-error"), error);
  } finally {
    event.submitter.disabled = false;
    byId("email-toggle").disabled = false;
    byId("email-link-back").disabled = false;
  }
};


async function startProviderAuth(provider) {
  const attempt = ++authAttempt;
  const github = provider === "github";
  const path = "auth/" + provider + "/login/";
  const current = () => attempt === authAttempt;
  const fail = (error) => {
    if (!current()) return;
    transitionAuth(() => {
      stopProviderAuth();
      setInlineFeedback(byId("auth-error"), error.message);
    });
  };

  transitionAuth(() => {
    setInlineFeedback(byId("auth-error-hint"), "");
    setInlineFeedback(byId("auth-error"));
    byId("password-form").reset();
    byId("password-form").classList.add("hidden");
    byId("auth-providers").classList.add("hidden");
    byId("auth-provider-cancel").classList.remove("hidden");
  });
  try {
    const flow = await api(path + "start", {});
    if (!current()) return;
    const expires = Date.now() + flow.expires_in * 1000;
    const telegramLink = github ? null : new URL(flow.deep_link);
    const start = telegramLink?.searchParams.get("start");
    if (telegramLink && (telegramLink.origin !== "https://t.me" || !/^auth_[A-Za-z0-9_-]{43}$/.test(start))) {
      throw new Error("Ссылка входа в Telegram недоступна.");
    }
    setConfirmationCode("auth-provider-code", github ? flow.user_code : "/start " + start);
    const link = byId("auth-provider-link");
    link.href = github ? "https://github.com/login/device" : telegramLink.href;
    link.textContent = github ? "Открыть GitHub" : "Открыть Telegram";
    byId("auth-provider-copy").textContent = github
      ? "Введите этот код на GitHub."
      : "Откройте бота в Telegram для подтверждения или отправьте ему команду вручную:";
    transitionAuth(() => byId("auth-provider-status").classList.remove("hidden"));

    let interval = github ? flow.interval : 1;
    const credentials = github
      ? {device_code: flow.device_code, signature: flow.signature, expires_at: flow.expires_at}
      : {key: flow.key};
    const expired = github ? "Код GitHub истёк. Начните вход заново." : "Время подтверждения истекло.";
    async function poll() {
      if (!current()) return;
      try {
        if (Date.now() >= expires) throw new Error(expired);
        const result = await api(path + "poll?language=" + LoomisI18n.language, credentials);
        if (!current()) return;
        switch (result.status) {
          case "authorized":
            await signIn(result, current);
            if (current()) stopProviderAuth();
            return;
          case "needs_registration":
            transitionAuth(() => {
              pendingOAuth = result.pending_token;
              registering = false;
              byId("auth-provider-status").classList.add("hidden");
              byId("password-form").classList.remove("hidden");
              renderAuthForm();
              byId("auth-username").focus();
            });
            return;
          case "slow_down":
            interval = Math.max(interval + 5, result.interval || 0);
            break;
          case "authorization_pending":
          case "pending":
            break;
          case "expired_token":
            throw new Error(expired);
          default:
            throw new Error(github ? "Вход через GitHub отклонён." : "Вход через Telegram отклонён.");
        }
        authPollTimer = setTimeout(poll, interval * 1000);
      } catch (error) {
        fail(error);
      }
    }
    authPollTimer = setTimeout(poll, interval * 1000);
  } catch (error) {
    fail(error);
  }
}

byId("auth-github").onclick = () => startProviderAuth("github");
byId("auth-telegram").onclick = () => startProviderAuth("telegram");

const streams = {team: new Map(), terminal: new Map()};
const traffic = new Map(), lights = new Map();
let agentsInProject = [], terminalAgent, view = "team", frame;
let gameTeamView = null;
let projectTeamCards = [];
const timeFormat = new Intl.DateTimeFormat("ru", {dateStyle: "short", timeStyle: "medium"});

function element(tag, css, text) {
  const node = document.createElement(tag);
  if (css) node.className = css;
  if (text != null) node.textContent = text;
  return node;
}

function httpUrl(value) {
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) && /^https?:\/\//i.test(value) ? url.href : null;
  } catch {
    return null;
  }
}

document.addEventListener("click", (event) => {
  const anchor = event.target.closest?.("a[href]");
  const open = window.pywebview?.api?.open_external_link;
  const url = anchor && httpUrl(anchor.href);
  if (!open || !url) return;
  event.preventDefault();
  open(url).catch((error) => notify(error.message));
});

function inlineMarkdown(node, text, links = true) {
  const tokens = /`([^`\n]+)`|\[([^\]\n]+)\]\((https?:\/\/(?:[^\s<>()]|\([^\s<>()]*\))+)\)|(https?:\/\/[^\s<>"'`]+)|\*\*(.+?)\*\*|__(.+?)__|~~(.+?)~~|\*([^*]+)\*|(?<!\w)_([^_]+)_(?!\w)/gi;
  let offset = 0;
  for (const match of text.matchAll(tokens)) {
    node.append(text.slice(offset, match.index));
    const [, code, label, namedUrl, bareUrl, bold, strong, strike, italic, emphasis] = match;
    if (code) node.append(element("code", "", code));
    else if (namedUrl || bareUrl) {
      let value = namedUrl || bareUrl;
      if (bareUrl) {
        value = value.replace(/[.,!?;:]+$/, "");
        while (value.endsWith(")") && value.split(")").length > value.split("(").length) value = value.slice(0, -1);
        value = value.replace(/[.,!?;:]+$/, "");
      }
      const url = links && httpUrl(value);
      if (url) {
        const anchor = element("a", "chat-link");
        anchor.href = url;
        anchor.target = "_blank";
        anchor.rel = "noopener noreferrer";
        if (label) inlineMarkdown(anchor, label, false);
        else anchor.textContent = value;
        node.append(anchor);
        if (bareUrl) node.append(bareUrl.slice(value.length));
      } else node.append(match[0]);
    } else {
      const styled = element(bold || strong ? "strong" : strike ? "s" : "em");
      inlineMarkdown(styled, bold || strong || strike || italic || emphasis, links);
      node.append(styled);
    }
    offset = match.index + match[0].length;
  }
  node.append(text.slice(offset));
}

let mermaidModule, diagramId = 0;
let diagramQueue = Promise.resolve();
const chatDiagrams = new Map();

new MutationObserver(() => {
  for (const [card, redraw] of chatDiagrams) {
    if (card.isConnected) redraw();
    else chatDiagrams.delete(card);
  }
}).observe(document.documentElement, {attributes: true, attributeFilter: ["data-theme"]});

function diagramCard(source) {
  const card = element("section", "diagram-card");
  const header = element("div", "code-head");
  const controls = element("div", "diagram-tools");
  const view = element("div", "diagram-view");
  const fallback = element("p", "diagram-error", "Не удалось отобразить диаграмму Mermaid.");
  fallback.hidden = true;
  const frame = element("iframe");
  frame.title = LoomisI18n.translate("Диаграмма Mermaid");
  frame.setAttribute("sandbox", "");
  frame.referrerPolicy = "no-referrer";
  frame.hidden = true;
  view.append(frame);
  header.append(element("strong", "", "Диаграмма Mermaid"), controls);

  let scale = 1, width = 0, theme;
  function resize() {
    frame.style.width = `min(${width * scale}px, ${scale * 100}%)`;
  }
  for (const [label, factor] of [["−", 0.8], ["100%", 0], ["+", 1.25]]) {
    const button = element("button", "text-action", label);
    button.type = "button";
    button.setAttribute("aria-label", LoomisI18n.translate(factor === 0 ? "Сбросить масштаб" :
      factor > 1 ? "Увеличить диаграмму" : "Уменьшить диаграмму"));
    button.onclick = () => {
      scale = factor ? Math.max(0.25, Math.min(4, scale * factor)) : 1;
      resize();
    };
    controls.append(button);
  }
  controls.hidden = true;
  card.append(header, view, fallback);

  function redraw() {
    const nextTheme = document.documentElement.dataset.theme === "light" ? "default" : "dark";
    if (theme === nextTheme) return;
    if (source.length > 24000 || /^---[^\S\n]*$/m.test(source.trimStart().split("\n", 1)[0]) ||
        /%%\s*\{/.test(source)) {
      fallback.hidden = false;
      return;
    }
    theme = nextTheme;
    diagramQueue = diagramQueue.then(async () => {
      if (!card.isConnected || theme !== nextTheme) return;
      const mermaid = await (mermaidModule ||= import(
        "https://cdn.jsdelivr.net/npm/mermaid@11.15.0/dist/mermaid.esm.min.mjs"
      )).then((module) => module.default);
      if (!card.isConnected || theme !== nextTheme) return;
      mermaid.initialize({
        startOnLoad: false, securityLevel: "strict", theme: nextTheme, htmlLabels: false,
        maxTextSize: 24000, maxEdges: 250, suppressErrorRendering: true,
      });
      const {svg} = await mermaid.render("loomis-diagram-" + ++diagramId, source);
      if (!card.isConnected || theme !== nextTheme) return;
      const root = new DOMParser().parseFromString(svg, "image/svg+xml").documentElement;
      const [, , svgWidth, svgHeight] = (root.getAttribute("viewBox") || "").trim().split(/[\s,]+/).map(Number);
      width = Math.min(svgWidth || 680, (svgWidth || 680) * 420 / (svgHeight || 440));
      frame.style.aspectRatio = (svgWidth || 680) + " / " + (svgHeight || 440);
      frame.srcdoc = '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">' +
        '<style>html,body{margin:0;overflow:hidden}body>svg{display:block;width:100%!important;max-width:100%!important;height:auto!important}</style>' + svg;
      resize();
      frame.hidden = false;
      controls.hidden = false;
      fallback.hidden = true;
    }).catch(() => {
      frame.hidden = controls.hidden = true;
      fallback.hidden = false;
    });
  }
  requestAnimationFrame(() => {
    if (!card.isConnected) return;
    for (const previous of chatDiagrams.keys()) {
      if (!previous.isConnected) chatDiagrams.delete(previous);
    }
    chatDiagrams.set(card, redraw);
    redraw();
  });
  return card;
}

function codeCard(language, source) {
  const card = element("div", "code-card");
  const head = element("div", "code-head");
  const copy = element("button", "text-action", "Копировать");
  copy.type = "button";
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(source);
      copy.textContent = "Скопировано";
      setTimeout(() => { copy.textContent = "Копировать"; }, 1600);
    } catch (error) {
      notify(error.message);
    }
  };
  head.append(element("span", "", language || "Код"), copy);
  const pre = element("pre"), code = element("code");
  pre.dataset.userContent = "";
  let offset = 0;
  const tokens = /("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|\/\/[^\n]*|\b(?:const|let|return|function|class|import|from|def|async|await|if|else|for|true|false|null|None)\b|\b\d+(?:\.\d+)?\b)/g;
  for (const match of source.matchAll(tokens)) {
    code.append(source.slice(offset, match.index), element("span", "code-token", match[0]));
    offset = match.index + match[0].length;
  }
  code.append(source.slice(offset));
  pre.append(code);
  card.append(head, pre);
  return card;
}

function tableCells(line) {
  const cells = [""];
  let separators = 0;
  const parts = line.trim().match(/\\.|\||[^\\|]+|\\/g) || [];
  for (const part of parts) {
    if (part === "|") {
      separators++;
      cells.push("");
    } else {
      cells[cells.length - 1] += part === "\\|" ? "|" : part;
    }
  }
  if (parts[0] === "|") cells.shift();
  if (parts.at(-1) === "|") cells.pop();
  return {cells: cells.map((cell) => cell.trim()), separators};
}

function markdownTable(header, divider) {
  const {cells: headings, separators} = tableCells(header);
  const {cells: markers, separators: dividerPipes} = tableCells(divider);
  if ((!separators && !dividerPipes) || !headings.length || headings.length !== markers.length
      || !markers.every((marker) => /^:?-+:?$/.test(marker))) return;

  const wrap = element("div", "markdown-table");
  wrap.dataset.userContent = "";
  wrap.tabIndex = 0;
  const table = element("table");
  const appendRow = (row, cells, tag) => {
    markers.forEach((marker, column) => {
      const cell = element(tag);
      if (tag === "th") cell.scope = "col";
      if (marker.endsWith(":")) cell.style.textAlign = marker.startsWith(":") ? "center" : "right";
      else if (marker.startsWith(":")) cell.style.textAlign = "left";
      inlineMarkdown(cell, cells[column] || "");
      row.append(cell);
    });
  };
  appendRow(table.createTHead().insertRow(), headings, "th");
  const rows = table.createTBody();
  wrap.append(table);
  return {wrap, append: (cells) => appendRow(rows.insertRow(), cells, "td")};
}

function renderMarkdown(body, text, terminal, depth = 0) {
  const lines = text.split(/\r?\n/);
  let lists = [];
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fence = line.match(/^\s*(`{3,}|~{3,})\s*([\w+#.-]*)\s*$/);
    if (fence) {
      lists = [];
      const code = [];
      const closing = new RegExp("^\\s*" + fence[1][0] + "{" + fence[1].length + ",}\\s*$");
      while (++i < lines.length && !closing.test(lines[i])) code.push(lines[i]);
      const source = code.join("\n");
      body.append(!terminal && fence[2].toLowerCase() === "mermaid"
        ? diagramCard(source) : codeCard(fence[2], source));
      continue;
    }
    if (!terminal && depth < 8 && /^\s*>/.test(line)) {
      const quoted = [line.replace(/^\s*> ?/, "")];
      while (/^\s*>/.test(lines[i + 1] || "")) quoted.push(lines[++i].replace(/^\s*> ?/, ""));
      const kind = quoted[0].match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*/i);
      const quote = element("blockquote", kind ? "chat-quote chat-callout" : "chat-quote");
      if (kind) {
        const labels = {NOTE: "Заметка", TIP: "Совет", IMPORTANT: "Важно", WARNING: "Предупреждение", CAUTION: "Осторожно"};
        quote.dataset.variant = kind[1].toLowerCase();
        quote.append(element("strong", "", labels[kind[1].toUpperCase()]));
        quoted[0] = quoted[0].slice(kind[0].length);
      }
      // Quote depth is bounded by the number of leading markers on each line.
      renderMarkdown(quote, quoted.join("\n"), false, depth + 1);
      body.append(quote);
      lists = [];
      continue;
    }
    const item = line.match(/^(\s*)([-+*]|\d+[.)])\s+(.+)/);
    const heading = line.match(/^(#{1,6})\s+(.+)/);
    const divider = lines[i + 1];
    const table = !terminal && !item && !heading && line.trim() && divider
      && (line.includes("|") || divider.includes("|")) && markdownTable(line, divider);
    if (table) {
      lists = [];
      body.append(table.wrap);
      i++;
      while (lines[i + 1]?.includes("|")) {
        const next = lines[i + 1];
        if (/^\s*(?:#{1,6}\s|>|`{3,}|~{3,}|(?:[-+*]|\d+[.)])\s)/.test(next)) break;
        const row = tableCells(next);
        if (!row.separators) break;
        table.append(row.cells);
        i++;
      }
      continue;
    }
    if (item) {
      const indent = item[1].replace(/\t/g, "    ").length;
      const tag = /^\d/.test(item[2]) ? "ol" : "ul";
      while (lists.length && indent < lists.at(-1).indent) lists.pop();
      if (lists.at(-1)?.indent === indent && lists.at(-1).node.localName !== tag) lists.pop();
      if (!lists.length || indent > lists.at(-1).indent) {
        const list = element(tag);
        list.dataset.userContent = "";
        if (tag === "ol") list.start = parseInt(item[2], 10);
        (lists.at(-1)?.node.lastElementChild || body).append(list);
        lists.push({indent, node: list});
      }
      const entry = element("li");
      inlineMarkdown(entry, item[3]);
      lists.at(-1).node.append(entry);
      continue;
    }
    lists = [];
    if (terminal) {
      const output = element("span", "", line + (i + 1 < lines.length ? "\n" : ""));
      output.dataset.userContent = "";
      body.append(output);
    } else if (line.trim()) {
      const block = element(heading ? "h" + heading[1].length : "p");
      block.dataset.userContent = "";
      inlineMarkdown(block, heading ? heading[2] : line);
      body.append(block);
    }
  }
}

function isRecoveryNotice(event) {
  return event.sender_name === "Loomis" && event.step_title === "Восстановление работы";
}

function messageNode(event, channel) {
  const own = event.sender_name === "User";
  const entry = element("article", channel === "terminal" ? "terminal-entry" : own ? "chat-message own-message" : "chat-message");
  const head = element("header", "message-header");
  const name = event.sender_name || event.agent_name || agentsInProject.find((agent) => agent.id === event.agent_id)?.name;
  if (channel === "terminal") {
    head.append(element("h4", "", event.step_title || "Вывод шага агента"));
  } else {
    head.append(element("strong", "", own ? "Вы" : name || "Агент"));
  }
  if (channel === "team" && event.target_name) head.append(element("span", "recipient", event.target_name));
  const created = event.created_at;
  const stamp = created ? new Date(/(?:Z|[+-]\d{2}:\d{2})$/i.test(created) ? created : created + "Z") : new Date();
  const time = element("time", "", timeFormat.format(stamp));
  time.dateTime = stamp.toISOString();
  head.append(time);
  const body = element("div", "message-body");
  let content = LoomisI18n.translateProviderErrors(String(event.content ?? event.message ?? ""));
  if (channel === "team" && event.sender_name === "Loomis" &&
      (content === "Разработка приостановлена: синхронизирован статус с другого устройства. [project_sync]" ||
       content === "Статус проекта обновлён из аккаунта. Разработка на паузе.")) {
    content = uiCopy("Статус проекта обновлён из аккаунта. Разработка на паузе.",
                     "Project status synced from your account. Development is paused.");
  }
  if (channel === "terminal") {
    content = content.replace(/[0-9#*]\uFE0F?\u20E3|(?:\p{Extended_Pictographic}|\p{Emoji_Presentation})\uFE0F?[\u{E0020}-\u{E007F}]*(?:\u200D(?=\p{Extended_Pictographic}))?/gu, "");
  }
  if (isRecoveryNotice(event)) body.textContent = content;
  else renderMarkdown(body, content, channel === "terminal");
  if (event.media_id != null && event.sender_name !== "User" && channel !== "terminal") {
    const thumbnail = element("img", "chat-thumbnail");
    thumbnail.alt = "Сгенерированное изображение";
    apiFetch(`projects/${event.project_id}/media/${event.media_id}`).then(async (response) => {
      if (!response.ok) return;
      const src = URL.createObjectURL(await response.blob());
      thumbnail.onload = thumbnail.onerror = () => URL.revokeObjectURL(src);
      thumbnail.src = src;
      body.append(thumbnail);
    }).catch(() => {});
  }
  entry.append(head, body);
  if (channel === "team" &&
      (content.length > 800 || content.split("\n").length > 12)) {
    body.classList.add("collapsed-message");
    const toggle = element("button", "message-toggle", "Показать полностью");
    toggle.type = "button";
    toggle.setAttribute("aria-expanded", "false");
    toggle.onclick = () => {
      const expanded = !body.classList.toggle("collapsed-message");
      toggle.setAttribute("aria-expanded", String(expanded));
      toggle.textContent = LoomisI18n.translate(expanded ? "Свернуть" : "Показать полностью");
    };
    entry.append(toggle);
  }
  return entry;
}

function historyPage(key) {
  if (!historyPages.has(key)) historyPages.set(key, {key, start: 0});
  return historyPages.get(key);
}

// Keep two visible pages and a small cache on either side of the reader.
const historyLimit = 500;

function trimHistory(page, entries, older = false) {
  const excess = entries.length - historyLimit;
  if (excess <= 0) return;
  const drop = older ? 0 : page.follow === false ? Math.min(excess, page.start) : excess;
  if (drop) {
    entries.splice(0, drop);
    page.start = Math.max(0, page.start - drop);
    page.more = true;
  }
  if (entries.length > historyLimit) {
    entries.length = historyLimit;
    page.gap = true;
    page.cursor = entries.at(-1).event.id;
  }
}

function rememberPosition(channel) {
  const pane = byId(channel);
  const page = pane.historyPage;
  if (page && pane.clientHeight && page.rendered?.length) {
    page.scrollTop = pane.scrollTop;
    page.follow = !page.newer && isChatAtBottom(pane);
  }
}

function refreshStream(channel, reset = false, move = 0, preserve = false) {
  const pane = byId(channel);
  const key = channel === "team" ? 0 : terminalAgent;
  const entries = streams[channel].get(key) || [];
  const page = historyPage(key);
  const same = pane.historyPage === page;
  if (same) rememberPosition(channel);
  const follow = !move && !preserve && page.follow !== false;
  const top = pane.getBoundingClientRect().top;
  const anchor = same && !follow && Array.from(pane.querySelectorAll("article"))
    .find(node => node.getBoundingClientRect().bottom > top);
  const offset = anchor && anchor.getBoundingClientRect().top;
  const last = Math.max(0, entries.length - 200);
  page.start = follow ? last : Math.max(0, Math.min(last, page.start + move));
  page.newer = page.gap || entries.length > page.start + 200;
  pane.historyPage = page;
  const visible = entries.slice(page.start, page.start + 200);
  const indicator = pane.querySelector(".typing-indicator");
  const nodes = [];
  if (page.start || page.more) {
    const older = element("button", "history-older", "Показать предыдущие");
    older.onclick = () => {
      if (page.start) refreshStream(channel, false, -100);
      else void requestHistory(project.id, selection, key, "older");
    };
    nodes.push(older);
  }
  for (const item of visible) {
    item.node ??= messageNode(item.event, channel);
    nodes.push(item.node);
  }
  if (page.newer) {
    const newer = element("button", "history-newer", "Показать следующие");
    newer.onclick = () => {
      if (entries.length > page.start + 200) refreshStream(channel, false, 100);
      else void requestHistory(project.id, selection, key, "newer");
    };
    nodes.push(newer);
  }
  if (indicator) nodes.push(indicator);
  // Keep unchanged articles mounted (expanded text, images and selection).
  const keep = new Set(nodes);
  for (const child of Array.from(pane.children)) if (!keep.has(child)) child.remove();
  let cursor = pane.firstChild;
  for (const node of nodes) {
    if (node === cursor) cursor = cursor.nextSibling;
    else pane.insertBefore(node, cursor);
  }
  for (const item of page.rendered || []) if (!item.node?.isConnected) item.node = undefined;
  page.rendered = visible;
  if (channel === "terminal") {
    byId("terminal-count").textContent = entries.length + " записей";
    byId("clear-terminal").disabled = !entries.length;
  } else syncProjectTyping();
  if (follow && visible.length) scrollChatToBottom(pane, reset || channel === "terminal" || !same);
  else if (anchor?.isConnected) pane.scrollTop += anchor.getBoundingClientRect().top - offset;
  else pane.scrollTop = move < 0 ? pane.scrollHeight : move > 0 ? 0 : page.scrollTop || 0;
  if (key && project && historyPages.get(0)?.requested && !page.requested) {
    void requestHistory(project.id, selection, key);
  }
}

function emptyChatPlaceholder() {
  return element("p", "chat-empty-placeholder", "В чате пока нет сообщений.");
}

function setChatSending(pane, sending) {
  pane.querySelector(".chat-empty-placeholder")?.classList.toggle("sending", sending);
}

function isChatAtBottom(pane) {
  return pane.scrollHeight - pane.scrollTop - pane.clientHeight < 80
    || Math.abs((chatScrollTargets.get(pane) ?? Infinity) - pane.scrollHeight) < 1;
}

const chatScrollTargets = new WeakMap();

function scrollChatToBottom(pane, instant = false) {
  const smooth = !instant && !matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (smooth) chatScrollTargets.set(pane, pane.scrollHeight);
  else chatScrollTargets.delete(pane);
  pane.scrollTo({top: pane.scrollHeight, behavior: smooth ? "smooth" : "instant"});
}

{
  const pane = byId("team");
  const stopFollowing = () => {
    if (chatScrollTargets.delete(pane)) pane.scrollTo({top: pane.scrollTop, behavior: "instant"});
  };
  for (const type of ["wheel", "pointerdown", "touchstart", "keydown", "scrollend"]) {
    pane.addEventListener(type, stopFollowing, {passive: true});
  }
}

function renderTypingIndicator(pane, label) {
  let indicator = pane.querySelector(".typing-indicator");
  if (!label) {
    if (indicator && !indicator.classList.contains("leaving")) {
      indicator.classList.add("leaving");
      setTimeout(() => {
        if (indicator.classList.contains("leaving")) indicator.remove();
        if (pane.id === "team") renderTeamEmpty();
      }, 180);
    }
    return;
  }
  const atBottom = !indicator && isChatAtBottom(pane);
  if (!indicator) {
    indicator = element("div", "typing-indicator");
    indicator.setAttribute("role", "status");
    const dots = element("span", "typing-dots");
    dots.setAttribute("aria-hidden", "true");
    for (let index = 0; index < 3; index++) dots.append(element("span"));
    const text = element("span", "typing-label");
    text.dataset.userContent = "";
    indicator.append(dots, text);
    pane.append(indicator);
  }
  indicator.classList.remove("leaving");
  if (indicator.lastElementChild.textContent !== label) indicator.lastElementChild.textContent = label;
  if (atBottom) scrollChatToBottom(pane);
}

function syncProjectTyping() {
  const names = teamChatWorkingStatuses.has(project?.status) || teamChatPlanningStatuses.has(project?.status)
    ? agentsInProject.filter((agent) => agent.enabled
      && ["working", "running"].includes((traffic.get(agent.id) || agent).traffic_state)).map((agent) => agent.name)
    : [];
  const label = names.length
    ? LoomisI18n.translate(names.length === 1 ? "{names} печатает..." : "{names} печатают...")
      .replace("{names}", () => names.join(", "))
    : "";
  renderTypingIndicator(byId("team"), label);
  renderTeamEmpty();
}

function receiveMessage(event, channel, replay = false) {
  const key = channel === "team" ? 0 : event.agent_id;
  if (key == null || deletedAgents.has(event.agent_id)) return;
  const bucket = streams[channel];
  if (!bucket.has(key)) bucket.set(key, []);
  const entries = bucket.get(key);
  const page = historyPage(key);
  if (!replay && page.pending) {
    const request = page.pending;
    if (request.live.size < 100 || request.live.has(event.id)) request.live.set(event.id ?? event, event);
    else request.overflow = true;
    return;
  }
  if (!replay && page.gap) return;
  if (!replay && page.more && event.id < entries[0]?.event.id) return;
  if (!replay && page.loaded && event.id != null) {
    page.cursor = Math.max(page.cursor, event.id);
    page.snapshot = Math.max(page.snapshot, event.id);
  }
  const index = event.id == null || !entries.length || entries.at(-1).event.id < event.id
    ? -1 : entries.findIndex(item => item.event.id >= event.id);
  if (index < 0) entries.push({event});
  else {
    if (entries[index].event.id === event.id) return;
    entries.splice(index, 0, {event});
    if (index < page.start) page.start++;
  }
  if (!replay && entries.length > historyLimit) {
    if (byId(channel).historyPage === page) rememberPosition(channel);
    trimHistory(page, entries);
  }
  if (!replay) frame ??= requestAnimationFrame(() => {
    frame = undefined;
    refreshStream(view);
  });
}

function renderTerminalTabs() {
  if (!agentsInProject.some((agent) => agent.id === terminalAgent)) terminalAgent = agentsInProject[0]?.id;
  byId("terminal-tabs").replaceChildren(...agentsInProject.map((agent) => {
    const tab = element("button", "tab", agent.name);
    tab.dataset.userContent = "";
    tab.type = "button";
    tab.setAttribute("aria-pressed", String(agent.id === terminalAgent));
    tab.onclick = () => {
      rememberPosition("terminal");
      terminalAgent = agent.id;
      for (const button of tab.parentElement.children) button.setAttribute("aria-pressed", String(button === tab));
      refreshStream(view, true);
    };
    return tab;
  }));
  if (view === "terminal") refreshStream(view, true);
}

byId("clear-terminal").onclick = async () => {
  if (!project) return;
  const current = selection;
  const id = project.id;
  try {
    await api("projects/" + id + "/clear-view", {channel: "terminal", agent_id: terminalAgent});
    await loadHistory(id, current);
  } catch (error) {
    if (current === selection) notify(error.message);
  }
};

const terminalFontKey = "loomis-terminal-font";
let terminalFont = Number(localStorage.getItem(terminalFontKey)) || 13;
function setTerminalFont(size) {
  terminalFont = Math.max(10, Math.min(28, size));
  byId("terminal").style.setProperty("--terminal-font", terminalFont + "px");
  byId("font-smaller").disabled = terminalFont === 10;
  byId("font-larger").disabled = terminalFont === 28;
  localStorage.setItem(terminalFontKey, String(terminalFont));
}
setTerminalFont(terminalFont);
byId("font-smaller").onclick = () => setTerminalFont(terminalFont - 1);
byId("font-larger").onclick = () => setTerminalFont(terminalFont + 1);

function choiceChip(label, checked, onChange) {
  const chip = element("label", "choice-chip");
  const input = element("input");
  input.type = "checkbox";
  input.checked = checked;
  input.onchange = () => onChange(input.checked);
  chip.append(input, label);
  return chip;
}

const animatedAttachments = new WeakSet();

function animateAttachment(chip, entry) {
  if (animatedAttachments.has(entry)) return;
  animatedAttachments.add(entry);
  chip.classList.add("attachment-enter");
}

function renderAttachmentChips(container, attachments, remove, busy) {
  container.replaceChildren();
  attachments.forEach((entry, index) => {
    const {file} = entry;
    const chip = element("span", "attachment-chip");
    animateAttachment(chip, entry);
    chip.innerHTML = icon('<path d="M6 3h8l4 4v14H6zM14 3v5h4M9 12h6m-6 4h6"/>');
    const name = element("span", "attachment-name");
    name.dataset.userContent = "";
    name.textContent = name.title = file.name;
    const button = element("button", "attachment-remove");
    button.type = "button";
    button.textContent = "×";
    button.setAttribute("aria-label", "Удалить: " + file.name);
    button.disabled = Boolean(busy);
    button.onclick = () => {
      remove(index);
      const buttons = container.querySelectorAll(".attachment-remove");
      (buttons[Math.min(index, buttons.length - 1)] || container.parentElement.querySelector("textarea"))?.focus();
    };
    chip.append(name, button);
    container.append(chip);
  });
}

async function cacheComposerFile(state, entry, session) {
  const id = entry.cacheId = chatRequestId();
  try {
    const descriptor = await chatAttachmentDescriptor(entry.file);
    if (!sameSession(session)) return;
    const body = new FormData();
    body.append("file", entry.file);
    const saved = await api("projects/" + state.fileProject + "/chat/draft/files/" + id,
      body, session, "PUT", AbortSignal.timeout(12000));
    if (sameSession(session) && saved.id === id && saved.sha256 === descriptor.sha256
        && saved.name === descriptor.name && saved.size === descriptor.size) entry.cached = true;
  } catch {
    // The original File remains available for a normal, deliberate send.
  } finally {
    if (!entry.cached && state === teamComposer && sameSession(session)) {
      notify(uiCopy("Вложение не сохранено в черновике. Не закрывайте окно до отправки.",
                    "Attachment not saved to the draft. Keep this window open until you send it."));
    }
  }
}

function cacheNewFiles(state) {
  if (!state.fileProject) return;
  for (const entry of state.attachments) {
    if (!entry.cacheId) entry.caching = cacheComposerFile(state, entry, token);
  }
}

async function restoreComposerFiles(state, files, session) {
  for (const meta of files) {
    if (!sameSession(session)) return;
    try {
      const response = await apiFetch("projects/" + state.fileProject + "/chat/draft/files/" + meta.id,
        {signal: AbortSignal.timeout(12000)}, session);
      if (!response.ok) throw new Error();
      const file = new File([await response.blob()], meta.name);
      const descriptor = await chatAttachmentDescriptor(file);
      if (descriptor.sha256 !== meta.sha256 || file.size !== meta.size) throw new Error();
      if (!sameSession(session)) return;
      state.attachments.push({file, cacheId: meta.id, cached: true});
    } catch {
      if (state === teamComposer && sameSession(session)) notify(uiCopy(
        "Не удалось восстановить вложение. Проверьте файл перед отправкой.",
        "Could not restore a draft attachment. Check your files before sending."));
    }
  }
  if (state === teamComposer) renderChatAttachments();
}

async function removeComposerFile(state, entry) {
  if (state.busy) return;
  const session = token;
  if (entry.cacheId) {
    state.busy = true;
    syncComposer();
    try {
      await entry.caching;
      if (!sameSession(session)) return;
      await api("projects/" + state.fileProject + "/chat/draft/files/" + entry.cacheId,
        undefined, session, "DELETE", AbortSignal.timeout(8000));
    } catch {
      if (state === teamComposer) notify(uiCopy("Не удалось удалить вложение. Попробуйте снова.",
        "Could not remove the attachment. Try again."));
      return;
    } finally {
      state.busy = false;
      if (state === teamComposer) syncComposer();
    }
  }
  state.attachments = state.attachments.filter(item => item !== entry);
  if (state === teamComposer) setAttachments(state.attachments);
}

function setAttachments(attachments = []) {
  teamComposer.attachments = attachments;
  cacheNewFiles(teamComposer);
  renderChatAttachments();
  syncComposer();
}

function renderChatAttachments() {
  const {attachments = [], busy} = teamComposer;
  renderAttachmentChips(byId("chat-attachment"), attachments,
    (index) => void removeComposerFile(teamComposer, attachments[index]), busy);
}


const teamChatWorkingStatuses = new Set(["active", "council", "running", "working", "finalizing", "in_progress"]);
const teamChatPlanningStatuses = new Set(["draft", "planning", "ready_to_plan", "awaiting_approval", "review_pending"]);
const resumableStatuses = new Set(["paused", "blocked", "interrupted", "error"]);
const teamChatWorking = "Агенты выполняют задачу — дождитесь завершения этапа или нажмите «Пауза»";

function isPatchChat() {
  return resumableStatuses.has(project?.status) || ["review_pending", "completed"].includes(project?.status);
}

function composerMode() {
  if (teamComposer.clarifying) return "question";
  // Keep the caption and remaining files visible when an upload starts a run.
  const ready = ["running", "finalizing"].includes(project?.status)
    && teamComposer.guidance?.snapshot?.scope && !teamComposer.attachments?.length;
  return ready || teamComposer.guidance?.request ? "guidance" : "edit";
}

function syncComposerText() {
  const mode = composerMode();
  const input = byId("message-input");
  const value = mode === "guidance" ? teamComposer.guidance?.text
    : mode === "question" ? teamComposer.questionText : teamComposer.text;
  if (input.value !== (value ?? "")) input.value = value ?? "";
}

function syncComposer() {
  const working = teamChatWorkingStatuses.has(project?.status);
  if (working) discardRecording(true);
  const {busy, recording, microphonePending, finishingRecording, guidance} = teamComposer;
  const mode = composerMode();
  const question = mode === "question";
  const live = mode === "guidance";
  const recordingBusy = Boolean(recording || microphonePending || finishingRecording);
  const available = project && project.status !== "deleted" && actionBusy !== "build_spec";
  const input = byId("message-input");
  const send = byId("send-button");
  const statusPill = byId("team-chat-status");
  for (const id of ["mode-edit", "mode-clarify"]) {
    const button = byId(id);
    button.setAttribute("aria-pressed", String(question === (id === "mode-clarify")));
    button.disabled = !project || recordingBusy;
  }
  syncComposerText();
  input.maxLength = live ? 1000 : 32000;
  byId("message-form").classList.toggle("agents-working", working);
  const hasAgent = agentsInProject.some((agent) => agent.enabled && agent.agent_role_type !== "image_gen");
  input.disabled = !available || (live ? !guidance?.snapshot?.scope || Boolean(guidance?.request)
    : (working && !question) || teamComposer.draftVersion == null || Boolean(busy));
  send.disabled = live
    ? !available || !guidance || Boolean(guidance.sending) || (!guidance.request && (input.disabled || !input.value.trim()))
    : input.disabled || teamComposer.draftFailure === "conflict" || Boolean(teamComposer.receipt)
      || recordingBusy || !hasAgent || (question && !input.value.trim());
  for (const id of ["chat-attach", "chat-record", "chat-attachment"]) byId(id).hidden = live || question;
  byId("chat-attach").disabled = input.disabled || live || question;
  byId("chat-attachment").querySelectorAll("button").forEach((button) => {
    button.disabled = Boolean(busy);
  });
  byId("chat-record").disabled = !recording && (input.disabled || live || question || recordingBusy);
  const label = question ? "Отправить вопрос" : live ? (guidance?.request ? "Проверить отправку" : "Отправить правку") : "Отправить";
  send.setAttribute("aria-label", label);
  send.title = question || live ? label : "Enter — отправить · Shift+Enter — новая строка";
  input.placeholder = question ? "Задайте вопрос о проекте…" : live ? "Опишите правку для следующего шага…"
    : working ? "Ожидание завершения этапа..."
    : isPatchChat() ? "Опишите доработку проекта…" : "Введите сообщение или укажите @имя агента…";
  input.setAttribute("aria-label", question ? "Вопрос о проекте без изменений"
    : live ? "Уточнение для текущей задачи" : "Сообщение команде");
  LoomisI18n.setMessage(statusPill, question
    ? (busy && teamComposer.receipt?.clarification ? "Агент готовит ответ…" : "Агент ответит по контексту проекта без правок и коммитов.")
    : live ? "Правка попадёт в следующий подходящий запрос." : working ? teamChatWorking : "");
  renderTeamReceipt();
  renderDeferredChat();
  renderTeamDraftState();
  renderGuidance();
  syncProjectTyping();
}

function selectView(next) {
  const previous = view;
  if (previous && previous !== next) {
    rememberPosition(previous);
    if (previous === "team") {
      discardRecording(true);
      syncComposer();
    }
  }
  view = next;
  workCenter.querySelectorAll("[data-view]").forEach((button) => {
    const active = button.dataset.view === view;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  });
  for (const channel of ["team", "terminal"]) byId(channel).classList.toggle("hidden", channel !== view);
  byId("terminal-controls").classList.toggle("hidden", view !== "terminal");
  byId("message-form").classList.toggle("hidden", view !== "team");
  byId("project-review").classList.toggle("hidden", view !== "team" || project?.status !== "review_pending");
  byId("resume-notice").hidden = view !== "team" || !resumableStatuses.has(project?.status);
  syncWorkspaceContent();
  renderTeamEmpty();
  refreshStream(view, view === "terminal" && previous !== view);
}
const workCenter = byId("work-center");
workCenter.querySelectorAll("[data-view]").forEach((button) => button.onclick = () => selectView(button.dataset.view));

function uiCopy(ru, en) {
  return LoomisI18n.language === "en" ? en : ru;
}

const componentCatalog = {
  python: ["Python 3.12", "https://www.python.org/downloads/windows/"],
  git: ["Git", "https://git-scm.com/download/win"],
  node: ["Node.js LTS + npm", "https://nodejs.org/en/download"],
  dotnet: [".NET SDK 10", "https://dotnet.microsoft.com/download/dotnet/10.0"],
  sqlcmd: ["SQLCMD", "https://learn.microsoft.com/sql/tools/sqlcmd/sqlcmd-download-install"],
  java: ["OpenJDK 21", "https://learn.microsoft.com/java/openjdk/download"],
  cmake: ["CMake", "https://cmake.org/download/"],
  docker: ["Docker Desktop", "https://docs.docker.com/desktop/setup/install/windows-install/"],
  rust: ["Rustup", "https://rustup.rs/"],
  go: ["Go", "https://go.dev/dl/"],
  godot: ["Godot 4", "https://godotengine.org/download/windows/"],
  unity: ["Unity Hub", "https://unity.com/download", true],
  unreal: ["Epic Games Launcher", "https://www.unrealengine.com/download", true],
  "roblox-studio": ["Roblox Studio", "https://create.roblox.com/docs/studio/setup", true],
  pytest: ["pytest", "https://docs.pytest.org/en/stable/getting-started.html"],
  tsc: ["TypeScript", "https://www.typescriptlang.org/download/"],
  gcc: ["GCC", "https://www.msys2.org/", true],
  curl: ["curl", "https://curl.se/windows/", true],
};
const componentAliases = new Map([["godot4", "godot"], ["npm", "node"], ["cargo", "rust"],
  ["rustc", "rust"], ["javac", "java"]]);
const componentDialog = byId("component-dialog");
let componentRunning = false;
let componentRequest;
const missingTools = check => (check?.tools || []).filter(row => !row.optional &&
  (row.ready === false || row.installed === false));
const requiredNames = check => missingTools(check).map(row => row.tool);

function componentNote(name, service) {
  if (service) return uiCopy("Запустите Docker Desktop, затем перепроверьте.", "Start Docker Desktop, then recheck.");
  if (name === "pytest") return uiCopy("Требуется Python с pip. Установка в профиль пользователя.", "Requires Python with pip. Installs for the current user.");
  if (name === "tsc") return uiCopy("Требуется Node.js с npm. Установка в папку инструментов Loomis.", "Requires Node.js with npm. Installs in Loomis tools.");
  if (name === "unity") return uiCopy("Войдите в Hub. В Installs установите редактор нужной версии и модули платформы. Укажите Unity.exe.",
    "Sign in to Hub. Install the editor version and platform modules in Installs. Select Unity.exe.");
  if (name === "unreal") return uiCopy("Войдите в Epic Games. В библиотеке Unreal Engine установите нужную версию и укажите UnrealEditor.exe.",
    "Sign in to Epic Games. Install the requested version in the Unreal Engine library and select UnrealEditor.exe.");
  if (name === "roblox-studio") return uiCopy("Установите Studio, войдите в аккаунт и укажите RobloxStudioBeta.exe.",
    "Install Studio, sign in and locate RobloxStudioBeta.exe.");
  if (name === "godot") return uiCopy("Нужен редактор Godot 4.3 или новее.", "Use Godot 4.3 or later.");
  return "";
}

function componentHelp(names, current, recheck, {optional = false, services = [], creation = false} = {}) {
  if (!current() || !names.length || componentDialog.open) return;
  if (componentRunning) return notify(uiCopy("Идёт установка компонентов.", "Component setup is in progress."));
  const dialog = componentDialog;
  const session = token;
  const request = componentRequest = {current};
  const valid = () => componentRequest === request && current() && sameSession(session);
  const find = selector => dialog.querySelector(selector);
  const status = find("[role=status]");
  const yes = find("[data-install]");
  const dismiss = find("[data-dismiss]");
  const native = window.pywebview?.api;
  const keys = [...new Set(names.map(name => componentAliases.get(name) || name))];
  const picks = new Map();
  byId("components-heading").textContent = optional ? uiCopy("Инструменты на этом ПК", "Tools on this PC")
    : creation ? uiCopy("Для создания нужны компоненты", "Components required for creation")
    : uiCopy("Разработка на паузе", "Development on hold");
  find("[data-info]").textContent = optional
    ? uiCopy("Для пустого проекта они необязательны. Выберите только нужные инструменты.", "Optional for an empty project. Select only the tools you need.")
    : uiCopy("Установить недостающие компоненты? После установки Loomis перепроверит окружение.",
      "Install the missing components? Loomis will check the environment again afterwards.");
  find("[data-close]").ariaLabel = uiCopy("Закрыть", "Close");
  dismiss.textContent = uiCopy("Не сейчас", "Not now");
  status.textContent = "";
  find(".component-list").replaceChildren(...keys.map(name => {
    const item = element("div", "component-row");
    const [title, url, manual] = Object.hasOwn(componentCatalog, name) ? componentCatalog[name] : [name, null, true];
    const service = services.includes(name);
    const label = element("label");
    if (!manual && !service && typeof native?.install_components === "function") {
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = !optional;
      checkbox.onchange = sync;
      picks.set(name, checkbox);
      label.append(checkbox);
    }
    label.append(element("strong", "", title));
    item.append(label);
    if (url && !service) {
      const link = element("a", "text-action", uiCopy("Официальная страница ↗", "Official site ↗"));
      link.href = url;
      link.rel = "noopener noreferrer";
      link.target = "_blank";
      item.append(link);
    }
    const note = componentNote(name, service) || (!url
      ? uiCopy("Установите из документации проекта и укажите путь в разделе «Цикл».", "Follow the project documentation and set the path in Cycle.") : "");
    if (note) item.append(element("small", "", note));
    return item;
  }));
  const selected = () => [...picks].filter(([, input]) => input.checked).map(([key]) => key);
  function sync() {
    yes.textContent = selected().length ? uiCopy("Да, установить", "Yes, install") : uiCopy("Перепроверить", "Recheck");
    yes.disabled = componentRunning;
  }
  sync();
  find("[data-close]").onclick = dismiss.onclick = () => dialog.close();
  yes.onclick = async () => {
    if (!valid()) return dialog.close();
    if (componentRunning) return;
    const tools = selected();
    if (!tools.length) {
      dialog.close();
      return recheck();
    }
    componentRunning = true;
    sync();
    for (const input of picks.values()) input.disabled = true;
    status.textContent = uiCopy("Подтвердите установку в Windows. Дождитесь окончания установки.", "Confirm in Windows and wait for setup to finish.");
    let result;
    try {
      result = await native.install_components(tools, LoomisI18n.language === "en");
    } catch {
      result = {code: "unavailable"};
    } finally {
      componentRunning = false;
    }
    if (!valid()) {
      if (componentRequest === request) dialog.close();
      return;
    }
    dialog.close();
    if (result?.code === "cancelled") return;
    if (!result?.ok) notify(result?.code === "timeout"
      ? uiCopy("Установка ещё может идти. Проверьте её перед повтором.", "Setup may still be running. Check before retrying.")
      : uiCopy("Не всё установлено. Откройте официальную страницу и перепроверьте.", "Setup is incomplete. Use the official site and recheck."));
    await recheck();
  };
  dialog.showModal();
}

function componentButton(text, action) {
  const button = element("button", "button secondary small", text);
  button.type = "button";
  button.onclick = action;
  return button;
}

function paintComponentNotice(box, names, open, recheck) {
  const signature = JSON.stringify(names);
  if (box.dataset.contents === signature && !names.length) return;
  box.dataset.contents = signature;
  if (!names.length) {
    if (!box.hidden) {
      if (matchMedia("(prefers-reduced-motion: reduce)").matches) box.hidden = true;
      else box.animate([{opacity: 1}, {opacity: 0, transform: "translateY(-5px)"}], {duration: 190})
        .finished.then(() => { if (box.dataset.contents === signature) box.hidden = true; }, () => {});
    }
    return;
  }
  box.hidden = false;
  box.dataset.userContent = "";
  const copy = element("span", "", uiCopy("Нужны компоненты · ", "Components required · ") + names.join(", "));
  copy.setAttribute("role", "status");
  box.replaceChildren(copy, componentButton(uiCopy("Установить", "Install"), open),
    componentButton(uiCopy("Перепроверить", "Recheck"), recheck));
}

let componentPromptKey = "";
function renderPauseDetails(check) {
  const box = byId("pause-details");
  const receipt = check?.publication;
  const mode = receipt ? "files" : check?.error ? "error" : check?.uncertain ? "request" : "";
  box.hidden = !mode || !project || !needsEnvironmentCheck();
  if (box.hidden) return;
  const id = project.id;
  const current = selection;
  const active = () => current === selection && check === environmentPreflight && project?.id === id;
  const buttons = box.querySelector(".pause-actions");
  const retry = () => active() && checkEnvironment(false, true);
  const title = box.querySelector("strong");
  const body = box.querySelector("p");
  buttons.replaceChildren();
  if (mode === "files") {
    title.textContent = uiCopy("Запись файлов прервалась", "File update interrupted");
    body.textContent = uiCopy("Сверьте файлы проекта с копиями. В files.json указаны пути, в папках с номерами хранятся доступные версии.",
      "Compare project files with the saved copies. files.json maps each path to a numbered folder with its available versions.");
    const open = componentButton(uiCopy("Папка проекта", "Project folder"), openProjectFolder);
    buttons.append(open);
    if (window.pywebview?.api?.project_open_local_folder) {
      buttons.append(componentButton(uiCopy("Копии", "Copies"), async () => {
        try {
          const result = await window.pywebview.api.project_open_local_folder(id, receipt);
          if (!result?.ok && active()) notify(uiCopy("Папка копий недоступна.", "Copies are unavailable."));
        } catch {
          if (active()) notify(uiCopy("Не удалось открыть папку.", "Could not open folder."));
        }
      }));
    } else {
      body.textContent += " .git/loomis-publish-pending/" + receipt;
    }
    const reviewed = componentButton(uiCopy("Сверил файлы", "Files reviewed"), async () => {
      const message = uiCopy("Вы сохранили нужные версии и проверили рабочую папку? Копии останутся в служебной папке проекта. Продолжить работу можно будет вручную.",
        "Have you saved the versions you need and checked the workspace? Copies will stay in the local Git directory. Resume manually when ready.");
      if (!active() || !await confirmAction(message) || !active()) return;
      reviewed.disabled = true;
      try {
        await api("projects/" + id + "/publication-reviewed", {receipt});
      } catch (error) {
        if (active()) notify(error.message);
      } finally {
        if (active()) await retry();
      }
    });
    reviewed.disabled = check.pending;
    buttons.append(reviewed);
  } else if (mode === "error") {
    title.textContent = uiCopy("Окружение не проверено", "Environment not verified");
    body.textContent = uiCopy("Проверьте доступ к папке проекта и повторите проверку.", "Check workspace access and try again.");
    buttons.append(componentButton(uiCopy("Перепроверить", "Recheck"), retry));
  } else {
    title.textContent = uiCopy("Результат операции неизвестен", "Operation outcome unknown");
    body.textContent = uiCopy("Проверьте последние изменения и расходы у провайдера. Повторный запрос может снова списать токены.",
      "Check recent changes and provider usage. Repeating a request may incur an additional charge.");
  }
  buttons.hidden = !buttons.childElementCount;
}

function projectComponents(check, prompt = false) {
  const names = requiredNames(check);
  const current = selection;
  const active = () => current === selection && check === environmentPreflight && !!project &&
    workspaceShelf === "project" && !byId("project-page").classList.contains("hidden");
  const recheck = () => active() && checkEnvironment(false, true, check.component_pause);
  const open = () => componentHelp(names, active, recheck, {
    services: missingTools(check).filter(row => row.installed && row.tool === "docker").map(row => row.tool),
  });
  const box = byId("component-notice");
  paintComponentNotice(box, names, open, recheck);
  const key = JSON.stringify([current, project?.id, check?.component_pause, names]);
  if (prompt && names.length && !check?.publication && !check?.uncertain && key !== componentPromptKey && workspaceShelf === "project" &&
      !byId("project-page").classList.contains("hidden") && !document.querySelector("dialog[open]")) {
    componentPromptKey = key;
    open();
  }
  return open;
}

function needsEnvironmentCheck() {
  return project?.status === "awaiting_approval" || resumableStatuses.has(project?.status);
}

async function checkEnvironment(reveal = false, force = false, resumePause = null) {
  if (!project || (!force && !needsEnvironmentCheck()) || environmentPreflight?.pending) return;
  const previous = environmentPreflight;
  const check = {...previous, ready: undefined, pending: true, error: false};
  environmentPreflight = check;
  renderEnvironmentCheck();
  renderProjectControls();
  try {
    const result = await api("projects/" + project.id + "/check-environment", {});
    Object.assign(check, {publication: null, uncertain: false, component_pause: null, build_approval_required: false, automatic_verification: false, separate_output: null, tools: [], missing_slots: []}, result);
  } catch {
    check.error = true;
  } finally {
    if (check === environmentPreflight) {
      if (reveal && !check.publication && check.ready === false && !requiredNames(check).length && byId("modal-backdrop").inert) {
        showModal("workspace-cycle-modal");
      }
      check.pending = false;
      renderEnvironmentCheck();
      renderProjectControls();
      if (!check.error) {
        projectComponents(check, Boolean(reveal || check.component_pause));
        if (!check.uncertain && !check.publication && resumePause && resumePause === check.component_pause && check.ready === true &&
            project?.status === "paused" && !actionBusy && workspaceShelf === "project") {
          await runProjectAction(byId("resume-notice").querySelector("button"), resumePause);
        }
      }
    }
  }
}

function renderEnvironmentCheck() {
  const panel = byId("environment-preflight");
  byId("cycle-preflight-host").hidden = !environmentPreflight;
  panel.classList.toggle("hidden", !environmentPreflight);
  renderPreflight(panel, environmentPreflight, {pickerFor: () => true});
  projectComponents(environmentPreflight);
  renderPauseDetails(environmentPreflight);
}

function renderPreflight(panel, check, {pickerFor = () => false, host = false, pickTool = null, pickerDisabled = false} = {}) {
  panel.querySelector("[data-recheck]").disabled = Boolean(check?.pending);
  panel.querySelector(".component-get")?.remove();
  const missing = requiredNames(check);
  if (missing.length && !check.pending && !pickTool) {
    const active = () => host ? !byId("project-modal").inert : environmentPreflight === check;
    const button = componentButton(uiCopy("Установить компоненты", "Install components"), host
      ? () => componentHelp(missing, active, checkCreateEnvironment, {optional: true})
      : () => projectComponents(check)());
    button.classList.add("component-get");
    panel.append(button);
  }
  setInlineFeedback(panel.querySelector("[role=status]"), check?.pending ? "Проверяем инструменты…"
    : check?.error ? "Не удалось проверить окружение."
    : check?.missing_slots?.length ? "Заполните обязательные слоты команды перед разработкой."
    : check?.tools?.length === 0 ? "План не требует дополнительных инструментов." : "");
  panel.querySelector("ul").replaceChildren(...(check?.tools || []).map(({tool, installed, ready, status: label}) => {
    const row = document.createElement("li");
    const name = document.createElement("strong");
    const status = document.createElement("span");
    name.textContent = tool;
    name.dataset.userContent = "";
    status.className = installed && ready !== false ? "tool-status installed" : "tool-status";
    status.textContent = label;
    row.append(name, status);
    if (!pickerFor(tool)) return row;
    const picker = document.createElement("button");
    picker.type = "button";
    picker.className = "button secondary small component-path-button";
    picker.textContent = "Указать путь";
    picker.disabled = Boolean(check?.pending || pickerDisabled);
    picker.onclick = () => pickTool ? pickTool(tool) : openToolPathPicker(tool, host);
    row.append(picker);
    return row;
  }));
}

byId("cycle-to-spec").onclick = () => {
  if (project?.status !== "draft") return;
  showModal();
  byId("spec-text").focus();
};
byId("environment-preflight").querySelector("[data-recheck]").onclick = () =>
  checkEnvironment(false, true, environmentPreflight?.component_pause);
const createPreflightPanel = byId("create-environment-preflight");
async function checkCreateEnvironment() {
  const revision = modalRevision;
  const check = {pending: true};
  renderPreflight(createPreflightPanel, check, {pickerFor: (tool) => tool === "git", host: true});
  try {
    Object.assign(check, await api("projects/check-environment", {}));
  } catch {
    check.error = true;
  } finally {
    if (revision === modalRevision) {
      check.pending = false;
      renderPreflight(createPreflightPanel, check, {pickerFor: (tool) => tool === "git", host: true});
    }
  }
}
createPreflightPanel.querySelector("[data-recheck]").onclick = checkCreateEnvironment;

function openToolPathPicker(tool, host) {
  const current = selection;
  const endpoint = host ? "projects/set-tool-path" : "projects/" + project.id + "/set-tool-path";
  const parentModal = host ? "project-modal" : "workspace-cycle-modal";
  byId("tool-path-modal").dataset.returnTo = parentModal;
  const input = byId("tool-path-input");
  const form = byId("tool-path-form");
  const nativeActions = byId("tool-path-native");
  nativeActions.hidden = !(window.pywebview || desktopWindowExpected);
  input.value = "";
  byId("tool-path-modal").querySelector("[role=status]").textContent = "";
  showModal("tool-path-modal");
  const revision = modalRevision;
  const active = () => current === selection && revision === modalRevision;
  const savePath = async (path) => {
    if (!path || !active()) return;
    const status = byId("tool-path-modal").querySelector("[role=status]");
    const buttons = [...byId("tool-path-modal").querySelectorAll("button:not(.close-modal)")];
    buttons.forEach(button => { button.disabled = true; });
    setInlineFeedback(status, "");
    try {
      const result = await api(endpoint, {tool, path});
      if (!active()) return;
      showModal(parentModal);
      if (host) {
        renderPreflight(createPreflightPanel, result, {pickerFor: (tool) => tool === "git", host: true});
      } else {
        const pause = environmentPreflight?.component_pause;
        environmentPreflight = result;
        if (pause && result.ready === true) await checkEnvironment(false, true, pause);
        renderEnvironmentCheck();
        renderProjectControls();
      }
    } catch (error) {
      if (active()) setInlineFeedback(status, error.message);
    } finally {
      buttons.forEach(button => { button.disabled = false; });
    }
  };
  form.onsubmit = (event) => {
    event.preventDefault();
    savePath(input.value.trim());
  };
  const nativeButtons = [...nativeActions.querySelectorAll("button")];
  nativeButtons.forEach(button => { button.disabled = false; });
  desktopSessionAPI.then(() => {
    if (active()) nativeActions.hidden = typeof window.pywebview?.api?.select_tool_path !== "function";
  });
  for (const [id, folder] of [["tool-path-file", false], ["tool-path-folder", true]]) {
    byId(id).onclick = async () => {
      nativeButtons.forEach(button => { button.disabled = true; });
      try {
        await desktopSessionAPI;
        if (!active()) return;
        const path = await window.pywebview?.api?.select_tool_path?.(folder);
        await savePath(path);
      } catch (error) {
        if (active()) notify(error.message);
      } finally {
        if (active()) nativeButtons.forEach(button => { button.disabled = false; });
      }
    };
  }
}

function setStatus(status) {
  const enteringDraft = status === "draft" && byId("spec-panel").classList.contains("hidden");
  if (project) {
    project.status = status;
    const item = projectsSnapshot?.find(row => row.id === project.id);
    if (item) item.status = status;
    showStageTag(byId("project-stage-tag"), status);
    renderHomeActions();
    void refreshGuidance();
    if (!["draft", "planning", "ready_to_plan"].includes(status)) project.team_editable = false;
    for (const button of projectCollectionButtons()) {
      if (button.dataset.id !== String(project.id)) continue;
      button.toggleAttribute("data-completed", status === "completed");
      const tag = button.querySelector(".lm-state");
      if (tag) showStageTag(tag, status, true);
      const label = button.querySelector(".project-library-state");
      if (label) LoomisI18n.setMessage(label, projectCollectionStatus(status));
    }
    if (!["draft", "deleted", "council"].includes(status)) {
      const current = selection;
      const revision = statusRevision;
      api("projects/" + project.id).then(({team_editable, team_locked}) => {
        if (current !== selection || revision !== statusRevision || project.status !== status) return;
        if (project.team_editable !== team_editable) {
          project.team_editable = team_editable;
          setStatus(status);
        }
        project.team_locked = team_locked;
        renderProjectControls();
      }).catch((error) => {
        if (current === selection && revision === statusRevision) notify(error.message);
      });
    }
  }
  const step = {draft: 1, planning: project?.team_editable ? 1 : 2, ready_to_plan: project?.team_editable ? 1 : 2, council: 2, awaiting_approval: 2,
    running: 3, finalizing: 4, paused: 3, blocked: 3, interrupted: 3, error: 3, review_pending: 4, completed: 4}[status];
  all("#project-stepper li").forEach((item, index) => {
    const active = index + 1 === step;
    item.classList.toggle("active", active);
    if (active) item.setAttribute("aria-current", "step");
    else item.removeAttribute("aria-current");
  });
  updateAgentLights();
  environmentPreflight = undefined;
  if (componentDialog.open && !componentRequest?.current()) componentDialog.close();
  if (needsEnvironmentCheck()) checkEnvironment(status === "awaiting_approval");
  else renderEnvironmentCheck();
  renderProjectControls();
  renderGitPush();
  if (gitCommitsVisible()) loadGitCommits();
  syncCompletionScreen();
  byId("project-review").classList.toggle("hidden", view !== "team" || status !== "review_pending");
  if (enteringDraft) loadSpecItems(project.id, selection).catch((error) => notify(error.message));
}

function renderAutoCommit() {
  const button = byId("chat-auto-commit");
  const enabled = project?.auto_commit !== false;
  button.disabled = !project || button.dataset.pending === String(project.id);
  button.setAttribute("aria-pressed", String(enabled));
  LoomisI18n.setMessage(button, enabled ? "Автокоммит: Вкл" : "Автокоммит: Выкл");
}

byId("chat-auto-commit").onclick = async () => {
  if (!project) return;
  const active = project;
  const button = byId("chat-auto-commit");
  button.dataset.pending = String(active.id);
  renderAutoCommit();
  try {
    const saved = await api("projects/" + active.id, {auto_commit: active.auto_commit === false}, token, "PATCH");
    if (project === active && saved.revision >= active.revision) {
      active.auto_commit = saved.auto_commit;
    }
  } catch (error) {
    if (project === active) notify(error.message);
  } finally {
    if (button.dataset.pending === String(active.id)) delete button.dataset.pending;
    renderAutoCommit();
  }
};

function specIsBusy() {
  return specLoading || Boolean(projectDraftState?.spec.loading) || Boolean(projectDraftState?.spec.pending) || specFilePicking?.selection === selection;
}

function renderProjectControls() {
  const specBusy = specIsBusy();
  renderAutoCommit();
  const status = project?.status;
  const available = {
    draft: ["build_spec"], planning: ["council"], ready_to_plan: ["council"], awaiting_approval: ["approve"],
    council: ["pause"], running: ["pause", "rollback"], finalizing: ["pause", "rollback"], paused: ["resume", "rollback"], blocked: ["resume"], interrupted: ["resume"], error: ["resume"], review_pending: ["rollback"], completed: ["rollback"],
  }[status] || [];
  const automaticCheck = status === "paused" && environmentPreflight?.automatic_verification
    && !project.workspace_missing && environmentPreflight.ready;
  const needsBuild = status === "paused" && environmentPreflight?.build_approval_required
    && !project.workspace_missing && environmentPreflight.ready;
  const buildOpen = Boolean(document.querySelector("#command-approvals .build-approval"));
  byId("resume-notice").hidden = view !== "team" || !available.includes("resume") || buildOpen;
  byId("resume-notice").querySelector("[role=status]").textContent = project?.workspace_missing
    ? uiCopy("Укажите папку этого проекта на ПК, чтобы продолжить.", "Choose this project’s folder on this PC to resume.")
    : automaticCheck && environmentPreflight.separate_output
      ? uiCopy("Loomis оставит файл «" + environmentPreflight.separate_output
          + "» на месте и проверит сборку и SQL. Ничего переносить или удалять не нужно. Запускайте только доверенный проект.",
        "Loomis will leave “" + environmentPreflight.separate_output
          + "” in place and check the build and SQL. No need to move or delete anything. Only run trusted projects.")
    : automaticCheck ? automaticCheckNotice()
    : needsBuild ? uiCopy("Для проверки .NET нужно разрешение. Сборка не запускалась.",
        "The .NET check needs permission. The build has not started.")
      : uiCopy("Разработка приостановлена.", "Development paused.");
  syncWorkspaceContent();
  const hasCycleActions = available.length && status !== "draft";
  byId("project-controls").classList.toggle("hidden", !hasCycleActions);
  const collecting = status === "draft" && !project?.workspace_missing;
  byId("cycle-draft").hidden = !collecting;
  byId("cycle-empty").hidden = Boolean(collecting || hasCycleActions || project?.workspace_missing);
  byId("cycle-to-spec").disabled = Boolean(actionBusy);
  all("[data-action]").forEach((button) => {
    const action = button.dataset.action;
    const visible = available.includes(action);
    button.classList.toggle("hidden", !visible);
    if (action === "resume") {
      const tools = environmentPreflight?.tools || [];
      const needsTool = tools.some(item => !item.optional && item.ready === false &&
        (!item.installed || item.tool !== "docker"));
      button.textContent = environmentPreflight?.ready === false && !environmentPreflight?.publication &&
        !environmentPreflight?.missing_slots?.length
        ? (needsTool ? "Проверить и продолжить" : "Продолжить после запуска сервисов")
        : automaticCheck ? uiCopy("Проверить автоматически", "Verify automatically")
        : needsBuild ? uiCopy("Запросить сборку .NET", "Request .NET build") : "Продолжить с места остановки";
    }
    button.disabled = !visible || actionBusy || (action === "resume" && buildOpen) ||
      (["rollback", "approve", "resume"].includes(action) && Boolean(environmentPreflight?.publication)) ||
      (project?.workspace_missing && ["council", "approve", "resume", "rollback"].includes(action)) ||
      (["approve", "resume"].includes(action) && (environmentPreflight?.pending ||
        environmentPreflight?.error || requiredNames(environmentPreflight).length > 0)) ||
      (["approve", "resume"].includes(action) && Boolean(environmentPreflight?.missing_slots?.length)) ||
      (action === "build_spec" && (specBusy || specEdit || projectDraftState?.spec.pendingFiles?.length > 0
        || projectDraftState?.spec.note?.trim()
        || (!byId("spec-items").childElementCount && !byId("spec-notes-list").childElementCount && !byId("spec-text").value.trim())));
  });
  if (!gameTeamView) byId("add-agent-button").hidden = !project || teamLocked();
  byId("revision-hint").hidden = !["review_pending", "completed"].includes(status);
  syncComposer();
  byId("spec-cancel-edit").disabled = specBusy || actionBusy;
  byId("spec-add").disabled = status !== "draft" || specBusy || actionBusy || !byId("spec-note-text").value.trim();
  byId("spec-note-open").disabled = status !== "draft" || specBusy || actionBusy || Boolean(specEdit);
  byId("spec-note-text").readOnly = specBusy || Boolean(actionBusy);
  byId("spec-text").readOnly = specBusy || Boolean(actionBusy);
  byId("spec-attach").disabled = specBusy || actionBusy || Boolean(specEdit);
  const specControlsBlocked = status !== "draft" || specBusy || Boolean(actionBusy) || Boolean(specEdit);
  byId("spec-panel").querySelectorAll(".spec-row-action").forEach((button) => {
    button.disabled = specControlsBlocked;
  });
  renderTeamEmpty();
}

function renderTeamEmpty() {
  const card = byId("team-empty");
  const visible = Boolean(project && projectHistoryLoaded && view === "team" && !streams.team.get(0)?.length
    && !byId("team").querySelector(".typing-indicator"));
  card.classList.toggle("sending", Boolean(teamComposer.busy));
  card.classList.toggle("hidden", !visible);
  card.style.display = visible ? "" : "none";
  if (view === "team") byId("team").classList.toggle("hidden", visible);
  if (!visible) return;
  const button = byId("team-empty-action");
  const hasAgents = agentsInProject.some((agent) => agent.enabled);
  const status = project.status;
  let copy, label, action;
  if (!hasAgents && teamLocked()) {
    copy = "Заполните обязательные слоты команды перед разработкой.";
    label = "Открыть команду";
    action = () => byId("workspace-team-button").click();
  } else if (!hasAgents && project) {
    copy = "Подключите ИИ-агента, чтобы обсудить задачу и подготовить план.";
    label = "Добавить агента";
    action = () => openAgentModal();
  } else if (status === "draft") {
    copy = "Добавьте материалы для сборки ТЗ.";
    label = "Перейти к ТЗ";
    action = () => byId("spec-text").focus();
  } else if (["planning", "ready_to_plan"].includes(status)) {
    copy = "Начните обсуждение, чтобы агенты подготовили план по ТЗ.";
    label = "Составить план";
    action = () => document.querySelector('[data-action="council"]').click();
  } else if (status === "awaiting_approval") {
    copy = "План готов. Утвердите его, чтобы начать разработку.";
    label = "Запустить разработку";
    action = () => document.querySelector('[data-action="approve"]').click();
  } else {
    copy = status === "council" ? "Агенты готовят план. Сообщения появятся здесь." : "Задайте агентам вопрос о проекте.";
    label = "Написать агентам";
    action = () => byId("message-input").focus();
  }
  byId("team-empty-copy").textContent = copy;
  button.textContent = label;
  button.onclick = action;
  button.disabled = actionBusy || (status === "awaiting_approval" && hasAgents &&
      (environmentPreflight?.pending || environmentPreflight?.tools?.some((tool) => !tool.optional && !tool.installed)))
    || (status === "council" && hasAgents && byId("message-input").disabled);
}

function specRowAction(label, action, callback) {
  const button = element("button", "icon-button spec-row-action spec-row-" + action);
  button.type = "button";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.innerHTML = icon(action === "edit"
    ? '<path d="m14 5 5 5M4 20l1-5L16 4a2 2 0 0 1 3 0l1 1a2 2 0 0 1 0 3L9 19l-5 1Z"/>'
    : '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7l1-3h4l1 3"/>');
  button.onclick = callback;
  return button;
}

function specNoteRow(content, onEdit, onRemove) {
  const item = element("li", "spec-text-item");
  const details = element("details", "fold-panel");
  const summary = element("summary", "", content.split(/\r?\n/, 1)[0].slice(0, 100) || content.slice(0, 100));
  const body = element("p", "spec-note-body", content);
  summary.dataset.userContent = body.dataset.userContent = "";
  details.append(summary, body);
  const buttons = element("div", "spec-note-actions");
  buttons.append(specRowAction("Редактировать заметку", "edit", onEdit),
    specRowAction("Удалить заметку", "remove", onRemove));
  item.append(details, buttons);
  return item;
}

function specAttachmentRow(name, onRemove) {
  const item = element("li", "spec-attachment-row");
  const label = element("div", "spec-attachment-label");
  label.innerHTML = icon('<path d="M6 3h8l4 4v14H6zM14 3v5h4M9 12h6m-6 4h6"/>');
  const filename = element("span", "spec-attachment-name", name);
  filename.title = name;
  filename.dataset.userContent = "";
  label.append(filename);
  const remove = specRowAction("Удалить вложение", "remove", onRemove);
  remove.classList.add("spec-attachment-remove");
  item.append(label, remove);
  return item;
}

function createSpecItem({id, title, content}) {
  if (title !== "Текст") {
    const row = specAttachmentRow(title, () => mutateSpecItem({id, item: row}, "DELETE"));
    row.dataset.specId = id;
    row.classList.add("spec-file-card");
    return row;
  }
  const item = specNoteRow(content, () => {
    if (project?.status !== "draft" || specIsBusy() || actionBusy || specEdit) return;
    setSpecEdit({id, content});
    renderProjectControls();
  }, () => {
    if (project?.status !== "draft" || specIsBusy() || actionBusy || specEdit) return;
    void mutateSpecItem({id, item}, "DELETE");
  });
  item.dataset.specId = id;
  return item;
}

function renderSpecEmpty() {
  byId("spec-empty").classList.toggle("hidden", Boolean(byId("spec-items").childElementCount));
  byId("spec-notes-empty").hidden = Boolean(byId("spec-notes-list").childElementCount);
}

function appendSpecItem(data, animate = false) {
  const item = createSpecItem(data);
  if (animate && item.classList.contains("spec-file-card")) {
    byId("spec-materials").open = true;
    item.classList.add("attachment-enter");
  }
  (item.classList.contains("spec-file-card") ? byId("spec-items") : byId("spec-notes-list")).append(item);
  renderSpecEmpty();
}

function openSpecNote(open) {
  byId("spec-note-composer").hidden = !open;
  byId("spec-note-open").setAttribute("aria-expanded", String(open));
  if (open) {
    byId("spec-notes").open = true;
    byId("spec-note-text").focus({preventScroll: true});
  }
}

function specSnapshot(spec) {
  const edit = spec.edit?.dirty ? {id: spec.edit.id, content: spec.edit.content} : null;
  return {text: spec.text || "", note: spec.note || "", edit};
}

function dirtySpec(spec) {
  if (spec.unconfirmed) return true;
  if (!spec.saved) return Boolean(spec.text || spec.note || spec.edit?.dirty);
  return spec.saved !== JSON.stringify(specSnapshot(spec));
}

function showSpecDraft(spec) {
  if (spec !== projectDraftState?.spec) return;
  const state = byId("spec-draft-state");
  state.hidden = !spec.failure && !spec.restored;
  state.textContent = spec.failure || uiCopy("Черновик восстановлен", "Draft restored");
}

async function restoreSpecDraft(spec, projectId, session) {
  if (spec.finished) { spec.finished = false; spec.saved = null; }
  if (spec.saved || dirtySpec(spec)) return;
  if (spec.loading) return spec.loading;
  spec.projectId = projectId;
  spec.loading = (async () => {
    try {
      const row = await api("projects/" + projectId + "/spec-draft", undefined, session, "GET", AbortSignal.timeout(6000));
      if (!sameSession(session) || !Number.isSafeInteger(row?.version) || dirtySpec(spec)) return;
      spec.version = row.version;
      spec.pendingFiles = row.pending_files;
      if (spec === projectDraftState?.spec) renderPendingSpecFiles(spec);
      spec.text = row.text;
      spec.note = row.note;
      spec.edit = row.edit ? {...row.edit, dirty: true} : null;
      spec.restored = Boolean(spec.text || spec.note || spec.edit);
      spec.saved = JSON.stringify(specSnapshot(spec));
      spec.failure = "";
      if (spec === projectDraftState?.spec && project?.status === "draft") {
        byId("spec-text").value = spec.text;
        setSpecEdit(spec.edit);
      }
    } catch {
      spec.failure = uiCopy("Не удалось загрузить черновик. Автосохранение недоступно.",
        "Draft unavailable. Autosave is off.");
    } finally {
      spec.loading = null;
      showSpecDraft(spec);
    }
  })();
  return spec.loading;
}

// Retry only a versioned draft save, never a note submission or a planning action.
const specRetryDelays = [1500, 4000, 10000];

function retrySpecDraft(spec, session) {
  if (!sameSession(session) || spec.finished || !spec.retryable || !dirtySpec(spec)) return;
  void writeSpecDraft(spec, session);
}

window.addEventListener("online", () => {
  for (const {account, spec} of projectDrafts.values()) {
    if (account === activeProjectKey) retrySpecDraft(spec, token);
  }
});

async function writeSpecDraft(spec, session) {
  clearTimeout(spec.timer);
  if (spec.writing) return spec.writing;
  if (!dirtySpec(spec) && spec.version != null) return true;
  if (!spec.projectId || !sameSession(session) || spec.finished) return false;
  const path = "projects/" + spec.projectId + "/spec-draft";
  spec.writing = (async () => {
    try {
      if (spec.version == null) {
        // An initial read may have failed. Never replace unseen text from another session.
        const row = await api(path, undefined, session, "GET", AbortSignal.timeout(6000));
        if (!sameSession(session)) return false;
        if (!Number.isSafeInteger(row?.version)) throw new Error("Missing draft version");
        // A failed initial read also hid the upload queue. Recover it without
        // replacing anything typed while the server was unavailable.
        spec.pendingFiles = row.pending_files;
        if (spec === projectDraftState?.spec) {
          renderPendingSpecFiles(spec);
          renderProjectControls();
        }
        if (row.text || row.note || row.edit) throw Object.assign(new Error(), {status: 409});
        spec.version = row.version;
        spec.saved = JSON.stringify({text: "", note: "", edit: null});
        spec.failure = "";
      }
      while (dirtySpec(spec) && !spec.finished && sameSession(session)) {
        // Replay an unacknowledged PUT with its original version and content first.
        // The API returns the saved version for an exact match, even after a lost reply.
        const payload = spec.unconfirmed ?? specSnapshot(spec);
        spec.unconfirmed = payload;
        const result = await api(path, {version: spec.version, ...payload}, session, "PUT", AbortSignal.timeout(6000));
        if (!sameSession(session)) return false;
        if (!Number.isSafeInteger(result?.version)) throw new Error("Missing draft version");
        spec.version = result.version;
        spec.saved = JSON.stringify(payload);
        spec.unconfirmed = null;
        spec.failure = "";
      }
      spec.retries = 0;
      spec.retryable = false;
      return !dirtySpec(spec);
    } catch (error) {
      if (!sameSession(session) || spec.finished) return false;
      spec.retryable = !error.status || error.status === 408 || error.status === 429 || error.status >= 500;
      if (!spec.retryable) spec.unconfirmed = null;
      spec.failure = error.status === 409
        ? uiCopy("Черновик изменён в другом окне. Скопируйте свой текст перед перезагрузкой.",
                 "Draft changed in another window. Copy your text before reloading.")
        : uiCopy("Черновик не сохранён. Проверьте подключение и свободное место.",
                 "Draft not saved. Check your connection and free space.");
      const delay = specRetryDelays[spec.retries || 0];
      if (spec.retryable && delay && dirtySpec(spec)) {
        spec.retries = (spec.retries || 0) + 1;
        clearTimeout(spec.timer);
        const retryAfter = error.status === 429 && error.retryAfter > 0 ? error.retryAfter * 1000 : 0;
        spec.timer = setTimeout(() => retrySpecDraft(spec, session), Math.min(2147483647, Math.max(delay, retryAfter)));
        spec.failure = uiCopy("Черновик пока не сохранён. Loomis повторит попытку.",
                              "Draft not saved yet. Loomis will retry.");
      }
      return false;
    } finally {
      spec.writing = null;
      showSpecDraft(spec);
    }
  })();
  return spec.writing;
}

function queueSpecDraft(spec) {
  if (!spec) return;
  spec.retries = 0;
  spec.restored = false;
  clearTimeout(spec.timer);
  const session = token;
  spec.timer = setTimeout(() => void writeSpecDraft(spec, session), 250);
  showSpecDraft(spec);
}

function setSpecEdit(target) {
  const input = byId("spec-note-text");
  const draft = projectDraftState?.spec;
  specEdit = target ? {id: target.id} : null;
  input.value = target ? target.content : draft?.note ?? "";
  if (draft) draft.edit = target ? {id: target.id, content: input.value, dirty: !!target.dirty} : null;
  LoomisI18n.setMessage(byId("spec-add"), target ? "Сохранить изменения" : "Добавить");
  openSpecNote(Boolean(target || draft?.note));
}

byId("spec-note-open").onclick = () => openSpecNote(true);
byId("spec-note-text").oninput = ({target}) => {
  const draft = projectDraftState?.spec;
  if (!draft) return;
  if (specEdit) draft.edit = {id: specEdit.id, content: target.value, dirty: true};
  else draft.note = target.value;
  queueSpecDraft(draft);
  renderProjectControls();
};

async function mutateSpecItem(target, method, body) {
  const current = selection;
  const path = `projects/${project.id}/spec-items/${target.id}`;
  const draft = projectDraftState.spec;
  const submittedEdit = draft.edit;
  draft.pending = true;
  byId("spec-text").readOnly = true;
  renderProjectControls();
  try {
    const session = token;
    if (method === "PATCH") {
      if (!await writeSpecDraft(draft, session)) return;
      if (submittedEdit?.dirty) body.draft_version = draft.version;
    }
    if (!sameSession(session)) return;
    const updated = await api(path, body, session, method);
    const clearEdit = draft.edit === submittedEdit && submittedEdit?.id === target.id;
    if (clearEdit) {
      draft.edit = null;
      draft.restored = false;
      await writeSpecDraft(draft, session);
    }
    if (current !== selection) {
      if (draft === projectDraftState?.spec) {
        if (clearEdit) setSpecEdit(null);
        await loadSpecItems(project.id, selection);
      }
      return;
    }
    const item = target.item ?? [...byId("spec-items").children, ...byId("spec-notes-list").children]
      .find((entry) => entry.dataset.specId === String(target.id));
    if (updated) {
      const replacement = createSpecItem(updated);
      if (item) {
        if (replacement.firstElementChild.matches("details")) replacement.firstElementChild.open = item.firstElementChild.open;
        item.replaceWith(replacement);
      }
    } else {
      item?.remove();
      renderSpecEmpty();
    }
    if (clearEdit) setSpecEdit(null);
  } catch (error) {
    notify(error.message);
  } finally {
    draft.pending = false;
    if (draft === projectDraftState?.spec) renderProjectControls();
  }
}

byId("spec-cancel-edit").onclick = () => {
  if (!specEdit && projectDraftState) projectDraftState.spec.note = "";
  setSpecEdit(null);
  queueSpecDraft(projectDraftState?.spec);
  openSpecNote(false);
  renderProjectControls();
  byId("spec-note-open").focus();
};
async function loadSpecItems(projectId, current, animateNew = false) {
  specLoading = true;
  renderProjectControls();
  try {
    const [items] = await Promise.all([
      api("projects/" + projectId + "/spec-items"),
      restoreSpecDraft(projectDraftState.spec, projectId, token),
    ]);
    if (current !== selection) return;
    const list = byId("spec-items");
    const notes = byId("spec-notes-list");
    const visibleIds = new Set([...list.children, ...notes.children].map((item) => item.dataset.specId));
    const expanded = new Set([...notes.children].filter(row => row.firstElementChild.open).map(row => row.dataset.specId));
    list.replaceChildren();
    notes.replaceChildren();
    items.forEach((item) => appendSpecItem(item, animateNew && !visibleIds.has(String(item.id))));
    for (const note of notes.children) note.firstElementChild.open = expanded.has(note.dataset.specId);
    renderSpecEmpty();
  } finally {
    if (current === selection) {
      specLoading = false;
      renderProjectControls();
    }
  }
}

function mediaForm(file, channel, caption = "", targets = []) {
  const data = new FormData();
  data.append("file", file);
  data.append("channel", channel);
  data.append("caption", caption);
  for (const id of targets) data.append("target_agent_ids", id);
  return data;
}

byId("spec-text").oninput = ({target}) => {
  const draft = projectDraftState?.spec;
  if (draft) {
    draft.revision = Symbol();
    draft.text = target.value;
    queueSpecDraft(draft);
  }
  renderProjectControls();
};

function bindSpecResize(specText, specResizeHandle) {
  let specResize;
  specResizeHandle.onpointerdown = (event) => {
    if (event.button !== 0 || specResize) return;
    specResize = {id: event.pointerId, y: event.clientY, height: specText.offsetHeight};
    specResizeHandle.setPointerCapture(event.pointerId);
  };
  specResizeHandle.onpointermove = (event) => {
    if (event.pointerId !== specResize?.id) return;
    const height = specResize.height + (event.clientY - specResize.y) / interfaceScale;
    specText.style.height = Math.max(0, height) + "px";
  };
  specResizeHandle.onlostpointercapture = () => { specResize = undefined; };
  specResizeHandle.onkeydown = (event) => {
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
    event.preventDefault();
    specText.style.height = Math.max(0, specText.offsetHeight + (event.key === "ArrowUp" ? -16 : 16)) + "px";
  };
}
bindSpecResize(byId("spec-text"), byId("spec-resize-handle"));
byId("spec-form").onsubmit = async (event) => {
  event.preventDefault();
  if (byId("spec-note-composer").hidden) return;
  const input = byId("spec-note-text");
  const message = input.value.trim();
  const draft = projectDraftState?.spec;
  const submittedNote = draft?.note;
  if (project?.status !== "draft" || specIsBusy() || actionBusy || !message) return;
  if (specEdit) {
    if (!draft.edit?.dirty) {
      setSpecEdit(null);
      renderProjectControls();
      return;
    }
    await mutateSpecItem(specEdit, "PATCH", {text: message});
    return;
  }
  const current = selection;
  draft.pending = true;
  renderProjectControls();
  try {
    const session = token;
    const id = project.id;
    if (!await writeSpecDraft(draft, session) || !sameSession(session)) return;
    const item = await api("projects/" + id + "/spec-items", {text: message, draft_version: draft.version}, session);
    if (draft.note === submittedNote) {
      draft.note = "";
      draft.restored = false;
      await writeSpecDraft(draft, session);
      if (draft === projectDraftState?.spec && !specEdit) {
        input.value = "";
        openSpecNote(false);
        byId("spec-note-open").focus({preventScroll: true});
      }
    }
    if (current !== selection) {
      if (draft === projectDraftState?.spec) await loadSpecItems(project.id, selection);
      return;
    }
    appendSpecItem(item);
  } catch (error) {
    if (current === selection) notify(error.message);
  } finally {
    draft.pending = false;
    if (draft === projectDraftState?.spec) renderProjectControls();
  }
};

const specPicker = byId("spec-file");
const specFileExtensions = new Set(specPicker.accept.split(","));
const specImageExtensions = new Set([".png", ".jpg", ".jpeg", ".webp"]);

async function reconcileSpecImports(draft, session) {
  // A dropped PUT or POST reply is ambiguous. Read the queue and committed materials
  // without replacing local text, uploading anything again, or starting a plan.
  try {
    const row = await api("projects/" + draft.projectId + "/spec-draft", undefined, session, "GET",
      AbortSignal.timeout(6000));
    if (!sameSession(session) || !Array.isArray(row?.pending_files)) return;
    draft.pendingFiles = row.pending_files;
    if (draft === projectDraftState?.spec && project?.status === "draft") {
      renderPendingSpecFiles(draft);
      await loadSpecItems(draft.projectId, selection, true);
    }
  } catch {
    if (draft === projectDraftState?.spec && sameSession(session)) {
      notify(uiCopy("Не удалось проверить импорт. Проверьте материалы перед запуском.",
                    "Import status unavailable. Check your materials before planning."));
    }
  }
}

function renderPendingSpecFiles(draft) {
  const list = byId("spec-pending-files");
  list.hidden = !draft?.pendingFiles?.length;
  list.replaceChildren();
  if (list.hidden) return;
  list.append(element("small", "hint", uiCopy(
    "Завершите импорт или удалите файлы из очереди, чтобы составить план.",
    "Resume or remove the pending files before creating a plan.")));
  for (const item of draft.pendingFiles) {
    const row = element("div", "spec-buttons");
    const label = element("span", "attachment-name", item.name);
    label.dataset.userContent = "";
    row.append(label);
    for (const [method, title] of [["POST", uiCopy("Продолжить", "Resume")], ["DELETE", uiCopy("Удалить", "Remove")]]) {
      const button = element("button", "button secondary", title);
      button.type = "button";
      button.onclick = async () => {
        if (draft !== projectDraftState?.spec || specIsBusy() || actionBusy) return;
        const session = token;
        const current = selection;
        draft.pending = true;
        renderProjectControls();
        try {
          await api("projects/" + draft.projectId + "/spec-draft/files/" + item.id, undefined, session, method);
          draft.pendingFiles = draft.pendingFiles.filter(f => f !== item);
          if (current === selection && method === "POST") await loadSpecItems(draft.projectId, current, true);
        } catch (error) {
          if (sameSession(session)) await reconcileSpecImports(draft, session);
          if (current === selection) notify(error.message);
        } finally {
          draft.pending = false;
          if (draft === projectDraftState?.spec) {
            renderPendingSpecFiles(draft);
            renderProjectControls();
          }
        }
      };
      row.append(button);
    }
    list.append(row);
  }
}

async function uploadSpecFiles(files) {
  if (project?.status !== "draft" || specIsBusy() || actionBusy || specEdit || !files.length) return;
  const current = selection;
  const draft = projectDraftState.spec;
  const session = token;
  const path = "projects/" + project.id;
  let refreshItems = false;
  draft.pending = true;
  renderProjectControls();
  try {
    for (const file of files) {
      if (!sameSession(session)) return;
      const extension = file.name.match(/\.[^.]+$/)?.[0].toLowerCase();
      if (!specFileExtensions.has(extension)) {
        notify("Этот формат файла не поддерживается.");
        continue;
      }
      const useQueue = draft.pendingFiles && file.size <= 5 * 1024 * 1024 && draft.pendingFiles.length < 8;
      try {
        if (useQueue) {
          const body = new FormData();
          body.append("file", file);
          const route = path + "/spec-draft/files/" + chatRequestId();
          const staged = await api(route, body, session, "PUT");
          draft.pendingFiles.push(staged);
          if (!sameSession(session)) return;
          await api(route, undefined, session, "POST");
          draft.pendingFiles = draft.pendingFiles.filter(f => f !== staged);
          refreshItems = true;
        } else if (specImageExtensions.has(extension)) {
          await api(path + "/media", mediaForm(file, "spec"));
          refreshItems = true;
        } else {
          const body = new FormData();
          body.append("file", file);
          const item = await api(path + "/spec-items", body);
          if (current === selection) {
            appendSpecItem(item, true);
            byId("spec-empty").classList.add("hidden");
          } else {
            refreshItems = true;
          }
        }
      } catch (error) {
        if (sameSession(session) && useQueue) await reconcileSpecImports(draft, session);
        if (sameSession(session)) notify(file.name + "\n" + error.message);
      }
    }
    if (draft === projectDraftState?.spec) renderPendingSpecFiles(draft);
    if (refreshItems && draft === projectDraftState?.spec) await loadSpecItems(project.id, selection, true);
  } catch (error) {
    if (sameSession(session)) notify(error.message);
  } finally {
    draft.pending = false;
    if (draft === projectDraftState?.spec) renderProjectControls();
  }
}

byId("spec-attach").onclick = () => {
  if (byId("spec-attach").disabled || !project) return;
  specFilePicking = {selection};
  renderProjectControls();
  try {
    specPicker.click();
  } catch (error) {
    specFilePicking = null;
    renderProjectControls();
    notify(error.message);
  }
};
specPicker.addEventListener("cancel", () => {
  if (!specFilePicking) return;
  specFilePicking = null;
  renderProjectControls();
});
specPicker.onchange = () => {
  const files = Array.from(specPicker.files);
  const target = specFilePicking;
  specFilePicking = null;
  specPicker.value = "";
  renderProjectControls();
  if (!target || target.selection === selection) return uploadSpecFiles(files);
};

const specPanel = byId("spec-panel");
specPanel.addEventListener("dragover", (event) => {
  if (!event.dataTransfer?.types.includes("Files")) return;
  event.preventDefault();
  specPanel.classList.add("spec-drop-active");
});
specPanel.addEventListener("dragleave", (event) => {
  if (!specPanel.contains(event.relatedTarget)) specPanel.classList.remove("spec-drop-active");
});
specPanel.addEventListener("drop", (event) => {
  event.preventDefault();
  specPanel.classList.remove("spec-drop-active");
  return uploadSpecFiles(Array.from(event.dataTransfer.files));
});

function removeCommandApproval(id) {
  const approvals = byId("command-approvals");
  const panel = [...approvals.children].find((card) => card.dataset.approvalId === id);
  if (!panel) return;
  const focused = panel.contains(document.activeElement);
  const next = panel.nextElementSibling ?? panel.previousElementSibling;
  panel.remove();
  if (panel.classList.contains("build-approval")) renderProjectControls();
  if (focused) {
    const fallback = document.querySelector("#project-list [aria-current=true]") ?? byId("new-project-button");
    (next?.querySelector('.spec-buttons button:not([aria-disabled="true"])') ?? fallback)?.focus();
  }
}

function showCommandApproval({id, command, kind, agent_id, agent_name, expires_at}, projectId, closeApproval) {
  if ([...byId("command-approvals").children].some((panel) => panel.dataset.approvalId === id)) return;
  const panel = element("section", "command-approval glass-panel stack");
  const sql = kind === "sql_review";
  const build = kind === "dotnet_build";
  if (build) {
    panel.classList.add("build-approval");
    panel.setAttribute("role", "region");
    panel.setAttribute("aria-labelledby", "approval-" + id);
  }
  const heading = element("h3", "", ({
    failover: "Подтвердите передачу задачи", step: "Подтвердите шаг",
    dotnet_build: uiCopy("Проверить сборку .NET?", "Check the .NET build?"),
    sql_review: uiCopy("Проверьте SQL", "Check the SQL scripts")
  })[kind]
    || "Подтвердите команду");
  const body = element("div", "approval-content");
  const details = element("div", "approval-metadata");
  const agent = element("p", "approval-details");
  const name = element("span", "", agent_name || String(agent_id ?? ""));
  name.dataset.userContent = "";
  agent.append(agent_name || agent_id != null ? "Агент: " : "Агент не указан", name);
  const deadline = element("p", "approval-details");
  if (expires_at && Number.isFinite(Date.parse(expires_at))) {
    const time = element("time", "", new Date(expires_at).toLocaleString(LoomisI18n.language, {
      dateStyle: "short", timeStyle: "medium"
    }));
    time.dateTime = expires_at;
    time.dataset.userContent = "";
    deadline.append("Срок ответа: ", time);
  } else {
    deadline.textContent = build
      ? uiCopy("Ожидаем вашего решения. Без таймера.", "Waiting for your decision. No time limit.")
      : "Без срока ответа";
  }
  if ((sql || build) && LoomisI18n.language === "en") {
    const hint = sql ? "Use a separate test database. This check does not run SQL. Confirm only after a successful check."
      : "Build a copy of the project? MSBuild can run code and download packages. Only allow trusted projects.";
    command = [hint, ...command.split("\n").slice(1)].join("\n");
  }
  const text = element("p", "approval-command", command);
  text.dataset.userContent = "";
  body.id = "approval-content-" + id;
  heading.id = "approval-" + id;
  body.setAttribute("role", "region");
  body.setAttribute("aria-labelledby", heading.id);
  body.append(text);
  if (!sql && !build) details.append(agent);
  details.append(deadline);
  const disclosure = element("button", "button secondary approval-disclosure", "Показать полный текст");
  disclosure.type = "button";
  disclosure.setAttribute("aria-controls", body.id);
  disclosure.setAttribute("aria-expanded", "false");
  disclosure.onclick = () => {
    const expanded = body.classList.toggle("expanded");
    disclosure.setAttribute("aria-expanded", String(expanded));
    disclosure.textContent = expanded ? "Свернуть текст" : "Показать полный текст";
    if (expanded) {
      body.tabIndex = 0;
    } else {
      body.removeAttribute("tabindex");
      body.scrollTop = 0;
    }
  };
  const buttons = element("div", "spec-buttons");
  panel.dataset.approvalId = id;
  const yes = sql ? uiCopy("SQL проверен", "SQL verified") : "Разрешить";
  const no = sql || build ? uiCopy("Позже", "Later") : "Отклонить";
  for (const [approved, label] of [[true, yes], [false, no]]) {
    const button = element("button", build && approved ? "button primary" : "button secondary", label);
    button.type = "button";
    button.onclick = async () => {
      if (button.getAttribute("aria-disabled") === "true") return;
      for (const option of buttons.children) option.setAttribute("aria-disabled", "true");
      try {
        await api("projects/" + projectId + "/approvals/" + id, {approved});
        closeApproval(id);
      } catch (error) {
        if (!panel.isConnected) return;
        notify(error.message);
        if (error.status === 409) closeApproval(id);
        for (const option of buttons.children) option.removeAttribute("aria-disabled");
      }
    };
    buttons.append(button);
  }
  panel.append(heading, details, disclosure, body, buttons);
  const container = byId("command-approvals");
  if (build) {
    container.prepend(panel);
    container.scrollTop = 0;
    renderProjectControls();
  } else container.append(panel);
}

const recoveryBanner = byId("recovery-banner");
const recoveryMessage = byId("recovery-message");
const dismissRecovery = byId("dismiss-recovery");
const closeGuard = byId("desktop-close-guard");
const stayInDesktop = byId("desktop-stay");
const closeDesktop = byId("desktop-close-anyway");

window.showLoomisCloseGuard = () => {
  if (!closeGuard.open) closeGuard.showModal();
};
stayInDesktop.onclick = () => closeGuard.close();
let desktopClosing = false;
window.closeLoomisAfterDrafts = async () => {
  if (desktopClosing) return;
  desktopClosing = true;
  try {
    if (!await prepareDesktopExit()) return;
    await window.pywebview.api.close_window();
  } finally {
    desktopClosing = false;
  }
};
closeDesktop.onclick = window.closeLoomisAfterDrafts;
dismissRecovery.onclick = () => {
  recoveryBanner.hidden = true;
};

function showRecoveryNotice(event) {
  if (typeof event.notice_id !== "string" || !event.notice_id) return;
  const key = "loomis-recovery-notice-" + event.notice_id;
  const seen = desktopPreferences.seenRecoveryNotices || [];
  if (localStorage.getItem(key) || seen.includes(event.notice_id)) return;
  localStorage.setItem(key, "1");
  if (desktopWindowExpected || window.pywebview) {
    saveDesktopPreferences({seenRecoveryNotices: [...seen, event.notice_id]});
  }
  recoveryMessage.textContent = event.content;
  dismissRecovery.hidden = false;
  recoveryBanner.hidden = false;
}

const agentsWithCompletedSteps = new Set();

function receiveHistoryEvent(event, replay = false) {
  const channel = event.channel || event.type;
  if (channel !== "team_chat" && channel !== "terminal") return;
  if (channel === "team_chat" && event.agent_id != null && event.step_title === "Выполнение шага разработки") {
    agentsWithCompletedSteps.add(event.agent_id);
    if (!replay) updateLight(event.agent_id);
  }
  receiveMessage(event, channel === "team_chat" ? "team" : channel, replay);
}

async function requestHistory(projectId, current, key, mode = "initial") {
  if (current !== selection) return;
  const page = historyPage(key);
  if (page.pending) {
    if (mode === "catchup") page.retry = true;
    return;
  }
  const channel = key ? "terminal" : "team";
  const entries = streams[channel].get(key) || [];
  const older = mode === "older";
  const forward = mode === "newer" || (mode === "catchup" && page.loaded);
  const request = {live: new Map()};
  page.requested = true;
  page.pending = request;
  const valid = () => current === selection && historyPages.get(key) === page;
  const active = () => view === channel && (!key || terminalAgent === key);
  let preserve = false;
  let move = 0;
  try {
    const params = new URLSearchParams({compact: "true", channel: key ? "terminal" : "team_chat", limit: "100"});
    if (key) params.set("agent_id", key);
    if (older) {
      params.set("before_id", entries[0].event.id);
      params.set("snapshot_id", page.snapshot);
    }
    if (forward) params.set("after_id", page.cursor);
    if (!key && mode === "catchup") params.set("include_completed", "true");
    do {
      const data = await api(`projects/${projectId}/history?${params}`);
      if (!valid()) return;
      if (page.version != null && page.version !== data.history_version) {
        return loadHistory(projectId, current);
      }
      page.version = data.history_version;
      if (!older && !forward) {
        streams[channel].delete(key);
        if (!key) {
          agentsWithCompletedSteps.clear();
          projectHistoryLoaded = true;
        }
      }
      for (const id of data.completed_agent_ids || []) agentsWithCompletedSteps.add(id);
      params.delete("include_completed");
      if (!forward) page.more = data.has_more;
      if (!older) {
        page.snapshot = data.snapshot_id;
        page.gap = forward && data.has_more;
        page.cursor = page.gap ? data.messages.at(-1).id : data.snapshot_id;
      }
      page.loaded = true;
      preserve ||= forward && entries.length > 0 && data.messages.at(-1)?.id > entries.at(-1).event.id;
      for (const event of data.messages) receiveHistoryEvent(event, true);
      if (older) move = -data.messages.length;
      if (mode === "newer") move = data.messages.length;
      if (preserve) page.follow = false;
      const items = streams[channel].get(key) || [];
      trimHistory(page, items, older);
      // Publish each page immediately. Leave the remaining gap on the server.
      if (!forward || !page.gap || mode === "newer" || items.length > historyLimit - 100) break;
      if (active()) refreshStream(channel, true, 0, preserve);
      params.set("snapshot_id", data.snapshot_id);
      params.set("after_id", page.cursor);
    } while (true);
  } catch (error) {
    if (forward) page.gap = true;
    if (valid()) notify(error.message);
  } finally {
    if (valid()) {
      page.pending = null;
      // Never append the live tail across an unread range.
      if (request.overflow && page.loaded) page.gap = true;
      if (!page.gap) {
        const items = streams[channel].get(key);
        for (const event of request.live.values()) {
          if (page.more && event.id < items?.[0]?.event.id) continue;
          receiveHistoryEvent(event, true);
        }
        trimHistory(page, streams[channel].get(key) || []);
      }
      updateAgentLights();
      if (active()) {
        refreshStream(channel, true, move, preserve);
      } else if (preserve) {
        page.follow = false;
      }
      if (page.retry) {
        page.retry = false;
        void requestHistory(projectId, current, key, "catchup");
      }
    }
  }
}

function loadHistory(projectId, current) {
  if (current !== selection) return;
  historyPages.clear();
  streams.terminal.clear();
  byId("terminal").replaceChildren();
  const team = requestHistory(projectId, current, 0);
  if (view === "terminal" && terminalAgent) return Promise.all([team, requestHistory(projectId, current, terminalAgent)]);
  return team;
}

function catchUpHistory(projectId, current) {
  for (const [key, page] of historyPages) {
    if (page.requested || key === 0) void requestHistory(projectId, current, key, "catchup");
  }
}

function subscribeHistory(projectId, current) {
  // Subscribe before taking the snapshot. A stalled handshake must not block HTTP.
  return new Promise(resolve => {
    let started = false;
    const start = () => {
      if (started) return false;
      started = true;
      clearTimeout(timeout);
      resolve(loadHistory(projectId, current));
      return true;
    };
    const timeout = setTimeout(start, 800);
    void connect(projectId, current, false, start);
  });
}

let recordApprovalClosure;

async function connect(projectId, current, reconnecting = false, startHistory) {
  if (current !== selection || !token) return;
  const session = token;
  const status = byId("project-connection-status");
  const setConnectionStatus = (message) => {
    if (status) status.textContent = message;
  };
  if (!reconnecting) setConnectionStatus("Подключение…");
  const reconnect = () => {
    if (current === selection && sameSession(session)) {
      setConnectionStatus("Переподключение…");
      setTimeout(() => {
        if (sameSession(session)) void connect(projectId, current, true);
      }, 3500);
    }
  };
  try {
    if (refreshInFlight || accessExpiresAt() <= Date.now() + 60_000) {
      await refreshAccessToken();
    }
  } catch {
    reconnect();
    return;
  }
  if (current !== selection || !sameSession(session)) return;
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  try {
    socket = new WebSocket(scheme + "//" + location.host + "/ws/" + projectId, ["loomis", token]);
  } catch {
    startHistory?.();
    reconnect();
    return;
  }
  const connection = socket;
  const active = () => current === selection && connection === socket
    && connection.readyState === WebSocket.OPEN;
  let approvalChanges;
  const closeApproval = (id) => {
    if (current !== selection) return;
    recordApprovalClosure?.(id);
    removeCommandApproval(id);
  };
  recordApprovalClosure = (id) => approvalChanges?.set(id, false);
  async function syncApprovals() {
    const changes = approvalChanges = new Map();
    try {
      const snapshot = await api("projects/" + projectId + "/approvals");
      if (!active()) return;
      const pending = new Map(snapshot.map((approval) => [approval.id, approval]));
      for (const [id, approval] of changes) {
        if (approval) pending.set(id, approval);
        else pending.delete(id);
      }
      for (const card of [...(byId("command-approvals")?.children ?? [])]) {
        if (!pending.has(card.dataset.approvalId)) removeCommandApproval(card.dataset.approvalId);
      }
      for (const approval of pending.values()) showCommandApproval(approval, projectId, closeApproval);
      setConnectionStatus("");
    } catch {
      if (!active()) return;
      setConnectionStatus("Восстановление подтверждений…");
      setTimeout(() => { if (active()) void syncApprovals(); }, 3500);
    } finally {
      approvalChanges = undefined;
    }
  }
  socket.onopen = () => {
    if (!active()) return;
    if (!startHistory?.()) catchUpHistory(projectId, current);
    void recoverTeamComposer();
    void refreshGuidance();
    if (reconnecting) loadAgents(projectId, current).catch((error) => {
      if (active()) notify(error.message);
    });
    void syncApprovals();
  };
  socket.onmessage = ({data}) => {
    if (current !== selection || connection !== socket) return;
    const event = JSON.parse(data);
    if (event.type === "status") {
      const revision = ++statusRevision;
      if (reconnecting && event.snapshot) {
        api("projects/" + projectId).then(({status}) => {
          if (current === selection && connection === socket && statusRevision === revision && status !== project.status) {
            setStatus(status);
          }
        }).catch((error) => {
          if (current === selection && connection === socket && statusRevision === revision) notify(error.message);
        });
      } else {
        setStatus(event.status);
        if (event.status === "deleted") loadProjects().catch((error) => notify(error.message));
      }
    }
    if (["team_chat", "terminal"].includes(event.type)) {
      showRecoveryNotice(event);
      receiveHistoryEvent(event);
    }
    if (event.type === "guidance_changed") void refreshGuidance();
    if (event.type === "history_changed") {
      loadHistory(projectId, current);
      loadGitCommits();
    }
    if (event.type === "git_commit") loadGitCommits();
    if (event.type === "approval_closed") {
      closeApproval(event.id);
    }
    if (event.type === "traffic_state") {
      traffic.set(event.agent_id, event);
      updateAgentLights();
      syncProjectTyping();
    }
    if (event.type === "approval") {
      approvalChanges?.set(event.id, event);
      showCommandApproval(event, projectId, closeApproval);
    }
  };
  socket.onclose = () => {
    if (connection === socket) {
      startHistory?.();
      reconnect();
    }
  };
}

let clearPageTransition;

function playPageTransition(className, duration, ...targets) {
  const restarting = targets.some((target) => target.classList.contains(className));
  clearPageTransition?.();
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  // Commit the removal before reapplying the same animation.
  if (restarting) {
    for (const target of targets) void target.offsetWidth;
  }
  for (const target of targets) target.classList.add(className);
  const cleanup = () => {
    clearTimeout(timer);
    for (const target of targets) target.classList.remove(className);
    clearPageTransition = undefined;
  };
  const timer = setTimeout(cleanup, duration);
  clearPageTransition = cleanup;
}

async function selectProject(item) {
  const switchingProject = project && item && project.id !== item.id && inProjectWorkspace();
  const current = ++selection;
  discardRecording(true);
  closeContextMenu();
  byId("git-commits").replaceChildren();
  if (item) localStorage.setItem(activeProjectKey, item.id);
  else if (token) localStorage.removeItem(activeProjectKey);
  historyPages.clear();
  projectHistoryLoaded = false;
  const draftKey = item && JSON.stringify([activeProjectKey, item.id]);
  projectDraftState = draftKey ? projectDrafts.get(draftKey) : undefined;
  if (draftKey && !projectDraftState) {
    projectDraftState = {projectId: item.id, account: activeProjectKey, team: {attachments: []}, spec: {}};
    projectDrafts.set(draftKey, projectDraftState);
  }
  teamComposer = projectDraftState?.team ?? {attachments: []};
  syncComposerText();
  byId("chat-deferred").open = false;
  byId("live-guidance").open = false;
  renderChatAttachments();
  deletedAgents.clear();
  project = item;
  syncSidebarRail();
  recoveryBanner.hidden = true;
  delete byId("completion-scene").dataset.chat;
  syncCompletionScreen();
  if (item) {
    rememberRecentProject(item.id);
    showHubPage(false, "project");
  } else if (workspaceShelf === "project") {
    showHubPage(false, "projects");
  }
  specLoading = false;
  actionBusy = null;
  specEdit = null;
  byId("spec-text").readOnly = false;
  byId("spec-panel").classList.add("hidden");
  byId("spec-form").reset();
  const draft = projectDraftState?.spec;
  byId("spec-text").value = draft?.text ?? "";
  byId("spec-draft-state").hidden = true;
  renderPendingSpecFiles(draft);
  if (draft) showSpecDraft(draft);
  byId("spec-notes").open = false;
  byId("spec-materials").open = false;
  setSpecEdit(draft?.edit ?? null);
  byId("spec-items").replaceChildren();
  byId("spec-notes-list").replaceChildren();
  renderSpecEmpty();
  byId("command-approvals").replaceChildren();
  byId("project-connection-status").textContent = "";
  recordApprovalClosure = undefined;
  socket?.close();
  socket = undefined;
  Object.values(streams).forEach((stream) => stream.clear());
  for (const channel of Object.keys(streams)) {
    const pane = byId(channel);
    pane.historyPage = undefined;
    pane.replaceChildren();
  }
  traffic.clear();
  agentsWithCompletedSteps.clear();
  lights.clear();
  agentsInProject = [];
  terminalAgent = undefined;
  renderTerminalTabs();
  projectTeamCards = [];
  if (!gameTeamView) renderWorkspaceTeamCards(projectTeamCards);
  renderProjectTitle();
  selectView("team");
  setStatus(item?.status || "—");
  if (switchingProject) {
    playPageTransition("workspace-record-switch", 155, byId("project-page"));
  }
  if (item) renderProjectCollections();
  syncProjectCollectionSelection();
  byId("stats-button").disabled = !item;
  if (!item) return;
  const revision = statusRevision;
  const initialHistory = subscribeHistory(item.id, current);
  await Promise.all([
    loadTeamDraft(teamComposer, item.id, token),
    loadAgents(item.id, current),
    item.status === "draft" && !specLoading ? loadSpecItems(item.id, current).catch(error => {
      if (current === selection) notify(error.message);
    }) : undefined,
    initialHistory,
    api(`projects/${item.id}`).then((latest) => {
      if (selection !== current) return;
      // Only the detail request checks the workspace on disk.
      project.workspace_path = latest.workspace_path;
      project.workspace_missing = latest.workspace_missing;
      renderProjectTitle();
      renderProjectControls();
      if (statusRevision === revision && latest.status !== project.status) {
        setStatus(latest.status);
      }
    }),
  ]);
}

function teamLocked() {
  return project?.team_locked || ["running", "finalizing", "review_pending", "completed"].includes(project?.status);
}

async function loadTeamSlots(projectId, current) {
  const container = byId("team-slots");
  container.replaceChildren();
  const recovery = await api(`projects/${projectId}/team-recovery`);
  if (current !== selection || gameTeamView || byId("workspace-team-modal").inert) return;
  project.team_locked = recovery.locked;
  renderProjectControls();
  container.replaceChildren(...recovery.slots.map((slot) => {
    const form = element("form", "agent-card glass-card");
    const label = element("label", "field");
    const category = slot.category === "image" ? "Генерация изображений" : "Универсальная / Код";
    const title = element("strong", "", LoomisI18n.translate("Слот") + " " + slot.slot + ": " +
      LoomisI18n.translate(category));
    title.dataset.userContent = "";
    label.append(title);
    if (slot.requires_tools) label.append(element("small", "", "Нужна поддержка инструментов"));
    form.append(label);
    if (!slot.models.length) {
      form.append(element("small", "", "В Model Hub нет совместимых моделей."));
      return form;
    }
    const select = element("select");
    select.required = true;
    select.append(new Option(LoomisI18n.translate("Выберите модель"), ""));
    for (const model of slot.models) {
      const option = new Option(model.name, model.id);
      option.dataset.userContent = "";
      select.append(option);
    }
    label.append(select);
    const submit = element("button", "button primary small", "Заполнить слот");
    submit.type = "submit";
    form.append(submit);
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (current !== selection || !select.value) return;
      submit.disabled = select.disabled = true;
      try {
        await api(`projects/${projectId}/agents/from-hub`, {slot: slot.slot, preset_ids: [Number(select.value)]});
        if (current === selection) {
          await loadAgents(projectId, current);
          checkEnvironment(false, true);
        }
      } catch (error) {
        if (current === selection) notify(error.message);
      } finally {
        submit.disabled = select.disabled = false;
      }
    };
    return form;
  }));
}

function makeWorkspaceAgentCard(agent, onContextMenu) {
  const card = element("article", "agent-card glass-card");
  card.tabIndex = 0;
  card.oncontextmenu = onContextMenu;
  const name = element("strong", "", agent.name);
  name.dataset.userContent = "";
  if (agent.agent_role_type === "image_gen") name.append(imageBadge());
  const details = element("small", "", [agent.provider, agent.model].filter(Boolean).join(" · "));
  const description = element("div");
  description.append(name, details);
  if (agent.settings?.tool_check) {
    description.append(element("small", "", LoomisI18n.translate(toolStatus(agent.settings.tool_check))));
  }
  const light = element("span", "traffic-light");
  light.setAttribute("role", "img");
  light.tabIndex = 0;
  const retry = element("button", "icon-button retry-agent");
  retry.innerHTML = icon('<path d="M4 11a8 8 0 1 1 2 6m-2-6V5m0 6h6"/>');
  retry.setAttribute("aria-label", "Перезапустить");
  retry.type = "button";
  retry.hidden = true;
  const signals = element("div", "agent-signals");
  signals.append(light, retry);
  card.append(description, signals);
  return {card, light, retry};
}

function renderWorkspaceTeamCards(cards) {
  byId("agent-grid").replaceChildren(...(cards.length ? cards : ["В проекте пока нет агентов."]));
}

function showWorkspaceTeam(game = null) {
  closeContextMenu();
  gameTeamView?.stop?.();
  gameTeamView = game;
  byId("team-slots").replaceChildren();
  showModal("workspace-team-modal");
  if (game) {
    game.render();
    game.start?.();
  } else {
    const add = byId("add-agent-button");
    add.hidden = !project || teamLocked();
    add.disabled = false;
    renderWorkspaceTeamCards(projectTeamCards);
    if (project) loadTeamSlots(project.id, selection).catch(error => notify(error.message));
  }
}

async function loadAgents(projectId, current) {
  const previousTraffic = new Map(traffic);
  const agents = await api("projects/" + projectId + "/agents");
  if (current !== selection) return;
  for (const [id, event] of previousTraffic) {
    if (traffic.get(id) === event) traffic.delete(id);
  }
  const ids = new Set(agents.map((agent) => agent.id));
  for (const agent of agentsInProject) if (!ids.has(agent.id)) removeAgentHistory(agent);
  agentsInProject = agents;
  lights.clear();
  projectTeamCards = agents.map(agent => {
    const {card, light, retry} = makeWorkspaceAgentCard(agent, event => {
      openContextMenu(event, {
        kind: "agent", item: agent, path: `projects/${projectId}/agents/${agent.id}`, projectId, current,
      });
    });
    retry.onclick = async () => {
      const current = selection;
      retry.dataset.pending = "";
      retry.disabled = true;
      try {
        await api("projects/" + projectId + "/agents/" + agent.id + "/retry", {});
        await loadAgents(projectId, current);
      } catch (error) {
        if (current === selection) notify(error.message);
      } finally {
        delete retry.dataset.pending;
        if (current === selection) updateLight(agent.id);
      }
    };
    lights.set(agent.id, {light, agent, retry});
    return card;
  });
  if (!gameTeamView) {
    renderWorkspaceTeamCards(projectTeamCards);
    if (!byId("workspace-team-modal").inert) await loadTeamSlots(projectId, current);
  }
  if (current !== selection) return;
  updateAgentLights();
  renderTerminalTabs();
  renderProjectControls();
}

function updateAgentLights() {
  const showRetry = canShowRetry();
  for (const id of lights.keys()) updateLight(id, showRetry);
}

function canShowRetry() {
  if (!resumableStatuses.has(project?.status)) return false;
  if (project.failover_mode !== "auto") return true;
  return agentsInProject.every((member) =>
    !member.enabled || (traffic.get(member.id) || member).traffic_state === "error");
}

const agentStatusIcons = `
  <svg class="signal-sleeping" width="24" height="24" viewBox="0 0 24 24" shape-rendering="geometricPrecision" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M12 3C7 3 3 7 3 12s4 9 9 9c4 0 7-2 9-6-4 1-8-1-10-4-1-2-1-5 1-8Z"/>
    <path class="sleep-mark" d="M16 4h5l-5 5h5"/>
  </svg>
  <svg class="signal-working" width="24" height="24" viewBox="0 0 24 24" shape-rendering="geometricPrecision" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="m8 6-6 6 6 6m8-12 6 6-6 6M14 4l-4 16"/>
  </svg>
  <svg class="signal-waiting" width="24" height="24" viewBox="0 0 24 24" shape-rendering="geometricPrecision" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <circle cx="12" cy="12" r="9"/>
    <path class="clock-hands" d="M12 6v6l4 2"/>
  </svg>
  <svg class="signal-completed" width="24" height="24" viewBox="0 0 24 24" shape-rendering="geometricPrecision" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"/>
    <path d="m8 12 3 3 5-5"/>
  </svg>
  <svg class="signal-error" width="24" height="24" viewBox="0 0 24 24" shape-rendering="geometricPrecision" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <circle cx="12" cy="12" r="9"/>
    <path d="M12 7v5m0 4h0"/>
  </svg>`;

function renderAgentStatus(light, status, label, name) {
  if (!light.firstElementChild) light.innerHTML = agentStatusIcons;
  light.dataset.state = status;
  light.title = label;
  light.setAttribute("aria-label", name ? name + " · " + label : label);
}

function updateLight(id, showRetry = canShowRetry()) {
  const card = lights.get(id);
  if (!card) return;
  const {light, agent, retry} = card;
  const state = traffic.get(id) || agent;
  const status = agent.enabled ? state.traffic_state : "error";
  let visualStatus = "sleeping";
  if (agent.enabled && project?.status === "completed") visualStatus = "completed";
  else if (status === "error" || status === "working") visualStatus = status;
  else if (status === "asking" || (agent.agent_role_type !== "image_gen"
    && teamChatWorkingStatuses.has(project?.status) && !agentsWithCompletedSteps.has(id))) visualStatus = "waiting";
  const labels = {sleeping: "Спит", completed: "Проект завершён", working: "Работает",
    waiting: status === "asking" ? "Ждёт ответа в личном чате" : "Ждёт своей очереди",
    error: state.last_error || "Агент недоступен"};
  const canRetry = state.can_retry ?? agent.can_retry;
  retry.hidden = !agent.enabled || status !== "error" || !showRetry;
  retry.disabled = retry.hidden || "pending" in retry.dataset || !canRetry;
  retry.title = canRetry ? "Перезапустить" : "Нет сохранённого контекста для перезапуска";
  const label = labels[visualStatus];
  renderAgentStatus(light, visualStatus, label, agent.name);
}

function syncWorkspaceContent() {
  const collectingSpec = project?.status === "draft" && actionBusy !== "build_spec";
  byId("spec-panel").classList.toggle("hidden", !collectingSpec);
  workCenter.hidden = !project || collectingSpec;
}

function projectAcronym(name) {
  const capitals = name.match(/\p{Lu}/gu) || [];
  const initials = capitals.length >= 2
    ? name.match(/[\p{Lu}\p{Nd}]/gu)
    : (name.match(/[\p{L}\p{Nd}]/gu) || []);
  return initials.slice(0, 3).join("").toUpperCase() || "—";
}

let dashboardUsageRequest = 0;
async function loadDashboardUsage() {
  const session = token;
  const request = ++dashboardUsageRequest;
  try {
    const usage = await api("projects/dashboard-usage");
    if (!sameSession(session) || request !== dashboardUsageRequest) return;
    byId("welcome-tokens").textContent = usage.total_tokens.toLocaleString("ru-RU");
  } catch (error) {
    if (sameSession(session) && request === dashboardUsageRequest) notify(error.message);
  }
}

let projectsSignature = "";
let projectListRequest = 0;
let projectsSnapshot = null;
// Filter only the already-loaded main library. Sidebar recents and network refresh are independent.
function createLibrarySearch(prefix, render) {
  const panel = byId(prefix + "-library-filter");
  const input = byId(prefix + "-library-query");
  const clear = byId(prefix + "-library-clear");
  const feedback = byId(prefix + "-library-no-matches");
  const normalize = value => String(value ?? "").normalize("NFKC").toLowerCase().replace(/ё/g, "е");
  function reset() { input.value = ""; }
  input.addEventListener("input", render);
  clear.onclick = () => {
    input.focus();
    reset();
    render();
  };
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !input.value || event.isComposing) return;
    event.preventDefault();
    event.stopPropagation();
    reset();
    render();
  });
  return {
    reset,
    apply(items, textFor) {
      const terms = normalize(input.value).trim().split(/\s+/u).filter(Boolean);
      const filtered = terms.length ? items.filter(item => {
        const text = normalize(textFor(item));
        return terms.every(term => text.includes(term));
      }) : items;
      // Do not hide an active filter when a background refresh removes the last item.
      panel.hidden = !items.length && !input.value;
      clear.hidden = !input.value;
      const message = terms.length && !filtered.length ? "В загруженном списке ничего не найдено." : "";
      if (feedback.dataset.message !== message) {
        feedback.dataset.message = message;
        LoomisI18n.setMessage(feedback, message);
      }
      return filtered;
    },
    focusFallback() {
      (panel.hidden ? byId(prefix + "-library-create") : input).focus({preventScroll: true});
    },
  };
}

const projectLibrarySearch = createLibrarySearch("project", renderProjectCollections);
const sidebarRecentLimit = 4;
const projectCollectionButtons = () => all("#project-list .project-item, #project-library-list .project-item");

function recentProjectIds() {
  if (!activeProjectKey) return [];
  try {
    const ids = JSON.parse(localStorage.getItem(activeProjectKey + ":recent") || "[]");
    return Array.isArray(ids) ? ids.filter(Number.isInteger).slice(0, sidebarRecentLimit) : [];
  } catch {
    return [];
  }
}

function rememberRecentProject(id) {
  if (!activeProjectKey || recentProjectIds()[0] === id) return false;
  const ids = [id, ...recentProjectIds().filter(value => value !== id)].slice(0, sidebarRecentLimit);
  localStorage.setItem(activeProjectKey + ":recent", JSON.stringify(ids));
  return true;
}

function showStageTag(node, status, compact = false) {
  const label = LoomisI18n.translate(projectCollectionStatus(status));
  const palette = {
    approved: "plan", running: "active", finalizing: "active", completed: "complete", review_pending: "complete",
    planning: "plan", ready_to_plan: "plan", council: "plan", awaiting_approval: "waiting",
    paused: "waiting", blocked: "waiting", interrupted: "waiting", error: "error",
  };
  node.dataset.userContent = "";
  node.className = "lm-state" + (compact ? " compact" : "");
  node.dataset.phase = palette[status] || "draft";
  node.title = label;
  node.setAttribute("aria-label", label);
  node.textContent = compact ? "" : label;
}

function projectCollectionStatus(status) {
  return {
    approved: "План утверждён.", completed: "Завершён", draft: "Черновик", planning: "Планирование", ready_to_plan: "Планирование",
    council: "Обсуждение плана", awaiting_approval: "План на утверждении", paused: "На паузе",
    blocked: "Требует внимания", interrupted: "Прерван", error: "Ошибка", review_pending: "На проверке",
    finalizing: "Завершение", running: "В работе",
  }[status] || "—";
}

function syncProjectCollectionSelection() {
  for (const button of projectCollectionButtons()) {
    button.setAttribute("aria-current", workspaceShelf === "project" && button.dataset.id === String(project?.id));
  }
}

function renderProjectCollections() {
  const snapshot = projectsSnapshot || [];
  const nav = byId("project-list");
  const browserMode = byId("workspace-shelf-switch").hidden;
  const byProjectId = new Map(snapshot.map(item => [item.id, item]));
  const newest = [...snapshot].reverse();
  const recent = [...new Set([...recentProjectIds(), ...newest.map(item => item.id)])]
    .map(id => byProjectId.get(id)).filter(Boolean);
  function card(item, isLibrary) {
    const button = document.createElement("button");
    button.className = isLibrary ? "project-item game-library-card" : "project-item project-button";
    button.dataset.id = item.id;
    button.dataset.userContent = "";
    button.type = "button";
    button.title = item.name;
    button.setAttribute("aria-label", item.name);
    button.toggleAttribute("data-completed", item.status === "completed");
    if (isLibrary) {
      button.innerHTML = '<span class="game-library-empty-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg></span>';
      const copy = element("span");
      const title = element("strong", "", item.name);
      title.dataset.userContent = "";
      const status = element("small", "project-library-state");
      LoomisI18n.setMessage(status, projectCollectionStatus(item.status));
      copy.append(title, status);
      button.append(copy);
    } else {
      const name = element("span", "project-name", item.name);
      name.dataset.userContent = "";
      const initials = element("span", "project-acronym", projectAcronym(item.name));
      initials.setAttribute("aria-hidden", "true");
      const tag = element("span");
      showStageTag(tag, item.status, true);
      button.append(name, initials, tag);
      button.insertAdjacentHTML("beforeend",
        '<svg class="project-completed" viewBox="0 0 16 16" aria-hidden="true"><path d="m3 8 3 3 7-7"/></svg>');
    }
    button.addEventListener("contextmenu", (event) => openProjectContextMenu(event, item));
    button.onclick = () => {
      byId("sidebar").classList.remove("open");
      if (project?.id === item.id) {
        const updated = rememberRecentProject(item.id);
        showHubPage(false, "project");
        if (updated) renderProjectCollections();
        catchUpHistory(item.id, selection);
      } else {
        void selectProject(item).catch(error => notify(error.message));
      }
      if (isLibrary) byId("current-project-name").focus();
    };
    return button;
  }
  function reconcile(container, items, list) {
    const key = JSON.stringify(items.map(item => [item.id, item.name, item.status, item.revision]));
    if (key === container.dataset.contents) return;
    const focused = container.contains(document.activeElement) ? document.activeElement.dataset.id : null;
    container.dataset.contents = key;
    container.replaceChildren(...items.map(item => {
      const button = card(item, list);
      if (!list) return button;
      const row = element("li");
      row.append(button);
      return row;
    }));
    if (focused && !container.closest(".hidden")) {
      const replacement = container.querySelector(`[data-id="${CSS.escape(focused)}"]`);
      if (replacement) replacement.focus({preventScroll: true});
      else if (list) projectLibrarySearch.focusFallback();
    }
  }
  reconcile(nav, browserMode ? snapshot : recent.slice(0, sidebarRecentLimit), false);
  reconcile(byId("project-library-list"), projectLibrarySearch.apply(newest, item => item.name), true);
  byId("sidebar-project-empty").hidden = !projectsSnapshot || Boolean(snapshot.length);
  byId("sidebar-recent-projects").hidden = browserMode || !snapshot.length;
  byId("project-library-empty").hidden = !projectsSnapshot || Boolean(snapshot.length) || !byId("project-library-filter").hidden;
  syncProjectCollectionSelection();
}

async function loadProjects(preferredId = project?.id, preserveSelection = false, refreshOnly = false) {
  const session = token;
  const current = selection;
  const request = ++projectListRequest;
  const feedback = byId("project-library-status");
  if (!projectsSnapshot) LoomisI18n.setMessage(feedback, "Загружаем проекты…");
  let projects;
  try {
    projects = await api("projects");
  } catch (error) {
    if (token && sameSession(session) && request === projectListRequest) {
      LoomisI18n.setMessage(feedback, "Не удалось обновить проекты. Повторим автоматически.");
    }
    throw error;
  }
  if (!token || !sameSession(session) || request !== projectListRequest) return;
  LoomisI18n.setMessage(feedback, "");
  const signature = JSON.stringify([session, projects.map(({id, name, revision, status}) => [id, name, revision, status])]);
  if (refreshOnly && signature === projectsSignature) return;
  projectsSignature = signature;
  byId("welcome-projects").textContent = projects.length;
  byId("welcome-completed").textContent = projects.filter((item) => item.status === "completed").length;
  loadDashboardUsage();
  byId("welcome-dashboard").dataset.projectCount = projects.length;
  closeProjectContextMenu();
  projectsSnapshot = projects;
  renderHomeActions();
  renderProjectCollections();
  const active = preserveSelection && projects.find((item) => item.id === project?.id);
  if (active) {
    const changed = project.revision !== active.revision;
    const rosterChanged = project.agents_revision !== active.agents_revision;
    project.revision = active.revision;
    project.agents_revision = active.agents_revision;
    project.name = active.name;
    project.team_locked = active.team_locked;
    project.git_repo_url = active.git_repo_url;
    project.auto_commit = active.auto_commit;
    renderAutoCommit();
    if (project.status !== active.status) setStatus(active.status);
    if (rosterChanged) loadAgents(active.id, selection).catch((error) => notify(error.message));
    if (changed && active.status === "draft") {
      loadSpecItems(active.id, selection).catch((error) => notify(error.message));
    }
    renderProjectTitle();
    renderProjectControls();
    syncProjectCollectionSelection();
    return;
  }
  if (current === selection && (!refreshOnly || project)) {
    await selectProject(projects.find((item) => item.id === preferredId));
  }
}

function refreshProjectCollections() {
  if (token && document.visibilityState === "visible") {
    loadProjects(project?.id, true, true).catch(() => {});
  }
}
setInterval(refreshProjectCollections, 12000);
window.addEventListener("online", refreshProjectCollections);
document.addEventListener("visibilitychange", refreshProjectCollections);

async function runProjectAction(button, componentPause = null) {
  if (!project || button.disabled) return;
  const current = selection;
  const revision = statusRevision;
  const path = "projects/" + project.id + "/actions";
  const action = button.dataset.action;
  const draft = projectDraftState.spec;
  const buildsSpec = action === "build_spec";
  if (buildsSpec) draft.pending = true;
  const cycle = byId("workspace-cycle-modal");
  const cycleRevision = cycle.contains(button) && !cycle.inert ? modalRevision : null;
  actionBusy = action;
  renderProjectControls();
  try {
    if (action === "rollback" && ["running", "finalizing"].includes(project.status)) {
      const paused = await api(path, {action: "pause"});
      if (current === selection && revision === statusRevision) setStatus(paused.status);
    }
    if (action === "resume" && environmentPreflight?.uncertain) {
      const check = environmentPreflight;
      if (componentPause || !await confirmAction(uiCopy(
          "Исход прошлой операции неизвестен. Повторная отправка может стоить токенов. Продолжить?",
          "The last operation is unconfirmed. Repeating it may incur a charge. Continue?"))
          || current !== selection || revision !== statusRevision || check !== environmentPreflight) return;
    }
    const payload = {action};
    if (action === "resume" && typeof componentPause === "string") payload.component_pause = componentPause;
    const submittedEdit = draft.edit;
    const submittedText = draft.text;
    const submittedRevision = draft.revision;
    const content = (submittedEdit?.content ?? submittedText)?.trim();
    if (action === "build_spec" && content) {
      payload.spec_text = content;
      if (specEdit) payload.spec_item_id = specEdit.id;
    }
    if (action === "build_spec") {
      if (!await writeSpecDraft(draft, token)) return;
      if (current !== selection || submittedRevision !== draft.revision || draft.pendingFiles?.length) return;
      payload.draft_version = draft.version;
      payload.start_planning = true;
    }
    if (action === "approve") {
      const snapshot = await api("projects/" + project.id);
      if (current !== selection) return;
      if (snapshot.status !== "awaiting_approval" || !snapshot.plan_digest) {
        setStatus(snapshot.status);
        notify("План больше не ожидает подтверждения.");
        return;
      }
      if (!await confirmAction(planPreview(snapshot)) || current !== selection) return;
      payload.plan_digest = snapshot.plan_digest;
      payload.agents_revision = snapshot.agents_revision;
    }
    const result = await api(path, payload);
    if (current === selection && cycleRevision === modalRevision &&
        ["approve", "resume"].includes(action) && ["running", "finalizing", "council"].includes(result.status)) {
      showModal();
    }
    if (action === "build_spec") {
      clearTimeout(draft.timer);
      draft.finished = true;
      draft.restored = false;
      draft.saved = null;
    }
    if (action === "build_spec" && content) {
      if (submittedEdit && draft.edit === submittedEdit) {
        draft.edit = null;
        if (draft === projectDraftState?.spec) setSpecEdit(null);
      } else if (!submittedEdit && draft.revision === submittedRevision) {
        draft.text = "";
        if (draft === projectDraftState?.spec && !specEdit) byId("spec-text").value = "";
      }
    }
    if (current === selection && revision === statusRevision) setStatus(result.status);
  } catch (error) {
    if (buildsSpec && error.status === 409 && error.detail?.code === "pending_spec_files"
        && Array.isArray(error.detail.pending_files)) {
      draft.pendingFiles = error.detail.pending_files;
      if (draft === projectDraftState?.spec) {
        renderPendingSpecFiles(draft);
        byId("spec-pending-files").scrollIntoView({block: "nearest"});
        notify(uiCopy("Сначала проверьте незавершённый импорт ТЗ.", "Review the pending imports first."));
      }
    } else if (["approve", "resume"].includes(action) && error.status === 409 && error.detail?.message) {
      if (current !== selection) return;
      setStatus(error.detail.status);
      notify(error.detail.message);
      if (error.detail.plan_digest && error.detail.status === "awaiting_approval") {
        await confirmAction(planPreview(error.detail, error.detail.message), true);
      }
    } else {
      notify(error.message);
    }
    if (current === selection && ["approve", "resume"].includes(action)) checkEnvironment();
  } finally {
    if (buildsSpec) draft.pending = false;
    if (current === selection) actionBusy = null;
    if (current === selection || (buildsSpec && draft === projectDraftState?.spec)) renderProjectControls();
  }
}

const rollbackButton = document.querySelector('[data-action="rollback"]');
all("[data-action]").forEach((button) => button.onclick = () => {
  if (button !== rollbackButton) {
    if (["build_spec", "council"].includes(button.dataset.action)) {
      if (button.disabled) return;
      const current = selection;
      const enabled = agentsInProject.filter((agent) => agent.enabled);
      byId("plan-confirm-team").replaceChildren(...enabled.map((agent) => element("li", "", agent.name)));
      const eligible = enabled.some((agent) => agent.agent_role_type !== "image_gen");
      byId("plan-confirm-empty").hidden = eligible;
      byId("plan-confirm-add").hidden = !project;
      byId("plan-confirm-add").onclick = () => openAgentModal(undefined, false, [], () => {
        if (current === selection && !button.disabled) button.click();
        else showModal();
      });
      const submit = byId("plan-confirm-submit");
      const automatic = project?.autonomy_mode === "autonomous";
      const notice = byId("plan-automatic-check");
      notice.hidden = !automatic;
      notice.textContent = automatic ? automaticCheckNotice() : "";
      submit.textContent = automatic ? uiCopy("Составить план и запустить", "Plan and start")
        : uiCopy("Подтвердить и составить план", "Confirm and create plan");
      submit.disabled = !eligible;
      submit.onclick = () => {
        showModal();
        if (current === selection) runProjectAction(button);
      };
      showModal("plan-confirm-modal");
      return;
    }
    runProjectAction(button);
    return;
  }
  const current = selection;
  byId("rollback-pause-note").classList.toggle("hidden", !["running", "finalizing"].includes(project.status));
  showModal("rollback-modal");
  byId("confirm-rollback").onclick = () => {
    showModal();
    if (current === selection) runProjectAction(button);
  };
});

for (const input of all(".composer-row textarea")) {
  let previousHeight;
  let growth;
  input.addEventListener("beforeinput", () => { previousHeight = input.offsetHeight; });
  input.addEventListener("input", () => {
    const start = previousHeight ?? input.offsetHeight;
    growth?.cancel();
    const height = input.offsetHeight;
    if (start && start !== height && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
      growth = input.animate([{height: start + "px"}, {height: height + "px"}],
        {duration: 200, easing: "cubic-bezier(0.22, 1, 0.36, 1)"});
    }
    previousHeight = undefined;
  });
}

function bindFilePaste(container, attachmentTarget) {
  container.addEventListener("paste", async (event) => {
    if (event.defaultPrevented) return;
    const target = attachmentTarget();
    if (!target) return;
    const clipboard = event.clipboardData;
    const files = Array.from(clipboard?.files || []);
    if (!files.length) {
      for (const item of clipboard?.items || []) {
        if (item.kind !== "file") continue;
        const file = item.getAsFile();
        if (file) files.push(file);
      }
    }
    if (files.length) {
      event.preventDefault();
      target.add(files);
      return;
    }
    const api = window.pywebview?.api;
    if (!api?.get_clipboard_files) return;
    try {
      const entries = await api.get_clipboard_files();
      if (!target.active()) return;
      for (const entry of entries) {
        if (entry.error) notify(entry.name + " — " + entry.error);
        else files.push(new File([Uint8Array.from(atob(entry.data), (byte) => byte.charCodeAt(0))], entry.name));
      }
      if (files.length) target.add(files);
    } catch (error) {
      if (target.active()) notify(error.message || "Не удалось прочитать буфер обмена.");
    }
  });
}

bindFilePaste(document, () => {
  const current = selection;
  const active = () => current === selection && project?.status === "draft"
    && specPanel.getClientRects().length > 0 && !byId("spec-attach").disabled
    && byId("modal-backdrop").inert;
  return active() ? {active, add: uploadSpecFiles} : null;
});

const teamInput = byId("message-input");
for (const id of ["mode-edit", "mode-clarify"]) {
  byId(id).onclick = () => {
    teamComposer.clarifying = id === "mode-clarify";
    syncComposer();
    if (!teamInput.disabled) teamInput.focus();
  };
}
teamInput.addEventListener("input", () => {
  if (composerMode() === "question") {
    teamComposer.questionText = teamInput.value;
    syncComposer();
    return;
  }
  if (composerMode() === "guidance") {
    const guidance = teamComposer.guidance ??= {};
    guidance.text = teamInput.value;
    guidance.feedback = "";
    syncComposer();
    return;
  }
  teamComposer.text = teamInput.value;
  teamComposer.revision = Symbol();
  if (project) queueTeamDraft(teamComposer, project.id, token);
  renderTeamDraftState();
});
teamInput.addEventListener("blur", () => {
  if (project && teamComposer.draftVersion != null
      && teamComposer.draftSaved !== JSON.stringify(teamDraftPayload(teamComposer))) {
    void writeTeamDraft(teamComposer, project.id, token);
  }
});
teamInput.onkeydown = (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!byId("send-button").disabled) byId("message-form").requestSubmit();
  }
};
byId("chat-attach").onclick = () => byId("chat-file").click();
const addFiles = (files) => {
  if (files.length && !byId("chat-attach").disabled) {
    setAttachments([...(teamComposer.attachments || []), ...files.map((file) => ({file}))]);
  }
};
byId("chat-file").onchange = ({target}) => {
  const files = Array.from(target.files);
  target.value = "";
  addFiles(files);
};
bindFilePaste(byId("message-form"), () => {
  const projectSelection = selection;
  const active = () => selection === projectSelection
    && !byId("chat-attach").disabled && teamInput.getClientRects().length > 0 && byId("modal-backdrop").inert;
  return active() ? {active, add: addFiles} : null;
});
byId("chat-record").onclick = () => {
  const state = teamComposer;
  recordMessage(state, teamInput, byId("chat-record"), (file) => {
    state.attachments.push({file});
    cacheNewFiles(state);
    if (state === teamComposer) renderChatAttachments();
  }, syncComposer);
};
byId("message-form").onsubmit = (event) => {
  event.preventDefault();
  if (composerMode() === "guidance") void sendGuidance();
  else void sendMessage();
};

function discardRecording(preserve = false) {
  stopRecording(teamComposer, byId("chat-record"), preserve);
}

const voiceLimitMs = 60_000;

function showVoiceMeter(recording, meter) {
  const timer = meter.querySelector("time");
  const canvas = meter.querySelector("canvas");
  const context = canvas.getContext("2d");
  const {analyser, started} = recording;
  const samples = analyser && new Float32Array(analyser.fftSize);
  const levels = new Float32Array(32);
  let lastSecond = -1;
  let lastSample = -Infinity;

  function draw(now) {
    const seconds = Math.floor(Math.min(now - started, voiceLimitMs) / 1000);
    if (seconds !== lastSecond) {
      lastSecond = seconds;
      timer.dateTime = `PT${seconds}S`;
      timer.textContent = seconds === 60 ? "01:00 / 01:00" : `00:${String(seconds).padStart(2, "0")} / 01:00`;
    }
    if (context && now - lastSample >= 50) {
      lastSample = now;
      let level = 0;
      if (analyser) {
        analyser.getFloatTimeDomainData(samples);
        const power = samples.reduce((sum, sample) => sum + sample * sample, 0);
        level = Math.min(1, Math.sqrt(power / samples.length) * 4);
      }
      levels.copyWithin(0, 1);
      levels[levels.length - 1] = level;
      const scale = window.devicePixelRatio;
      const width = Math.round(canvas.clientWidth * scale);
      const height = Math.round(canvas.clientHeight * scale);
      if (canvas.width !== width) canvas.width = width;
      if (canvas.height !== height) canvas.height = height;
      context.clearRect(0, 0, width, height);
      context.fillStyle = getComputedStyle(meter).color;
      const count = Math.min(levels.length, Math.floor(width / (4 * scale)));
      for (let index = 0; index < count; index++) {
        const bar = Math.max(2 * scale, levels[levels.length - count + index] * height);
        const step = width / count;
        context.fillRect(Math.round(index * step), Math.round((height - bar) / 2),
          Math.round(Math.min(3 * scale, step / 2)), Math.round(bar));
      }
    }
    recording.frame = requestAnimationFrame(draw);
  }
  draw(started);
}

function stopRecording(state, button, preserve = false) {
  state.microphonePending = undefined;
  if (!state.recording) return;
  const {recorder, audio, frame, timeout} = state.recording;
  if (preserve) {
    state.recording.preserve = true;
    state.finishingRecording = state.recording;
  }
  state.recording = undefined;
  clearTimeout(timeout);
  cancelAnimationFrame(frame);
  if (recorder.state !== "inactive") recorder.stop();
  recorder.stream.getTracks().forEach((track) => track.stop());
  if (audio) audio.close().catch(() => {});
  button.setAttribute("aria-pressed", "false");
  button.title = "Записать голосовое сообщение";
}

async function recordMessage(state, input, button, addFile, syncControls) {
  if (state.recording) {
    if (state.recording.recorder.state !== "inactive") state.recording.recorder.stop();
    return;
  }
  if (state.finishingRecording || state.microphonePending) return;
  const session = token;
  const request = Symbol();
  state.microphonePending = request;
  syncControls();
  let stream;
  try {
    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
      throw new Error("Запись с микрофона недоступна в этом окне.");
    }
    const formats = [["audio/webm;codecs=opus", "webm"], ["audio/ogg;codecs=opus", "ogg"], ["audio/mp4", "m4a"]];
    const format = formats.find(([mime]) => MediaRecorder.isTypeSupported(mime));
    if (!format) throw new Error("Браузер не поддерживает форматы аудиозаписи Loomis.");
    stream = await navigator.mediaDevices.getUserMedia({audio: true});
    if (state.microphonePending !== request || input.disabled) return;
    const [mimeType, extension] = format;
    const recorder = new MediaRecorder(stream, {mimeType});
    const parts = [];
    let reachedLimit = false;
    let bytes = 0;
    recorder.ondataavailable = ({data}) => {
      if (data.size) parts.push(data);
      bytes += data.size;
      if (bytes >= 4 * 1024 * 1024 && recorder.state === "recording") recorder.stop();
    };
    recorder.onstop = () => {
      if (state.recording === recording) stopRecording(state, button);
      else if (state.finishingRecording !== recording) return;
      if (state.finishingRecording === recording) state.finishingRecording = undefined;
      if (bytes && sameSession(session)) {
        const file = new File(parts, "Голосовое сообщение." + extension, {type: mimeType});
        addFile(file);
      }
      syncControls();
      if (bytes && reachedLimit && !recording.preserve && sameSession(session)) {
        const submit = input.form.querySelector('button[type="submit"]');
        if (!submit.disabled) input.form.requestSubmit(submit);
      }
    };
    recorder.onerror = () => {
      if (state.recording === recording) stopRecording(state, button);
      else if (state.finishingRecording !== recording) return;
      state.finishingRecording = undefined;
      syncControls();
      notify("Не удалось записать голосовое сообщение.");
    };
    recorder.start(1000);
    const started = performance.now();
    const recording = state.recording = {recorder, started};
    recording.timeout = setTimeout(() => {
      if (recorder.state !== "recording") return;
      reachedLimit = true;
      recorder.stop();
    }, voiceLimitMs);
    if (window.AudioContext) {
      try {
        recording.audio = new AudioContext();
        const analyser = recording.audio.createAnalyser();
        analyser.fftSize = 512;
        recording.audio.createMediaStreamSource(stream).connect(analyser);
        recording.analyser = analyser;
        recording.audio.resume().catch(() => {});
      } catch {
        // Recording can continue with the timer if audio analysis is unavailable.
      }
    }
    showVoiceMeter(recording, button.nextElementSibling);
    button.setAttribute("aria-pressed", "true");
    button.title = "Остановить запись";
  } catch (error) {
    if (state.microphonePending === request) notify(error.message);
  } finally {
    if (!state.recording || state.recording.recorder.stream !== stream) stream?.getTracks().forEach((track) => track.stop());
    if (state.microphonePending === request) state.microphonePending = undefined;
    syncControls();
  }
}

const teamChatAnswerWait = 15_000;
const teamChatWaitExpired = Symbol("team-chat-wait-expired");

async function waitForTeamChat(start) {
  let timer;
  let waiting = true;
  try {
    // Limit this foreground wait, not the server's work. The original response
    // will not re-enter the caller after this wait expires.
    const expiry = new Promise((resolve) => {
      timer = setTimeout(() => {
        waiting = false;
        resolve(teamChatWaitExpired);
      }, teamChatAnswerWait);
    });
    return await Promise.race([start(() => waiting), expiry]);
  } finally {
    waiting = false;
    clearTimeout(timer);
  }
}

const teamDeliveryMessages = {
  preparing: "Сохраняем номер запроса перед отправкой.",
  late: "Сервер пока не ответил. Проверьте отправку, прежде чем повторять запрос.",
  lateDraft: "Подтверждение сохранения задержалось. Loomis не начал эту отправку.",
  lateDefer: "Сервер пока не подтвердил, что запрос отложен. Проверьте его статус.",
  pending: "Сервер принял сообщение. Проверить результат можно позже.",
  unconfirmed: "Отправка не подтверждена. Сначала проверьте статус сообщения.",
  uncertain: "Итог запроса не подтверждён. Проверьте ход работы в истории; запрос не будет отправлен заново.",
  not_found: "Сервер пока не нашёл сообщение. Можно повторить отправку с тем же идентификатором.",
};

function renderTeamReceipt() {
  const receipt = teamComposer.receipt;
  const panel = byId("chat-delivery");
  panel.hidden = !receipt;
  const button = byId("chat-delivery-check");
  const checkingSkip = receipt?.skipRequested && ["unconfirmed", "not_found"].includes(receipt.status);
  const retryUpload = receipt?.status === "not_found" && !checkingSkip;
  button.disabled = Boolean(teamComposer.busy)
    || (retryUpload && !receipt.clarification && teamChatWorkingStatuses.has(project?.status));
  const needsFile = retryUpload && receipt.attachment && !receipt.file;
  LoomisI18n.setMessage(button, checkingSkip ? "Проверить отказ"
    : needsFile ? "Выбрать тот же файл" : retryUpload ? "Повторить отправку" : "Проверить отправку");
  const restored = retryUpload && receipt.restoredFile;
  const deliveryStatus = receipt?.status === "unconfirmed"
    ? (receipt.deferAwaiting ? "lateDefer" : receipt.preparationTimedOut ? "lateDraft" : receipt.timedOut ? "late" : "unconfirmed")
    : receipt?.status;
  LoomisI18n.setMessage(byId("chat-delivery-status"), checkingSkip
    ? "Отказ пока не подтверждён. Loomis не отправит этот файл повторно."
    : needsFile ? "Сервер не нашёл сообщение. Выберите исходный файл, чтобы повторить отправку с тем же номером."
    : restored ? "Файл восстановлен на этом ПК. Можно повторить отправку с тем же номером."
    : teamDeliveryMessages[deliveryStatus] || "");
  const skip = byId("chat-delivery-skip");
  skip.hidden = !(receipt?.status === "not_found" && receipt.attachment);
  skip.disabled = Boolean(teamComposer.busy) || teamComposer.draftFailure === "conflict";
  LoomisI18n.setMessage(skip, checkingSkip ? "Повторить отказ" : "Не отправлять этот файл");
  const defer = byId("chat-delivery-defer");
  defer.hidden = !["pending", "uncertain"].includes(receipt?.status);
  defer.disabled = Boolean(teamComposer.busy) || teamComposer.draftFailure === "conflict";
  const filename = byId("chat-delivery-filename");
  filename.textContent = receipt?.attachment?.name || "";
  filename.hidden = !filename.textContent;
}

function chatRequestId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, value => value.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

const guidanceStates = {
  queued: "Сохранено, ожидает следующего запроса",
  delivered: "Передано в запрос",
  not_delivered: "Не передано: запуск завершён или изменился",
};

function renderGuidance() {
  const panel = byId("live-guidance");
  const state = teamComposer.guidance;
  const items = state?.snapshot?.items ?? [];
  const restore = composerMode() === "edit" && Boolean(state?.text);
  panel.hidden = !project || teamComposer.clarifying || !(items.length || restore);
  byId("restore-guidance").hidden = !restore;
  const feedback = byId("guidance-feedback");
  feedback.hidden = Boolean(teamComposer.clarifying || !state?.feedback);
  LoomisI18n.setMessage(feedback, state?.feedback || "");
  byId("guidance-history").replaceChildren(...items.map((item) => {
    const row = document.createElement("li");
    const content = document.createElement("span");
    content.textContent = item.text;
    const label = document.createElement("small");
    LoomisI18n.setMessage(label, guidanceStates[item.state]);
    row.append(label, content);
    return row;
  }));
}

async function refreshGuidance() {
  if (!project || !token || project.status === "deleted") return;
  const state = teamComposer.guidance ??= {};
  const sequence = state.sequence = (state.sequence ?? 0) + 1;
  const session = token;
  const current = selection;
  try {
    const snapshot = await api(`projects/${project.id}/guidance`, undefined, session);
    if (!sameSession(session) || current !== selection || sequence !== state.sequence) return;
    state.snapshot = snapshot;
    if (snapshot.items.some((item) => item.request_id === state.request?.request_id)) {
      state.request = undefined;
      state.text = "";
      state.feedback = "";
    }
    syncComposer();
  } catch {
    // Guidance retrieval is independent of normal chat, and reconnect refreshes it.
  }
}

byId("restore-guidance").onclick = () => {
  const state = teamComposer.guidance;
  if (!state?.text || teamInput.disabled || composerMode() !== "edit") return;
  const next = [teamInput.value, state.text].filter(Boolean).join("\n");
  if (next.length > teamInput.maxLength) return notify(uiCopy("Слишком длинный текст.", "Text is too long."));
  state.text = "";
  teamInput.value = next;
  teamInput.dispatchEvent(new Event("input"));
  syncComposer();
  teamInput.focus();
};

async function sendGuidance() {
  const state = teamComposer.guidance;
  if (!project || !state || byId("send-button").disabled || composerMode() !== "guidance") return;
  const current = selection;
  const session = token;
  const request = state.request ??= {
    request_id: chatRequestId(), scope: state.snapshot.scope, text: state.text.trim(),
  };
  state.sending = true;
  syncComposer();
  try {
    const result = await api(`projects/${project.id}/guidance`, request, session);
    if (!sameSession(session) || state.request !== request) return;
    state.request = undefined;
    state.text = "";
    state.feedback = guidanceStates[result.state];
  } catch (error) {
    if (!sameSession(session) || state.request !== request) return;
    if ([409, 422].includes(error.status)) {
      state.request = undefined;
      state.feedback = error.message;
    } else {
      state.feedback = teamDeliveryMessages.unconfirmed;
    }
  } finally {
    state.sending = false;
    if (sameSession(session) && current === selection) {
      syncComposer();
      void refreshGuidance();
    }
  }
}

function teamDraftPayload(state) {
  const receipt = state.receipt;
  return {text: state.text ?? "", delivery: receipt ? {
    request_id: receipt.id, question: receipt.question,
    clear_on_complete: !receipt.clarification && state.revision === receipt.revision && !receipt.keepText,
    ...(receipt.clarification ? {clarification: true} : {}),
    ...(receipt.attachment ? {attachment: receipt.attachment} : {}),
    ...(receipt.skipRequested ? {skip_requested: true} : {}),
  } : null};
}

function renderTeamDraftState() {
  const node = byId("chat-draft-state");
  const problem = teamComposer.draftFailure;
  const text = problem === "conflict" ? "Черновик изменён в другом окне. Скопируйте свой текст, прежде чем обновить проект."
    : problem === "attachment" ? "Файл не сохранён, запрос модели не отправлен."
    : problem === "connection" ? "Не удалось сохранить черновик. Текст пока остаётся в этом окне."
    : teamComposer.text ? (teamComposer.draftSaved === JSON.stringify(teamDraftPayload(teamComposer))
      ? "Черновик сохранён." : "Сохраняем черновик…") : "";
  node.hidden = !text || (composerMode() !== "edit" && !problem);
  LoomisI18n.setMessage(node, text);
}

async function loadTeamDraft(state, projectId, session) {
  if (!session || state.draftVersion != null) return;
  if (state.draftLoading) return state.draftLoading;
  state.draftLoading = (async () => {
    try {
      const loaded = await api(`projects/${projectId}/chat/draft`, undefined, session);
      if (!sameSession(session)) return;
      const localEdit = state.revision !== undefined || Boolean(state.text);
      state.localAttachmentOutbox = desktopWindowExpected && loaded.local_attachment_outbox === true;
      if (state.localAttachmentOutbox && Array.isArray(loaded.composer_files)) {
        state.fileProject = projectId;
        await restoreComposerFiles(state, loaded.composer_files, session);
        if (!sameSession(session)) return;
      }
      state.draftVersion = loaded.version;
      state.hasDeferred = loaded.has_deferred === true;
      state.draftFailure = null;
      state.draftSaved = JSON.stringify({text: loaded.text, delivery: loaded.delivery});
      if (!localEdit) {
        state.text = loaded.text;
        if (state === teamComposer) syncComposerText();
      }
      if (loaded.delivery && !state.receipt) {
        if (loaded.delivery.clarification) {
          state.clarifying = true;
          state.questionText ??= loaded.delivery.question;
        }
        state.receipt = {
          id: loaded.delivery.request_id, question: loaded.delivery.question, status: "unconfirmed",
          attachment: loaded.delivery.attachment,
          clarification: loaded.delivery.clarification === true,
          skipRequested: loaded.delivery.skip_requested === true,
          revision: !localEdit && loaded.delivery.clear_on_complete ? state.revision : Symbol(),
        };
      }
      if (localEdit) queueTeamDraft(state, projectId, session);
      if (state === teamComposer) void readTeamReceipt(true);
    } catch {
      if (sameSession(session)) state.draftFailure = "connection";
    } finally {
      state.draftLoading = null;
      if (state === teamComposer) syncComposer();
    }
  })();
  return state.draftLoading;
}

function writeTeamDraft(state, projectId, session, sendReceipt = null, stillWaiting = () => true) {
  clearTimeout(state.draftTimer);
  const work = (state.draftWriting ?? Promise.resolve()).catch(() => {}).then(async () => {
    if (!sameSession(session) || !stillWaiting()) return false;
    await loadTeamDraft(state, projectId, session);
    if (!sameSession(session) || !stillWaiting() || state.draftVersion == null || state.draftFailure === "conflict") return false;
    const payload = teamDraftPayload(state);
    const key = JSON.stringify(payload);
    if (sendReceipt && state.receipt !== sendReceipt) return false;
    const stage = state.localAttachmentOutbox && sendReceipt?.attachment && !sendReceipt.fileStaged;
    if (key === state.draftSaved && !stage) return true;
    try {
      let body = {version: state.draftVersion, ...payload};
      if (stage) {
        const multipart = new FormData();
        multipart.append("draft", JSON.stringify(body));
        multipart.append("file", sendReceipt.file);
        body = multipart;
      }
      const path = `projects/${projectId}/chat/draft` + (stage ? "/attachment" : "");
      const stored = await api(path, body, session, "PUT", undefined, stillWaiting);
      if (!sameSession(session)) return false;
      state.draftVersion = stored.version;
      state.draftSaved = key;
      if (stage) sendReceipt.fileStaged = true;
      state.draftFailure = null;
      return true;
    } catch (error) {
      if (sameSession(session)) {
        state.draftFailure = error.status === 409 ? "conflict" : stage ? "attachment" : "connection";
        if (stage && error.status === 422) notify(error.message);
      }
      return false;
    } finally {
      if (state === teamComposer) syncComposer();
    }
  });
  state.draftWriting = work;
  return work;
}

function dirtyTeamDraft(team) {
  return team.draftVersion != null && team.draftSaved !== JSON.stringify(teamDraftPayload(team));
}

async function prepareDesktopExit() {
  const session = token;
  const drafts = () => [...projectDrafts.values()].filter(d => d.account === activeProjectKey);
  // Save the original project, including drafts awaiting the debounce timer in other tabs.
  // Never submit a chat message, stage a new attachment or start a model call on exit.
  const saved = await waitForTeamChat(async waiting => {
    const results = await Promise.all([
      window.flushLoomisGameDrafts?.(),
      ...[...hubChatDrafts.values()].filter(chat => sameSession(chat.token) && chat.localDraft && chat.dirty)
        .map(writeHubDraft),
      ...drafts().flatMap(d => d.team.attachments.map(item => item.caching)),
      ...drafts().filter(d => !d.spec.finished && (dirtySpec(d.spec) || d.spec.writing))
        .map(({spec}) => writeSpecDraft(spec, session)),
      ...drafts().filter(d => dirtyTeamDraft(d.team) || d.team.draftWriting)
        .map(({team, projectId}) => writeTeamDraft(team, projectId, session, null, waiting)),
    ]);
    return results.every(result => result !== false);
  }).catch(() => false);
  if (!sameSession(session)) return false;
  const failed = saved !== true || drafts().some(d => dirtyTeamDraft(d.team));
  const unsaved = drafts().some(({spec, team}) => spec.pending || (!spec.finished && dirtySpec(spec)) || team.guidance?.text?.trim() || team.questionText?.trim()
    || team.attachments.some(entry => !entry.cached && (entry !== team.receipt?.entry || !team.receipt.fileStaged)));
  const pendingChat = [...hubChatDrafts.values()].some(chat => sameSession(chat.token)
    && (chat.recording || chat.finishingRecording || (chat.dirty && (chat.text || chat.files.length))));
  if (!failed && !unsaved && !pendingChat && !drafts().some(d => d.team.recording || d.team.finishingRecording)) return true;
  closeGuard.close();
  const message = failed ? uiCopy(
    "Не все черновики удалось сохранить. Закрыть Loomis и потерять несохранённые изменения?",
    "Some drafts could not be saved. Close Loomis and lose unsaved changes?")
    : uiCopy("В проектах остались несохранённые тексты или вложения. Закрыть Loomis без них?",
             "Some project text or attachments are unsaved. Close Loomis without them?");
  return await confirmAction(message) && sameSession(session);
}

function queueTeamDraft(state, projectId, session) {
  clearTimeout(state.draftTimer);
  state.draftTimer = setTimeout(() => { void writeTeamDraft(state, projectId, session); }, 275);
}

async function recoverTeamComposer() {
  if (!project || !token) return;
  const state = teamComposer;
  const projectId = project.id;
  const session = token;
  await loadTeamDraft(state, projectId, session);
  if (state !== teamComposer || !sameSession(session)) return;
  if (state.draftFailure === "connection" && state.draftVersion != null) {
    void writeTeamDraft(state, projectId, session);
  }
  void readTeamReceipt(true);
}

function completeTeamReceipt(state, receipt, projectId, session) {
  state.receipt = null;
  if (receipt.entry) {
    state.attachments = state.attachments.filter((item) => item !== receipt.entry);
    if (state === teamComposer) renderChatAttachments();
  }
  if (receipt.clarification) {
    if (!receipt.keepText && state.questionText?.trim() === receipt.question) state.questionText = "";
    if (state === teamComposer) syncComposerText();
  } else if (state.revision === receipt.revision && !receipt.keepText) {
    state.text = "";
    if (state === teamComposer) syncComposerText();
  }
  void writeTeamDraft(state, projectId, session);
}

async function submitTeamReceipt(state, receipt, projectId, current, session) {
  if (receipt.skipRequested) return;
  const revision = statusRevision;
  receipt.status = "preparing";
  receipt.sending = true;
  receipt.timedOut = false;
  receipt.preparationTimedOut = false;
  receipt.deferAwaiting = false;
  state.busy = true;
  syncComposer();
  try {
    // Fix the draft and the outgoing ID in storage before the model can be invoked.
    const saved = await waitForTeamChat(waiting => writeTeamDraft(state, projectId, session, receipt, waiting));
    if (!sameSession(session) || state.receipt !== receipt) return;
    if (saved !== true) {
      // A late save can still update the version in the serialized draft queue,
      // but it cannot continue this expired action into a model dispatch.
      receipt.status = "unconfirmed";
      receipt.preparationTimedOut = saved === teamChatWaitExpired;
      return;
    }
    receipt.status = "unconfirmed";
    if (state === teamComposer) syncComposer();
    const path = "projects/" + projectId;
    let body;
    if (receipt.attachment) {
      body = mediaForm(receipt.file, "team_chat", receipt.question);
      body.append("request_id", receipt.id);
    } else {
      body = {question: receipt.question, request_id: receipt.id};
    }
    const result = await waitForTeamChat(mayRetryAuth => api(
      path + (receipt.clarification ? "/chat/clarify" : receipt.attachment ? "/media" : "/chat"), body, session, "POST", undefined, mayRetryAuth,
    ));
    if (!sameSession(session) || state.receipt !== receipt) return;
    if (result === teamChatWaitExpired) {
      receipt.timedOut = true;
      return;
    }
    if (receipt.attachment && !result?.receipt_state) throw new Error(teamDeliveryMessages.unconfirmed);
    if (result.receipt_state === "pending" || result.receipt_state === "uncertain") {
      receipt.status = result.receipt_state;
      return;
    }
    if (receipt.clarification && result.responses?.some(item => item.status !== "success")) receipt.keepText = true;
    completeTeamReceipt(state, receipt, projectId, session);
    if (result.status && current === selection && revision === statusRevision) setStatus(result.status);
    return true;
  } catch (error) {
    if (!sameSession(session) || state.receipt !== receipt) return;
    // These are pre-execution authentication or request-validation rejections.
    // Every other failure leaves the receipt in place; never send a new ID on retry.
    if ([401, 403, 422].includes(error.status)) {
      state.receipt = null;
      void writeTeamDraft(state, projectId, session);
    }
    notify(error.message);
  } finally {
    receipt.sending = false;
    state.busy = false;
    if (state === teamComposer) {
      syncComposer();
      if (receipt.checkAfterSend && state.receipt === receipt && sameSession(session)) {
        void readTeamReceipt(true);
      }
    }
  }
}

async function restoreStagedTeamAttachment(state, receipt, projectId, session) {
  if (!state.localAttachmentOutbox || !receipt.attachment || receipt.file || receipt.skipRequested) return;
  try {
    const restored = await waitForTeamChat(async mayRetryAuth => {
      const response = await apiFetch(`projects/${projectId}/chat/draft/attachment/${receipt.id}`, {}, session, mayRetryAuth);
      if (!response.ok || !sameSession(session) || !mayRetryAuth()) return null;
      const file = new File([await response.blob()], receipt.attachment.name);
      const descriptor = await chatAttachmentDescriptor(file);
      return {file, descriptor};
    });
    if (!restored || restored === teamChatWaitExpired) return;
    const {file, descriptor} = restored;
    if (!sameSession(session) || state.receipt !== receipt
        || Object.keys(descriptor).some(key => receipt.attachment[key] !== descriptor[key])) return;
    receipt.file = file;
    receipt.fileStaged = true;
    receipt.restoredFile = true;
  } catch {
    // Older, expired, or inaccessible drafts can still be recovered by reselecting the original.
  }
}

async function readTeamReceipt(quiet = false) {
  const state = teamComposer;
  const receipt = state.receipt;
  if (!project || !receipt) return;
  const missingLocalFile = receipt.status === "not_found" && state.localAttachmentOutbox
    && receipt.attachment && !receipt.file;
  if (quiet && !missingLocalFile && !receipt.skipRequested
      && !["preparing", "unconfirmed", "pending"].includes(receipt.status)) return;
  if (state.busy) {
    if (quiet && receipt.sending) receipt.checkAfterSend = true;
    return;
  }
  receipt.checkAfterSend = false;
  const current = selection;
  const session = token;
  const projectId = project.id;
  state.busy = true;
  syncComposer();
  try {
    const result = await waitForTeamChat(mayRetryAuth => api(
      "projects/" + projectId + "/chat/receipts/" + receipt.id, undefined, session, "GET", undefined, mayRetryAuth,
    ));
    if (!sameSession(session) || state.receipt !== receipt) return;
    if (result === teamChatWaitExpired) {
      if (!quiet && current === selection) notify("Сервер пока не ответил на проверку отправки.");
      return;
    }
    if (result.deferred) {
      await reconcileDeferredReceipt(state, receipt, projectId, session);
    } else if (result.receipt_state === "completed") {
      if (result.skipped || (receipt.clarification && result.responses?.some(item => item.status !== "success"))) receipt.keepText = true;
      completeTeamReceipt(state, receipt, projectId, session);
      if (current === selection) catchUpHistory(projectId, current);
    } else if (["pending", "uncertain", "not_found"].includes(result.receipt_state)) {
      receipt.status = result.receipt_state;
      receipt.deferAwaiting = false;
      if (receipt.status === "not_found") await restoreStagedTeamAttachment(state, receipt, projectId, session);
    }
  } catch (error) {
    if (!quiet && sameSession(session)) notify(error.message);
  } finally {
    state.busy = false;
    if (state === teamComposer) syncComposer();
  }
}

const deferredChatStates = {
  pending: "Запрос получен. Итог и расход по нему пока не подтверждены.",
  uncertain: "Итог и расход по запросу неизвестны. Loomis не отправил его повторно.",
  completed: "Отправка обработана. Ход работы можно посмотреть в истории проекта.",
};

function renderDeferredChat() {
  const panel = byId("chat-deferred");
  const state = teamComposer;
  const items = state.deferredItems || [];
  panel.hidden = !project || !state.hasDeferred;
  byId("chat-deferred-refresh").disabled = Boolean(state.deferredLoading);
  byId("chat-deferred-older").hidden = !state.deferredCursor;
  byId("chat-deferred-older").disabled = Boolean(state.deferredLoading);
  const message = byId("chat-deferred-message");
  message.hidden = !state.deferredError;
  LoomisI18n.setMessage(message, state.deferredError || "");
  byId("chat-deferred-list").replaceChildren(...items.map((item) => {
    const row = element("li");
    const content = element("p", "chat-deferred-prompt");
    content.dataset.userContent = "";
    content.textContent = item.question || item.filename || "";
    const status = element("small");
    LoomisI18n.setMessage(status, deferredChatStates[item.state] || deferredChatStates.uncertain);
    if (item.question && item.filename) {
      const file = element("p", "hint");
      file.dataset.userContent = "";
      file.textContent = item.filename;
      row.append(content, file, status);
    } else row.append(content, status);
    return row;
  }));
}

async function refreshDeferredChat(older = false) {
  const state = teamComposer;
  if (!project || !state.hasDeferred || state.deferredLoading) return;
  const session = token;
  const projectId = project.id;
  const cursor = older ? state.deferredCursor : null;
  if (older && !cursor) return;
  state.deferredLoading = true;
  state.deferredError = "";
  renderDeferredChat();
  try {
    const result = await waitForTeamChat(mayRetryAuth => api(
      `projects/${projectId}/chat/deferred` + (cursor ? "?before_id=" + cursor : ""),
      undefined, session, "GET", undefined, mayRetryAuth,
    ));
    if (!sameSession(session)) return;
    if (result === teamChatWaitExpired) {
      state.deferredError = "Не удалось обновить статусы. Запросы не отправлены заново.";
      return;
    }
    state.deferredItems = cursor ? [...(state.deferredItems || []), ...result.items] : result.items;
    state.deferredCursor = result.next_before_id;
  } catch {
    if (sameSession(session)) state.deferredError = "Не удалось обновить статусы. Запросы не отправлены заново.";
  } finally {
    state.deferredLoading = false;
    if (state === teamComposer) renderDeferredChat();
  }
}

function applyDeferredDraft(state, receipt, draft, projectId, session) {
  if (!sameSession(session) || state.receipt !== receipt) return false;
  const previous = receipt.deferAttempt?.version ?? state.draftVersion;
  if (draft.delivery !== null || draft.version !== previous + 1) {
    // Another window has already sent or edited something else. Do not copy its draft over the local one.
    state.draftFailure = "conflict";
    return false;
  }
  state.hasDeferred = true;
  state.receipt = null;
  state.draftVersion = draft.version;
  state.draftSaved = JSON.stringify({text: draft.text, delivery: null});
  state.draftFailure = null;
  if (receipt.entry) state.attachments = state.attachments.filter((item) => item !== receipt.entry);
  if (!receipt.deferAttempt || state.revision === receipt.deferAttempt.revision) {
    state.text = draft.text;
    if (state === teamComposer) syncComposerText();
  } else {
    // A reply may be lost and the user may have started a newer draft before checking again.
    void writeTeamDraft(state, projectId, session);
  }
  if (state === teamComposer) {
    renderChatAttachments();
    renderDeferredChat();
    byId("chat-deferred").open = true;
    void refreshDeferredChat();
  }
  return true;
}

async function reconcileDeferredReceipt(state, receipt, projectId, session) {
  if (!sameSession(session) || state.receipt !== receipt) return;
  receipt.status = "unconfirmed";
  receipt.deferAwaiting = true;
  const draft = await waitForTeamChat(mayRetryAuth => api(
    `projects/${projectId}/chat/draft`, undefined, session, "GET", undefined, mayRetryAuth,
  ));
  if (draft !== teamChatWaitExpired) applyDeferredDraft(state, receipt, draft, projectId, session);
}

byId("chat-deferred").addEventListener("toggle", (event) => {
  if (event.currentTarget.open) void refreshDeferredChat();
});
byId("chat-deferred-refresh").onclick = () => { void refreshDeferredChat(); };
byId("chat-deferred-older").onclick = () => { void refreshDeferredChat(true); };

byId("chat-delivery-defer").onclick = async () => {
  const state = teamComposer;
  const receipt = state.receipt;
  if (!project || state.busy || !["pending", "uncertain"].includes(receipt?.status)) return;
  const projectId = project.id;
  const session = token;
  state.busy = true;
  syncComposer();
  try {
    const saved = await waitForTeamChat(waiting => writeTeamDraft(state, projectId, session, null, waiting));
    if (!sameSession(session) || state.receipt !== receipt) return;
    if (saved !== true) {
      if (saved === teamChatWaitExpired && state === teamComposer) {
        notify("Сохранение черновика не подтвердилось. Loomis не начал перенос запроса.");
      }
      return;
    }
    receipt.deferAttempt = {version: state.draftVersion, revision: state.revision};
    const result = await waitForTeamChat(mayRetryAuth => api(`projects/${projectId}/chat/receipts/${receipt.id}/defer`, {
      version: receipt.deferAttempt.version,
    }, session, "POST", undefined, mayRetryAuth));
    if (!sameSession(session) || state.receipt !== receipt) return;
    if (result === teamChatWaitExpired) {
      receipt.status = "unconfirmed";
      receipt.deferAwaiting = true;
      return;
    }
    if (result.deferred) applyDeferredDraft(state, receipt, result.draft, projectId, session);
  } catch (error) {
    if (!sameSession(session) || state.receipt !== receipt) return;
    // The local change could have succeeded even if its acknowledgement was lost.
    receipt.status = "unconfirmed";
    receipt.deferAwaiting = true;
    if (state === teamComposer) notify(error.message);
  } finally {
    state.busy = false;
    if (state === teamComposer) {
      syncComposer();
      if (state.receipt === receipt && receipt.status === "unconfirmed") void readTeamReceipt(true);
    }
  }
};

byId("chat-delivery-check").onclick = () => {
  const state = teamComposer;
  const receipt = state.receipt;
  if (!project || !receipt || state.busy) return;
  if (receipt.status === "not_found" && !receipt.skipRequested) {
    if (receipt.clarification || !teamChatWorkingStatuses.has(project.status)) {
      if (receipt.attachment && !receipt.file) byId("chat-delivery-file").click();
      else void submitTeamReceipt(state, receipt, project.id, selection, token);
    }
  } else {
    void readTeamReceipt();
  }
};

byId("chat-delivery-skip").onclick = async () => {
  const state = teamComposer;
  const receipt = state.receipt;
  if (!project || state.busy || receipt?.status !== "not_found" || !receipt.attachment
      || state.draftFailure === "conflict") return;
  const session = token;
  const projectId = project.id;
  receipt.skipRequested = true;
  state.busy = true;
  syncComposer();
  try {
    // Restore the user's decision after reload even if the skip acknowledgement
    // or the original upload arrives late. An unconfirmed draft never starts skip.
    const saved = await waitForTeamChat(waiting => writeTeamDraft(state, projectId, session, null, waiting));
    if (!sameSession(session) || state.receipt !== receipt || saved !== true) return;
    receipt.status = "unconfirmed";
    const result = await waitForTeamChat(mayRetryAuth => api(
      `projects/${projectId}/chat/receipts/${receipt.id}/skip`, {}, session, "POST", undefined, mayRetryAuth,
    ));
    if (!sameSession(session) || state.receipt !== receipt) return;
    if (result !== teamChatWaitExpired && result?.skipped) {
      receipt.keepText = true;
      completeTeamReceipt(state, receipt, projectId, session);
    }
  } catch {
    // An earlier upload may already own the ID. A read-only check, not another
    // mutation, decides whether the file was skipped or was already accepted.
  } finally {
    state.busy = false;
    if (state === teamComposer) {
      syncComposer();
      if (state.receipt === receipt && receipt.status === "unconfirmed") void readTeamReceipt(true);
    }
  }
};

window.addEventListener("online", () => { void recoverTeamComposer(); });

async function chatAttachmentDescriptor(file) {
  if (!crypto.subtle) throw new Error("Для безопасной отправки файлов откройте Loomis по HTTPS или в настольном приложении.");
  if (!file.size || file.size > 5 * 1024 * 1024 || file.name.length > 500) {
    throw new Error("Размер медиафайла должен быть от 1 байта до 5 МБ.");
  }
  const bytes = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  return {
    name: file.name, size: file.size,
    sha256: Array.from(new Uint8Array(bytes), x => x.toString(16).padStart(2, "0")).join(""),
  };
}

byId("chat-delivery-file").onchange = async ({target}) => {
  const file = target.files[0];
  target.value = "";
  const state = teamComposer;
  const receipt = state.receipt;
  if (!file || state.busy || receipt?.status !== "not_found" || !receipt.attachment || receipt.skipRequested) return;
  const current = selection;
  const session = token;
  state.busy = true;
  syncComposer();
  try {
    const descriptor = await chatAttachmentDescriptor(file);
    if (!sameSession(session) || current !== selection || state.receipt !== receipt) return;
    if (Object.keys(descriptor).some(key => receipt.attachment[key] !== descriptor[key])) {
      notify("Файл отличается от исходного. Выберите тот же файл.");
      return;
    }
    receipt.file = file;
  } catch (error) {
    if (sameSession(session) && current === selection) notify(error.message);
  } finally {
    state.busy = false;
    if (state === teamComposer) syncComposer();
  }
};

async function sendMessage() {
  const state = teamComposer;
  const message = byId("message-input").value.trim();
  const {attachments = [], recording} = state;
  if (!project || byId("send-button").disabled || recording || state.receipt) return;
  if (!message && !attachments.length) return;
  const current = selection;
  const session = token;
  const revision = state.revision;
  const projectId = project.id;
  const clarification = composerMode() === "question";
  if (clarification || !attachments.length) {
    const receipt = {id: chatRequestId(), question: message, revision, clarification};
    state.receipt = receipt;
    return submitTeamReceipt(state, receipt, projectId, current, session);
  }

  for (const [index, entry] of attachments.entries()) {
    if (!sameSession(session) || current !== selection || state.revision !== revision
        || teamChatWorkingStatuses.has(project.status) || !state.attachments.includes(entry)) return;
    state.busy = true;
    syncComposer();
    let descriptor;
    try {
      await entry.caching;
      descriptor = await chatAttachmentDescriptor(entry.file);
    } catch (error) {
      if (sameSession(session) && current === selection) notify(error.message);
      return;
    } finally {
      state.busy = false;
      if (state === teamComposer) syncComposer();
    }
    if (!sameSession(session) || current !== selection
        || teamChatWorkingStatuses.has(project.status) || state.receipt) return;
    const receipt = {
      id: entry.cacheId || chatRequestId(), question: message, revision, attachment: descriptor, file: entry.file, entry,
      keepText: index + 1 < attachments.length,
    };
    state.receipt = receipt;
    if (!(await submitTeamReceipt(state, receipt, projectId, current, session))) return;
  }
}

const contextMenu = byId("context-menu");
let contextTarget, contextTrigger, modalTrigger;
let modalRevision = 0;

function openContextMenu(event, target) {
  if (target.kind === "agent" && teamLocked()) return;
  event.preventDefault();
  contextTrigger = event.currentTarget;
  contextTarget = target;
  closeProjectContextMenu();
  const edit = byId("context-edit");
  edit.innerHTML = icon('<path d="m14 5 5 5M4 20l1-5L16 4a2 2 0 0 1 3 0l1 1a2 2 0 0 1 0 3L9 19l-5 1Z"/>');
  edit.append("Редактировать");
  const commitMenu = target.kind === "commit";
  edit.hidden = commitMenu || target.kind === "game-agent";
  byId("context-delete").hidden = commitMenu;
  const rollback = byId("context-rollback-commit");
  const copy = byId("context-copy-commit");
  copy.hidden = !commitMenu;
  rollback.hidden = !commitMenu || target.isHead;
  rollback.disabled = gitRollbackPending || teamChatWorkingStatuses.has(project?.status);
  positionContextMenu(contextMenu, event, contextTrigger);
  contextMenu.inert = false;
  contextMenu.querySelector("button:not([hidden]):enabled").focus({preventScroll: true});
}

function positionContextMenu(menu, event, trigger) {
  const margin = 8;
  const anchor = trigger.getBoundingClientRect();
  const x = event.clientX || (event.clientY ? 0 : anchor.left);
  const y = event.clientY || (event.clientX ? 0 : anchor.bottom);
  menu.style.left = Math.max(margin, Math.min(x / interfaceScale, innerWidth / interfaceScale - menu.offsetWidth - margin)) + "px";
  menu.style.top = Math.max(margin, Math.min(y / interfaceScale, innerHeight / interfaceScale - menu.offsetHeight - margin)) + "px";
}

function closeContextMenu(restoreFocus = false) {
  if (contextMenu.inert) return;
  contextMenu.inert = true;
  if (restoreFocus) contextTrigger?.focus({preventScroll: true});
  contextTarget = contextTrigger = null;
}

document.addEventListener("click", (event) => {
  if (!contextMenu.contains(event.target)) closeContextMenu();
});
window.addEventListener("resize", () => closeContextMenu());
contextMenu.addEventListener("keydown", (event) => {
  if (!["ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
  event.preventDefault();
  const [first, last = first] = contextMenu.querySelectorAll("button:not([hidden]):enabled");
  (event.key === "Home" || (event.key !== "End" && document.activeElement === last) ? first : last).focus();
});

byId("context-edit").onclick = () => {
  const target = contextTarget;
  closeContextMenu(true);
  openAgentModal(target);
};

function openWorkspaceRename({title, name, maxLength, emptyMessage, submit}) {
  LoomisI18n.setMessage(byId("rename-title"), title);
  const input = byId("rename-name");
  input.maxLength = maxLength;
  input.value = name;
  const form = byId("rename-form");
  form.onsubmit = (event) => {
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    if (byId("rename-modal").inert || button.disabled) return;
    const value = input.value.trim();
    if (!value) {
      showCursorToast(emptyMessage, event);
      return;
    }
    void submit(button, value);
  };
  showModal("rename-modal");
}

function renameProject(target) {
  openWorkspaceRename({
    title: "Переименовать проект", name: target.item.name, maxLength: 255,
    emptyMessage: "Введите название проекта.",
    submit: (button, name) => mutateFromModal(button, target, "PATCH", {name}),
  });
}

byId("context-delete").onclick = () => {
  const target = contextTarget;
  closeContextMenu(true);
  confirmContextDeletion(target);
};

const projectDeleteFolderLabel = "Также удалить папку проекта с компьютера (включая все файлы)";
const gameDeleteFolderLabel = "Также удалить папку игры с компьютера (включая все файлы)";

function prepareDeleteConfirmation(title, {repo = "", local = false, path = "", game = false, hint = ""} = {}) {
  const checkbox = byId("delete-github-repo");
  const localCheckbox = byId("delete-local-folder");
  checkbox.checked = false;
  localCheckbox.checked = false;
  localCheckbox.disabled = false;
  byId("delete-local-option").classList.toggle("hidden", !local);
  LoomisI18n.setMessage(byId("delete-local-label"), game ? gameDeleteFolderLabel : projectDeleteFolderLabel);
  byId("delete-local-path").textContent = path;
  byId("delete-github-option").classList.toggle("hidden", !repo);
  byId("delete-github-name").textContent = repo;
  const note = byId("delete-local-hint");
  note.classList.toggle("hidden", !hint);
  LoomisI18n.setMessage(note, hint);
  LoomisI18n.setMessage(byId("delete-title"), title);
  const button = byId("confirm-delete");
  button.disabled = false;
  button.onclick = null;
  showModal("delete-modal");
  return {checkbox, localCheckbox};
}

function openGameDeleteConfirmation({title, path, deleteToken, current, remove}) {
  const canDeleteFiles = Boolean(path && deleteToken);
  const {localCheckbox} = prepareDeleteConfirmation(`Удалить игру «${title}»?`, {
    game: true, local: canDeleteFiles, path: canDeleteFiles ? path : "",
    hint: canDeleteFiles ? "" : "Папку игры не удалось проверить. Можно убрать игру только из списка.",
  });
  const revision = modalRevision;
  byId("confirm-delete").onclick = async ({currentTarget}) => {
    if (!current() || currentTarget.disabled) return;
    const deleteFiles = canDeleteFiles && localCheckbox.checked;
    if (deleteFiles && !deleteToken) {
      notify("Откройте окно удаления заново, чтобы ещё раз проверить папку игры.");
      return;
    }
    const ticket = deleteFiles ? deleteToken : null;
    if (deleteFiles) deleteToken = null;
    currentTarget.disabled = localCheckbox.disabled = true;
    try {
      const completed = await remove(deleteFiles, ticket);
      if (completed && current()) {
        if (revision === modalRevision) showModal();
        notify("Игра удалена.");
      }
    } finally {
      if (revision === modalRevision) currentTarget.disabled = localCheckbox.disabled = false;
    }
  };
}

function confirmContextDeletion(target) {
  const isProject = target.kind === "project";
  const kind = isProject ? "проект" : "агента";
  const repo = isProject && githubUsername && target.item.github_repo_url
    ? new URL(target.item.github_repo_url.trim()).pathname.replace(/^\/|\/+$/g, "").replace(/\.git$/, "")
    : "";
  const {checkbox, localCheckbox} = prepareDeleteConfirmation(`Удалить ${kind} «${target.item.name}»?`, {
    repo, local: isProject, path: isProject ? (target.item.workspace_path || "") : "",
  });
  byId("confirm-delete").onclick = async ({currentTarget}) => {
    if (target.kind === "game-agent") {
      const revision = modalRevision;
      currentTarget.disabled = true;
      try {
        await target.remove();
        if (revision === modalRevision && target.current()) showWorkspaceTeam(target.team);
      } catch (error) {
        if (revision === modalRevision && target.current()) notify(error.message);
      } finally {
        currentTarget.disabled = false;
      }
      return;
    }
    if (!isProject) {
      mutateFromModal(currentTarget, target, "DELETE");
      return;
    }
    const query = new URLSearchParams({
      delete_github_repo: Boolean(repo && checkbox.checked),
      delete_local_folder: localCheckbox.checked,
    });
    mutateFromModal(currentTarget, {...target, path: `${target.path}?${query}`}, "DELETE");
  };
}

function removeAgentHistory({id, name}) {
  deletedAgents.add(id);
  historyPages.delete(id);
  streams.terminal.delete(id);
  const messages = streams.team.get(0) || [];
  streams.team.set(0, messages.filter(({event}) => event.agent_id !== id
    && (event.agent_id != null || (event.sender_name !== name && event.target_name !== "@" + name))));
  byId("terminal").replaceChildren();
  refreshStream(view, true);
}

async function mutateFromModal(button, target, method, body, onError = (error) => notify(error.message)) {
  const revision = modalRevision;
  const session = token;
  button.disabled = true;
  try {
    const result = await api(target.path, body, session, method);
    if (target.kind === "project" && method === "DELETE" && result?.project_deleted === false) {
      if (sameSession(session) && result.warning) notify(result.warning);
      return;
    }
    if (revision === modalRevision && !target.afterSave) showModal();
    if (!sameSession(session)) return;
    if (target.kind === "project" && method === "DELETE") {
      notify(result?.github_repo_deleted ? "Проект и репозиторий GitHub удалены." : "Проект удалён.");
      if (result?.warning) notify(result.warning);
    }
    try {
      if (target.kind === "project") await loadProjects(project?.id, true);
      else if (target.current === selection) {
        if (method === "DELETE") {
          removeAgentHistory(target.item);
          agentsInProject = agentsInProject.filter((agent) => agent.id !== target.item.id);
          renderTerminalTabs();
        }
        await loadAgents(target.projectId, target.current);
        if (revision === modalRevision) target.afterSave?.();
      }
    } catch (error) {
      notify(error.message);
    }
  } catch (error) {
    if (revision === modalRevision) onError(error);
    else notify(error.message);
  } finally {
    button.disabled = false;
  }
}

let projectDraft;
let projectModelMode;
let projectModelSelection = [];
let projectModelGroup;
let projectCreationPending = false;
let hubDraft;

function automaticCheckNotice() {
  return uiCopy("Автономный режим для доверенных проектов. MSBuild может выполнять код и скачивать пакеты. Для C# Loomis соберёт Release, проверит SQL-скрипты во временной LocalDB и завершит проект после успешных проверок.",
    "Autonomous mode for trusted projects. MSBuild can run code and download packages. For C# projects, Loomis will build Release, check SQL in a temporary LocalDB and finish after successful checks.");
}

function planPreview(snapshot, title = uiCopy("Утвердить план и запустить?", "Approve the plan and start development?")) {
  return [title, ...(snapshot.autonomy_mode === "autonomous" ? [automaticCheckNotice()] : []), snapshot.plan_content, "SHA-256 " + snapshot.plan_digest,
    uiCopy("Ревизия команды ", "Team revision ") + snapshot.agents_revision].join("\n\n");
}

function confirmAction(message, readOnly = false) {
  const dialog = byId("action-confirm");
  if (dialog.open) return Promise.resolve(false);
  dialog.querySelector('[value="confirm"]').hidden = readOnly;
  LoomisI18n.setMessage(byId("action-confirm-message"), message);
  dialog.returnValue = "";
  const result = new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), {once: true});
  });
  dialog.showModal();
  return result;
}

function showModal(id, closeReason) {
  if (byId("action-confirm").open) byId("action-confirm").close();
  const backdrop = byId("modal-backdrop");
  if (!id && !byId("tool-path-modal").inert) id = byId("tool-path-modal").dataset.returnTo;
  if (contextTarget && id !== "workspace-" + (contextTarget.kind === "commit" ? "git" : "team") + "-modal") closeContextMenu();
  if (!id && (backdrop.inert || !byId("agent-test-status").classList.contains("hidden"))) return;
  if (!backdrop.inert && id !== "project-modal" && !byId("project-modal").inert) {
    byId("project-model-dialog").close();
    if (closeReason === "dismiss") {
      const fields = byId("project-form").querySelectorAll("input[id], select[id]");
      const values = [...fields].map((field) => [
        field.id, field.type === "checkbox" ? field.checked : field.value,
      ]);
      projectDraft = {
        revision: modalRevision,
        values,
        customPath: customProjectPath,
        modelMode: projectModelSelection.length || projectModelMode === "manual" ? projectModelMode : undefined,
        models: projectModelSelection,
        modelGroup: projectModelGroup,
      };
    } else if (closeReason === "discard") {
      projectDraft = undefined;
    }
  }
  if (!backdrop.inert && id !== "hub-modal" && !byId("hub-modal").inert) {
    hubForm.elements.namedItem("api_key").value = "";
    if (!editingPreset && closeReason === "dismiss") {
      hubDraft = {
        revision: modalRevision,
        values: Object.fromEntries(hubDraftFields.map((name) => [name, hubForm.elements.namedItem(name).value])),
      };
    } else if (!editingPreset && closeReason === "discard") {
      hubDraft = undefined;
    }
  }
  if (id !== "hub-chat-modal" && hubChat) {
    if (hubChatConfirm.open) hubChatConfirm.close();
    stopRecording(hubChat, hubChatRecord, Boolean(token));
    hubChatModal.classList.remove("is-drop-target");
    hubChat.history = [];
    hubChat.hasVisibleMessages = false;
    hubChat = null;
    byId("hub-chat-stream").replaceChildren();
    byId("hub-chat-files").replaceChildren();
    byId("hub-chat-input").value = "";
  }
  if (id !== "settings-modal") {
    resetEmailLink();
    setAccountForm();
  }
  if (id !== "workspace-team-modal") {
    gameTeamView?.stop?.();
    gameTeamView = null;
  }
  modalRevision++;
  clearInterval(integrationsTimer);
  if (id && backdrop.inert) modalTrigger = document.activeElement;
  backdrop.inert = !id;
  backdrop.classList.toggle("hidden", !id);
  all(".modal").forEach((modal) => {
    modal.inert = modal.id !== id;
    modal.classList.toggle("hidden", modal.inert);
  });
  byId("app-screen").inert = Boolean(id);
  if (id) {
    const modal = byId(id);
    const field = [...modal.querySelectorAll("input:enabled, select:enabled")]
      .find((input) => input.getClientRects().length && !input.closest("[inert]"));
    (field || modal.querySelector(".close-modal")).focus();
  } else {
    modalTrigger?.focus();
    modalTrigger = null;
  }
}

byId("add-agent-button").onclick = () => gameTeamView ? gameTeamView.add() : openAgentModal();
const nativeApiHints = {
  anthropic_api: {baseUrl: "https://api.anthropic.com/v1", model: "claude-sonnet-5-5"},
  gemini_api: {baseUrl: "https://generativelanguage.googleapis.com/v1beta", model: "gemini-3.8-flash"},
};
const cliProviders = new Set(["codex", "claude", "opencode", "qwen", "cli"]);
const cliCommands = {
  codex: "codex exec --json --sandbox workspace-write -",
  claude: "claude -p",
  opencode: "opencode run",
  qwen: "qwen",
};
const agentForm = byId("agent-form");
const agentProvider = byId("agent-provider");
const agentRole = byId("agent-role");

function imageBadge() {
  const badge = element("span", "image-agent-badge", "IMG");
  badge.title = "Генератор изображений";
  return badge;
}

function syncRoleProvider(role, provider) {
  const image = role.value === "image_gen";
  for (const option of provider.options) {
    option.disabled = image && cliProviders.has(option.value.toLowerCase());
  }
  if (provider.selectedOptions[0]?.disabled) provider.value = "api";
}
let agentTarget;

const creationModelNotice = "Черновик создан, но модели не подключились. Выберите другие модели или проверьте настройки подключения.";
const creationModelRetryNotice = "Снова не удалось подключить выбранные модели. Выберите другие модели или проверьте настройки подключения.";

function paintCreationModelNotice(message = "") {
  const notice = byId("agent-creation-notice");
  notice.hidden = !message;
  LoomisI18n.setMessage(notice, message);
  if (message) byId("agent-modal").setAttribute("aria-describedby", notice.id);
  else byId("agent-modal").removeAttribute("aria-describedby");
}

function openCreationModelRecovery(target, ids) {
  openAgentModal(target, false, ids, undefined, true);
}

function openAgentModal(target, manual = false, preselected = [], afterSave, creationRecovery = false) {
  if (!target?.game && !project) return;
  agentTarget = {...(target || {kind: "agent", path: "projects/" + project.id + "/agents",
    projectId: project.id, current: selection, afterSave}), creationRecovery};
  paintCreationModelNotice(creationRecovery ? creationModelNotice : "");
  byId("agent-probe-progress").hidden = true;
  byId("agent-probe-report").hidden = true;
  const agent = target?.item;
  const settings = agent?.settings || {};
  agentForm.reset();
  for (const option of agentProvider.options) option.hidden = Boolean(target?.game && cliProviders.has(option.value));
  for (const option of agentRole.options) option.hidden = Boolean(target?.game && option.value === "image_gen");
  setInlineFeedback(byId("agent-error"));
  byId("game-agent-manual-note").hidden = !target?.game;
  agentRole.disabled = agentProvider.disabled = false;
  byId("agent-test-status").classList.add("hidden");
  agentProvider.querySelector("[data-custom]")?.remove();
  const provider = agent?.provider || "api";
  if (!Array.from(agentProvider.options).some((option) => option.value === provider)) {
    const option = new Option(provider, provider);
    option.dataset.custom = "";
    agentProvider.add(option);
  }
  agentProvider.value = provider;
  agentRole.value = agent?.agent_role_type || "conversational";
  byId("agent-name").value = agent?.name || "";
  byId("agent-model").value = agent?.model || "";
  byId("agent-base-url").value = settings.base_url || settings.baseUrl || "";
  byId("agent-api-key").placeholder = settings.has_api_key ? "Ключ сохранён · введите новый для замены" : "";
  byId("agent-title").textContent = agent ? "Настройки агента" : "Подключить ИИ";
  byId("agent-submit").textContent = agent ? "Сохранить" : "Добавить агента";
  renderAgentFields();
  byId("agent-add-tabs").classList.toggle("hidden", Boolean(agent));
  selectAgentAddTab(agent || manual ? "manual" : "hub", preselected, true);
}

function clearAgentErrors() {
  agentForm.querySelectorAll("[aria-invalid]").forEach((field) => field.removeAttribute("aria-invalid"));
  setInlineFeedback(byId("agent-error"));
}

function renderAgentFields() {
  syncRoleProvider(agentRole, agentProvider);
  const isApi = !cliProviders.has(agentProvider.value.toLowerCase());
  byId("agent-api-fields").inert = !isApi;
  byId("agent-base-url").disabled = byId("agent-api-key").disabled = !isApi;
  const hints = nativeApiHints[agentProvider.value];
  byId("agent-base-url").placeholder = hints?.baseUrl || "https://nvidia.com";
  byId("agent-model").placeholder = hints?.model || (isApi ? "" : agentProvider.value);
  clearAgentErrors();
}
agentProvider.onchange = agentRole.onchange = renderAgentFields;
agentForm.addEventListener("input", ({target}) => {
  target.removeAttribute("aria-invalid");
  if (!agentForm.querySelector("[aria-invalid]")) setInlineFeedback(byId("agent-error"));
});
all(".close-modal").forEach((button) => button.onclick = () => showModal(undefined, "discard"));
function bindBackdropDismiss(backdrop, dismiss, isBackdrop = (event) => event.target === backdrop) {
  let press, release;
  document.addEventListener("pointerdown", (event) => {
    press = event.isPrimary && event.button === 0 && isBackdrop(event) ? event.pointerId : undefined;
    release = false;
  }, true);
  document.addEventListener("pointerup", (event) => {
    release = press === event.pointerId && event.button === 0 && isBackdrop(event);
    press = undefined;
  }, true);
  document.addEventListener("pointercancel", () => { press = undefined; release = false; }, true);
  backdrop.addEventListener("click", (event) => {
    const shouldDismiss = release && event.detail > 0 && isBackdrop(event);
    release = false;
    if (shouldDismiss) dismiss();
  });
}

bindBackdropDismiss(byId("modal-backdrop"), () => showModal(undefined, "dismiss"));
for (const dialog of all("dialog")) {
  bindBackdropDismiss(dialog, () => dialog.close(), (event) => {
    if (!dialog.open || event.target !== dialog) return false;
    const bounds = dialog.getBoundingClientRect();
    return event.clientX < bounds.left || event.clientX >= bounds.right ||
      event.clientY < bounds.top || event.clientY >= bounds.bottom;
  });
}
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || document.querySelector("dialog:modal")) return;
  if (!contextMenu.inert) closeContextMenu(true);
  else showModal(undefined, "dismiss");
});
const sidebarToggle = byId("sidebar-toggle");
const sidebarScreen = byId("app-screen");
const sidebarRailKey = "loomis-sidebar-rail";
let sidebarPreference = localStorage.getItem(sidebarRailKey);

function inProjectWorkspace() {
  return Boolean(project && !byId("project-page").classList.contains("hidden"));
}

function syncSidebarRail() {
  const collapsed = sidebarPreference === null ? innerWidth < 1240 : sidebarPreference === "true";
  sidebarScreen.classList.toggle("icon-rail", collapsed);
  const label = collapsed ? "Развернуть" : "Свернуть в значки";
  sidebarToggle.title = LoomisI18n.translate(label);
  sidebarToggle.setAttribute("aria-label", sidebarToggle.title);
  sidebarToggle.setAttribute("aria-expanded", String(!collapsed));
}

syncSidebarRail();
window.addEventListener("resize", syncSidebarRail);
sidebarToggle.onclick = () => {
  const collapsed = !sidebarScreen.classList.contains("icon-rail");
  sidebarPreference = String(collapsed);
  localStorage.setItem(sidebarRailKey, sidebarPreference);
  saveDesktopPreferences({sidebar_collapsed: collapsed});
  syncSidebarRail();
};

for (const id of ["hub-mobile-menu", "mobile-menu", "game-mobile-menu", "game-workspace-mobile-menu", "home-mobile-menu", "projects-mobile-menu"]) {
  byId(id).onclick = () => byId("sidebar").classList.toggle("open");
}

const agentFields = {
  name: ["agent-name", "Имя должно содержать от 2 до 100 символов."],
  model: ["agent-model", "Введите имя модели длиной до 255 символов."],
  base_url: ["agent-base-url", "Введите корректный Base URL с http:// или https://."],
  api_key: ["agent-api-key", "Введите API Key."],
};

function showAgentErrors(fields, message) {
  const inputs = fields.map((field) => byId(agentFields[field][0]));
  inputs.forEach((input) => input.setAttribute("aria-invalid", "true"));
  setInlineFeedback(byId("agent-error"), message || fields.map((field) => agentFields[field][1]).join("\n"));
  inputs[0]?.focus();
}

function validBaseUrl(value) {
  if (!/^https?:\/\/[^/]/.test(value) || /[\s\\\u0000-\u001f]/.test(value)) return false;
  try {
    const url = new URL(value);
    return Boolean(url.hostname) && url.port !== "0";
  } catch {
    return false;
  }
}

agentForm.onsubmit = async (event) => {
  event.preventDefault();
  if (!agentTarget || (agentTarget.game ? !agentTarget.game.current() : agentTarget.current !== selection)
      || byId("agent-submit").disabled) return;
  clearAgentErrors();
  const name = byId("agent-name").value.trim();
  const provider = agentProvider.value;
  const isCli = cliProviders.has(provider.toLowerCase());
  const model = byId("agent-model").value.trim() || (isCli ? provider : "");
  const settings = {};
  const errors = [];
  if ([...name].length < 2 || [...name].length > 100) errors.push("name");
  if (!model || [...model].length > 255) errors.push("model");
  if (isCli) {
    const command = cliCommands[provider.toLowerCase()];
    if (command && (agentTarget.item?.provider !== provider || !agentTarget.item.settings?.command)) {
      settings.command = command;
    }
  } else {
    const keyInput = byId("agent-api-key");
    const entered = keyInput.value.trim();
    const apiKey = entered.replace(/^(?:Bearer(?:\s+|$))+/i, "").trim();
    settings.base_url = byId("agent-base-url").value.trim();
    if (!validBaseUrl(settings.base_url)) errors.push("base_url");
    if (apiKey) keyInput.value = settings.api_key = apiKey;
    else if (entered || !agentTarget.item?.settings?.has_api_key) errors.push("api_key");
  }
  if (errors.length) {
    showAgentErrors(errors);
    return;
  }
  const target = agentTarget;
  const revision = modalRevision;
  const button = byId("agent-submit");
  const status = byId("agent-test-status");
  const candidate = {name, provider, model, settings, agent_role_type: agentRole.value};
  const showError = (error) => {
    const fields = Array.isArray(error.detail)
      ? [...new Set(error.detail.map((item) => item.loc?.at(-1)).filter((field) => Object.hasOwn(agentFields, field)))]
      : [];
    showAgentErrors(fields, error.message);
  };
  const fields = [...agentForm.querySelectorAll("input:enabled")];
  fields.forEach((field) => { field.readOnly = true; });
  byId("agent-hub-tab").disabled = byId("agent-manual-tab").disabled = true;
  agentProvider.disabled = agentRole.disabled = button.disabled = true;
  status.classList.remove("hidden");
  if (target.game) {
    let connected = false;
    byId("agent-group-tab").disabled = true;
    try {
      if (!settings.base_url?.startsWith("https://") || candidate.agent_role_type !== "conversational") {
        throw new Error(LoomisI18n.translate("Играм нужна текстовая модель с HTTPS API."));
      }
      await target.game.manual(candidate);
      byId("agent-api-key").value = "";
      connected = true;
    } catch (error) {
      if (revision === modalRevision && target.game.current()) showError(error);
    } finally {
      status.classList.add("hidden");
      fields.forEach(field => { field.readOnly = false; });
      byId("agent-hub-tab").disabled = byId("agent-group-tab").disabled = byId("agent-manual-tab").disabled = false;
      agentProvider.disabled = agentRole.disabled = button.disabled = false;
    }
    if (connected && revision === modalRevision && target.game.current()) target.afterSave?.();
    return;
  }
  let failure;
  try {
    if (candidate.agent_role_type !== "image_gen") {
      await api("projects/" + target.projectId + "/agents/test", {
        ...candidate, ...(target.item && {agent_id: target.item.id}),
      });
    }
  } catch (error) {
    failure = error;
  } finally {
    status.classList.add("hidden");
    fields.forEach((field) => { field.readOnly = false; });
    byId("agent-hub-tab").disabled = byId("agent-manual-tab").disabled = false;
    agentProvider.disabled = agentRole.disabled = button.disabled = false;
  }
  if (revision !== modalRevision || target.current !== selection) return;
  if (failure) {
    showError(failure);
    return;
  }
  if (candidate.agent_role_type === "image_gen") {
    status.classList.remove("hidden");
    agentRole.disabled = agentProvider.disabled = true;
  }
  try {
    await mutateFromModal(button, target, target.item ? "PATCH" : "POST", candidate, showError);
  } finally {
    if (revision === modalRevision) {
      status.classList.add("hidden");
      agentRole.disabled = agentProvider.disabled = false;
    }
  }
};

function renderTelegramLogs() {
  byId("telegram-logs").checked = telegramLogsEnabled;
  byId("telegram-logs-state").textContent = telegramLogsEnabled ? "Вкл" : "Выкл";
}

function renderProjectTitle() {
  for (const id of ["project-heading", "project-settings-button",
    "stats-button", "workspace-team-button", "workspace-cycle-button", "workspace-git-button", "project-stepper", "project-work-area",
    "workspace-project-back"]) {
    byId(id).classList.toggle("hidden", !project);
  }
  renderGitPush();
  byId("project-settings-button").disabled = !project;
  byId("project-bind-folder").classList.toggle("hidden", !project?.workspace_missing);
  byId("cycle-bind-folder").classList.toggle("hidden", !project?.workspace_missing);
  byId("completion-bind-folder").classList.toggle("hidden", !project?.workspace_missing);
  const projectName = byId("current-project-name");
  projectName.toggleAttribute("data-user-content", Boolean(project));
  projectName.textContent = project?.name || "Выберите проект";
  for (const [id, value] of [["current-project-workspace", project?.workspace_path],
    ["current-project-git", project?.git_repo_url]]) {
    const location = byId(id);
    location.querySelector("span").textContent = value ? ": " + value : "";
    location.title = value || "";
    location.hidden = !value;
  }
}

byId("workspace-project-back").onclick = () => {
  if (!project || byId("app-screen").inert) return;
  const id = String(project.id);
  closeContextMenu();
  byId("sidebar").classList.remove("open");
  showHubPage(false, "projects");
  const card = [...byId("project-library-list").querySelectorAll("button[data-id]")]
    .find(button => button.dataset.id === id);
  (card || byId("project-library-create")).focus({preventScroll: true});
  refreshProjectCollections();
};

function openDashboard() {
  showHubPage(false, "home");
  if (byId("sidebar").classList.contains("open")) {
    byId("sidebar").classList.remove("open");
    byId("home-mobile-menu").focus();
  }
  refreshProjectCollections();
}

byId("brand-home").onclick = openDashboard;

function gitCommitsVisible() {
  return !byId("workspace-git-modal").inert;
}

byId("workspace-team-button").onclick = () => showWorkspaceTeam();
for (const panel of ["cycle", "git"]) {
  byId("workspace-" + panel + "-button").onclick = () => {
    showModal("workspace-" + panel + "-modal");
    if (panel === "git") loadGitCommits();
    if (panel === "cycle" && project) {
      checkEnvironment(false, true);
    }
  };
}
let gitRequest = 0;
let gitPushPending = false;
let gitRollbackPending = false;

function renderGitPush() {
  const push = byId("git-push");
  push.classList.toggle("hidden", project?.auto_push_mode !== "manual_finish");
  push.disabled = gitPushPending || !project?.git_repo_url || project.status !== "completed";
  push.title = !project?.git_repo_url ? "Укажите Git-репозиторий в настройках проекта."
    : push.disabled && !gitPushPending ? "Доступно после завершения проекта." : "";
}

byId("git-push").onclick = async () => {
  if (!project || gitPushPending) return;
  const current = selection;
  gitPushPending = true;
  renderGitPush();
  try {
    await api("projects/" + project.id + "/push", {});
    if (current === selection) notify("Коммиты отправлены.");
  } catch (error) {
    if (current === selection) notify(error.message);
  } finally {
    gitPushPending = false;
    renderGitPush();
  }
};

async function loadGitCommits() {
  if (!project || !gitCommitsVisible()) return;
  const current = selection;
  const path = "projects/" + project.id;
  const request = ++gitRequest;
  const list = byId("git-commits");
  if (!list.childElementCount) list.replaceChildren(element("p", "", "Загрузка коммитов…"));
  try {
    const commits = await api(path + "/commits");
    if (current !== selection || request !== gitRequest || !gitCommitsVisible()) return;
    if (contextTarget?.kind === "commit") closeContextMenu();
    list.replaceChildren(...(commits.length ? commits.map((commit, index) => {
      const row = element("div", "git-commit glass-card");
      const target = {kind: "commit", commit, path, current, isHead: index === 0};
      row.tabIndex = 0;
      row.oncontextmenu = (event) => openContextMenu(event, target);
      row.append(
        element("strong", "", commit.short_hash + " · " + commit.message.split("\n", 1)[0]),
        element("small", "", commit.author + " · " + new Date(commit.created_at).toLocaleString())
      );
      if (!target.isHead) {
        const button = element("button", "button secondary git-rollback", "Откатить");
        button.type = "button";
        button.disabled = gitRollbackPending || teamChatWorkingStatuses.has(project?.status);
        button.onclick = () => rollbackGitCommit(target);
        row.append(button);
      }
      return row;
    }) : [element("p", "", "Коммитов пока нет.")]));
  } catch (error) {
    if (current === selection && request === gitRequest && gitCommitsVisible()) {
      const message = element("p");
      LoomisI18n.setMessage(message, error.message);
      list.replaceChildren(message);
    }
  }
}

byId("context-copy-commit").onclick = async () => {
  const {commit} = contextTarget;
  closeContextMenu(true);
  try {
    await navigator.clipboard.writeText(commit.hash);
    notify("Хэш коммита скопирован.");
  } catch {
    notify("Не удалось скопировать хэш коммита.");
  }
};

byId("context-rollback-commit").onclick = () => {
  const target = contextTarget;
  closeContextMenu(true);
  return rollbackGitCommit(target);
};

async function rollbackGitCommit({commit, path, current, isHead}) {
  if (isHead || current !== selection || gitRollbackPending || teamChatWorkingStatuses.has(project?.status) ||
    !await confirmAction(
      "Локальная ветка вернётся к коммиту " + commit.short_hash +
      ". Последующие локальные коммиты будут удалены. Откатить?"
    )) return;
  if (current !== selection || gitRollbackPending || teamChatWorkingStatuses.has(project?.status)) return;
  gitRollbackPending = true;
  all(".git-rollback").forEach((button) => { button.disabled = true; });
  try {
    const result = await api(path + "/commits/" + commit.hash + "/rollback", {});
    if (current !== selection) return;
    closeContextMenu();
    setStatus(result.status);
    await Promise.all([loadHistory(project.id, current), loadAgents(project.id, current)]);
    if (!result.context_restored) notify("Для этого коммита история восстановлена по дате. План нужно утвердить заново.");
  } catch (error) {
    if (current === selection) notify(error.message);
  } finally {
    gitRollbackPending = false;
    all(".git-rollback").forEach((button) => {
      button.disabled = teamChatWorkingStatuses.has(project?.status);
    });
  }
}

for (const button of all("[data-folder-input]")) {
  button.onclick = async (event) => {
    const field = byId(button.dataset.folderInput);
    const revision = modalRevision;
    button.disabled = true;
    try {
      const path = await window.pywebview?.api?.select_folder?.();
      if (revision === modalRevision && path) {
        field.value = path;
        if (field.id === "project-workspace") customProjectPath = true;
      }
    } catch {
      if (revision === modalRevision) showCursorToast("Введите путь к папке вручную.", event);
    } finally {
      button.disabled = false;
      if (revision === modalRevision) field.focus();
    }
  };
}

const locationForm = byId("project-location-form");
const projectsDirField = byId("default-projects-dir");

function selectSettingsTab(tab) {
  if (tab.id !== "account-tab") {
    resetEmailLink();
    setAccountForm();
  }
  for (const button of all(".settings-tabs .tab")) {
    const selected = button === tab;
    button.classList.toggle("active", selected);
    button.setAttribute("aria-selected", selected);
    button.tabIndex = selected ? 0 : -1;
    byId(button.getAttribute("aria-controls")).hidden = !selected;
  }
  clearInterval(integrationsTimer);
  if (tab.id === "account-tab") {
    refreshIntegrations();
    integrationsTimer = setInterval(() => {
      if (!telegramLinkAttempt) refreshIntegrations();
    }, 3000);
  }
}

const settingsTabs = [...all(".settings-tabs .tab")];
for (const tab of settingsTabs) {
  tab.onclick = () => selectSettingsTab(tab);
  tab.onkeydown = (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const index = settingsTabs.indexOf(tab);
    const offset = event.key === "ArrowLeft" ? -1 : 1;
    const next = event.key === "Home" ? settingsTabs[0]
      : event.key === "End" ? settingsTabs.at(-1)
      : settingsTabs[(index + offset + settingsTabs.length) % settingsTabs.length];
    selectSettingsTab(next);
    next.focus();
  };
}

function applyLanguage(language) {
  LoomisI18n.setLanguage(language);
  if (projectsSnapshot) renderHomeActions();
  if (project) {
    showStageTag(byId("project-stage-tag"), project.status);
    renderPauseDetails(environmentPreflight);
  }
  renderAutoCommit();
  if (project) syncComposer();
  syncProjectTyping();
  if (hubChat) syncHubChat(hubChat);
  localStorage.setItem("loomis-language", LoomisI18n.language);
  for (const card of all("[data-language]")) {
    card.setAttribute("aria-pressed", card.dataset.language === LoomisI18n.language);
  }
}

applyLanguage(localStorage.getItem("loomis-language"));

const pendingLanguageKey = () => activeProjectKey + ":pending-language";
let languageWrite;
let languageSyncTimer;
function scheduleLanguageSync(session) {
  clearTimeout(languageSyncTimer);
  languageSyncTimer = setTimeout(async () => {
    if (!sameSession(session)) return;
    try {
      const user = await api("auth/me", undefined, session);
      if (!user.language_sync_pending) return;
    } catch {
      // Retry when a network error prevents checking the relay profile.
    }
    if (sameSession(session)) scheduleLanguageSync(session);
  }, 15000);
}

async function saveLanguage() {
  const session = token;
  if (!session || languageWrite === session) return;
  const key = pendingLanguageKey();
  languageWrite = session;
  try {
    while (sameSession(session)) {
      const language = localStorage.getItem(key);
      if (!language) return;
      try {
        const user = await api("auth/me", {language}, session, "PATCH");
        if (localStorage.getItem(key) === language) localStorage.removeItem(key);
        if (sameSession(session) && user.language_sync_pending) scheduleLanguageSync(session);
      } catch {
        if (localStorage.getItem(key) === language) {
          if (sameSession(session)) notify("Не удалось сохранить язык.");
          return;
        }
      }
    }
  } finally {
    if (languageWrite === session) languageWrite = undefined;
  }
}

for (const card of all("[data-language]")) {
  card.onclick = () => {
    const language = card.dataset.language;
    if (language !== LoomisI18n.language) {
      applyLanguage(language);
      if (token) localStorage.setItem(pendingLanguageKey(), language);
    }
    void saveLanguage();
  };
}

const interfaceScaleInput = byId("interface-scale");
function setInterfaceScale(value) {
  const scale = Number(value) || 100;
  const percent = Math.min(130, Math.max(85, Math.round(scale / 5) * 5));
  interfaceScale = percent / 100;
  document.documentElement.style.setProperty("--ui-scale", interfaceScale);
  interfaceScaleInput.value = percent;
  const label = percent + "%";
  interfaceScaleInput.setAttribute("aria-valuetext", label);
  byId("interface-scale-value").value = label;
  localStorage.setItem(interfaceScaleKey, percent);
}

setInterfaceScale(localStorage.getItem(interfaceScaleKey));
interfaceScaleInput.oninput = () => setInterfaceScale(interfaceScaleInput.valueAsNumber);
byId("interface-scale-reset").onclick = () => setInterfaceScale(100);

function openSettings(tabId, cardId) {
  projectsDirField.value = defaultProjectsDir;
  renderTelegramLogs();
  showModal("settings-modal");
  const tab = byId(tabId);
  selectSettingsTab(tab);
  byId("settings-modal").scrollTop = 0;
  if (cardId) {
    const card = byId(cardId);
    card.focus({preventScroll: true});
    card.scrollIntoView({block: "nearest"});
  }
}

function setAccountForm(active) {
  accountPanelRevision++;
  if (recovery?.account) closeRecovery();
  for (const field of ["username", "password"]) {
    const form = byId("account-" + field + "-form");
    form.reset();
    form.querySelector(".form-error").textContent = "";
    byId("account-" + field + "-disclosure").inert = field !== active;
    byId("account-edit-" + field).setAttribute("aria-expanded", field === active);
  }
  if (active === "username") byId("account-username").focus();
  if (active === "password") byId(accountHasPassword ? "account-old-password" : "account-password").focus();
}

const accountActions = all(".account-actions button");
for (const field of ["username", "password"]) {
  const button = byId("account-edit-" + field);
  const form = byId("account-" + field + "-form");
  button.onclick = () => setAccountForm(button.getAttribute("aria-expanded") === "false" ? field : undefined);
  form.onsubmit = async (event) => {
    event.preventDefault();
    const save = form.querySelector('[type="submit"]');
    const errorField = form.querySelector(".form-error");
    const session = token;
    const revision = accountPanelRevision;
    save.disabled = true;
    byId("account-forgot").disabled = true;
    for (const action of accountActions) action.disabled = true;
    setInlineFeedback(errorField);
    try {
      const body = {};
      if (field === "username") {
        body.username = validateField("account-username", validatedUsername, byId("account-username").value);
      } else {
        body.password = byId("account-password").value;
        if (accountHasPassword) {
          body.old_password = byId("account-old-password").value;
          if (!body.old_password) throw invalidField("account-old-password", "Введите текущий пароль.");
        }
        validateField("account-password", validate_password_strength, body.password, accountUsername, accountEmail);
      }
      const user = await api("auth/credentials", body, session, "PATCH");
      if (!sameSession(session)) return;
      if (user.access_token) void saveTokenPair(user);
      integrationsRevision++;
      renderAccountName(user);
      if (revision === accountPanelRevision) {
        setAccountForm();
        button.disabled = false;
        button.focus();
      }
      notify(field === "username" ? "Логин изменён." : "Пароль изменён.");
    } catch (error) {
      if (sameSession(session) && revision === accountPanelRevision) showAuthError(form, errorField, error);
    } finally {
      save.disabled = false;
      byId("account-forgot").disabled = false;
      for (const action of accountActions) action.disabled = false;
    }
  };
}

byId("settings-button").onclick = () => openSettings("general-tab");
for (const provider of ["telegram", "github", "email"]) {
  byId(provider + "-alert").onclick = () => openSettings("account-tab", provider + "-card");
}

byId("projects-dir-form").onsubmit = async (event) => {
  event.preventDefault();
  const session = token;
  const button = event.submitter;
  button.disabled = true;
  try {
    const user = await api("auth/me", {default_projects_dir: projectsDirField.value}, session, "PATCH");
    if (!sameSession(session)) return;
    defaultProjectsDir = typeof user.default_projects_dir === "string" ? user.default_projects_dir : "";
    projectsDirField.value = defaultProjectsDir;
    fillDefaultProjectPath();
    notify("Общая папка сохранена");
  } catch (error) {
    if (sameSession(session)) notify(error.message);
  } finally {
    button.disabled = false;
  }
};

byId("project-settings-button").onclick = () => {
  if (!project) return;
  locationForm.reset();
  renderProjectSettings(project);
  showModal("project-settings-modal");
};

byId("settings-delete-project").onclick = () => {
  if (project) confirmContextDeletion({kind: "project", item: project, path: "projects/" + project.id});
};

function renderIntegrations(user) {
  renderAccountName(user);
  const verified = Boolean(user.email_verified && user.email);
  linkedProviderCount = [verified, user.telegram_id, user.github_linked].filter(Boolean).length;
  byId("email-alert").hidden = verified;
  const emailStatus = byId("email-status");
  const address = verified ? user.email : "";
  if (emailStatus.textContent !== address) resetEmailLink();
  emailStatus.hidden = !verified;
  emailStatus.textContent = address;
  byId("email-unlinked").hidden = verified;
  byId("email-connect-label").hidden = verified;
  byId("email-disconnect-label").hidden = !verified;
  byId("email-address-field").hidden = verified;
  byId("email-verify-label").hidden = verified;
  byId("email-unlink-label").hidden = !verified;
  byId("email-link-back").hidden = verified;
  telegramId = user.telegram_id;
  githubUsername = user.github_username;
  for (const [provider, account, avatarUrl] of [
    ["telegram", telegramId && (user.telegram_username || String(telegramId)), user.telegram_avatar_url],
    ["github", user.github_linked && (githubUsername ? "@" + githubUsername : "GitHub"), user.github_avatar_url],
  ]) {
    const linked = Boolean(account);
    byId(provider + "-alert").hidden = linked;
    byId(provider + "-card").classList.toggle("linked", linked);
    const status = byId(provider + "-status");
    const displayName = linked ? account : "Не привязан";
    if (status.textContent !== displayName) status.textContent = displayName;
    renderIntegrationAvatar(provider, account, avatarUrl);
    byId(provider + "-connect").hidden = linked;
    byId(provider + "-disconnect").hidden = !linked;
  }
  if (telegramId) showTelegramCode();
  if (githubUsername) stopGitHubDevice();
  renderGitHubFields();
}

function renderIntegrationAvatar(provider, account, url) {
  const avatar = byId(provider + "-avatar");
  const name = account || "";
  const source = name && url ? url : "";
  avatar.hidden = !name;
  if (avatar.dataset.name === name && avatar.dataset.source === source) return;
  avatar.dataset.name = name;
  avatar.dataset.source = source;
  avatar.textContent = [...name.replace(/^@/, "")].slice(0, 2).join("").toUpperCase();
  if (source) {
    const image = element("img");
    image.alt = "";
    image.referrerPolicy = "no-referrer";
    image.onload = () => {
      if (avatar.dataset.name === name && avatar.dataset.source === source) avatar.replaceChildren(image);
    };
    image.src = source;
  }
}

function renderGitHubFields() {
  const checkbox = byId("project-new-repo");
  checkbox.disabled = !githubUsername;
  if (checkbox.disabled) checkbox.checked = false;
  byId("project-visibility-field").classList.toggle("hidden", !checkbox.checked);
}

async function refreshIntegrations(background = false) {
  if (integrationUpdatePending) return;
  const session = token;
  const revision = modalRevision;
  const credentialsRevision = integrationsRevision;
  try {
    const user = await api("auth/me", undefined, session);
    if (sameSession(session) && revision === modalRevision && credentialsRevision === integrationsRevision) {
      renderIntegrations(user);
    }
  } catch (error) {
    if (!background && sameSession(session) && revision === modalRevision) {
      clearInterval(integrationsTimer);
      notify(error.message);
    }
  }
}

byId("project-new-repo").onchange = renderGitHubFields;

function showTelegramCode(result) {
  clearTimeout(telegramCodeTimer);
  telegramLinkAttempt = result;
  byId("telegram-instructions").hidden = !result;
  if (result) {
    byId("telegram-link").href = result.deep_link;
    telegramCodeTimer = setTimeout(showTelegramCode, result.expires_in * 1000);
  } else {
    byId("telegram-link").removeAttribute("href");
  }
}

function stopGitHubDevice() {
  clearTimeout(githubDeviceTimer);
  githubDeviceFlow = undefined;
  byId("github-device-instructions").hidden = true;
  setConfirmationCode("github-device-code", "");
}

byId("telegram-connect").onclick = (event) => {
  const button = event.currentTarget;
  const alert = byId("telegram-link-error");
  setInlineFeedback(alert);
  updateIntegration(button, async (session) => {
    const result = await api("auth/generate-link-code", undefined, session, "POST");
    if (!sameSession(session)) return;
    showTelegramCode(result);
    const check = async () => {
      if (!sameSession(session) || telegramLinkAttempt !== result) return;
      try {
        if (result.key) {
          const event = await api("auth/telegram/link/poll", {key: result.key}, session);
          if (!sameSession(session) || telegramLinkAttempt !== result) return;
          if (event.status === "rejected") throw new Error("Подтверждение недоступно или истекло. Начните заново.");
          if (event.status === "expired_token") {
            showTelegramCode();
            return;
          }
        }
        await refreshIntegrations(true);
      } catch (error) {
        if (!sameSession(session) || telegramLinkAttempt !== result) return;
        showTelegramCode();
        setInlineFeedback(alert, error.message);
        return;
      }
      if (telegramLinkAttempt === result) setTimeout(check, 3000);
    };
    setTimeout(check, 3000);
  }, event, error => { setInlineFeedback(alert, error.message); });
};

byId("github-connect").onclick = (event) => {
  if (githubDeviceFlow) return;
  updateIntegration(event.currentTarget, async (session) => {
    const flow = await api("auth/github/device/start", {}, session);
    if (!sameSession(session)) return;
    githubDeviceFlow = flow;
    setConfirmationCode("github-device-code", flow.user_code);
    byId("github-device-instructions").hidden = false;
    const poll = async () => {
      if (!sameSession(session) || githubDeviceFlow !== flow) return;
      try {
        const result = await api("auth/github/device/poll", {
          device_code: flow.device_code, signature: flow.signature, expires_at: flow.expires_at,
        }, session);
        if (!sameSession(session) || githubDeviceFlow !== flow) return;
        if (result.status === "authorized") {
          integrationsRevision++;
          renderIntegrations(result.user);
        } else if (result.status === "authorization_pending" || result.status === "slow_down") {
          if (result.status === "slow_down") flow.interval = Math.max(flow.interval + 5, result.interval || 0);
          githubDeviceTimer = setTimeout(poll, flow.interval * 1000);
        } else {
          throw new Error(result.status === "access_denied" ? "Вход через GitHub отклонён." : "Код GitHub истёк. Начните вход заново.");
        }
      } catch (error) {
        if (!sameSession(session) || githubDeviceFlow !== flow) return;
        stopGitHubDevice();
        notify(error.message);
      }
    };
    githubDeviceTimer = setTimeout(poll, flow.interval * 1000);
  }, event);
};

const unlinkDialog = byId("unlink-dialog");
const unlinkProof = byId("unlink-proof");
const unlinkSubmit = byId("unlink-submit");
let unlinkAttempt;
let unlinkTimer;

function showUnlinkProof(password) {
  byId("unlink-proof-field").hidden = false;
  byId("unlink-proof-label").textContent = password ? "Текущий пароль" : "Код подтверждения";
  unlinkProof.type = password ? "password" : "text";
  unlinkProof.inputMode = password ? "text" : "numeric";
  unlinkProof.autocomplete = password ? "current-password" : "one-time-code";
  unlinkProof.maxLength = password ? 1024 : 6;
}

for (const [provider, title] of [["telegram", "Telegram"], ["github", "GitHub"]]) {
  byId(provider + "-disconnect").onclick = () => {
    if (linkedProviderCount < 2) {
      notify(lastProviderError);
      return;
    }
    const password = provider === "github" && accountHasPassword;
    unlinkAttempt = {provider, password, session: token};
    byId("unlink-title").textContent = "Отвязать " + title;
    byId("unlink-message").textContent = password ? "Введите текущий пароль." : "Вы уверены, что хотите отвязать аккаунт?";
    setInlineFeedback(byId("unlink-error"));
    byId("unlink-form").reset();
    byId("unlink-proof-field").hidden = true;
    byId("unlink-device").hidden = true;
    unlinkSubmit.hidden = unlinkSubmit.disabled = false;
    unlinkSubmit.textContent = password ? "Отвязать" : "Продолжить";
    if (password) showUnlinkProof(true);
    unlinkDialog.showModal();
    if (password) unlinkProof.focus();
  };
}
byId("unlink-cancel").onclick = () => unlinkDialog.close();
unlinkDialog.addEventListener("close", () => {
  if (unlinkDialog.open) return;
  unlinkAttempt = undefined;
  clearTimeout(unlinkTimer);
  byId("unlink-form").reset();
});

function currentUnlink(attempt) {
  return unlinkDialog.open && unlinkAttempt === attempt && sameSession(attempt.session);
}

function finishUnlink(attempt, user) {
  if (!sameSession(attempt.session)) return;
  integrationsRevision++;
  renderIntegrations(user);
  if (currentUnlink(attempt)) unlinkDialog.close();
}

function pollUnlink(attempt, flow) {
  const github = attempt.provider === "github";
  const path = "auth/" + attempt.provider + "/unlink/poll";
  const body = github ? {
    device_code: flow.device_code, signature: flow.signature, expires_at: flow.expires_at,
  } : {key: flow.key};
  let interval = github ? flow.interval : 3;
  const poll = async () => {
    if (!currentUnlink(attempt)) return;
    try {
      const result = await api(path, body, attempt.session);
      if (result.status === "authorized") {
        finishUnlink(attempt, result.user);
        return;
      }
      if (!currentUnlink(attempt)) return;
      if (result.status === "slow_down") interval = Math.max(interval + 5, result.interval || 0);
      else if (!["authorization_pending", "pending"].includes(result.status)) {
        throw new Error("Подтверждение недоступно или истекло. Начните заново.");
      }
      unlinkTimer = setTimeout(poll, interval * 1000);
    } catch (error) {
      if (currentUnlink(attempt)) setInlineFeedback(byId("unlink-error"), error.message);
    }
  };
  unlinkTimer = setTimeout(poll, interval * 1000);
}

byId("unlink-form").onsubmit = async (event) => {
  event.preventDefault();
  const attempt = unlinkAttempt;
  if (!attempt || unlinkSubmit.disabled || unlinkSubmit.hidden) return;
  const {provider, password, session} = attempt;
  unlinkSubmit.disabled = true;
  setInlineFeedback(byId("unlink-error"));
  try {
    if (password) {
      if (!unlinkProof.value) throw invalidField("unlink-proof", "Введите текущий пароль.");
      const user = await api("auth/github", {password: unlinkProof.value}, session, "DELETE");
      finishUnlink(attempt, user);
      return;
    }
    const path = "auth/" + provider + "/unlink" + (provider === "telegram" ? "" : "/start");
    const flow = await api(path, {}, session);
    if (!currentUnlink(attempt)) return;
    unlinkSubmit.hidden = true;
    if (provider === "github") {
      byId("unlink-message").textContent = "Введите этот код на GitHub, чтобы подтвердить отвязку.";
      byId("unlink-device-code").textContent = flow.user_code;
      byId("unlink-device").hidden = false;
    } else {
      byId("unlink-message").textContent = "Подтвердите отвязку в сообщении от бота Loomis в Telegram.";
    }
    byId("unlink-cancel").focus();
    pollUnlink(attempt, flow);
  } catch (error) {
    if (currentUnlink(attempt)) showAuthError(event.target, byId("unlink-error"), error);
  } finally {
    if (currentUnlink(attempt)) unlinkSubmit.disabled = false;
  }
};

async function updateIntegration(button, action, event, onError = error => showCursorToast(error.message, event)) {
  if (integrationUpdatePending) return;
  const session = token;
  const revision = modalRevision;
  integrationUpdatePending = true;
  integrationsRevision++;
  button.disabled = true;
  try {
    await action(session);
  } catch (error) {
    if (sameSession(session) && revision === modalRevision) onError(error);
  } finally {
    integrationUpdatePending = false;
    button.disabled = false;
  }
}

const projectSettings = {
  autonomy_mode: ["autonomy-mode", "autonomous"],
  failover_mode: ["failover-mode", "auto"],
  verbosity_level: ["verbosity-mode", "concise"],
  deadline_minutes: ["deadline", 10],
  commit_mode: ["commit-mode", "sequential"],
  target_commit_count: ["target-commit-count", 5],
  auto_push_mode: ["auto-push-mode", "after_each"],
};
const projectPreferenceKeys = {
  autonomy_mode: "work_mode",
  verbosity_level: "report_verbosity",
};

function rememberProjectSettings(settings) {
  const defaultProjectPrefs = {...desktopPreferences.defaultProjectPrefs};
  for (const [key, value] of Object.entries(settings)) {
    const [id] = projectSettings[key];
    if (byId("project-" + id).validity.valid) {
      defaultProjectPrefs[projectPreferenceKeys[key] ?? key] = value;
    }
  }
  return saveDesktopPreferences({defaultProjectPrefs});
}

function renderProjectSettings(item) {
  for (const [key, [id, fallback]] of Object.entries(projectSettings)) {
    const field = byId("settings-" + id);
    if (field) field.value = item[key] ?? fallback;
  }
}

function syncCommitSettings(prefix) {
  const exact = byId(prefix + "-commit-mode").value === "exact_count";
  byId(prefix + "-target-commit-count-field").inert = !exact;
  byId(prefix + "-target-commit-count").disabled = !exact;
  byId(prefix + "-auto-push-mode").disabled = exact;
  if (exact) byId(prefix + "-auto-push-mode").value = "after_each";
}

byId("project-commit-mode").onchange = () => syncCommitSettings("project");

function readProjectSettings(prefix) {
  return Object.fromEntries(Object.entries(projectSettings).flatMap(([key, [id]]) => {
    const field = byId(prefix + "-" + id);
    if (!field || (key === "target_commit_count" && field.disabled)) return [];
    return [[key, field.type === "number" ? field.valueAsNumber : field.value]];
  }));
}

function projectLocation() {
  const path = byId("project-workspace").value;
  const creating = byId("project-new-repo").checked;
  return {
    workspace_path: path.trim() ? path : null,
    ...(creating && {github_visibility: byId("project-visibility").value}),
  };
}

locationForm.onsubmit = async (event) => {
  event.preventDefault();
  if (!project) return;
  const target = project;
  const revision = modalRevision;
  const button = event.submitter;
  const updates = readProjectSettings("settings");
  for (const key of Object.keys(updates)) {
    if (updates[key] === target[key]) delete updates[key];
  }
  if (!Object.keys(updates).length) return;
  button.disabled = true;
  try {
    const saved = await api("projects/" + target.id, updates, token, "PATCH");
    if (project !== target) return;
    for (const key of Object.keys(projectSettings)) {
      target[key] = saved[key];
    }
    renderProjectTitle();
    if (revision === modalRevision) {
      locationForm.reset();
      renderProjectSettings(saved);
    }
  } catch (error) {
    if (project === target) notify(error.message);
  } finally {
    button.disabled = false;
  }
};
byId("telegram-logs").onchange = async ({target}) => {
  const session = token;
  target.disabled = true;
  byId("telegram-logs-state").textContent = target.checked ? "Вкл" : "Выкл";
  try {
    const user = await api("auth/me", {tg_logs_enabled: target.checked}, session, "PATCH");
    if (sameSession(session)) telegramLogsEnabled = user.tg_logs_enabled;
  } catch (error) {
    if (sameSession(session)) notify(error.message);
  } finally {
    target.disabled = false;
    renderTelegramLogs();
  }
};

function matchesPreset({name, config_json: {model}}, query) {
  const term = query.trim().toLocaleLowerCase("ru");
  return [name, model].some((value) => value.toLocaleLowerCase("ru").includes(term));
}

let agentPickerRequest = 0;
let agentModelMode;
const agentModelModes = ["hub", "group", "manual"];

const agentTabContent = byId("agent-tab-content");
const agentTabObserver = new ResizeObserver(() => {
  const active = agentModelMode === "manual" ? agentForm : byId("agent-import-form");
  if (active.offsetHeight && !byId("agent-modal").inert) {
    agentTabContent.style.height = getComputedStyle(active).height;
  }
});
agentTabObserver.observe(agentForm);
agentTabObserver.observe(byId("agent-import-form"));

function selectAgentAddTab(mode, preselected = [], opening = false) {
  const outgoing = agentModelMode === "manual" ? agentForm : byId("agent-import-form");
  let preview;
  if (!opening && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
    agentTabContent.querySelector(".agent-tab-preview")?.remove();
    preview = outgoing.cloneNode(true);
    preview.removeAttribute("id");
    preview.querySelectorAll("[id]").forEach((node) => node.removeAttribute("id"));
    preview.inert = true;
    preview.classList.add("agent-tab-preview");
    agentTabContent.append(preview);
    preview.animate([{opacity: 1}, {opacity: 0}], {duration: 160, fill: "forwards"}).finished
      .then(() => preview.remove());
  }
  agentModelMode = mode;
  for (const kind of agentModelModes) {
    const tab = byId("agent-" + kind + "-tab");
    tab.classList.toggle("active", mode === kind);
    tab.setAttribute("aria-pressed", String(mode === kind));
    tab.disabled = false;
  }
  const manual = mode === "manual";
  byId("agent-role").closest("label").hidden = Boolean(agentTarget?.game);
  byId("agent-import-form").classList.toggle("hidden", manual);
  agentForm.classList.toggle("hidden", !manual);
  if (opening) {
    agentTabContent.style.height = "auto";
    showModal("agent-modal");
  } else if (preview) {
    const incoming = manual ? agentForm : byId("agent-import-form");
    incoming.animate([{opacity: 0}, {opacity: 1}], {duration: 200, easing: "ease-out"});
  }
  if (manual) {
    agentPickerRequest++;
    return;
  }
  const search = byId("agent-preset-search");
  const groups = mode === "group";
  search.value = "";
  search.placeholder = groups ? "Поиск по названию" : "Поиск по названию или провайдеру";
  search.setAttribute("aria-label", groups ? "Поиск пресетов" : "Поиск моделей");
  byId("agent-presets").setAttribute("aria-label", groups ? "Пресеты" : "Модели проекта");
  loadPresetChoices("agent", agentTarget?.game ? [] : agentsInProject.map(({name}) => name), preselected);
}
for (const kind of agentModelModes) byId("agent-" + kind + "-tab").onclick = () => {
  if (agentModelMode !== kind) selectAgentAddTab(kind);
};

const creationValidation = new WeakMap();
const creationNudges = new WeakMap();

function clearCreationNudge(target) {
  clearTimeout(creationNudges.get(target));
  creationNudges.delete(target);
  target.classList.remove("creation-invalid");
}

// The button stays keyboard-operable. The same guard handles clicks, Enter
// and requestSubmit(); no native popup can preempt this feedback.
function paintCreationValidation(form, issues, submit = false) {
  const valid = issues.length === 0;
  const previous = creationValidation.get(form);
  if (!submit && !previous) return valid;
  const next = new Map(issues.filter(issue => issue.target && (submit || previous.has(issue.target)))
    .map(issue => [issue.target, issue]));
  for (const target of previous?.keys() || []) {
    if (next.has(target)) continue;
    target.removeAttribute("aria-invalid");
    clearCreationNudge(target);
  }
  if (next.size) creationValidation.set(form, next);
  else creationValidation.delete(form);
  for (const target of next.keys()) {
    target.setAttribute("aria-invalid", "true");
    if (submit) clearCreationNudge(target);
  }
  if (submit && next.size) {
    // Flush removal once, so another click restarts both effects for all fields.
    void form.offsetWidth;
    for (const target of next.keys()) {
      target.classList.add("creation-invalid");
      creationNudges.set(target, setTimeout(() => clearCreationNudge(target), 2000));
    }
  }
  const feedback = form.querySelector("[data-create-feedback]");
  if (feedback) {
    const message = [...next.values()].map(({message}) => LoomisI18n.translate(message)).join(" ");
    if (submit || feedback.textContent !== message) feedback.textContent = message;
  }
  if (submit && next.size) {
    const {target, focus} = next.values().next().value;
    (focus && !focus.disabled ? focus : target).focus({preventScroll: true});
    target.scrollIntoView({block: "nearest", inline: "nearest"});
  }
  return valid;
}

function clearCreationValidation(form) {
  paintCreationValidation(form, []);
}

const createProjectForm = byId("project-form");
let projectServerIssues = [];
function projectCreationIssues() {
  const name = byId("project-name");
  const invalid = [];
  if (!name.value.trim() || Array.from(name.value.trim()).length > 255) {
    invalid.push({target: name, message: "Введите название проекта."});
  }
  const modes = createProjectForm.querySelector(".project-model-tabs");
  if (!hasProjectModelChoice()) invalid.push({target: modes, focus: byId("project-hub-tab"),
    message: "Выберите модели, пресет или «Добавить в проекте»."});
  for (const field of createProjectForm.querySelectorAll("input, select, textarea")) {
    if (field === name || !field.willValidate || field.validity.valid || !field.getClientRects().length) continue;
    const label = field.labels?.[0]?.textContent?.trim() || "";
    invalid.push({target: field, message: [label, field.validationMessage].filter(Boolean).join(": ")});
  }
  for (const issue of projectServerIssues) if (!invalid.some(row => row.target === issue.target)) invalid.push(issue);
  return invalid;
}

function syncProjectCreationValidation() {
  if (!byId("project-modal").inert) paintCreationValidation(createProjectForm, projectCreationIssues());
}

function projectCreationCorrection(event) {
  projectServerIssues = projectServerIssues.filter(issue => issue.target !== event.target);
  syncProjectCreationValidation();
}
createProjectForm.addEventListener("input", projectCreationCorrection);
createProjectForm.addEventListener("change", projectCreationCorrection);

function projectCreationServerIssues(error) {
  const fieldIds = {
    name: "project-name", workspace_path: "project-workspace", github_visibility: "project-new-repo",
    deadline_minutes: "project-deadline", target_commit_count: "project-target-commit-count",
  };
  if (Array.isArray(error.detail)) return error.detail.flatMap(issue => {
    const target = byId(fieldIds[issue?.loc?.at(-1)]);
    return target ? [{target, message: issue.msg}] : [];
  });
  const pathError = [409, 422].includes(error.status) && /(?:папк[аиуе]|путь к папке)/i.test(error.message);
  const githubError = error.status === 422 && /Сначала привяжите GitHub/i.test(error.message);
  const id = fieldIds[error.field] || (pathError ? "project-workspace" : githubError ? "project-new-repo" : "");
  return id ? [{target: byId(id), message: error.message}] : [];
}

// One creation panel and reveal transition for projects and games.
function mountCreationModelPanel(host, prefix) {
  const panel = byId("creation-model-panel-template").content.cloneNode(true);
  for (const control of panel.querySelectorAll("[data-model-control]")) {
    control.id = prefix + "-" + control.dataset.modelControl;
  }
  panel.querySelector(".project-model-tabs").setAttribute("aria-labelledby", prefix + "-models-label");
  panel.querySelector(".setting-help").setAttribute("aria-describedby", prefix + "-models-help");
  host.replaceChildren(panel);
}

function renderCreationModelSelection(prefix, names) {
  const summary = byId(prefix + "-model-summary");
  summary.inert = !names.length;
  if (!names.length) return;
  const badges = byId(prefix + "-model-badges");
  if (badges.childElementCount === names.length
      && names.every((name, index) => badges.children[index].textContent === name)) return;
  badges.replaceChildren(...names.map(name => element("span", "project-model-badge", name)));
}

mountCreationModelPanel(byId("project-creation-models"), "project");

function hasProjectModelChoice() {
  return projectModelMode === "manual"
    || (projectModelMode === "hub" && projectModelSelection.length > 0)
    || (projectModelMode === "group" && Boolean(projectModelGroup?.models.length));
}

function renderProjectModelSummary() {
  syncProjectCreationValidation();
  const names = projectModelGroup ? [projectModelGroup.name] : projectModelSelection.map(({name}) => name);
  renderCreationModelSelection("project", names);
}
function selectProjectAddTab(mode) {
  if (mode !== projectModelMode) {
    projectModelSelection = [];
    projectModelGroup = undefined;
  }
  projectModelMode = mode;
  for (const kind of ["hub", "manual", "group"]) {
    const tab = byId("project-" + kind + "-tab");
    tab.classList.toggle("active", mode === kind);
    tab.setAttribute("aria-pressed", String(mode === kind));
  }
  renderProjectModelSummary();
}
function openProjectModelPicker(mode) {
  if (projectModelDialog.open || !["hub", "group"].includes(mode)) return;
  projectPickerMode = mode;
  const groups = mode === "group";
  const search = byId("project-preset-search");
  search.value = "";
  search.placeholder = groups ? "Поиск по названию" : "Поиск по названию или провайдеру";
  search.setAttribute("aria-label", groups ? "Поиск пресетов" : "Поиск моделей");
  byId("project-model-title").textContent = groups ? "Выбор пресета для проекта" : "Выбор моделей для проекта";
  const done = byId("project-picker-done");
  done.disabled = !groups;
  done.onclick = () => {
    if (!groups) {
      const checked = [...byId("project-presets").querySelectorAll("input:checked")];
      selectProjectAddTab(checked.length ? "hub" : undefined);
      projectModelSelection = checked.map(input => ({id: Number(input.value), name: input.parentElement.dataset.name}));
      renderProjectModelSummary();
    }
    projectModelDialog.close();
  };
  projectModelDialog.showModal();
  if (groups) loadProjectModelGroups();
  else loadPresetChoices("project", [], projectModelMode === mode ? projectModelSelection.map(({id}) => id) : []);
}
byId("project-hub-tab").onclick = () => openProjectModelPicker("hub");
byId("project-group-tab").onclick = () => openProjectModelPicker("group");
byId("project-manual-tab").onclick = () => selectProjectAddTab("manual");
byId("project-edit-models").onclick = () => openProjectModelPicker(projectModelMode);
const projectModelDialog = byId("project-model-dialog");
byId("project-picker-close").onclick = byId("project-picker-done").onclick = () => projectModelDialog.close();
projectModelDialog.onkeydown = (event) => {
  if (event.key !== "Escape") return;
  event.preventDefault();
  event.stopPropagation();
  projectModelDialog.close();
};
projectModelDialog.onclose = () => {
  if (projectModelDialog.open) return;
  if (gamePickerSession) {
    gamePickerSession = null;
    gamePickerMode = "";
    projectPickerHome.append(projectModelDialog);
    byId("project-picker-done").disabled = false;
    byId("project-picker-done").onclick = () => projectModelDialog.close();
    return;
  }
  projectPickerMode = "";
};

function filterModelChoices(picker, mode) {
  const term = byId(picker + "-preset-search").value.trim().toLocaleLowerCase();
  const rows = [...byId(picker + "-presets").children];
  if (!rows.length) return;
  for (const row of rows) row.classList.toggle("hidden", !row.dataset.search.includes(term));
  const status = byId(picker + "-presets-status");
  status.hidden = rows.some((row) => !row.classList.contains("hidden"));
  setInlineFeedback(status, mode === "group" ? "Пресеты не найдены." : "Модели не найдены.");
}
byId("project-preset-search").oninput = () => filterModelChoices("project", gamePickerMode || projectPickerMode);
byId("agent-preset-search").oninput = () => filterModelChoices("agent", agentModelMode);

let projectPickerRequest = 0;
let projectPickerMode = "";
let gamePickerMode = "";
let gamePickerSession = null;
const projectPickerHome = projectModelDialog.parentElement;

// The same searchable model/preset dialog and cards serve projects and games.
async function openGameModelPicker(mode, eligible, ids, stillOpen, commit, host, selectedGroupId = null) {
  if (projectModelDialog.open) return;
  const session = {};
  gamePickerSession = session;
  gamePickerMode = mode;
  const groups = mode === "group";
  const list = byId("project-presets");
  const search = byId("project-preset-search");
  const status = byId("project-presets-status");
  const done = byId("project-picker-done");
  const title = byId("project-model-title");
  const selected = [...ids];
  const current = () => gamePickerSession === session && projectModelDialog.open && stillOpen();
  const valid = new Map(eligible.map(item => [item.id, item]));
  search.value = "";
  search.placeholder = groups ? "Поиск по названию" : "Поиск по названию или провайдеру";
  search.setAttribute("aria-label", groups ? "Поиск пресетов" : "Поиск моделей");
  title.textContent = groups ? "Выбор пресета для игры" : "Выбор моделей для игры";
  list.replaceChildren();
  status.hidden = false;
  setInlineFeedback(status, groups ? "Загрузка пресетов…" : "Загрузка моделей…");
  done.disabled = true;
  done.onclick = () => {
    if (!current()) return;
    if (!groups) commit(selected);
    projectModelDialog.close();
  };
  host.append(projectModelDialog);
  projectModelDialog.showModal();
  try {
    const rows = await api(groups ? "hub/presets" : "hub/models", undefined, token, "GET", AbortSignal.timeout(7000), current);
    if (!current()) return;
    if (groups) {
      list.replaceChildren(...rows.filter(group => group.models.length >= 1 && group.models.length <= 3
        && group.models.every(item => valid.has(item.id))).map(group => {
        const button = element("button", "choice-chip project-preset-choice");
        button.type = "button";
        button.dataset.search = group.name.toLocaleLowerCase();
        button.setAttribute("aria-pressed", String(selectedGroupId === group.id));
        button.append(modelGroupDetails(group));
        button.onclick = () => {
          if (!current()) return;
          commit(group.models.map(item => item.id), group);
          projectModelDialog.close();
        };
        return button;
      }));
      setInlineFeedback(status, "Нет пресетов с 1–3 подходящими текстовыми моделями.");
    } else {
      const byIdValue = new Map(rows.filter(item => valid.has(item.id)).map(item => [item.id, item]));
      const controls = [];
      const sync = () => {
        for (const input of controls) input.disabled = selected.length >= 3 && !input.checked;
      };
      list.replaceChildren(...eligible.map(item => {
        const preset = byIdValue.get(item.id) || {...item, adapter_type: "HTTPS", config_json: {model: ""}};
        const card = modelChoice(preset, selected.includes(item.id), () => {
          if (!current()) return;
          const input = card.firstChild;
          const index = selected.indexOf(item.id);
          if (input.checked && index < 0 && selected.length < 3) selected.push(item.id);
          if (!input.checked && index >= 0) selected.splice(index, 1);
          sync();
        });
        controls.push(card.firstChild);
        return card;
      }));
      sync();
      setInlineFeedback(status, "Моделей пока нет.");
    }
    filterModelChoices("project", mode);
    done.disabled = false;
  } catch (error) {
    if (current()) {
      setInlineFeedback(status, error.message);
      done.disabled = false;
    }
  }
}

function closeGameModelPicker() {
  if (gamePickerSession && projectModelDialog.open) projectModelDialog.close();
}
async function loadProjectModelGroups() {
  const request = ++projectPickerRequest;
  const revision = modalRevision;
  const list = byId("project-presets");
  const status = byId("project-presets-status");
  list.replaceChildren();
  status.hidden = false;
  setInlineFeedback(status, "Загрузка пресетов…");
  try {
    const groups = await api("hub/presets");
    if (request !== projectPickerRequest || revision !== modalRevision || !projectModelDialog.open) return;
    const available = groups.filter(({models}) => models.length);
    list.replaceChildren(...available.map((group) => {
      const button = element("button", "choice-chip project-preset-choice");
      button.type = "button";
      button.dataset.search = group.name.toLocaleLowerCase();
      button.setAttribute("aria-pressed", String(projectModelGroup?.id === group.id));
      const details = modelGroupDetails(group);
      button.append(details);
      button.onclick = () => {
        if (request !== projectPickerRequest || revision !== modalRevision || !projectModelDialog.open) return;
        selectProjectAddTab("group");
        projectModelGroup = group;
        projectModelSelection = group.models;
        renderProjectModelSummary();
        projectModelDialog.close();
      };
      return button;
    }));
    setInlineFeedback(status, "Нет пресетов с моделями.");
    filterModelChoices("project", "group");
  } catch (error) {
    if (request === projectPickerRequest && revision === modalRevision) setInlineFeedback(status, error.message);
  }
}

function checkedPresets(id) {
  return [...byId(id).querySelectorAll("input:checked")].map((input) => Number(input.value));
}

function modelChoice(preset, checked, onChange) {
  const chip = choiceChip("", checked, onChange);
  chip.firstChild.value = preset.id;
  chip.dataset.name = preset.name;
  const provider = [...hubProvider.options].find((option) => option.value === preset.adapter_type)?.text || preset.adapter_type;
  const details = element("span", "project-model-details");
  details.dataset.userContent = "";
  details.append(
    element("strong", "", preset.name),
    element("small", "", [provider, preset.config_json.model,
      ...(preset.agent_role_type === "image_gen" ? ["IMG"] : [])].join(" · ")),
  );
  if (preset.config_json.tool_check) {
    details.append(element("small", "", LoomisI18n.translate(toolStatus(preset.config_json.tool_check))));
  }
  chip.replaceChildren(chip.firstChild, details);
  chip.dataset.search = [preset.name, provider, preset.adapter_type, preset.config_json.model]
    .join(" ").toLocaleLowerCase();
  return chip;
}

async function loadPresetChoices(picker, existingNames = [], preselected = []) {
  const list = byId(picker + "-presets");
  const status = byId(picker + "-presets-status");
  const importing = picker === "agent";
  const gameTarget = importing ? agentTarget?.game : null;
  const validForGame = model => !gameTarget || gameTarget.eligible(model.id);
  const groups = importing && agentModelMode === "group";
  const request = importing ? ++agentPickerRequest : ++projectPickerRequest;
  const revision = modalRevision;
  const isCurrent = () => revision === modalRevision && (importing
    ? request === agentPickerRequest : request === projectPickerRequest && projectModelDialog.open);
  const sync = () => {
    if (importing) byId("import-submit").disabled = !agentModelIds().length;
  };
  list.replaceChildren();
  setInlineFeedback(status, groups ? "Загрузка пресетов…" : "Загрузка моделей…");
  status.hidden = false;
  if (importing) sync();
  try {
    const entries = await api(groups ? "hub/presets" : "hub/models");
    if (!isCurrent()) return;
    if (importing) {
      const models = groups ? entries.flatMap(group => group.models) : entries;
      agentTarget.names = new Map(models.map(model => [model.id, model.name]));
    }
    if (groups) {
      for (const group of entries) {
        const models = group.models.filter(model => !existingNames.includes(model.name) && validForGame(model));
        if (!models.length) continue;
        const chip = choiceChip("", false, sync);
        chip.firstChild.dataset.modelIds = models.map(({id}) => id).join(",");
        chip.replaceChildren(chip.firstChild, modelGroupDetails({...group, models}));
        chip.dataset.search = group.name.toLocaleLowerCase();
        list.append(chip);
      }
      setInlineFeedback(status, "Нет пресетов с моделями.");
    } else {
      const available = entries.filter(model => !existingNames.includes(model.name) && validForGame(model));
      list.replaceChildren(...available.map((preset) => modelChoice(preset, preselected.includes(preset.id), sync)));
      setInlineFeedback(status, entries.length ? "Все модели уже подключены." : "Моделей пока нет.");
    }
    filterModelChoices(picker, groups ? "group" : "hub");
    if (!importing) byId("project-picker-done").disabled = false;
    sync();
  } catch (error) {
    if (isCurrent()) setInlineFeedback(status, error.message);
  }
}

function agentModelIds() {
  if (agentModelMode !== "group") return checkedPresets("agent-presets");
  const selected = byId("agent-presets").querySelectorAll("input:checked");
  return [...new Set([...selected].flatMap((input) => input.dataset.modelIds.split(",").map(Number)))];
}

function fillDefaultProjectPath() {
  if (customProjectPath) return;
  const name = byId("project-name").value.trim();
  let folder = Array.from(name.replace(/[<>:"/\\|?*\x00-\x1f]+/g, "-").replace(/^[ .]+|[ .]+$/g, ""))
    .slice(0, 120).join("").replace(/[ .]+$/g, "") || "project";
  if (/^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$/i.test(folder.split(".")[0])) folder = "_" + folder;
  const separator = defaultProjectsDir.includes("\\") ? "\\" : "/";
  const root = defaultProjectsDir.endsWith(separator) ? defaultProjectsDir : defaultProjectsDir + separator;
  byId("project-workspace").value = name && defaultProjectsDir ? root + folder : "";
}

byId("project-name").oninput = fillDefaultProjectPath;
byId("project-workspace").oninput = ({target}) => {
  customProjectPath = Boolean(target.value.trim());
};
byId("project-workspace").onblur = fillDefaultProjectPath;

function openProjectModal() {
  projectServerIssues = [];
  clearCreationValidation(createProjectForm);
  createProjectForm.reset();
  customProjectPath = projectDraft?.customPath ?? false;
  for (const [key, [id, fallback]] of Object.entries(projectSettings)) {
    const field = byId("project-" + id);
    const saved = desktopPreferences.defaultProjectPrefs?.[projectPreferenceKeys[key] ?? key];
    field.value = saved ?? fallback;
    if (!field.value || !field.validity.valid) field.value = fallback;
  }
  for (const [id, value] of projectDraft?.values ?? []) {
    const field = byId(id);
    if (field.type === "checkbox") field.checked = value;
    else field.value = value;
  }
  syncCommitSettings("project");
  selectProjectAddTab(projectDraft?.modelMode);
  projectModelSelection = projectDraft?.models ?? [];
  projectModelGroup = projectDraft?.modelGroup;
  renderProjectModelSummary();
  fillDefaultProjectPath();
  renderGitHubFields();
  showModal("project-modal");
  checkCreateEnvironment();
  refreshIntegrations();
}
for (const id of ["new-project-button", "welcome-create", "project-library-create"]) {
  byId(id).onclick = openProjectModal;
}
byId("project-form").onsubmit = async (event) => {
  event.preventDefault();
  if (projectCreationPending || byId("project-modal").inert || projectModelDialog.open) return;
  projectServerIssues = [];
  if (!paintCreationValidation(createProjectForm, projectCreationIssues(), true)) return;
  const manual = projectModelMode === "manual";
  const group = projectModelGroup;
  let models = manual ? [] : [...projectModelSelection];
  const revision = modalRevision;
  const session = token;
  const form = event.currentTarget;
  const settings = readProjectSettings("project");
  const saved = rememberProjectSettings(settings);
  const payload = {
    name: byId("project-name").value,
    ...settings,
    ...projectLocation(),
    ...(!customProjectPath && {workspace_path: null}),
  };
  projectCreationPending = true;
  createProjectForm.setAttribute("aria-busy", "true");
  try {
    await saved;
    if (group) {
      const groups = await api("hub/presets", undefined, session);
      const selected = groups.find(({id}) => id === group.id);
      if (!selected?.models.length) {
        if (revision === modalRevision) {
          selectProjectAddTab();
          paintCreationValidation(createProjectForm, projectCreationIssues(), true);
        }
        throw new Error("Выбранный пресет больше недоступен.");
      }
      models = selected.models;
    }
    const created = await api("projects", payload, session);
    let report;
    if (models.length && created.status === "draft") {
      report = await connectProjectModels("projects/" + created.id + "/agents", models, session,
        byId("project-probe-progress"), () => revision === modalRevision && sameSession(session));
    }
    if (!sameSession(session)) return;
    const modalCurrent = revision === modalRevision;
    if (modalCurrent || projectDraft?.revision === revision) projectDraft = undefined;
    if (modalCurrent) {
      form.reset();
      customProjectPath = false;
      showModal();
    }
    await loadProjects(created.id);
    if (sameSession(session) && modalCurrent && byId("modal-backdrop").inert && project?.id === created.id) {
      if (report) reconcileProbeReport(report);
      if (teamLocked()) byId("workspace-team-button").click();
      else if (report?.remaining.length) {
        openCreationModelRecovery(undefined, report.remaining);
        showProbeReport(report);
      } else if (manual) openAgentModal(undefined, true);
    }
  } catch (error) {
    if (sameSession(session)) {
      if (revision === modalRevision) {
        projectServerIssues = projectCreationServerIssues(error);
        if (projectServerIssues.length) paintCreationValidation(createProjectForm, projectCreationIssues(), true);
      }
      notify(error.message);
    }
  } finally {
    byId("project-probe-progress").hidden = true;
    projectCreationPending = false;
    createProjectForm.removeAttribute("aria-busy");
  }
};

// Commit each verified model separately. Never retry a lost response automatically.
// The API keeps its all-or-nothing contract for callers importing a whole roster.
async function connectProjectModels(path, models, session, panel, current) {
  byId("toasts").querySelectorAll(".tools-warning").forEach(toast => toast.remove());
  const unique = [...new Map(models.map(model => [model.id, model])).values()];
  const added = [];
  const failures = [];
  const remaining = new Set(unique.map(model => model.id));
  let uncertain;
  const status = element("span");
  status.setAttribute("role", "status");
  const elapsed = element("small");
  elapsed.setAttribute("aria-hidden", "true");
  const stop = element("button", "button secondary small", uiCopy("Остановить после этой", "Stop after this one"));
  stop.type = "button";
  let stopped = false;
  stop.onclick = () => {
    stopped = true;
    stop.disabled = true;
    stop.textContent = uiCopy("Завершаем проверку…", "Finishing check…");
  };
  panel.replaceChildren(status, elapsed, stop);
  panel.hidden = false;
  for (const [index, model] of unique.entries()) {
    if (stopped || !current()) break;
    stop.hidden = index === unique.length - 1;
    const prefix = uiCopy("Проверяем", "Checking") + " " + (index + 1) + "/" + unique.length;
    status.textContent = prefix + " · " + model.name;
    const start = performance.now();
    elapsed.textContent = "";
    const tick = setInterval(() => {
      elapsed.textContent = Math.floor((performance.now() - start) / 1000) + uiCopy(" с", " s");
    }, 1000);
    panel.scrollIntoView({block: "nearest"});
    try {
      const result = await api(path + "/from-hub", {preset_ids: [model.id]}, session,
        "POST", AbortSignal.timeout(110000), current);
      added.push(...result);
      remaining.delete(model.id);
    } catch (error) {
      const seconds = error.probeTimeout;
      const reason = seconds ? uiCopy(
        "нет ответа за " + seconds + " с. Повторите отдельно.",
        "timed out after " + seconds + " s. Retry separately."
      ) : LoomisI18n.translate(error.message);
      failures.push(model.name + " — " + reason);
      // A server or transport failure may hide a successful save. Reload before retrying.
      if (![400, 422].includes(error.status)) {
        if (!error.status || error.status >= 500) uncertain = model;
        break;
      }
    } finally {
      clearInterval(tick);
    }
  }
  if (current()) {
    panel.hidden = true;
    if (!remaining.size) warnUnconfirmedTools(added);
  }
  return {added, failures, remaining: [...remaining], stopped, uncertain};
}

// The POST may have committed before its response was lost. Only trust the
// refreshed roster for this project, never a same-name manual agent.
function reconcileProbeReport(report) {
  const model = report.uncertain;
  if (!model) return;
  const saved = agentsInProject.find(agent => agent.preset_id === model.id && agent.name === model.name);
  if (saved) {
    report.failures.pop();
    report.added.push(saved);
    report.remaining = report.remaining.filter(id => id !== model.id);
    if (!report.remaining.length) warnUnconfirmedTools(report.added);
  } else {
    report.failures[report.failures.length - 1] = model.name + " — " + uiCopy(
      "Нет подтверждения от сервера. Проверьте команду перед повтором.",
      "No confirmation from the server. Check the team before retrying."
    );
  }
}

function showProbeReport(report) {
  const panel = byId("agent-probe-report");
  const details = [];
  if (report.added.length) {
    paintCreationModelNotice("");
    // A toast would cover the retry button on a scaled desktop.
    const unconfirmed = report.added.filter(item => item.settings?.tool_check === "unconfirmed");
    const names = report.added.map(item => item.name).join(", ");
    details.push(uiCopy("Подключены", "Connected") + " · " + names);
    if (unconfirmed.length) {
      const models = unconfirmed.length === report.added.length ? "" : " · " + unconfirmed.map(item => item.name).join(", ");
      details.push(uiCopy("Вызов инструментов не подтверждён", "Tool calling not confirmed") + models);
    }
  } else if (report.stopped || report.uncertain) {
    paintCreationModelNotice("");
  }
  details.push(...report.failures);
  if (report.stopped) details.push(uiCopy("Оставшиеся проверки остановлены.", "Remaining checks stopped."));
  panel.replaceChildren(...details.map(text => element("div", "", text)));
  if (report.added.length || agentsInProject.length) {
    const done = element("button", "button secondary small", uiCopy("Продолжить с подключёнными", "Use connected models"));
    done.type = "button";
    done.onclick = () => agentTarget.afterSave ? agentTarget.afterSave() : showModal();
    panel.append(done);
  }
  panel.hidden = !panel.childElementCount;
}

function warnUnconfirmedTools(agents) {
  if (Array.isArray(agents) && agents.some(agent => agent.settings?.tool_check === "unconfirmed")) {
    notify("Не все модели подтвердили вызов инструментов. Чат доступен. Проверьте статус в разделе «Модели».", 7500, "tools-warning");
  }
}

byId("agent-import-form").onsubmit = async (event) => {
  event.preventDefault();
  const ids = agentModelIds();
  if (!ids.length || !agentTarget || (agentTarget.game ? !agentTarget.game.current() : agentTarget.current !== selection)) return;
  const button = byId("import-submit");
  if (button.disabled) return;
  const target = agentTarget;
  const revision = modalRevision;
  const session = token;
  const choices = [...byId("agent-presets").querySelectorAll("input"),
    ...agentModelModes.map((kind) => byId("agent-" + kind + "-tab"))];
  button.disabled = true;
  choices.forEach((input) => { input.disabled = true; });
  try {
    if (target.game) {
      await target.game.add(ids);
      if (revision === modalRevision && target.game.current()) target.afterSave?.();
      return;
    }
    const current = () => revision === modalRevision && target.current === selection && sameSession(session);
    byId("agent-probe-report").hidden = true;
    const models = ids.map(id => ({id, name: target.names?.get(id) || "#" + id}));
    const report = await connectProjectModels(target.path, models, session, byId("agent-probe-progress"), current);
    if (target.current === selection && sameSession(session)) await loadAgents(target.projectId, target.current);
    if (!current()) return;
    reconcileProbeReport(report);
    if (report.remaining.length) {
      if (target.creationRecovery && !report.added.length) paintCreationModelNotice(creationModelRetryNotice);
      showProbeReport(report);
      const present = new Set(agentsInProject.map(agent => agent.name));
      if (report.added.length || report.stopped || report.remaining.some(id => present.has(target.names?.get(id)))) {
        selectAgentAddTab("hub", report.remaining);
      }
      return;
    }
    if (!target.afterSave) showModal();
    else target.afterSave();
  } catch (error) {
    const current = revision === modalRevision && (target.game
      ? target.game.current() : target.current === selection && sameSession(session));
    if (target.creationRecovery) {
      if (current) paintCreationModelNotice(creationModelRetryNotice);
    } else if (target.game && current) {
      const status = byId("agent-presets-status");
      status.hidden = false;
      setInlineFeedback(status, error.message);
    } else if (sameSession(session) && !target.game) notify(error.message);
  } finally {
    if (revision === modalRevision) {
      choices.forEach((input) => { input.disabled = false; });
      button.disabled = !agentModelIds().length;
    }
  }
};

const hubForm = byId("hub-form");
const hubDraftFields = ["name", "provider", "agent_role_type", "model", "base_url"];
const hubProvider = byId("hub-provider");
hubProvider.replaceChildren(...[...agentProvider.options].map((option) => option.cloneNode(true)));
hubProvider.value = "api";

const hubRole = byId("hub-role");
const hubModal = byId("hub-modal");
const hubToolsHelp = byId("hub-tools-field").querySelector(".setting-help");

// The model form scrolls on smaller windows. Keep the hint on the roomier side.
function positionHubToolsHelp() {
  if (!hubToolsHelp.matches(":hover, :focus-visible")) return;
  const modal = hubModal.getBoundingClientRect();
  const button = hubToolsHelp.getBoundingClientRect();
  hubToolsHelp.classList.toggle("help-above", button.top - modal.top >= modal.bottom - button.bottom);
}
hubToolsHelp.addEventListener("pointerenter", positionHubToolsHelp);
hubToolsHelp.addEventListener("focus", positionHubToolsHelp);
hubModal.addEventListener("scroll", positionHubToolsHelp);
window.addEventListener("resize", positionHubToolsHelp);

function toolStatus(mode, fallback = "Инструменты не проверены") {
  if (mode === "native") return "Модель вызывает инструменты напрямую";
  if (mode === "json") return "Модель вызывает инструменты через JSON";
  if (mode === "unconfirmed") return "Вызов инструментов не подтверждён";
  return fallback;
}

function renderToolStatus() {
  const config = editingPreset?.config_json;
  const fields = hubForm.elements;
  const unchanged = config && editingPreset.adapter_type === hubProvider.value &&
    config.model === fields.namedItem("model").value.trim() &&
    (config.base_url || "") === fields.namedItem("base_url").value.trim() && !fields.namedItem("api_key").value;
  LoomisI18n.setMessage(byId("hub-tools"), toolStatus(unchanged && config.tool_check,
    "Проверим при подключении к обычному проекту"));
}
hubForm.addEventListener("input", renderToolStatus);

function renderHubFields() {
  syncRoleProvider(hubRole, hubProvider);
  const provider = hubProvider.value.toLowerCase();
  const isApi = !cliProviders.has(provider);
  const hasCredentials = isApi || ["codex", "claude", "opencode"].includes(provider);
  byId("hub-api-fields").classList.toggle("hidden", !hasCredentials);
  const fields = hubForm.elements;
  const image = hubRole.value === "image_gen";
  byId("hub-tools-field").classList.toggle("hidden", image || !isApi);
  renderToolStatus();
  fields.namedItem("base_url").disabled = fields.namedItem("api_key").disabled = !hasCredentials;
  const hints = nativeApiHints[provider];
  fields.namedItem("base_url").placeholder = hints?.baseUrl || "";
  fields.namedItem("model").placeholder = hints?.model || "";
  fields.namedItem("base_url").required = isApi;
  fields.namedItem("api_key").required = isApi && !editingPreset?.config_json.has_api_key;
}
hubProvider.onchange = hubRole.onchange = renderHubFields;

let editingPreset;
let hubPresets = [];
let hubRatings = new Map();
let hubRequest = 0;
const hubSearch = byId("hub-search");
const hubStatus = byId("hub-status");

function openHubForm(preset) {
  editingPreset = preset;
  const config = preset?.config_json;
  hubForm.reset();
  const type = preset?.adapter_type || "api";
  hubProvider.querySelector("[data-custom]")?.remove();
  if (![...hubProvider.options].some((option) => option.value === type)) {
    const option = new Option(type, type);
    option.dataset.custom = "";
    hubProvider.add(option);
  }
  hubProvider.value = type;
  hubRole.value = preset?.agent_role_type || "conversational";
  const fields = hubForm.elements;
  fields.namedItem("name").value = preset?.name || "";
  fields.namedItem("model").value = config?.model || "";
  fields.namedItem("base_url").value = config?.base_url || "";
  fields.namedItem("api_key").placeholder = config?.has_api_key ? "Ключ сохранён" : "";
  for (const [name, value] of Object.entries(preset ? {} : hubDraft?.values ?? {})) {
    fields.namedItem(name).value = value;
  }
  byId("hub-modal-title").textContent = preset ? "Настройки модели" : "Добавить модель";
  renderHubFields();
  showModal("hub-modal");
}

function hubModelButton(label, paths, danger = false) {
  const button = element("button", danger ? "icon-button danger" : "icon-button");
  button.type = "button";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.innerHTML = icon(paths);
  return button;
}

function hubEditButtons(name, onEdit) {
  const edit = hubModelButton("Редактировать " + name, '<path d="m14 6 4 4M5 19l4-1 11-11-4-4L5 14z"/>');
  const remove = hubModelButton("Удалить " + name,
    '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7l1-3h4l1 3"/>', true);
  edit.onclick = onEdit;
  return {edit, remove};
}

const toolChecks = new Set();
function appendToolCheck(card, preset) {
  if (preset.agent_role_type === "image_gen") return;
  const status = element("small", "tool-status");
  status.setAttribute("role", "status");
  card.append(status);
  if (cliProviders.has(preset.adapter_type.toLowerCase())) {
    LoomisI18n.setMessage(status, "Инструментами управляет CLI");
    return;
  }
  const mode = preset.config_json.tool_check;
  const button = element("button", "button secondary small check-tools", "Проверить инструменты");
  button.type = "button";
  const pending = toolChecks.has(preset.id);
  button.disabled = pending;
  LoomisI18n.setMessage(status, pending ? "Проверяем инструменты…" : toolStatus(mode));
  card.append(button);
  button.onclick = async () => {
    const session = token;
    if (!await confirmAction("Для проверки Loomis отправит модели короткий тест без данных проекта. Если API отклонит формат, Loomis попробует другой. Провайдер может списать токены. Продолжить?")) return;
    if (!sameSession(session) || !button.isConnected || toolChecks.has(preset.id)) return;
    toolChecks.add(preset.id);
    button.disabled = true;
    LoomisI18n.setMessage(status, "Проверяем инструменты…");
    try {
      const checked = await api("hub/models/" + preset.id + "/check-tools", {}, session);
      if (sameSession(session)) {
        if (hubPresets.includes(preset)) Object.assign(preset, checked);
        else if (!modelGroupsTab) await loadHubModels();
      }
    } catch (error) {
      if (sameSession(session)) notify(error.message);
    } finally {
      toolChecks.delete(preset.id);
      if (sameSession(session) && !modelGroupsTab) renderHubModels();
    }
  };
}

function renderHubModels() {
  const matches = hubPresets.filter((preset) => matchesPreset(preset, hubSearch.value));
  matches.sort((a, b) => b.total_tokens_used - a.total_tokens_used);
  setInlineFeedback(hubStatus, matches.length ? "" : hubPresets.length ? "Модели не найдены." : "Моделей пока нет.");
  byId("hub-models").replaceChildren(...matches.map((preset) => {
    const card = element("li", "hub-model glass-panel");
    const actions = element("div", "hub-model-actions");
    const {edit, remove} = hubEditButtons(preset.name, () => openHubForm(preset));
    remove.onclick = async () => {
      const session = token;
      if (!await confirmAction("Удалить модель «" + preset.name + "»?") || !sameSession(session)) return;
      remove.disabled = true;
      try {
        await api("hub/models/" + preset.id, undefined, token, "DELETE");
        await loadHubModels();
      } catch (error) {
        notify(error.message);
      } finally {
        remove.disabled = false;
      }
    };
    const chat = hubModelButton("Тестовый чат",
      '<path d="M7 4h10a4 4 0 0 1 4 4v4a4 4 0 0 1-4 4h-2l-3 4-3-4H7a4 4 0 0 1-4-4V8a4 4 0 0 1 4-4Z M8 8h8m-7 4h6"/>');
    chat.onclick = () => openHubChat(preset);
    actions.append(chat, edit, remove);
    const provider = [...hubProvider.options].find((option) => option.value === preset.adapter_type)?.text || preset.adapter_type;
    const usage = element("div", "hub-usage");
    const rating = hubRatings.get(preset.model_key) ?? 100;
    const badge = element("span", "hub-rating", Math.round(rating) + "%");
    badge.title = hubRatings.has(preset.model_key) ? "Надёжность модели" : "Начальный рейтинг модели";
    usage.append(element("strong", "", statsNumber.format(preset.total_tokens_used)),
      element("small", "", "Токенов за всё время"));
    const heading = element("h3", "", preset.name);
    heading.dataset.userContent = "";
    if (preset.agent_role_type === "image_gen") heading.append(imageBadge());
    heading.append(badge);
    card.append(heading, element("small", "hub-model-detail", provider + " / " + preset.config_json.model));
    appendToolCheck(card, preset);
    card.append(usage, actions);
    return card;
  }));
}

let modelGroupsTab = false;
let modelGroupsRequest = 0;
let hubGroups = [];

function modelGroupDetails(group, tag = "strong") {
  const details = element("span", "project-model-details");
  const name = element(tag, "", group.name);
  name.dataset.userContent = "";
  details.append(name, element("small", "", "Моделей: " + group.models.length));
  return details;
}

function selectHubTab(groups, refresh = true) {
  const changed = modelGroupsTab !== groups;
  modelGroupsTab = groups;
  if (changed) hubSearch.value = "";
  hubSearch.placeholder = groups ? "Поиск по названию" : "Название или модель";
  hubSearch.setAttribute("aria-label", groups ? "Поиск по названию" : "Поиск по названию или модели");
  for (const [id, active] of [["hub-models-tab", !groups], ["hub-presets-tab", groups]]) {
    byId(id).classList.toggle("active", active);
    byId(id).setAttribute("aria-pressed", String(active));
  }
  for (const id of ["hub-models", "hub-add"]) byId(id).classList.toggle("hidden", groups);
  for (const id of ["hub-presets", "hub-add-preset"]) byId(id).classList.toggle("hidden", !groups);
  setInlineFeedback(hubStatus, "");
  if (!refresh) return;
  if (groups) {
    renderHubGroups();
    loadModelGroups();
  } else {
    renderHubModels();
    loadHubModels();
  }
}

function renderHubGroups() {
  const term = hubSearch.value.trim().toLocaleLowerCase("ru");
  const matches = hubGroups.filter(({name}) => name.toLocaleLowerCase("ru").includes(term));
  byId("hub-presets").replaceChildren(...matches.map((group) => {
    const card = element("li", "hub-model hub-preset glass-panel");
    const models = element("ul");
    models.dataset.userContent = "";
    models.append(...group.models.map(({name}) => element("li", "", name)));
    const actions = element("div", "hub-model-actions");
    const {edit, remove} = hubEditButtons(group.name, () => openModelGroupForm(group));
    remove.onclick = () => confirmModelGroupDeletion(group);
    actions.append(edit, remove);
    card.append(modelGroupDetails(group, "h3"));
    if (group.models.length) card.append(models);
    card.append(actions);
    return card;
  }));
  setInlineFeedback(hubStatus, matches.length ? "" : hubGroups.length ? "Пресеты не найдены." : "Пресетов пока нет.");
}

async function loadModelGroups() {
  const request = ++modelGroupsRequest;
  const session = token;
  if (!hubGroups.length) setInlineFeedback(hubStatus, "Загрузка пресетов…");
  try {
    const groups = await api("hub/presets");
    if (request !== modelGroupsRequest || !sameSession(session) || !modelGroupsTab) return;
    hubGroups = groups;
    renderHubGroups();
  } catch (error) {
    if (request === modelGroupsRequest && sameSession(session) && modelGroupsTab) setInlineFeedback(hubStatus, error.message);
  }
}

const modelGroupForm = byId("model-group-form");
const modelGroupName = byId("model-group-name");
const modelGroupChoices = byId("model-group-choices");
const modelGroupStatus = byId("model-group-status");
const modelGroupSave = byId("model-group-save");
let editingModelGroup;

function syncModelGroupForm() {
  const count = checkedPresets("model-group-choices").length;
  modelGroupSave.disabled = !modelGroupName.value.trim() || !count || count > 100;
  setInlineFeedback(modelGroupStatus, count > 100 ? "Выберите не более 100 моделей." : "");
}

async function openModelGroupForm(group) {
  editingModelGroup = group;
  byId("model-group-title").textContent = group ? "Редактировать пресет" : "Создать пресет";
  modelGroupName.value = group?.name ?? "";
  modelGroupChoices.replaceChildren();
  modelGroupSave.disabled = true;
  setInlineFeedback(modelGroupStatus, "Загрузка моделей…");
  showModal("model-group-modal");
  modelGroupName.focus();
  const revision = modalRevision;
  try {
    const models = await api("hub/models");
    if (revision !== modalRevision) return;
    const selected = new Set(group?.models.map(({id}) => id));
    modelGroupChoices.replaceChildren(...models.map(({id, name, config_json}) => {
      const label = element("span", "", name + " · " + config_json.model);
      label.dataset.userContent = "";
      const chip = choiceChip("", selected.has(id), syncModelGroupForm);
      chip.firstChild.value = id;
      chip.lastChild.replaceWith(label);
      return chip;
    }));
    syncModelGroupForm();
    if (!models.length) setInlineFeedback(modelGroupStatus, "Сначала добавьте модель.");
  } catch (error) {
    if (revision === modalRevision) setInlineFeedback(modelGroupStatus, error.message);
  }
}

async function mutateModelGroup(button, method, group, data) {
  const session = token;
  const revision = modalRevision;
  button.disabled = true;
  if (data) modelGroupForm.inert = true;
  try {
    await api(group ? "hub/presets/" + group.id : "hub/presets", data, session, method);
    if (revision === modalRevision) showModal();
    if (sameSession(session) && modelGroupsTab) await loadModelGroups();
  } catch (error) {
    if (sameSession(session)) notify(error.message);
  } finally {
    button.disabled = false;
    if (data) {
      modelGroupForm.inert = false;
      if (revision === modalRevision) syncModelGroupForm();
    }
  }
}

function confirmModelGroupDeletion(group) {
  prepareDeleteConfirmation("Удалить пресет «" + group.name + "»?");
  const button = byId("confirm-delete");
  button.onclick = () => mutateModelGroup(button, "DELETE", group);
}

modelGroupName.oninput = () => {
  if (modelGroupChoices.childElementCount) syncModelGroupForm();
};
modelGroupForm.onsubmit = (event) => {
  event.preventDefault();
  if (modelGroupSave.disabled) return;
  const data = {name: modelGroupName.value.trim(), model_ids: checkedPresets("model-group-choices")};
  mutateModelGroup(modelGroupSave, editingModelGroup ? "PATCH" : "POST", editingModelGroup, data);
};
byId("hub-models-tab").onclick = () => selectHubTab(false);
byId("hub-presets-tab").onclick = () => selectHubTab(true);
byId("hub-add-preset").onclick = () => openModelGroupForm();

const hubChatInput = byId("hub-chat-input");
const hubChatFile = byId("hub-chat-file");
const hubChatStatus = byId("hub-chat-status");
const hubChatStream = byId("hub-chat-stream");
const hubChatModal = byId("hub-chat-modal");
const hubChatRecord = byId("hub-chat-record");
const hubChatConfirm = byId("hub-chat-confirm");
const hubChatTimeout = 240_000;
const hubChatEncoder = new TextEncoder();
const hubChatTokenWarning = 8000;


function hubChatText(text) {
  return LoomisI18n.stripEmoji(String(text ?? ""));
}

async function hubChatMedia(chat, attachment) {
  const path = attachment.kind === "generated"
    ? "chat-files/" + attachment.attachment_id
    : chat.path + "/media/" + attachment.attachment_id;
  const response = await apiFetch(path, {}, chat.token);
  if (!response.ok) throw new Error("Не удалось загрузить вложение.");
  return response.blob();
}

function hubChatAttachment(chat, attachment) {
  const row = element("div", "hub-chat-attachment");
  const download = element("button", "hub-chat-download");
  download.innerHTML = icon('<path d="M12 3v12m-5-5 5 5 5-5M5 16v4h14v-4"/>');
  download.append(element("span", "", "Скачать"));
  const name = element("span", "attachment-name", hubChatText(attachment.filename));
  name.title = attachment.filename;
  name.dataset.userContent = "";
  download.type = "button";
  download.onclick = async () => {
    try {
      const blob = await hubChatMedia(chat, attachment);
      if (hubChat !== chat) return;
      const url = URL.createObjectURL(blob);
      const link = element("a");
      link.href = url;
      link.download = attachment.filename;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      if (hubChat === chat) setInlineFeedback(hubChatStatus, error.message);
    }
  };
  const file = element("div", "attachment-chip hub-chat-file-card");
  file.append(name);
  if (attachment.kind === "generated") {
    file.append(element("small", "", new Intl.NumberFormat(document.documentElement.lang, {
      style: "unit", unit: "byte",
    }).format(attachment.size)));
  }
  file.append(download);
  row.append(file);
  if (attachment.kind === "image") {
    const image = element("img", "chat-thumbnail");
    image.alt = "Изображение во вложении";
    hubChatMedia(chat, attachment).then((blob) => {
      if (hubChat !== chat || !row.isConnected) return;
      const url = URL.createObjectURL(blob);
      image.onload = image.onerror = () => URL.revokeObjectURL(url);
      image.src = url;
      row.append(image);
    }).catch(() => {});
  }
  if (attachment.transcript) {
    const transcript = element("div", "hub-chat-content", hubChatText(attachment.transcript));
    transcript.dataset.userContent = "";
    row.append(element("strong", "", "Расшифровка аудио"), transcript);
  }
  return row;
}

function renderHubChat(chat, messages, localClear = false) {
  if (!localClear) {
    chat.history = messages.slice(-20);
    chat.lastMessageId = messages.at(-1)?.id;
  }
  const clearedThrough = hubChatClearMarkers.get(chat.path) ?? 0;
  messages = messages.filter(({id}) => id > clearedThrough);
  chat.hasVisibleMessages = messages.length > 0;
  byId("hub-chat-clear").disabled = !chat.hasVisibleMessages || chat.busy;
  const atBottom = isChatAtBottom(hubChatStream);
  const scrollTop = hubChatStream.scrollTop;
  const indicator = hubChatStream.querySelector(".typing-indicator");
  for (const child of [...hubChatStream.children]) if (child !== indicator) child.remove();
  const rows = messages.map((message) => {
    const own = message.role === "user";
    const row = element("article", own ? "chat-message own-message" : "chat-message");
    const sender = element("strong", "", own ? "Вы" : hubChatText(chat.name));
    if (!own) sender.dataset.userContent = "";
    const body = element("div", "message-body hub-chat-content");
    body.dataset.userContent = "";
    renderMarkdown(body, hubChatText(message.content));
    row.append(sender, body);
    for (const attachment of message.attachments_json) row.append(hubChatAttachment(chat, attachment));
    const metrics = element("div", "message-header");
    if (message.token_usage != null) {
      metrics.append(element("small", "", "Токены"), " " + statsNumber.format(message.token_usage) + " ");
    }
    if (message.latency_ms != null) {
      metrics.append(element("small", "", "Время ответа, мс"), " " + statsNumber.format(message.latency_ms));
    }
    if (metrics.hasChildNodes()) row.append(metrics);
    return row;
  });
  if (!rows.length) rows.push(emptyChatPlaceholder());
  if (indicator) indicator.before(...rows);
  else hubChatStream.append(...rows);
  hubChatStream.scrollTop = atBottom ? hubChatStream.scrollHeight : scrollTop;
}

function renderHubChatFiles(chat) {
  byId("hub-chat-files").replaceChildren(...chat.files.map((entry) => {
    const chip = element("span", "attachment-chip");
    animateAttachment(chip, entry);
    const name = element("span", "attachment-name", hubChatText(entry.file.name));
    name.title = entry.file.name;
    const remove = element("button", "attachment-remove", "×");
    name.dataset.userContent = "";
    chip.append(name, remove);
    remove.type = "button";
    remove.setAttribute("aria-label", "Удалить вложение");
    remove.onclick = () => {
      chat.files = chat.files.filter((item) => item !== entry);
      scheduleHubDraft(chat);
      renderHubChatFiles(chat);
      syncHubChat(chat);
    };
    remove.disabled = chat.busy;
    return chip;
  }));
}

function syncHubChat(chat) {
  if (chat !== hubChat) return;
  const recording = Boolean(chat.recording || chat.microphonePending || chat.finishingRecording);
  hubChatInput.disabled = byId("hub-chat-attach").disabled = chat.busy;
  byId("hub-chat-reset").disabled = byId("hub-chat-send").disabled = chat.busy || recording;
  byId("hub-chat-clear").disabled = chat.busy || !chat.hasVisibleMessages;
  hubChatRecord.disabled = chat.busy || Boolean(chat.microphonePending || chat.finishingRecording) || (!chat.recording && chat.files.length >= 8);
  renderTypingIndicator(hubChatStream, chat.typing ? LoomisI18n.translate("Печатает...") : "");
}

async function runHubChat(chat, pending, action, typing = false) {
  if (!chat || chat.busy) return;
  chat.busy = true;
  chat.typing = typing;
  if (typing) setChatSending(hubChatStream, true);
  syncHubChat(chat);
  renderHubChatFiles(chat);
  setInlineFeedback(hubChatStatus, pending);
  try {
    await action();
    if (hubChat === chat) setInlineFeedback(hubChatStatus);
  } catch (error) {
    if (hubChat === chat) setInlineFeedback(hubChatStatus, error.message || "Ошибка запроса");
  } finally {
    chat.busy = false;
    chat.typing = false;
    if (hubChat === chat) {
      setChatSending(hubChatStream, false);
      syncHubChat(chat);
      renderHubChatFiles(chat);
      hubChatInput.focus();
    }
  }
}

function hubDraftRequest(chat) {
  const signature = JSON.stringify({content: (chat.text || "").trim(), attachment_ids: chat.files.map(f => f.id)});
  return chat.request?.signature === signature ? chat.request.id : null;
}

function scheduleHubDraft(chat) {
  chat.dirty = true;
  if (chat.draftVersion == null) return;
  clearTimeout(chat.timer);
  chat.timer = setTimeout(() => void writeHubDraft(chat), 250);
}

function writeHubDraft(chat) {
  clearTimeout(chat.timer);
  if (chat.draftVersion == null) return Promise.resolve(!chat.localDraft);
  const session = chat.token;
  chat.writing = (chat.writing || Promise.resolve()).then(async () => {
    if (!sameSession(session)) return false;
    if (!chat.dirty) return true;
    const files = [...chat.files];
    const text = chat.text || "";
    const ids = files.map(f => f.id || null);
    const request_id = hubDraftRequest(chat);
    const reuse_files = files.length > 0 && files.length === chat.savedFiles?.length
      && files.every((item, i) => item === chat.savedFiles[i]);
    const form = new FormData();
    form.append("draft", JSON.stringify({version: chat.draftVersion, text, ids, request_id, reuse_files}));
    if (!reuse_files) for (const entry of files) form.append("file", entry.file);
    try {
      const saved = await api(chat.path + "/draft", form, session, "PUT");
      if (!sameSession(session)) return false;
      chat.draftVersion = saved.version;
      chat.savedFiles = files;
      chat.dirty = text !== (chat.text || "") || request_id !== hubDraftRequest(chat)
        || files.length !== chat.files.length || files.some((item, i) => item !== chat.files[i]);
      return !chat.dirty;
    } catch (error) {
      if (chat === hubChat) setInlineFeedback(hubChatStatus, error.message);
      return false;
    }
  });
  return chat.writing;
}

async function refreshHubChat(chat) {
  const session = chat.token;
  const messages = await api(chat.path + "/chat", undefined, session, "GET", undefined, undefined,
    response => { chat.localDraft = response.headers.get("X-Loomis-Local-Draft") === "1"; });
  if (hubChat === chat) renderHubChat(chat, messages);
  if (!chat.localDraft || chat.draftVersion != null || !sameSession(session)) return;
  const saved = await api(chat.path + "/draft", undefined, session);
  const files = await Promise.all(saved.files.map(async (meta, i) => {
    const response = await apiFetch(chat.path + "/draft/" + saved.version + "/" + i, {}, session);
    if (!response.ok) throw new Error(uiCopy("Вложение черновика изменилось.", "Draft attachment changed."));
    const blob = await response.blob();
    if (blob.size !== meta.size) throw new Error(uiCopy("Неполное вложение.", "Incomplete attachment."));
    return {file: new File([blob], meta.name), id: meta.id};
  }));
  if (!sameSession(session)) return;
  if (chat.dirty) {
    if (!saved.text && !saved.files.length) {
      chat.draftVersion = saved.version;
      scheduleHubDraft(chat);
    }
    return;
  }
  chat.draftVersion = saved.version;
  chat.text = saved.text;
  chat.files = files;
  chat.savedFiles = [...files];
  if (saved.request_id) {
    const body = {content: saved.text.trim(), attachment_ids: files.map(f => f.id)};
    chat.request = {signature: JSON.stringify(body), id: saved.request_id};
  }
  if (hubChat === chat) hubChatInput.value = chat.text;
}

function openHubChat(preset) {
  const key = JSON.stringify([activeProjectKey, preset.id]);
  let chat = hubChatDrafts.get(key);
  if (!chat) {
    chat = {path: "hub/models/" + preset.id, files: [], history: [], busy: false};
    hubChatDrafts.set(key, chat);
  }
  Object.assign(chat, {name: preset.name, token});
  hubChat = chat;
  hubChatInput.value = chat.text ?? "";
  byId("hub-chat-title").textContent = hubChatText(preset.name);
  showModal("hub-chat-modal");
  syncHubChat(chat);
  renderHubChatFiles(chat);
  runHubChat(chat, "Загрузка истории…", () => refreshHubChat(chat));
}

hubChatInput.addEventListener("input", () => {
  if (!hubChat) return;
  hubChat.text = hubChatInput.value;
  hubChat.revision = Symbol();
  scheduleHubDraft(hubChat);
});
byId("hub-chat-attach").onclick = () => hubChatFile.click();
function addHubChatFiles(chat, files) {
  if (chat !== hubChat || !chat || chat.busy || !files.length) return;
  if (chat.files.length + files.length + Number(Boolean(chat.recording || chat.microphonePending || chat.finishingRecording)) > 8) {
    setInlineFeedback(hubChatStatus, "Можно прикрепить до 8 файлов.");
    return;
  }
  chat.files.push(...files.map((file) => ({file})));
  scheduleHubDraft(chat);
  setInlineFeedback(hubChatStatus);
  renderHubChatFiles(chat);
  syncHubChat(chat);
}

hubChatFile.onchange = () => {
  addHubChatFiles(hubChat, Array.from(hubChatFile.files));
  hubChatFile.value = "";
};
bindFilePaste(hubChatModal, () => {
  const chat = hubChat;
  const active = () => chat && chat === hubChat && !chat.busy && !hubChatModal.inert;
  return active() ? {active, add: (files) => addHubChatFiles(chat, files)} : null;
});
hubChatRecord.onclick = () => {
  const chat = hubChat;
  if (!chat || hubChatRecord.disabled) return;
  recordMessage(chat, hubChatInput, hubChatRecord, (file) => {
    if (hubChat === chat) addHubChatFiles(chat, [file]);
    else if (chat.files.length < 8) { chat.files.push({file}); scheduleHubDraft(chat); }
  }, () => syncHubChat(chat));
};
hubChatModal.ondragover = (event) => {
  if (!event.dataTransfer.types.includes("Files")) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = hubChat && !hubChat.busy ? "copy" : "none";
  hubChatModal.classList.toggle("is-drop-target", event.dataTransfer.dropEffect === "copy");
};
hubChatModal.ondragleave = (event) => {
  if (!hubChatModal.contains(event.relatedTarget)) hubChatModal.classList.remove("is-drop-target");
};
hubChatModal.ondrop = (event) => {
  if (!event.dataTransfer.types.includes("Files")) return;
  event.preventDefault();
  hubChatModal.classList.remove("is-drop-target");
  addHubChatFiles(hubChat, Array.from(event.dataTransfer.files));
};
hubChatInput.onkeydown = (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
  event.preventDefault();
  byId("hub-chat-form").requestSubmit();
};
function estimateHubChatTokens(chat, content) {
  // Estimate text at four UTF-8 bytes per token and use file size before upload.
  const textBytes = (value) => hubChatEncoder.encode(value).length;
  let bytes = textBytes(content);
  for (const message of chat.history) {
    bytes += textBytes(message.content ?? "") + 16;
    for (const attachment of message.attachments_json) {
      bytes += textBytes(attachment.filename) +
        textBytes((attachment.transcript || attachment.text || "").slice(0, 240));
    }
  }
  for (const {file} of chat.files) {
    const media = /^(image|audio)\//.test(file.type);
    bytes += textBytes(file.name) + (media ? Math.ceil(file.size / 32) : file.size);
  }
  return Math.ceil(bytes / 4);
}

byId("hub-chat-form").onsubmit = async (event) => {
  event.preventDefault();
  const chat = hubChat;
  const content = hubChatInput.value.trim();
  if (!chat || byId("hub-chat-send").disabled || hubChatConfirm.open || (!content && !chat.files.length)) return;
  const submittedRevision = chat.revision;
  const files = [...chat.files];
  const session = chat.token;
  const estimated = estimateHubChatTokens(chat, content);
  if (estimated > hubChatTokenWarning) {
    const count = new Intl.NumberFormat(LoomisI18n.language).format(estimated);
    byId("hub-chat-confirm-message").textContent =
      `Запрос объёмный (~${count} токенов) и может потратить заметную часть баланса. Отправить?`;
    hubChatConfirm.returnValue = "";
    const closed = new Promise((resolve) => hubChatConfirm.addEventListener("close", resolve, {once: true}));
    hubChatConfirm.showModal();
    await closed;
    if (hubChat !== chat || hubChatConfirm.returnValue !== "send" || chat.revision !== submittedRevision) return;
  }
  runHubChat(chat, "", async () => {
    for (const entry of files) {
      if (entry.id) continue;
      const data = new FormData();
      data.append("file", entry.file);
      entry.id = (await api(chat.path + "/media", data, session)).attachment_id;
      if (!sameSession(session)) return;
    }
    const body = {content, attachment_ids: files.map((entry) => entry.id)};
    const signature = JSON.stringify(body);
    if (chat.request?.signature !== signature) chat.request = {signature, id: chatRequestId()};
    if (chat.request.conflict) {
      if (hubChat !== chat || !await confirmAction(uiCopy(
        "Ответ не подтверждён. Новый запрос может привести к повторному списанию. Отправить заново?",
        "The reply is unconfirmed. Sending a new request may incur another charge. Send again?"
      )) || hubChat !== chat || chat.revision !== submittedRevision || !sameSession(session)) return;
      chat.request = {signature, id: chatRequestId()};
    }
    if (chat.localDraft) {
      chat.dirty = true;
      if (!await writeHubDraft(chat) || !sameSession(session)) {
        throw new Error(uiCopy("Не удалось сохранить черновик. Сообщение не отправлено.",
          "Could not save the draft. Message was not sent."));
      }
    }
    try {
      await api(chat.path + "/chat", {...body, request_id: chat.request.id},
        session, "POST", AbortSignal.timeout(hubChatTimeout));
    } catch (error) {
      if (error.field === "hub_request") chat.request.conflict = true;
      throw error;
    }
    chat.request = null;
    chat.files = chat.files.filter((entry) => !files.includes(entry));
    if (chat.revision === submittedRevision) {
      chat.text = "";
      if (hubChat === chat) hubChatInput.value = "";
    }
    if (chat.localDraft) {
      chat.dirty = true;
      await writeHubDraft(chat);
    }
    if (hubChat === chat) await refreshHubChat(chat);
  }, true);
};
byId("hub-chat-clear").onclick = async () => {
  const chat = hubChat;
  if (!chat?.hasVisibleMessages || chat.busy) return;
  if (!await confirmAction("Очистить сообщения в чате? Память и контекст диалога сохранятся.") ||
      chat !== hubChat || chat.busy) return;
  hubChatClearMarkers.set(chat.path, chat.lastMessageId);
  renderHubChat(chat, [], true);
};

byId("hub-chat-reset").onclick = async () => {
  const chat = hubChat;
  if (!chat || byId("hub-chat-reset").disabled ||
      !await confirmAction("Сбросить историю и вложения этой сессии?") || chat !== hubChat || chat.busy) return;
  runHubChat(chat, "Сброс сессии…", async () => {
    clearTimeout(chat.timer);
    if (chat.writing) await chat.writing;
    if (!sameSession(chat.token)) return;
    await api(chat.path + "/chat", undefined, chat.token, "DELETE");
    chat.draftVersion = chat.localDraft ? 0 : undefined;
    chat.dirty = false;
    chat.savedFiles = [];
    if (sameSession(chat.token)) hubChatClearMarkers.delete(chat.path);
    chat.files = [];
    chat.request = null;
    chat.text = "";
    if (hubChat !== chat) return;
    hubChatInput.value = "";
    renderHubChat(chat, []);
  });
};

async function loadHubModels() {
  const revision = ++hubRequest;
  const session = token;
  if (!modelGroupsTab && !hubPresets.length) setInlineFeedback(hubStatus, "Загрузка моделей…");
  try {
    const [presets, leaderboard] = await Promise.all([
      api("hub/models"), api("hub/leaderboard"),
    ]);
    if (revision !== hubRequest || !sameSession(session)) return;
    hubPresets = presets;
    byId("welcome-models").textContent = presets.length;
    hubRatings = new Map(leaderboard.map((entry) => [entry.model_key, entry.reliability_score]));
    if (!modelGroupsTab) renderHubModels();
  } catch (error) {
    if (revision === hubRequest && sameSession(session) && !modelGroupsTab) setInlineFeedback(hubStatus, error.message);
  }
}

function showHubPage(open, shelf = workspaceShelf) {
  const oldShelf = workspaceShelf;
  workspaceShelf = shelf === "project" && !project ? "projects" : shelf;
  const pages = {home: "home-page", project: "project-page", projects: "project-library", games: "game-library", game: "game-workspace-page"};
  const hubPage = byId("hub-page");
  const oldHub = !hubPage.classList.contains("hidden");
  const visible = open ? hubPage : byId(pages[workspaceShelf]);
  if (componentDialog.open && !componentRequest?.current()) componentDialog.close();
  for (const id of [...Object.values(pages), "hub-page"]) byId(id).classList.toggle("hidden", byId(id) !== visible);
  const games = ["games", "game"].includes(workspaceShelf);
  byId("app-screen").dataset.shelf = workspaceShelf;
  byId("brand-home").setAttribute("aria-current", !open && workspaceShelf === "home" ? "page" : "false");
  byId("workspace-projects").setAttribute("aria-pressed", String(["projects", "project"].includes(workspaceShelf)));
  byId("workspace-games").setAttribute("aria-pressed", String(games));
  byId("project-list").hidden = games;
  byId("sidebar-game-list").hidden = !games;
  byId("new-project-button").hidden = games;
  byId("new-game-button").hidden = !games;
  syncProjectCollectionSelection();
  if ((open && !oldHub) || (oldShelf !== workspaceShelf && workspaceShelf !== "project")) {
    discardRecording(true);
    syncComposer();
  }
  syncSidebarRail();
  if (oldHub !== open || oldShelf !== workspaceShelf) {
    playPageTransition("hub-projects-morph", 200, visible);
  }
  byId("app-screen").dispatchEvent(new Event("loomis-page-changed"));
  const button = byId("hub-button");
  button.classList.toggle("shows-projects", open);
  const backLabel = games ? "К играм" : workspaceShelf === "home" ? "На главную" : "К проектам";
  LoomisI18n.setMessage(button.querySelector(".hub-nav-projects > span"), backLabel);
  button.title = LoomisI18n.translate(open ? backLabel : "Модели");
  button.setAttribute("aria-label", button.title);
  if (!open && workspaceShelf === "games" && (oldHub || oldShelf !== workspaceShelf)) {
    byId("app-screen").dispatchEvent(new Event("loomis-games-visible"));
  }
}

for (const name of ["projects", "games"]) {
  byId("workspace-" + name).onclick = () => {
    if (byId("app-screen").inert || byId("workspace-shelf-switch").hidden) return;
    closeContextMenu();
    const previous = workspaceShelf;
    showHubPage(false, name);
    if (name === "projects" && previous !== name) refreshProjectCollections();
    if (byId("sidebar").classList.contains("open")) {
      byId("sidebar").classList.remove("open");
      byId(name === "games" ? "game-mobile-menu" : "projects-mobile-menu").focus();
    }
  };
}

hubSearch.oninput = () => modelGroupsTab ? renderHubGroups() : renderHubModels();
byId("hub-button").onclick = () => {
  const open = byId("hub-page").classList.contains("hidden");
  const sidebar = document.querySelector(".sidebar");
  const mobile = sidebar.classList.contains("open");
  sidebar.classList.remove("open");
  showHubPage(open);
  if (open) selectHubTab(modelGroupsTab);
  else closeContextMenu();
  if (mobile) byId(open ? "hub-mobile-menu" : ({
    home: "home-mobile-menu", projects: "projects-mobile-menu", project: "mobile-menu", games: "game-mobile-menu", game: "game-workspace-mobile-menu",
  })[workspaceShelf]).focus();
};
function renderHomeActions() {
  const projects = projectsSnapshot || [];
  const attention = projects.filter(item => ["paused", "error", "blocked", "interrupted", "awaiting_approval", "review_pending"].includes(item.status));
  const recents = recentProjectIds().map(id => projects.find(item => item.id === id)).filter(Boolean);
  const recent = recents[0];
  const target = attention.find(item => item.id === recent?.id) || attention[0] || recent || projects.at(-1);
  const tile = byId("welcome-create");
  tile.dataset.userContent = "";
  tile.querySelector("strong").textContent = !target ? uiCopy("Создать проект", "Create project")
    : attention.length ? uiCopy("Требует внимания", "Needs attention") : uiCopy("Вернуться к проекту", "Return to project");
  tile.querySelector("small").textContent = target ? target.name + " · " + LoomisI18n.translate(projectCollectionStatus(target.status))
    : uiCopy("Сайт или приложение", "Website or app");
  if (target) tile.removeAttribute("aria-haspopup");
  else tile.setAttribute("aria-haspopup", "dialog");
  tile.onclick = !target ? openProjectModal : () => void selectProject(target).catch(error => notify(error.message));
  // Offer only real destinations. Folder access never starts or resumes work.
  const shortcuts = byId("home-shortcuts");
  const folder = byId("home-folder");
  const other = byId("home-switch");
  const running = p => ["running", "council", "finalizing"].includes(p.status);
  const alternate = [...attention, ...projects.filter(running), ...recents]
    .find(item => item && item.id !== target?.id);
  const folderTarget = target?.workspace_missing ? null : target;
  folder.hidden = !folderTarget;
  folder.querySelector("span").textContent = uiCopy("Папка проекта", "Project folder");
  folder.title = folderTarget?.name || "";
  folder.onclick = folderTarget ? () => revealProjectFolder(folderTarget.id) : null;
  other.hidden = !alternate;
  other.querySelector("span").textContent = alternate ?
    LoomisI18n.translate(projectCollectionStatus(alternate.status)) + " · " + alternate.name : "";
  other.title = alternate?.name || "";
  other.onclick = alternate ? () => void selectProject(alternate).catch(error => notify(error.message)) : null;
  shortcuts.hidden = !folderTarget && !alternate;
  const summary = byId("home-summary");
  const active = projects.filter(running).length;
  summary.dataset.userContent = "";
  summary.textContent = projects.length
    ? uiCopy("В работе", "In progress") + " · " + active + "    /    " + uiCopy("Ждут решения", "Need attention") + " · " + attention.length
    : uiCopy("Продолжите работу или начните что-то новое.", "Pick up where you left off or start something new.");
}

// The walkthrough uses illustration-only SVG. It never clicks live controls,
// reads a user project, writes a file or contacts a provider.
function starterScenes() {
  const t = uiCopy;
  const icons = {
    bot: "M12 3v4m-2-4h4M5 7h14q2 0 2 2v9q0 2-2 2H5q-2 0-2-2V9q0-2 2-2M8 12v2m8-2v2M1 12v3m22-3v3",
    folder: "M3 19V6a1 1 0 0 1 1-1h6l2 3h8a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1M12 11v6m-3-3h6",
    team: "M8 4a3.5 3.5 0 1 0 .01 7A3.5 3.5 0 0 0 8 4M2 20v-1a6 5 0 0 1 12 0v1M16 4a3.5 3.5 0 0 1 0 7m1 3q5 1 5 6",
    pen: "M4 20l1-5L17 3q1-1 2 0l2 2q1 1 0 2L9 19ZM15 5l4 4M13 20h8",
    play: "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M10 8l6 4-6 4Z",
    search: "M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0m-2 6 6 6M6.5 10l2.5 2.5 5-5"
  };
  const pad = "M8 6h8c3 0 4 2 5 6l1 5c.4 3-2 4-4 2l-3-3H9l-3 3c-2 2-4.4 1-4-2l1-5q1-6 5-6ZM6 11h4m-2-2v4m7-1h.1m2-2h.1";
  // A step has two entry points only when both lead to the same action.
  return [
    {icon: icons.bot, title: t("Добавьте модель", "Add a model"),
      direct: t("Откройте «Модели» и нажмите «Добавить модель».",
                "Open Models and click Add a model."),
      home: t("Нажмите «Настроить модели», затем «Добавить модель».",
              "Click Set up models, then Add a model.")},
    {icon: icons.folder, title: t("Создайте проект", "Start a project"),
      direct: t("Нажмите «Создать проект». Введите имя и проверьте папку.",
                "Click Create project. Enter a name and check the folder."),
      home: t("На главной нажмите «Создать проект» и укажите имя.",
              "Click Create project on Home and enter a name."),
      game: {icon: pad, title: t("Создайте игру", "Start a game"),
        direct: t("Откройте «Игры» → «Создать игру». Выберите движок.",
                  "Open Games → Create game. Pick an engine."),
        home: t("На главной нажмите «Создать игру». Выберите движок.",
                "Click Create game on Home and pick an engine.")}},
    {icon: icons.team, title: t("Выберите помощника", "Choose an assistant"),
      direct: t("Выберите помощника «Из моделей» и создайте проект.",
                "Choose From models, pick an assistant and create the project."),
      game: {direct: t("Выберите помощника «Из моделей» и создайте игру.",
                       "Choose From models, pick an assistant and create the game.")}},
    {icon: icons.pen, title: t("Опишите задачу", "Describe the task"),
      direct: t("Напишите ТЗ. Добавьте уточнение в заметки и прикрепите файл.",
                "Write a brief, add a note and attach a file."),
      gameNote: t("Пример для сайта. В игре нажмите «Перейти к плану».",
                  "Website example. In a game, click Review the plan.")},
    {icon: icons.play, title: t("Проверьте план", "Review the plan"),
      direct: t("Нажмите «Запустить разработку» и проверьте план.",
                "Click Start development and review the plan."),
      game: {title: t("Соберите игру", "Build the game"),
             direct: t("Проверьте план. Затем «К разработке» → «Собрать игру».",
                       "Review and approve the plan, then build the game.")}},
    {icon: icons.search, title: t("Проверьте результат", "Check the result"),
      direct: t("Откройте папку. Если всё верно, завершите проект.",
                "Check the files, then complete the project."),
      home: t("Нажмите «Папка проекта». Затем вернитесь к проекту.",
              "Open Project folder, then return to the project to finish."),
      game: {title: t("Проверьте игру", "Test the game"),
             direct: t("Откройте игру в Godot и проверьте её клавишей F5.",
                       "Open the game in Godot. Press F5 to test it first.")}}
  ];
}

// Recordings contain only the demonstration profile. No API, model or native
// actions are dispatched by the player, even when the viewer clicks a field.
function playStarterScene(dialog, number, title, reduced) {
  const find = selector => dialog.querySelector(selector);
  const stage = find(".tour-player");
  const video = document.createElement("video");
  const play = find("[data-pause]");
  const replay = find("[data-replay]");
  const seek = find("[data-seek]");
  const clock = find("[data-time]");
  const error = find(".tour-error");
  const source = "/static/tour/" + (LoomisI18n.language === "en" ? "en" : "ru") + "-" + number;
  const controller = new AbortController();
  const {signal} = controller;
  function on(node, event, fn) { node.addEventListener(event, fn, {signal}); }
  video.className = "tour-screen";
  video.muted = true;
  video.playsInline = true;
  video.disablePictureInPicture = true;
  video.preload = "metadata";
  video.setAttribute("aria-label", title);
  video.poster = source + ".webp";
  video.src = source + ".webm";
  stage.replaceChildren(video);
  error.hidden = true;
  const stamp = seconds => Math.floor(seconds / 60) + ":" + String(Math.floor(seconds % 60)).padStart(2, "0");
  let raf;
  function progress() {
    const duration = Number.isFinite(video.duration) ? video.duration : 0;
    const elapsed = video.currentTime;
    seek.disabled = !duration || !video.readyState;
    seek.max = duration || 1;
    seek.value = elapsed;
    seek.style.setProperty("--played", (duration ? 100 * elapsed / duration : 0) + "%");
    const label = stamp(video.ended ? Math.ceil(duration) : elapsed) + " / " + stamp(Math.ceil(duration));
    if (clock.textContent !== label) {
      clock.textContent = label;
      seek.setAttribute("aria-valuetext", label);
    }
  }
  function update() {
    progress();
    if (!video.paused && !video.ended) raf = requestAnimationFrame(update);
  }
  function sync() {
    const paused = video.paused || video.ended;
    play.ariaLabel = play.title = paused ? uiCopy("Воспроизвести", "Play") : uiCopy("Пауза", "Pause");
    play.dataset.playing = String(!paused);
    cancelAnimationFrame(raf);
    update();
  }
  function failed() {
    if (signal.aborted) return;
    error.textContent = uiCopy("Видео не загрузилось. Нажмите «Повторить».", "Video unavailable. Click Replay to retry.");
    error.hidden = false;
    sync();
  }
  function start(rewind = false) {
    error.hidden = true;
    if (video.error) video.load();
    else if (rewind || video.ended) video.currentTime = 0;
    video.play().catch(reason => {
      if (signal.aborted || reason.name === "AbortError") return;
      if (reason.name === "NotAllowedError") sync();
      else failed();
    });
  }
  function toggle() {
    if (video.paused || video.ended) start();
    else video.pause();
  }
  replay.ariaLabel = replay.title = uiCopy("Повторить", "Replay");
  seek.ariaLabel = uiCopy("Позиция в видео", "Video position");
  on(play, "click", toggle);
  on(video, "click", toggle);
  on(replay, "click", () => start(true));
  on(seek, "input", () => {
    if (Number.isFinite(video.duration)) video.currentTime = seek.valueAsNumber;
    progress();
  });
  on(video, "error", failed);
  for (const event of ["play", "pause", "ended", "loadedmetadata", "seeked"]) on(video, event, sync);
  on(document, "visibilitychange", () => { if (document.hidden) video.pause(); });
  on(dialog, "keydown", event => {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.code === "Space" && (event.target === dialog || event.target === seek)) {
      event.preventDefault();
      if (!event.repeat) toggle();
      return;
    }
    // Keep fine pointer seeking while making individual key presses useful.
    if (![dialog, play, seek].includes(event.target) || seek.disabled) return;
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const delta = (event.key === "ArrowRight" ? 1 : -1) * (event.shiftKey ? 5 : 1);
    video.currentTime = Math.max(0, Math.min(video.duration, video.currentTime + delta));
    progress();
  });
  sync();
  if (!reduced && !document.hidden) start();
  return () => {
    controller.abort();
    cancelAnimationFrame(raf);
    video.pause();
    video.removeAttribute("src");
    video.load();
    video.remove();
  };
}

// A dialog's close event is queued. A new opening can already own the player
// when that event arrives, so dispose the previous clip on every paint.
let stopStarterDemo;
function openStarterGuide() {
  const dialog = byId("starter-guide");
  if (dialog.open || !activeProjectKey || !token) return;
  const account = activeProjectKey;
  const slides = starterScenes();
  let step = 0;
  const next = dialog.querySelector("[data-next]");
  const prev = dialog.querySelector("[data-prev]");
  const close = dialog.querySelector("[data-close]");
  const expand = dialog.querySelector("[data-expand]");
  const slide = dialog.querySelector(".guide-slide");
  const track = dialog.querySelector(".guide-track");
  const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
  let game = false;
  const fromHome = new Set();
  const kind = dialog.querySelector("[data-kind]");
  const route = dialog.querySelector("[data-route]");
  function configure(group, label, labels, choose) {
    group.setAttribute("aria-label", label);
    group.querySelectorAll("button").forEach((button, index) => {
      button.textContent = labels[index];
      button.onclick = () => {
        if (button.getAttribute("aria-pressed") === "true") return;
        choose(button.value);
        paint();
      };
    });
  }
  configure(kind, uiCopy("Что создаём", "What to create"),
    [uiCopy("Проект", "Project"), uiCopy("Игра", "Game")], value => { game = value === "game"; });
  configure(route, uiCopy("Откуда начать", "Where to start"),
    [uiCopy("Напрямую", "Direct"), uiCopy("С главной", "Home")],
    value => { if (value === "home") fromHome.add(step); else fromHome.delete(step); });
  function select(group, visible, value) {
    group.hidden = !visible;
    for (const button of group.querySelectorAll("button")) {
      button.setAttribute("aria-pressed", String(button.value === value));
    }
  }
  const tabs = slides.map((_, index) => {
    const button = element("button", "", "");
    button.type = "button";
    button.onclick = () => { if (index !== step) { step = index; paint(); } };
    return button;
  });
  track.replaceChildren(...tabs);
  function enlarge(value) {
    dialog.classList.toggle("tour-expanded", value);
    expand.ariaLabel = expand.title = value ? uiCopy("Свернуть видео", "Shrink video") : uiCopy("Увеличить видео", "Enlarge video");
    expand.setAttribute("aria-pressed", String(value));
  }
  function paint() {
    const entry = slides[step];
    const gameView = game && Boolean(entry.game);
    const variant = gameView ? entry.game : entry;
    const path = variant.icon ?? entry.icon;
    const title = variant.title ?? entry.title;
    const shortcut = Boolean(variant.home) && fromHome.has(step);
    const copy = shortcut ? variant.home : (game && entry.gameNote) || variant.direct;
    const clip = String(step + 1) + (gameView ? "-game" : "") + (shortcut ? "-home" : "");
    select(kind, Boolean(entry.game), gameView ? "game" : "project");
    select(route, Boolean(variant.home), shortcut ? "home" : "direct");
    byId("guide-heading").textContent = title;
    slide.querySelector("p").textContent = copy;
    dialog.querySelector(".guide-art").innerHTML = icon('<path d="' + path + '"/>');
    dialog.querySelector(".guide-number").textContent = String(step + 1).padStart(2, "0") + " / " + String(slides.length).padStart(2, "0");
    tabs.forEach((button, i) => {
      const label = (game && slides[i].game?.title) || slides[i].title;
      button.title = button.ariaLabel = (i + 1) + ". " + label;
      button.classList.toggle("seen", i <= step);
      if (step === i) button.setAttribute("aria-current", "step");
      else button.removeAttribute("aria-current");
    });
    stopStarterDemo?.();
    stopStarterDemo = playStarterScene(dialog, clip, title, reduced);
    if (step === 0 && document.activeElement === prev) next.focus();
    prev.disabled = step === 0;
    next.textContent = step === slides.length - 1 ? uiCopy("Всё понятно", "Got it") : uiCopy("Далее", "Next");
    if (!reduced) slide.animate([{opacity: 0, transform: "translateY(6px)"}, {opacity: 1, transform: "none"}], {duration: 240, easing: "ease-out"});
  }
  async function finish() {
    if (next.disabled) return;
    next.disabled = true;
    if (!reduced) await dialog.animate([{opacity: 1}, {opacity: 0, transform: "translateY(8px)"}], {duration: 210}).finished.catch(() => {});
    if (dialog.onclose !== onClose) return;
    next.disabled = false;
    if (!dialog.open || activeProjectKey !== account) return;
    dialog.close();
    localStorage.setItem(account + ":guide", "done");
    if (workspaceShelf === "home" && byId("welcome-widgets").inert) {
      byId("lighter-toggle").dispatchEvent(new CustomEvent("lighterrestore", {detail: true}));
    }
  }
  function onClose() {
    if (dialog.open) return;
    stopStarterDemo?.();
    stopStarterDemo = undefined;
    enlarge(false);
  }
  dialog.onclose = onClose;
  next.disabled = false;
  enlarge(false);
  expand.onclick = () => enlarge(!dialog.classList.contains("tour-expanded"));
  close.ariaLabel = close.title = uiCopy("Закрыть", "Close");
  close.onclick = finish;
  dialog.oncancel = event => {
    event.preventDefault();
    if (dialog.classList.contains("tour-expanded")) enlarge(false);
    else void finish();
  };
  prev.textContent = uiCopy("Назад", "Back");
  prev.onclick = () => { if (step) { step--; paint(); } };
  next.onclick = () => { if (step + 1 === slides.length) void finish(); else { step++; paint(); } };
  dialog.showModal();
  paint();
  dialog.querySelector("[data-pause]").focus();
}

byId("guide-open").onclick = openStarterGuide;
byId("welcome-models-open").onclick = () => byId("hub-button").click();
byId("hub-add").onclick = () => openHubForm();
hubForm.onsubmit = async (event) => {
  event.preventDefault();
  const data = new FormData(hubForm);
  const button = event.submitter;
  const type = data.get("provider");
  const provider = type.toLowerCase();
  const config = {model: data.get("model").trim()};
  if (cliProviders.has(provider)) {
    const command = cliCommands[provider];
    if (command && (editingPreset?.adapter_type !== type || (!editingPreset.config_json.command_template && provider !== "codex"))) {
      config.command_template = command;
    }
  }
  if (data.has("base_url")) {
    config.base_url = data.get("base_url").trim();
    const key = data.get("api_key").trim();
    if (key) config.api_key = key;
  }
  const revision = modalRevision;
  const session = token;
  const preset = editingPreset;
  button.disabled = true;
  try {
    await api(preset ? "hub/models/" + preset.id : "hub/models", {
      name: data.get("name").trim(),
      adapter_type: type,
      agent_role_type: data.get("agent_role_type"),
      config_json: config,
    }, session, preset ? "PATCH" : "POST");
    if (!preset && sameSession(session) && (revision === modalRevision || hubDraft?.revision === revision)) {
      hubDraft = undefined;
    }
    if (revision === modalRevision) showModal();
    if (sameSession(session)) await loadHubModels();
  } catch (error) {
    if (sameSession(session)) notify(error.message);
  } finally {
    button.disabled = false;
  }
};

function openProjectFolderPicker(returnTo) {
  if (!project) return;
  const selected = project;
  const form = byId("project-folder-form");
  const input = byId("project-folder-input");
  const browse = byId("project-folder-browse");
  const status = form.querySelector("[role=status]");
  const submit = form.querySelector("[type=submit]");
  input.value = "";
  setInlineFeedback(status, "");
  submit.disabled = browse.disabled = false;
  browse.classList.add("hidden");
  showModal("project-folder-modal");
  const revision = modalRevision;
  const active = () => selected === project && revision === modalRevision;
  desktopSessionAPI.then((native) => {
    if (active()) browse.classList.toggle("hidden", typeof native?.select_folder !== "function");
  });
  browse.onclick = async () => {
    try {
      const path = await window.pywebview.api.select_folder();
      if (active() && path) input.value = path;
    } catch (error) {
      if (active()) setInlineFeedback(status, error.message);
    }
  };
  form.onsubmit = async (event) => {
    event.preventDefault();
    submit.disabled = browse.disabled = true;
    setInlineFeedback(status, "");
    try {
      const result = await api("projects/" + selected.id + "/workspace", {path: input.value.trim()});
      if (selected !== project) return;
      Object.assign(project, result);
      renderProjectTitle();
      renderProjectControls();
      if (active()) showModal(returnTo);
      if (gitCommitsVisible()) loadGitCommits();
      syncCompletionScreen();
    } catch (error) {
      if (active()) setInlineFeedback(status, error.message);
    } finally {
      if (active()) submit.disabled = browse.disabled = false;
    }
  };
}

byId("project-bind-folder").onclick = () => openProjectFolderPicker();
byId("cycle-bind-folder").onclick = () => openProjectFolderPicker("workspace-cycle-modal");
byId("completion-bind-folder").onclick = () => openProjectFolderPicker();

async function revealProjectFolder(projectId) {
  const session = token;
  if (!session) return;
  try {
    const native = window.pywebview?.api ?? await desktopSessionAPI;
    if (!sameSession(session)) return;
    if (typeof native?.project_open_local_folder === "function") {
      const result = await native.project_open_local_folder(projectId);
      if (result?.ok || !sameSession(session)) return;
      if (result?.code !== "not_windows") {
        throw new Error(result?.error || "Не удалось открыть папку проекта.");
      }
    }
    // Browser/non-Windows compatibility. Never retry a failed or uncertain
    // native launch; that could open the same folder a second time.
    await api(`projects/${projectId}/open-folder`, undefined, session, "POST");
  } catch (error) {
    if (sameSession(session)) notify(error.message);
  }
}

function openProjectFolder() {
  if (project?.workspace_missing) return openProjectFolderPicker();
  if (project) return revealProjectFolder(project.id);
}

function statsFormat(value) {
  return value == null ? "—" : new Intl.NumberFormat(document.documentElement.lang).format(value);
}

function durationFormat(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  const total = Math.round(seconds);
  const parts = [Math.floor(total / 3600), Math.floor(total / 60) % 60, total % 60];
  return parts.map((part) => String(part).padStart(2, "0")).join(":");
}

async function completionStats(id) {
  const [stats, commits] = await Promise.all([
    api(`projects/${id}/stats`),
    api(`projects/${id}/commits`).catch(() => null),
  ]);
  return {stats, commits};
}

function renderCompletionTeam(target, {agents, completed_steps}) {
  const names = agents.map(({name}) => name);
  const visibleNames = names.slice(0, 3).join(", ");
  const others = names.length > 3 ? ` +${names.length - 3}` : "";
  const roster = element("span", "completion-team-roster", visibleNames + others);
  roster.dataset.userContent = "";
  roster.title = names.join(", ");
  target.replaceChildren(
    element("span", "", "Агентов"), ` ${statsFormat(agents.length)} / `,
    element("span", "", "Шагов"), ` ${statsFormat(completed_steps)}`,
    roster,
  );
}

const completionLighterPrefix = "loomis_lighter_closed_";

function closedCompletionLighterIds() {
  const saved = desktopPreferences.closedCompletionLighters;
  if (Array.isArray(saved)) return saved.map(String);
  return Object.keys(localStorage)
    .filter(key => key.startsWith(completionLighterPrefix) && localStorage.getItem(key) === "1")
    .map(key => key.slice(completionLighterPrefix.length));
}

function rememberCompletionLighter(id, closed) {
  const ids = new Set(closedCompletionLighterIds());
  const key = completionLighterPrefix + id;
  if (closed) {
    ids.add(id);
    localStorage.setItem(key, "1");
  } else {
    ids.delete(id);
    localStorage.removeItem(key);
  }
  return saveDesktopPreferences({closedCompletionLighters: [...ids]});
}

function syncCompletionScreen() {
  const scene = byId("completion-scene");
  const active = project?.status === "completed";
  const id = active ? String(project.id) : "";
  const page = byId("project-page");
  const changed = scene.dataset.project !== id;
  scene.dataset.project = id;
  const showChat = active && scene.dataset.chat === id;
  const showScene = active && !showChat;
  byId("back-to-completion").hidden = !showChat;
  scene.inert = !showScene;
  page.classList.toggle("is-completed", showScene);
  for (const panel of page.children) {
    if (panel !== scene) panel.inert = showScene;
  }
  if (active) byId("completion-name").textContent = project.name;
  if (!changed) return;
  delete scene.dataset.chat;
  scene.classList.remove("completion-lit", "completion-out");
  const verdict = byId("completion-verdict");
  verdict.textContent = uiCopy("Проект завершён", "Project completed");
  const release = byId("completion-release");
  release.hidden = true;
  release.textContent = "";
  const closed = active && closedCompletionLighterIds().includes(id);
  scene.classList.toggle("completion-closed", closed);
  const actions = byId("completion-actions");
  actions.inert = !closed;
  byId("completion-extinguish").disabled = closed;
  if (!active) return;
  if (!byId("workspace-cycle-modal").inert) showModal();
  const current = selection;
  for (const metric of ["time", "commits", "tokens", "team"]) byId("completion-" + metric).textContent = "—";
  completionStats(project.id).then(({stats, commits}) => {
    if (current !== selection || scene.dataset.project !== id) return;
    if (stats.local_acceptance) {
      verdict.textContent = uiCopy("Сборка и SQL проверены. Полная приёмка не подтверждена. Подробности в чате.",
        "Build and SQL verified. Full acceptance is unconfirmed. See chat for details.");
    }
    if (stats.release_dir && !project.workspace_missing) {
      release.textContent = uiCopy("Сборка в папке проекта · ", "Build in project folder · ") + stats.release_dir;
      release.hidden = false;
    }
    byId("completion-time").textContent = durationFormat(stats.duration_seconds);
    byId("completion-commits").textContent = `${statsFormat(commits?.length)} / ${statsFormat(stats.completed_steps)}`;
    byId("completion-tokens").textContent = statsFormat(stats.total_tokens);
    renderCompletionTeam(byId("completion-team"), stats);
  }).catch((error) => {
    if (scene.dataset.project === id) notify(error.message);
  });
}

function confirmCompletionAction() {
  const id = project.id;
  const button = byId("completion-confirm-button");
  button.disabled = false;
  showModal("completion-confirm-modal");
  const revision = modalRevision;
  const current = selection;
  const statusVersion = statusRevision;
  button.onclick = async () => {
    button.disabled = true;
    try {
      const {status} = await api(`projects/${id}/actions`, {action: "confirm_completion"});
      if (revision === modalRevision) showModal();
      if (current === selection && statusVersion === statusRevision) setStatus(status);
    } catch (error) {
      if (revision === modalRevision) {
        button.disabled = false;
        notify(error.message);
      }
    }
  };
}

byId("review-folder").onclick = openProjectFolder;
byId("review-complete").onclick = confirmCompletionAction;
byId("completion-scene").addEventListener("lighterclosed", (event) => {
  rememberCompletionLighter(event.currentTarget.dataset.project, true);
});
byId("completion-home").onclick = openDashboard;
byId("completion-stats").onclick = () => byId("stats-button").onclick();
byId("completion-return").onclick = () => {
  const scene = byId("completion-scene");
  scene.dataset.chat = scene.dataset.project;
  syncCompletionScreen();
  selectView("team");
  byId("message-input").focus();
};
byId("back-to-completion").onclick = () => {
  delete byId("completion-scene").dataset.chat;
  syncCompletionScreen();
  byId("completion-return").focus();
};

const statsNumber = new Intl.NumberFormat("ru");

function renderAgentStatsTable(body, agents, {showModel = false} = {}) {
  if (!agents.length) {
    body.append(element("p", "hint", "В проекте пока нет агентов."));
    return;
  }
  const table = element("table", "stats-table");
  const header = table.createTHead().insertRow();
  for (const title of ["Нейросеть", "Токены", "Доля выполненных задач"]) {
    const column = element("th", "", title);
    column.scope = "col";
    header.append(column);
  }
  const rows = table.createTBody();
  for (const agent of agents) {
    const row = rows.insertRow();
    const label = agent.name || LoomisI18n.translate("Модель") + " #" + agent.agent_id;
    const name = element("th", "", label);
    if (showModel && agent.model) name.append(" · ", element("code", "", agent.model));
    name.dataset.userContent = "";
    name.scope = "row";
    row.append(name);
    row.insertCell().textContent = Number.isFinite(agent.tokens)
      ? (agent.tokens_unknown ? "≥ " : "") + statsNumber.format(agent.tokens) : "—";
    const cell = row.insertCell();
    if (!Number.isFinite(agent.contribution_percent)) {
      cell.textContent = "—";
      continue;
    }
    const bar = element("progress");
    bar.max = 100;
    bar.value = agent.contribution_percent;
    bar.setAttribute("aria-label", LoomisI18n.translate("Доля выполненных задач") + ": " + label);
    cell.append(statsNumber.format(agent.contribution_percent) + " %", bar);
  }
  body.append(table);
}

function openStatsModal() {
  showModal("stats-modal");
  const body = byId("stats-body");
  LoomisI18n.setMessage(body, "Загрузка статистики…");
  return body;
}

function renderActiveWorkspaceStats(body, stats) {
  const total = element("p", "stats-total");
  const count = Number.isFinite(stats.total_tokens) ? statsNumber.format(stats.total_tokens) : "—";
  total.append(element("strong", "", (stats.usage_unknown && Number.isFinite(stats.total_tokens) ? "≥ " : "") + count),
    " токенов по проекту");
  body.replaceChildren(total);
  renderAgentStatsTable(body, stats.agents);
}

byId("stats-button").onclick = async () => {
  if (!project) return;
  const body = openStatsModal();
  const revision = modalRevision;
  try {
    const selected = project;
    const current = selection;
    const completed = selected.status === "completed";
    const {stats, commits} = completed ? await completionStats(selected.id)
      : {stats: await api(`projects/${selected.id}/stats`)};
    if (revision !== modalRevision || current !== selection) return;
    if (completed) {
      const total = element("p", "stats-total");
      total.append(element("strong", "", statsFormat(stats.total_tokens)), " ", element("span", "", "Токены"));
      body.replaceChildren(total);
      const summary = element("dl", "completion-stats-summary");
      for (const [label, value] of [
        ["Время вызовов агентов", durationFormat(stats.duration_seconds)],
        ["Выполнено коммитов / шагов", `${statsFormat(commits?.length)} / ${statsFormat(stats.completed_steps)}`],
      ]) {
        const metric = element("dd", "", value);
        metric.dataset.numeric = "";
        summary.append(element("dt", "", label), metric);
      }
      const team = element("dd");
      renderCompletionTeam(team, stats);
      summary.append(element("dt", "", "Команда проекта"), team);
      const links = element("div", "review-actions");
      const folder = element("button", "button secondary", selected.workspace_missing
        ? "Указать папку проекта на ПК" : "Открыть в Проводнике");
      folder.type = "button";
      folder.onclick = openProjectFolder;
      folder.title = selected.workspace_path || "";
      links.append(folder);
      const repository = selected.git_repo_url && URL.canParse(selected.git_repo_url)
        ? new URL(selected.git_repo_url) : null;
      if (repository?.protocol === "https:" && repository.hostname === "github.com") {
        const github = element("a", "button secondary", "GitHub");
        github.href = repository.href;
        github.target = "_blank";
        github.rel = "noopener noreferrer";
        links.append(github);
      }
      if (selected.auto_push_mode === "manual_finish" && selected.git_repo_url) {
        const push = element("button", "button secondary", "Push в Git");
        push.type = "button";
        push.onclick = async () => {
          push.disabled = true;
          try {
            if (current === selection) await byId("git-push").onclick();
          } finally {
            push.disabled = false;
          }
        };
        links.append(push);
      }
      body.append(summary, links);
      if (commits?.length) {
        const history = element("details", "completion-stats-history");
        const list = element("ol");
        for (const commit of commits) {
          const item = element("li");
          item.dataset.userContent = "";
          item.append(element("code", "", commit.short_hash), " ", commit.message);
          list.append(item);
        }
        history.append(element("summary", "", "История коммитов"), list);
        body.append(history);
      }
      renderAgentStatsTable(body, stats.agents, {showModel: true});
    } else {
      renderActiveWorkspaceStats(body, stats);
    }
  } catch (error) {
    if (revision === modalRevision) LoomisI18n.setMessage(body, error.message);
  }
};

byId("logout-button").onclick = () => {
  if (token) showModal("logout-modal");
};

byId("logout-confirm").onclick = async (event) => {
  if (!token) return;
  event.currentTarget.disabled = true;
  const button = event.currentTarget;
  try {
    await refreshInFlight?.catch(() => {});
    if (!token) return;
    await api("auth/logout", refreshToken ? {refresh_token: refreshToken} : undefined, token, "POST");
    await clearSession();
  } catch (error) {
    notify(error.message);
  } finally {
    button.disabled = false;
  }
};

async function clearSession() {
  showModal();
  clearTimeout(refreshTimer);
  refreshInFlight = undefined;
  refreshToken = null;
  sessionTokens.clear();
  token = null;
  for (const {spec} of projectDrafts.values()) clearTimeout(spec.timer);
  projectDrafts.clear();
  hubChatDrafts.clear();
  hubChatClearMarkers.clear();
  projectDraft = hubDraft = undefined;
  githubUsername = null;
  defaultProjectsDir = "";
  telegramId = null;
  showTelegramCode();
  stopGitHubDevice();
  hubPresets = [];
  hubGroups = [];
  hubRatings.clear();
  hubSearch.value = "";
  byId("hub-presets").replaceChildren();
  selectHubTab(false, false);
  renderHubModels();
  showHubPage(false);
  localStorage.removeItem(sessionKey);
  localStorage.removeItem(refreshKey);
  const cleared = writeDesktopSession(null);
  stopProviderAuth();
  selectProject(undefined);
  for (const metric of ["models", "projects", "tokens", "completed"]) byId("welcome-" + metric).textContent = "—";
  delete byId("welcome-dashboard").dataset.projectCount;
  showWorkspace(false);
  await cleared;
}

async function restoreSession() {
  try {
    const bridge = await desktopSessionAPI;
    try {
      const saved = await bridge?.load_preferences();
      desktopPreferences = {...saved, ...desktopPreferences};
      const {theme, sidebar_collapsed, homeLighterOpen, closedCompletionLighters} = desktopPreferences;
      if (theme === "dark" || theme === "light") setTheme(theme);
      if (typeof sidebar_collapsed === "boolean") sidebarPreference = String(sidebar_collapsed);
      syncSidebarRail();
      if (typeof homeLighterOpen === "boolean") {
        localStorage.setItem(homeLighterKey, String(homeLighterOpen));
        homeLighterToggle.setAttribute("aria-expanded", String(homeLighterOpen));
        homeLighterToggle.dispatchEvent(new CustomEvent("lighterrestore", {detail: homeLighterOpen}));
      } else if (localStorage.getItem(homeLighterKey) !== null && bridge) {
        saveDesktopPreferences({homeLighterOpen: localStorage.getItem(homeLighterKey) === "true"});
      }
      if (!Array.isArray(closedCompletionLighters) && bridge) {
        const ids = closedCompletionLighterIds();
        if (ids.length) saveDesktopPreferences({closedCompletionLighters: ids});
      }
    } catch (error) {
      notify(error.message);
    }
    const accessToken = localStorage.getItem(sessionKey);
    const saved = accessToken
      ? {access_token: accessToken, refresh_token: localStorage.getItem(refreshKey)}
      : await bridge?.load_session();
    if (saved) await signIn(typeof saved === "string" ? {access_token: saved} : saved);
  } catch (error) {
    if (token || error.status !== 401) notify(error.message);
  } finally {
    byId("auth-screen").dataset.sessionChecked = "";
    refreshAuthCRT();
  }
}
const projectContextMenu = byId("project-context-menu");
const projectGitHubAction = projectContextMenu.querySelector('[data-project-action="github"]');
let projectMenuTarget, projectMenuTrigger, projectMenuRepo;

function openProjectContextMenu(event, item) {
  event.preventDefault();
  closeContextMenu();
  projectMenuTrigger = event.currentTarget;
  projectMenuTarget = {kind: "project", item, path: "projects/" + item.id};
  const repo = item.github_repo_url || item.git_repo_url;
  const url = repo ? URL.parse(repo) : null;
  projectMenuRepo = url?.protocol === "https:" && url.hostname === "github.com" ? url.href : null;
  projectGitHubAction.hidden = !projectMenuRepo;
  positionContextMenu(projectContextMenu, event, projectMenuTrigger);
  projectContextMenu.inert = false;
  projectContextMenu.querySelector("button").focus({preventScroll: true});
}

function closeProjectContextMenu(restoreFocus = false) {
  projectContextMenu.inert = true;
  if (restoreFocus) projectMenuTrigger?.focus({preventScroll: true});
  projectMenuTarget = projectMenuTrigger = projectMenuRepo = null;
}

projectContextMenu.addEventListener("click", (event) => {
  const action = event.target.closest("[data-project-action]")?.dataset.projectAction;
  if (!action || !projectMenuTarget) return;
  const target = projectMenuTarget;
  const repo = projectMenuRepo;
  closeProjectContextMenu(true);
  if (action === "folder") {
    void revealProjectFolder(target.item.id);
  } else if (action === "github" && repo) {
    window.open(repo, "_blank", "noopener,noreferrer");
  } else if (action === "rename") {
    renameProject(target);
  } else if (action === "delete") {
    confirmContextDeletion(target);
  }
});

projectContextMenu.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    closeProjectContextMenu(true);
  }
});
projectContextMenu.addEventListener("focusout", (event) => {
  if (!projectContextMenu.contains(event.relatedTarget)) closeProjectContextMenu();
});
document.addEventListener("pointerdown", (event) => {
  if (!projectContextMenu.contains(event.target)) closeProjectContextMenu();
});
window.addEventListener("resize", () => closeProjectContextMenu());

restoreSession();
