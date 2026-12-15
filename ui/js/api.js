'use strict';
/* Mesh Lens page, part 1: helpers, the plugin mailbox and openHop's API. Vanilla JS, no build
 * step, no CDN. Security (DESIGN.md R6): everything that comes from the service, the mesh or the
 * network goes into the page through textContent (h(), svg()). There is no HTML parsing anywhere
 * on this page, no style or href is ever built from mesh data, and SVG geometry is only numbers we
 * computed, so a hostile node name can never become markup, script, a link or a style. This page
 * is same-origin with openHop's admin UI: XSS here would be an admin takeover. */

/* Follow openHop's theme. openHop keeps the user's theme id in the openhop_theme cookie (same
 * origin as this page) and puts it on <html> as data-theme, plus a "dark" class for every theme
 * but light. We do the same, before anything paints, and again when the tab regains focus so a
 * theme change made in openHop follows us here. */
const THEMES = ['light', 'dark', 'midnight', 'cyberpunk', 'dracula', 'nord', 'forest', 'synthwave', 'hacker', 'amoled'];
function themeFromCookie() {
  for (const part of document.cookie.split(';')) {
    const at = part.indexOf('=');
    if (at < 0 || part.slice(0, at).trim() !== 'openhop_theme') continue;
    let v = part.slice(at + 1).trim();
    try { v = decodeURIComponent(v); } catch (_) { /* keep raw */ }
    return THEMES.includes(v) ? v : 'dark';
  }
  return 'dark';
}
function applyTheme() {
  const id = themeFromCookie(), root = document.documentElement;
  if (root.dataset.theme !== id) root.dataset.theme = id;
  root.classList.toggle('dark', id !== 'light');
}
applyTheme();
document.addEventListener('visibilitychange', () => { if (!document.hidden) applyTheme(); });
window.addEventListener('focus', applyTheme);

const PLUGIN_ID = 'meshlens';
const API_SETTINGS = '/api/plugins/settings';
const API_RUNTIME = '/api/plugins/runtime';

const $ = (s, r = document) => r.querySelector(s);
const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

/* Element builder: the only way this page makes DOM. Text goes in as text; event handlers come
 * in as on:{click: fn}. Attributes that can carry script or styles are refused outright, so
 * even a careless edit later cannot reintroduce an injection path. */
function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (/^on/i.test(k) && k !== 'on') throw new Error('inline handlers are not allowed');
    if (k === 'style' || k === 'srcdoc') throw new Error('attribute not allowed: ' + k);
    if (k === 'text') e.textContent = String(v);
    else if (k === 'class') e.className = String(v);
    else if (k === 'on') for (const [ev, fn] of Object.entries(v)) e.addEventListener(ev, fn);
    else e.setAttribute(k, v === true ? '' : String(v));
  }
  for (const c of kids.flat(2)) {
    if (c == null || c === false) continue;
    e.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return e;
}

/* SVG builder, the twin of h(). Fixed tag list; attribute values are numbers or our own constant
 * strings, never mesh data (a node's name only ever goes in as a <title> child's text). */
const SVG_NS = 'http://www.w3.org/2000/svg';
const SVG_TAGS = new Set(['svg', 'g', 'path', 'line', 'circle', 'rect', 'polyline', 'text', 'title', 'desc']);
function svg(tag, attrs, ...kids) {
  if (!SVG_TAGS.has(tag)) throw new Error('svg tag not allowed: ' + tag);
  const e = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (/^on/i.test(k) && k !== 'on') throw new Error('inline handlers are not allowed');
    if (k === 'style' || /href$/i.test(k)) throw new Error('attribute not allowed: ' + k);
    if (typeof v === 'number' && !isFinite(v)) continue;
    if (k === 'text') e.textContent = String(v);
    else if (k === 'on') for (const [ev, fn] of Object.entries(v)) e.addEventListener(ev, fn);
    else e.setAttribute(k, typeof v === 'number' ? String(Math.round(v * 100) / 100) : String(v));
  }
  for (const c of kids.flat(2)) {
    if (c == null || c === false) continue;
    e.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return e;
}

/* Coerce anything from the service to a bounded string before showing it. */
function str(v, max = 200) {
  if (typeof v === 'string') return v.length > max ? v.slice(0, max) : v;
  if (typeof v === 'number' && isFinite(v)) return String(v);
  return '';
}

