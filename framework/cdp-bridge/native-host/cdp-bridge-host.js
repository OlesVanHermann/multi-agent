#!/usr/bin/env node
/**
 * CDP Bridge — Native Messaging Host
 * ====================================
 * 
 * This Node.js script serves TWO roles simultaneously:
 * 
 *   1. NATIVE MESSAGING HOST (stdin/stdout)
 *      Chrome spawns this process and connects its stdin/stdout pipes.
 *      The extension sends commands and receives responses through these pipes.
 *      Protocol: 4-byte little-endian length prefix + UTF-8 JSON payload.
 * 
 *   2. HTTP SERVER (port 9222)
 *      Python scripts (chrome-shared.py) send commands via HTTP.
 *      This server translates HTTP requests into native messages,
 *      waits for the extension's response, and returns it to Python.
 * 
 * FLOW:
 *   Python → HTTP POST :9222/command → Node.js → stdout → Chrome → Extension
 *   Extension → stdin → Node.js → HTTP response → Python
 * 
 * ENDPOINTS:
 *   GET  /json          → List all tabs (compatible with CDP /json)
 *   GET  /json/version  → Version info (compatible with CDP /json/version)
 *   POST /command       → Execute any command: { action, params }
 *   GET  /health        → Health check
 *
 * SÉCURITÉ (FW-01) — ce port pilote le vrai Chrome de l'opérateur :
 *   - Host = 127.0.0.1|localhost|[::1] suivi du port, sinon 403 (DNS rebinding)
 *   - en-tête Origin, ou Sec-Fetch-Site autre que « none » → 403 (page web)
 *   - « Authorization: Bearer <jeton> » sur CHAQUE requête, sinon 401 ; le jeton
 *     vit dans un fichier 0600 créé au premier démarrage (voir JETON D'ACCÈS)
 *   - GET réservé aux lectures pures ; tout le reste exige POST ou PUT (405)
 *   - corps en application/json uniquement (415), taille plafonnée (413)
 *   - identifiant d'onglet : entier strict, sinon 400 ; fermer un onglet exige
 *     l'identifiant (jamais de repli sur l'onglet actif). Les autres actions
 *     visent toujours l'onglet actif quand tabId est absent
 *   - aucun en-tête Access-Control-Allow-*, aucun upgrade WebSocket accepté
 *
 * NATIVE MESSAGING PROTOCOL:
 *   Each message is: [4 bytes: uint32 LE length] [N bytes: UTF-8 JSON]
 *   Messages from Chrome (stdin):  responses from the extension
 *   Messages to Chrome (stdout):   commands for the extension
 * 
 * MESSAGE SIZE LIMIT:
 *   Native messaging has a 1MB limit per message. For large payloads
 *   (screenshots, full-page HTML), the base64 data is chunked if needed.
 *   In practice, most viewport screenshots are under 500KB base64.
 */

const http = require("http");
const { URL } = require("url");
const crypto = require("crypto");
const fs = require("fs");
const os = require("os");
const nodePath = require("path");

// =============================================================================
// CONFIGURATION
// =============================================================================

const PORT = parseInt(process.env.CDP_BRIDGE_PORT || "9222", 10);
const COMMAND_TIMEOUT_MS = 60000; // 60s timeout per command
const MAX_NATIVE_MSG_SIZE = 1024 * 1024; // 1MB native messaging limit
const MAX_CONCURRENT_COMMANDS = 8; // Max commands in-flight to extension at once
const MAX_QUEUED_COMMANDS = 64; // Max commands waiting in queue
const MAX_HTTP_BODY_SIZE = 10 * 1024 * 1024; // 10MB max HTTP body
// Seul opt-out du jeton, pour d'anciens outils : explicite, et il ne coupe
// QUE le jeton — Host, Origin, Sec-Fetch-Site, méthodes et Content-Type restent
// contrôlés.
const ALLOW_NO_TOKEN = process.env.CDP_BRIDGE_ALLOW_NO_TOKEN === "1";
// Anti DNS-rebinding : Host doit désigner CE port sur le loopback, port compris
// (« 127.0.0.1 » nu n'est pas ce serveur).
const ALLOWED_HOSTS = new Set([
  `127.0.0.1:${PORT}`, `localhost:${PORT}`, `[::1]:${PORT}`
]);
const READ_METHODS = ["GET"];
const WRITE_METHODS = ["POST", "PUT"];

// =============================================================================
// STATE
// =============================================================================

let nextId = 1;

/** @type {Map<number, {resolve: Function, reject: Function, timer: NodeJS.Timeout}>} */
const pendingRequests = new Map();

/** @type {boolean} Whether stdin is connected (extension is alive) */
let extensionConnected = false;

/** @type {Buffer} Accumulator for partial stdin reads */
let stdinBuffer = Buffer.alloc(0);

/** @type {number} Commands currently in-flight to extension */
let activeCommands = 0;

/** @type {Array<{resolve: Function, reject: Function}>} Queue for throttled commands */
const commandQueue = [];

// =============================================================================
// NATIVE MESSAGING — STDIN (receive from extension)
// =============================================================================

/**
 * Read native messages from stdin.
 * 
 * Protocol: [4 bytes uint32 LE = length][length bytes = JSON payload]
 * 
 * We accumulate data in stdinBuffer because Node's stdin may deliver
 * partial reads. We parse complete messages as they become available.
 */
process.stdin.on("data", (chunk) => {
  extensionConnected = true;
  stdinBuffer = Buffer.concat([stdinBuffer, chunk]);

  // Process all complete messages in the buffer
  while (stdinBuffer.length >= 4) {
    const msgLen = stdinBuffer.readUInt32LE(0);

    // Safety check: reject absurdly large messages
    if (msgLen > MAX_NATIVE_MSG_SIZE * 2) {
      log("ERROR", `Message too large: ${msgLen} bytes, resetting buffer`);
      stdinBuffer = Buffer.alloc(0);
      break;
    }

    // Wait for the complete message body
    if (stdinBuffer.length < 4 + msgLen) break;

    // Extract and parse the message
    const msgData = stdinBuffer.slice(4, 4 + msgLen);
    stdinBuffer = stdinBuffer.slice(4 + msgLen);

    try {
      const msg = JSON.parse(msgData.toString("utf8"));
      handleExtensionResponse(msg);
    } catch (e) {
      log("ERROR", `Failed to parse native message: ${e.message}`);
    }
  }
});

process.stdin.on("end", () => {
  log("INFO", "stdin closed — extension disconnected");
  extensionConnected = false;
  // Reject all pending requests
  for (const [id, req] of pendingRequests) {
    clearTimeout(req.timer);
    req.reject(new Error("Extension disconnected"));
  }
  pendingRequests.clear();
  // Keep HTTP server alive — extension can reconnect later
  log("INFO", "HTTP server stays alive, waiting for extension reconnection...");
});

process.stdin.on("error", (err) => {
  log("ERROR", `stdin error: ${err.message}`);
});

// =============================================================================
// NATIVE MESSAGING — STDOUT (send to extension)
// =============================================================================

/**
 * Send a native message to the Chrome extension via stdout.
 * Format: [4 bytes uint32 LE length][JSON payload]
 */
function sendToExtension(msg) {
  const json = JSON.stringify(msg);
  const body = Buffer.from(json, "utf8");
  const header = Buffer.alloc(4);
  header.writeUInt32LE(body.length, 0);
  process.stdout.write(header);
  process.stdout.write(body);
}

// =============================================================================
// REQUEST-RESPONSE CORRELATION
// =============================================================================

/**
 * Acquire a slot to send a command. Waits if too many in-flight.
 * Returns a promise that resolves when a slot is available.
 */
function acquireSlot() {
  if (activeCommands < MAX_CONCURRENT_COMMANDS) {
    activeCommands++;
    return Promise.resolve();
  }
  if (commandQueue.length >= MAX_QUEUED_COMMANDS) {
    return Promise.reject(new Error(`Queue full (${MAX_QUEUED_COMMANDS} waiting)`));
  }
  return new Promise((resolve, reject) => {
    commandQueue.push({ resolve, reject });
  });
}

/**
 * Release a slot after command completes. Unblocks next queued command.
 */