/* openHop serves this page same-origin and signed in, so the session cookie is enough. If your
 * openHop also wants a bearer token, this looks for one where its own UI keeps it. */
const TOKEN_KEYS = ['pymc_jwt_token', 'openhop_token', 'auth_token', 'access_token', 'jwt', 'token'];
function getToken() {
  for (const get of [() => localStorage, () => sessionStorage]) {
    try {
      const s = get();
      for (const k of TOKEN_KEYS) { const v = s.getItem(k); if (v && v.trim()) return v.trim().replace(/^["']|["']$/g, ''); }
    } catch (_) { /* storage blocked */ }
  }
  return '';
}

/* One fetch wrapper for every call, so errors read the same everywhere: a network failure, a
 * signed-out session and an API error each become an Error with a sentence a person can act on. */
async function api(method, url, body) {
  const headers = { Accept: 'application/json', 'Content-Type': 'application/json' };
  const t = getToken();
  if (t) headers.Authorization = 'Bearer ' + t;
  let res;
  try {
    res = await fetch(url, { method, headers, credentials: 'same-origin', cache: 'no-store',
      body: body === undefined ? undefined : JSON.stringify(body) });
  } catch (e) {
    throw new Error('Cannot reach the repeater (' + e.message + ')');
  }
  const data = await res.json().catch(() => ({}));
  // Errors carry the HTTP status (callers tell "not found" apart) and a bounded message, never
  // the request: a request body can hold a token.
  const fail = (msg) => Object.assign(new Error(msg), { status: res.status });
  if (res.status === 401) throw fail('Sign-in required. Sign in to openHop, then reload this page.');
  if (!res.ok || data.success === false) throw fail(str(data.error, 200) || str(data.message, 200) || 'HTTP ' + res.status);
  return data;
}

/* The plugin's saved config. Deep-copied so callers can change it freely. The _cmd mailbox key
 * is dropped unless asked for: a form must not re-send an old command by accident. */
async function fetchConfig(keepCmd) {
  const r = await api('GET', API_SETTINGS + '?id=' + encodeURIComponent(PLUGIN_ID));
  const c = r.config || r.saved || r.defaults || {};
  const out = JSON.parse(JSON.stringify(isObj(c) ? c : {}));
  if (!keepCmd) delete out._cmd;
  return out;
}
/* Save the WHOLE config: openHop replaces it, it does not merge. restart:false keeps the service up. */
const postConfig = (config) => api('POST', API_SETTINGS, { id: PLUGIN_ID, config, restart: false });
async function fetchRuntime() {
  const r = await api('GET', API_RUNTIME + '?id=' + encodeURIComponent(PLUGIN_ID));
  return isObj(r.runtime) ? r.runtime : {};
}

/* app.js fills these in, so the mailbox code below can ask: what time is it on the repeater,
 * has the service finished command <id>, and please re-read runtime.json. */
const cmdCtx = { now: () => Date.now(), isProcessed: () => false, refresh: async () => {} };

/* Command ids carry the REPEATER's clock (the service rejects ids more than 10 min old or 2 min
 * ahead), so a phone with a wrong clock still works. Format: c-<13-digit ms>-<random a-z0-9>. */
function cmdId() {
  const a = new Uint8Array(8);
  crypto.getRandomValues(a);
  let s = '';
  for (const b of a) s += '0123456789abcdefghijklmnopqrstuvwxyz'[b % 36];
  return 'c-' + Math.round(cmdCtx.now()) + '-' + s;
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/* A saved _cmd is still waiting if the service hasn't processed it AND it is young enough to
 * run. Without the age test, an old id that fell off runtime.json's "last 50" list would
 * look unprocessed and block every later command forever. */
const CMD_MAX_AGE_MS = 10 * 60 * 1000;
function hasOpenCmd(c) {
  if (!isObj(c) || typeof c.id !== 'string' || !c.id || cmdCtx.isProcessed(c.id)) return false;
  const m = /^c-([0-9]{13})-/.exec(c.id);
  return !!m && cmdCtx.now() - Number(m[1]) <= CMD_MAX_AGE_MS;
}

/* Every config write in this page goes through one queue, so two writes never interleave their
 * read-modify-write. That matters for the token: a settings save that read the config while a
 * connect command (token inside) was in it must not write it back after we removed it. */
let cfgQueue = Promise.resolve();
function withConfig(fn) {
  const run = cfgQueue.then(() => fn());
  cfgQueue = run.catch(() => {});
  return run;
}
/* A processed or expired _cmd is dead weight in the config; drop it whenever we save. */
function dropDeadCmd(c) { if ('_cmd' in c && !hasOpenCmd(c._cmd)) delete c._cmd; return c; }

/* Change some settings: re-read the saved config (openHop replaces, it does not merge), apply
 * edit(config), save. An open command survives; a finished one is dropped. */
const saveConfig = (edit) => withConfig(async () => {
  const c = dropDeadCmd(await fetchConfig(true));
  edit(c);
  await postConfig(c);
});

/* Send a command: re-read the saved config (so nothing else is clobbered), add _cmd, save.
 * Never overwrite a _cmd the service hasn't picked up: wait for it, up to 15 s, then give up.
 * Returns the command id; watch runtime.mailbox.results[id] for the answer. */
function sendCmd(action, args) {
  return withConfig(async () => {
    const deadline = Date.now() + 15000;
    for (;;) {
      const payload = await fetchConfig(true);
      if (!hasOpenCmd(payload._cmd)) {
        const id = cmdId();
        payload._cmd = { id, action, args: args || {} };
        await postConfig(payload);
        return id;
      }
      if (Date.now() > deadline) throw new Error('Another action is still waiting for the service. Try again in a moment.');
      await sleep(1000);
      await cmdCtx.refresh();
    }
  });
}

/* R2a: the token rides in config.json only for as long as the service needs to pick it up.
 * Re-save the config without the connect command that carried token_id (whether or not it ran),
 * and without any connect command that is no longer open. A command from another tab stays. */
const clearConnectCmd = (tokenId) => withConfig(async () => {
  const c = await fetchConfig(true), cmd = c._cmd;
  if (isObj(cmd) && cmd.action === 'connect' && (!hasOpenCmd(cmd) || isObj(cmd.args) && cmd.args.token_id === tokenId)) delete c._cmd;
  else dropDeadCmd(c);
  await postConfig(c);
});

// ---------------------------------------------------------------- openHop API tokens (R11)
/* openHop tokens are full administrator credentials with no scope and no expiry. The page creates
 * one, hands it to the service once, and keeps no copy: it is never shown, stored or logged. */
const TOKEN_PREFIX = 'Mesh Lens plugin (meshlens)';
const API_TOKENS = '/api/auth/tokens';
const TOKEN_RE = /^[A-Za-z0-9_-]{20,200}$/;     // what the service's connect action accepts
const isId = (v) => Number.isInteger(v) && v > 0;
function localDay(d = new Date()) {
  const p = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
}
/* Returns {token, token_id}. The caller must drop its reference as soon as it is handed over. */
async function createToken() {
  const r = await api('POST', API_TOKENS, { name: TOKEN_PREFIX + ' ' + localDay() });
  const out = { token: typeof r.token === 'string' ? r.token : '', token_id: r.token_id };
  if (!isId(out.token_id)) throw new Error('openHop answered without a token id.');
  if (!TOKEN_RE.test(out.token)) {
    // Not a token Mesh Lens can use: revoke it at once rather than leave it behind.
    await revokeToken(out.token_id).catch(() => {});
    throw new Error('openHop returned a token in an unexpected format, so it was revoked again.');
  }
  return out;
}
/* [{id, name, created_at, last_used}]: names are text anyone with a token can set, so they are
 * shown as text only; times are epoch seconds or null. */
async function listTokens() {
  const r = await api('GET', API_TOKENS);
  const num = (v) => (typeof v === 'number' && isFinite(v) ? v : null);
  return (Array.isArray(r.tokens) ? r.tokens : []).filter((t) => isObj(t) && isId(t.id))
    .map((t) => ({ id: t.id, name: str(t.name, 120), created_at: num(t.created_at), last_used: num(t.last_used) }));
}
/* Revoke by id. Already gone (404) counts as revoked. */
async function revokeToken(id) {
  if (!isId(id)) throw new Error('Not a token id.');
  try { await api('DELETE', API_TOKENS + '/' + id); }
  catch (e) { if (e.status !== 404) throw e; }
}