function releaseSlot() {
  if (commandQueue.length > 0) {
    const next = commandQueue.shift();
    next.resolve(); // slot stays active, transferred to next waiter
  } else {
    activeCommands--;
  }
}

/**
 * Send a command to the extension and return a Promise for the response.
 * Uses auto-incrementing IDs for request-response correlation.
 * Throttled: max MAX_CONCURRENT_COMMANDS in-flight at once.
 */
async function sendCommand(action, params = {}) {
  if (!extensionConnected) {
    throw new Error("Extension not connected");
  }

  await acquireSlot();

  return new Promise((resolve, reject) => {
    const id = nextId++;
    const timer = setTimeout(() => {
      pendingRequests.delete(id);
      releaseSlot();
      reject(new Error(`Command timeout (${COMMAND_TIMEOUT_MS}ms): ${action}`));
    }, COMMAND_TIMEOUT_MS);

    pendingRequests.set(id, { resolve, reject, timer });
    sendToExtension({ id, action, params });
  });
}

/**
 * Handle a response from the extension (received via stdin).
 * Match it to a pending request by ID.
 */
function handleExtensionResponse(msg) {
  const { id, success, result, error } = msg;
  const pending = pendingRequests.get(id);
  if (!pending) {
    log("WARN", `No pending request for id=${id}`);
    return;
  }

  clearTimeout(pending.timer);
  pendingRequests.delete(id);
  releaseSlot();

  if (success) {
    pending.resolve(result);
  } else {
    pending.reject(new Error(error || "Unknown extension error"));
  }
}

// =============================================================================
// JETON D'ACCÈS (FW-01)
// =============================================================================

/**
 * Emplacement du fichier jeton. chrome-bridge.py et install.sh appliquent la
 * même règle : la changer ici, c'est la changer là-bas.
 */
function tokenFilePath() {
  if (process.env.CDP_BRIDGE_TOKEN_FILE) {
    return nodePath.resolve(process.env.CDP_BRIDGE_TOKEN_FILE);
  }
  const xdg = process.env.XDG_CONFIG_HOME;
  const configDir = xdg && nodePath.isAbsolute(xdg) ? xdg : nodePath.join(os.homedir(), ".config");
  return nodePath.join(configDir, "cdp-bridge", "token");
}

/**
 * Lit un fichier jeton existant. Refus — jamais de réparation silencieuse — s'il
 * est atteint par un lien symbolique, appartient à un autre compte, est lisible
 * par le groupe ou les autres, ou ne contient pas un jeton plausible.
 */
function readTokenFile(file) {
  // O_NOFOLLOW : un lien symbolique posé à cet endroit échoue (ELOOP)
  const fd = fs.openSync(file, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
  try {
    const st = fs.fstatSync(fd);
    if (!st.isFile()) throw new Error("not a regular file");
    // Sans getuid (hors POSIX), propriétaire et mode ne sont pas vérifiables
    if (typeof process.getuid === "function") {
      if (st.uid !== process.getuid()) throw new Error("not owned by the current user");
      if (st.mode & 0o077) {
        throw new Error(`mode ${(st.mode & 0o777).toString(8)} lets group or others read it (expected 600)`);
      }
    }
    const token = fs.readFileSync(fd, "utf8").trim();
    if (!/^[\x21-\x7e]{32,}$/.test(token)) throw new Error("empty or malformed token");
    return token;
  } finally {
    fs.closeSync(fd);
  }
}

/**
 * Jeton exigé sur chaque requête. CDP_BRIDGE_TOKEN (déjà lu avant FW-01) reste
 * une surcharge ; sinon le jeton vit dans son fichier, créé au premier
 * démarrage : 32 octets aléatoires en hexadécimal, 0600, répertoire 0700.
 * La valeur n'est jamais journalisée.
 */
function loadOrCreateToken() {
  const fromEnv = (process.env.CDP_BRIDGE_TOKEN || "").trim();
  if (fromEnv) return { token: fromEnv, source: "CDP_BRIDGE_TOKEN" };

  const file = tokenFilePath();
  const dir = nodePath.dirname(file);
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  // Le répertoire par défaut est le nôtre : resserré s'il a été élargi. Celui
  // d'un CDP_BRIDGE_TOKEN_FILE appartient à l'opérateur : on n'y touche pas.
  if (!process.env.CDP_BRIDGE_TOKEN_FILE && (fs.statSync(dir).mode & 0o077)) {
    fs.chmodSync(dir, 0o700);
  }

  let fd;
  try {
    // O_EXCL : ne réécrit jamais un fichier existant, ne suit aucun lien
    fd = fs.openSync(file, fs.constants.O_WRONLY | fs.constants.O_CREAT |
      fs.constants.O_EXCL | fs.constants.O_NOFOLLOW, 0o600);
  } catch (err) {
    if (err.code !== "EEXIST") throw err;
    return { token: readTokenFile(file), source: file };
  }
  try {
    fs.fchmodSync(fd, 0o600); // indépendant du umask
    const token = crypto.randomBytes(32).toString("hex");
    fs.writeSync(fd, token + "\n");
    return { token, source: file };
  } finally {
    fs.closeSync(fd);
  }
}

function sha256(text) {
  return crypto.createHash("sha256").update(text, "utf8").digest();
}

/** @type {Buffer|null} Empreinte du jeton attendu (null = opt-out actif) */
let authTokenDigest = null;

/**
 * « Authorization: Bearer <jeton> », seul canal accepté (jamais la query
 * string : elle finit dans les journaux et les historiques). Comparaison à
 * temps constant sur deux empreintes de même longueur.
 */
function hasValidToken(req) {
  const match = /^Bearer +(\S+)$/i.exec(req.headers.authorization || "");
  if (!match || authTokenDigest === null) return false;
  return crypto.timingSafeEqual(sha256(match[1]), authTokenDigest);
}

// =============================================================================
// HTTP SERVER
// =============================================================================

/**
 * Table des routes, consultée AVANT tout traitement : elle fixe les méthodes
 * admises et l'exigence de corps JSON. GET est réservé aux lectures pures ;
 * tout ce qui agit sur le navigateur exige POST ou PUT, qu'un <img>, un lien
 * ou une navigation ne savent pas émettre. Une route absente d'ici n'existe pas.
 */
function matchRoute(path) {
  switch (path) {
    case "/json":
    case "/json/list":    return { name: "list", methods: READ_METHODS };
    case "/json/version": return { name: "version", methods: READ_METHODS };
    case "/health":       return { name: "health", methods: READ_METHODS };
    case "/json/new":     return { name: "new", methods: WRITE_METHODS };
    case "/command":      return { name: "command", methods: WRITE_METHODS, jsonBody: true };
    case "/navigate":     return { name: "navigate", methods: WRITE_METHODS, jsonBody: true };
    case "/eval":         return { name: "eval", methods: WRITE_METHODS, jsonBody: true };
    case "/screenshot":   return { name: "screenshot", methods: WRITE_METHODS };
    case "/pdf":          return { name: "pdf", methods: WRITE_METHODS };
  }
  if (path.startsWith("/json/close/")) return { name: "close", methods: WRITE_METHODS };
  if (path.startsWith("/json/activate/")) return { name: "activate", methods: WRITE_METHODS };
  return null;
}

const server = http.createServer(async (req, res) => {
  // ── Défenses toujours actives, AVANT tout routage (opt-out compris) ──────

  // Anti DNS-rebinding : Host exact, port compris
  const host = (req.headers.host || "").toLowerCase();
  if (!ALLOWED_HOSTS.has(host)) {
    return jsonResponse(res, 403, { error: "Forbidden: invalid Host header" });
  }

  // Une page web ne pilote jamais le bridge. Un navigateur joint Origin à
  // toute requête cross-origin ou non-GET, et Sec-Fetch-Site à toutes ; les
  // clients légitimes (CLI, scripts) n'envoient ni l'un ni l'autre.
  if (req.headers.origin !== undefined) {
    return jsonResponse(res, 403, { error: "Forbidden: browser-originated request (Origin)" });
  }
  const fetchSite = req.headers["sec-fetch-site"];
  if (fetchSite !== undefined && fetchSite.trim().toLowerCase() !== "none") {
    return jsonResponse(res, 403, { error: "Forbidden: browser-originated request (Sec-Fetch-Site)" });
  }

  // Jeton sur CHAQUE requête, lectures comprises
  if (!ALLOW_NO_TOKEN && !hasValidToken(req)) {
    res.setHeader("WWW-Authenticate", "Bearer");
    return jsonResponse(res, 401, { error: "Unauthorized: missing or invalid token" });
  }

  // Cible en forme origine uniquement. Une cible invalide faisait lever
  // new URL() hors du try : rejet non capturé, donc arrêt du process.
  let url;
  try {
    if (!req.url.startsWith("/") || req.url.startsWith("//")) throw new Error("not origin-form");
    url = new URL(req.url, `http://localhost:${PORT}`);
  } catch (_e) {
    return jsonResponse(res, 400, { error: "Bad request target" });
  }
  const path = url.pathname;

  const route = matchRoute(path);
  if (!route) {
    return jsonResponse(res, 404, { error: `Unknown endpoint: ${path}` });
  }
  if (!route.methods.includes(req.method)) {
    res.setHeader("Allow", route.methods.join(", "));
    return jsonResponse(res, 405, { error: `Method ${req.method} not allowed on ${path}` });
  }
  // Corps : JSON déclaré — un formulaire HTML ne peut pas l'émettre, et fetch()
  // ne le peut qu'après un preflight CORS auquel ce serveur ne répond jamais
  if ((route.jsonBody || hasBody(req)) && !isJsonContentType(req)) {
    return jsonResponse(res, 415, { error: "Content-Type must be application/json" });
  }
  if (Number(req.headers["content-length"]) > MAX_HTTP_BODY_SIZE) {
    return bodyTooLarge(req, res);
  }

  try {
    // ─── CDP-compatible endpoints ────────────────────────────────────
    
    if (route.name === "list") {
      // GET /json — list all tabs (compatible with Chrome's CDP endpoint)
      const tabs = await sendCommand("list_tabs");
      // Transform to CDP-compatible format
      const cdpTabs = tabs.map(t => ({
        id: String(t.id),
        type: "page",
        title: t.title || "",
        url: t.url || "",
        webSocketDebuggerUrl: `ws://127.0.0.1:${PORT}/devtools/page/${t.id}`,
        devtoolsFrontendUrl: ""
      }));
      return jsonResponse(res, 200, cdpTabs);
    }

    if (route.name === "version") {
      // GET /json/version — version info
      return jsonResponse(res, 200, {
        Browser: "CDP Bridge/1.0.0 (Chrome Extension)",
        "Protocol-Version": "1.3",
        "V8-Version": "N/A",
        "WebKit-Version": "N/A",
        webSocketDebuggerUrl: `ws://127.0.0.1:${PORT}/devtools/browser`
      });
    }

    if (route.name === "health") {
      // GET /health — health check
      return jsonResponse(res, 200, {
        status: "ok",
        extensionConnected,
        pendingRequests: pendingRequests.size,
        activeCommands,
        queuedCommands: commandQueue.length,
        maxConcurrent: MAX_CONCURRENT_COMMANDS,
        uptime: process.uptime()
      });
    }

    // ─── Tab creation via HTTP (CDP-compatible) ──────────────────────

    if (route.name === "new") {
      // PUT|POST /json/new?<url> — create new tab (jamais GET : un <img> suffisait)
      const targetUrl = url.search ? url.search.substring(1) : "about:blank";
      let decodedUrl;
      try {
        decodedUrl = decodeURIComponent(targetUrl);
      } catch (_e) {
        throw httpError(400, "Malformed percent-encoding in target URL");
      }
      const result = await sendCommand("new_tab", { url: decodedUrl });
      return jsonResponse(res, 200, {
        id: String(result.tabId),
        type: "page",
        title: result.title || "",
        url: result.url || decodedUrl,
        webSocketDebuggerUrl: `ws://127.0.0.1:${PORT}/devtools/page/${result.tabId}`
      });
    }

    if (route.name === "close") {
      // POST|PUT /json/close/<tabId> — close tab. Identifiant strict : « abc »
      // donnait NaN, donc null, donc l'onglet ACTIF fermé côté extension.
      const tabId = parseTabIdSegment(path.slice("/json/close/".length));
      await sendCommand("close_tab", { tabId });
      return textResponse(res, 200, "Target is closing");
    }

    if (route.name === "activate") {
      // Pas implémenté côté extension. Déclaré quand même comme une écriture
      // (méthode, identifiant) pour ne jamais naître en GET le jour où il le sera.
      parseTabIdSegment(path.slice("/json/activate/".length));
      return jsonResponse(res, 404, { error: `Unknown endpoint: ${path}` });
    }

    // ─── Generic command endpoint ────────────────────────────────────

    if (route.name === "command") {
      // POST /command — execute any command
      const { action, params } = await readJsonBody(req);
      if (typeof action !== "string" || !action) {
        return jsonResponse(res, 400, { error: "Missing 'action' field" });
      }
      if (params !== undefined && params !== null &&
          (typeof params !== "object" || Array.isArray(params))) {
        return jsonResponse(res, 400, { error: "'params' must be a JSON object" });
      }
      const safeParams = params || {};
      // close_tab ne retombe JAMAIS sur l'onglet actif : identifiant exigé
      checkTabId(safeParams.tabId, action === "close_tab");
      const result = await sendCommand(action, safeParams);
      return jsonResponse(res, 200, { success: true, result });
    }

    // ─── Shortcut endpoints (convenience) ────────────────────────────

    if (route.name === "navigate") {
      const { tabId, url: targetUrl } = await readJsonBody(req);
      checkTabId(tabId, false);
      const result = await sendCommand("navigate", { tabId, url: targetUrl });
      return jsonResponse(res, 200, result);
    }

    if (route.name === "screenshot") {
      // POST uniquement : la capture attache le débogueur à l'onglet
      const { tabId, fullPage } = await readJsonBody(req, true);
      checkTabId(tabId, false);
      const action = fullPage ? "screenshot_full" : "screenshot";
      const result = await sendCommand(action, { tabId });
      // Return raw PNG binary
      const png = Buffer.from(result.data, "base64");
      res.writeHead(200, { "Content-Type": "image/png", "Content-Length": png.length });
      return res.end(png);
    }

    if (route.name === "pdf") {
      const { tabId } = await readJsonBody(req, true);
      checkTabId(tabId, false);
      const result = await sendCommand("pdf", { tabId });
      const pdfBuf = Buffer.from(result.data, "base64");
      res.writeHead(200, { "Content-Type": "application/pdf", "Content-Length": pdfBuf.length });
      return res.end(pdfBuf);
    }

    if (route.name === "eval") {
      const { tabId, expression } = await readJsonBody(req);
      checkTabId(tabId, false);
      const result = await sendCommand("evaluate", { tabId, expression });
      return jsonResponse(res, 200, result);
    }

    // ─── 404 ─────────────────────────────────────────────────────────

    return jsonResponse(res, 404, { error: `Unknown endpoint: ${path}` });

  } catch (err) {
    // Refus de validation (400, 413) : rien n'a été transmis à l'extension
    if (err.status === 413) return bodyTooLarge(req, res);
    if (err.status) return jsonResponse(res, err.status, { error: err.message });
    const isOverload = err.message.includes("Queue full");
    const status = isOverload ? 503 : 500;
    if (!isOverload) log("ERROR", `HTTP error: ${err.message}`);
    return jsonResponse(res, status, { error: err.message });
  }
});

// =============================================================================
// HTTP HELPERS
// =============================================================================

function jsonResponse(res, status, data) {
  const body = JSON.stringify(data);
  res.writeHead(status, { "Content-Type": "application/json" });
  res.end(body);
}

function textResponse(res, status, text) {
  res.writeHead(status, { "Content-Type": "text/plain" });
  res.end(text);
}

/** Erreur portant un statut HTTP : le handler la renvoie telle quelle. */
function httpError(status, message) {
  const err = new Error(message);
  err.status = status;
  return err;
}

function hasBody(req) {
  return req.headers["transfer-encoding"] !== undefined ||
    Number(req.headers["content-length"]) > 0;
}

function isJsonContentType(req) {
  const type = (req.headers["content-type"] || "").split(";")[0].trim().toLowerCase();
  return type === "application/json";
}

/**
 * 413 sans lire (ou sans finir de lire) le corps : la connexion est fermée
 * après la réponse plutôt que resynchronisée sur un corps dont on ne veut pas.
 */
function bodyTooLarge(req, res) {
  res.setHeader("Connection", "close");
  res.on("finish", () => req.destroy());
  return jsonResponse(res, 413, { error: "Request body too large" });
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let totalSize = 0;
    let overflow = false;
    req.on("data", (chunk) => {
      if (overflow) return; // le flux se vide, plus rien n'est gardé
      totalSize += chunk.length;
      if (totalSize > MAX_HTTP_BODY_SIZE) {
        overflow = true;
        chunks.length = 0;
        reject(httpError(413, "Request body too large"));
        return;
      }
      chunks.push(chunk);
    });
    req.on("end", () => {
      if (!overflow) resolve(Buffer.concat(chunks).toString("utf8"));
    });
    req.on("error", reject);
  });
}

/**
 * Corps JSON → objet. Tout le reste (JSON invalide, tableau, scalaire, null)
 * est un 400. `optional` : un corps vide vaut {} (/screenshot, /pdf).
 */
async function readJsonBody(req, optional = false) {
  const raw = await readBody(req);
  if (!raw.trim()) {
    if (optional) return {};
    throw httpError(400, "Missing JSON body");
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (_e) {
    throw httpError(400, "Invalid JSON body");
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw httpError(400, "JSON body must be an object");
  }
  return parsed;
}

/**
 * Identifiant d'onglet reçu dans un corps JSON : entier ≥ 0. Absent, il
 * désigne l'onglet actif — sauf si `required` (close_tab), où c'est un 400.
 */
function checkTabId(value, required) {
  if (value === undefined || value === null) {
    if (required) throw httpError(400, "Missing 'tabId': an explicit integer tab id is required");
    return;
  }
  if (!Number.isSafeInteger(value) || value < 0) {
    throw httpError(400, "Invalid 'tabId': must be a non-negative integer");
  }
}

/** Identifiant d'onglet dans le chemin : décimal strict, sinon 400. */
function parseTabIdSegment(segment) {
  if (!/^(0|[1-9][0-9]{0,9})$/.test(segment)) {
    throw httpError(400, "Invalid tab id: must be a decimal integer");
  }
  return Number(segment);
}

// =============================================================================
// LOGGING (to stderr so it doesn't corrupt the native messaging stdout)
// =============================================================================

function log(level, msg) {
  process.stderr.write(`[CDP Bridge Host] ${level}: ${msg}\n`);
}

// =============================================================================
// START
// =============================================================================

// Le jeton est prêt AVANT d'écouter : pas de fenêtre sans authentification, et
// un fichier jeton refusé empêche le démarrage au lieu d'ouvrir le port.
if (ALLOW_NO_TOKEN) {
  log("WARN", "CDP_BRIDGE_ALLOW_NO_TOKEN=1 — access token DISABLED: any local process can drive this browser");
} else {
  try {
    const loaded = loadOrCreateToken();
    authTokenDigest = sha256(loaded.token);
    log("INFO", `Access token required on every request (source: ${loaded.source})`);
  } catch (err) {
    log("ERROR", `Access token unavailable (${tokenFilePath()}): ${err.message}`);
    process.exit(1);
  }
}

server.listen(PORT, "127.0.0.1", () => {
  log("INFO", `HTTP server listening on http://127.0.0.1:${PORT}`);
  log("INFO", "Waiting for extension connection via native messaging...");
  extensionConnected = true; // stdin is connected by Chrome at launch
});

server.on("error", (err) => {
  if (err.code === "EADDRINUSE") {
    log("ERROR", `Port ${PORT} already in use. Is another instance running?`);
    process.exit(1);
  }
  log("ERROR", `Server error: ${err.message}`);
});

// Handle graceful shutdown
process.on("SIGTERM", () => {
  log("INFO", "SIGTERM received, shutting down");
  server.close();
  process.exit(0);
});

process.on("SIGINT", () => {
  log("INFO", "SIGINT received, shutting down");
  server.close();
  process.exit(0);
});
