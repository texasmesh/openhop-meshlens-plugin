'use strict';
/* Mesh Lens page, part 3: state, tabs, polling, New nodes, Collisions and Settings (with the
 * openHop token lifecycle). census.js and map.js draw their tabs. Uses the helpers in api.js.
 * Everything from runtime.json, a _cmd result or openHop is untrusted: it is checked here and
 * reaches the DOM only as text (h(), svg()). */

const POLL_MS = 2000, FAST_MS = 500, STALE_S = 20, CMD_WAIT_MS = 20000, CONNECT_WAIT_MS = 30000;
const PAGE = 50;                        // nodes per page (the service allows up to 200)
const UNVERIFIED = 'As advertised, unverified: anyone can create a node with any name and position.';

let rt = null, rtState = 'loading', rtError = '';   // runtime.json; state: loading | ok | empty | error
// Is the service alive? Judge by the BROWSER's clock: when did updated_at last change? Comparing
// updated_at with Date.now() would misfire whenever the repeater's clock is off.
let beatValue = null, beatSeenAt = 0, beatChanged = false;
const els = {};

const repeaterNow = () => (rt && typeof rt.updated_at === 'number' && beatSeenAt ? Math.round(rt.updated_at * 1000 + (Date.now() - beatSeenAt)) : Date.now());

/* One answer to "is the service up?": checking until the heartbeat has changed at least once
 * since this page opened (a stale file from a dead service never changes), then running. */
function serviceStatus() {
  if (rtState === 'loading') return { level: 'load', pill: 'Loading' };
  if (rtState === 'error') return { level: 'bad', pill: 'Offline', title: "Can't reach the repeater", msg: 'Check your connection and that you are signed in to openHop.', detail: rtError };
  if (rtState === 'empty') return { level: 'bad', pill: 'Offline', title: "The Mesh Lens service isn't running", msg: "It hasn't reported anything yet. Enable Mesh Lens on openHop's Plugins page, or restart it." };
  if (Date.now() - beatSeenAt > STALE_S * 1000) return { level: 'bad', pill: 'Offline', title: "The Mesh Lens service isn't running", msg: "It hasn't reported in over " + STALE_S + ' seconds. Restart it on openHop’s Plugins page.' };
  if (!beatChanged) return { level: 'load', pill: 'Checking', title: 'Checking the Mesh Lens service…', msg: 'This takes a few seconds.' };
  return { level: 'ok', pill: 'Running' };
}
const running = () => serviceStatus().level === 'ok';

// ---------------------------------------------------------------- data from runtime.json, checked
const NODE_TYPES = [
  { id: 'Repeater', one: 'Repeater', many: 'Repeaters', cls: 't-rep' },
  { id: 'Chat Node', one: 'Companion', many: 'Companions', cls: 't-comp' },
  { id: 'Room Server', one: 'Room server', many: 'Room servers', cls: 't-room' },
  { id: 'Sensor', one: 'Sensor', many: 'Sensors', cls: 't-sens' },
];
const TYPE = Object.fromEntries(NODE_TYPES.map((t) => [t.id, t]));
const HEX64 = /^[0-9a-f]{64}$/;
const int0 = (v) => (Number.isInteger(v) && v >= 0 ? v : 0);
const numOr = (v, d = null) => (typeof v === 'number' && isFinite(v) ? v : d);
const coord = (v, lim) => (typeof v === 'number' && isFinite(v) && Math.abs(v) <= lim ? v : null);
const sub = (k) => (rt && isObj(rt[k]) ? rt[k] : {});

const CONN_STATES = ['disconnected', 'connected', 'rejected', 'unreachable'];
function conn() {
  const c = sub('connection');
  return { state: CONN_STATES.includes(c.state) ? c.state : 'disconnected', token_id: isId(c.token_id) ? c.token_id : null,
    error: str(c.error, 200), last_poll: numOr(c.last_poll), next_poll: numOr(c.next_poll), token_in_config: c.token_in_config === true };
}
function summary() {
  const s = sub('summary'), bt = isObj(s.by_type) ? s.by_type : {};
  return { nodes_total: int0(s.nodes_total), with_position: int0(s.with_position), new_today: int0(s.new_today), new_week: int0(s.new_week),
    by_type: Object.fromEntries(NODE_TYPES.map((t) => [t.id, int0(bt[t.id])])) };
}
const rtSettings = () => { const s = sub('settings'); return { map_tiles: s.map_tiles === true, companion_trails: s.companion_trails === true }; };
/* A node row from a _cmd result or runtime.json. Unknown types and bad keys drop the row; a bad
 * position becomes "no position" ((0,0) included, as the service does). */
function cleanNode(n) {
  if (!isObj(n) || typeof n.pubkey !== 'string' || !HEX64.test(n.pubkey) || !TYPE[n.type]) return null;
  let lat = coord(n.lat, 90), lon = coord(n.lon, 180);
  if (lat === null || lon === null || lat === 0 && lon === 0) lat = lon = null;
  return { pubkey: n.pubkey, name: str(n.name, 64), type: n.type, lat, lon, first_seen: numOr(n.first_seen), first_seen_ours: numOr(n.first_seen_ours),
    last_seen: numOr(n.last_seen), advert_count: Number.isInteger(n.advert_count) && n.advert_count >= 0 ? n.advert_count : null, has_trail: n.has_trail === true };
}

// ---------------------------------------------------------------- formatting
const fmtN = (n) => (typeof n === 'number' && isFinite(n) ? n.toLocaleString() : '—');
const tsMs = (v) => (typeof v === 'number' && isFinite(v) && v > 0 ? (v > 1e12 ? v : v * 1000) : null);
const DT = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
const DTY = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
function when(v) {
  const t = tsMs(v);
  if (t === null) return '';
  return new Date(t).getFullYear() === new Date(repeaterNow()).getFullYear() ? DT.format(t) : DTY.format(t);
}
function span(s) {
  if (s < 3600) return Math.max(1, Math.floor(s / 60)) + ' min';
  if (s < 86400) return Math.floor(s / 3600) + ' h';
  return Math.floor(s / 86400) + ' d';
}
function ago(v) {
  const t = tsMs(v);
  if (t === null) return '';
  const s = (repeaterNow() - t) / 1000;
  if (s < -60) return 'in ' + span(-s);
  if (s < 60) return 'just now';
  return span(s) + ' ago';
}
const plural = (n, one, many) => fmtN(n) + ' ' + (n === 1 ? one : many);
const bytesLabel = (k) => k + (k === '1' ? ' byte' : ' bytes');

// ---------------------------------------------------------------- small view helpers
const panel = (id, title, lead, ...kids) => h('section', { class: 'panel', 'aria-labelledby': 'h-' + id },
  h('h2', { class: 'display panel-title', id: 'h-' + id, text: title }), lead && h('p', { class: 'panel-lead', text: lead }), kids);
const facts = (rows) => h('dl', { class: 'facts' }, rows.filter(Boolean).map(([k, v]) => [h('dt', { text: k }), h('dd', null, v)]));
const note = (cls, title, msg, extra) => h('div', { class: 'note ' + cls, role: cls === 'bad' ? 'alert' : null },
  title && h('strong', { text: title }), msg && h('p', { class: 'small', text: msg }), extra);
const sr = (text) => h('span', { class: 'sr', text });
const rebuild = (el, ...kids) => el.replaceChildren(...kids.flat(3).filter(Boolean));
function focusFk(root, fk) { const b = [...root.querySelectorAll('[data-fk]')].find((x) => x.getAttribute('data-fk') === fk); if (b) b.focus(); }
/* Rebuild a container but keep keyboard focus on "the same" control, found by data-fk. */
function rebuildKeep(el, ...kids) {
  const a = document.activeElement, fk = a && el.contains(a) && a.getAttribute('data-fk');
  rebuild(el, ...kids);
  if (fk) focusFk(el, fk);
}
/* makeSortable once the table is in the page: these tables are built detached and swapped in by
 * rebuild(), and sortable.js can only put keyboard focus back on a connected button. A microtask
 * runs before the next paint, so the table is never seen unsorted. */
const sortable = (table, key, opts) => queueMicrotask(() => makeSortable(table, key, opts));
/* A sort value for a cell whose text is relative ("3 h ago"): the time itself, or empty. */
const sortTs = (v) => { const t = tsMs(v); return t === null ? '' : String(t); };
/* Redraw only when what a section shows has changed. */
const memo = {};
function changed(key, deps) { const s = JSON.stringify(deps); if (memo[key] === s) return false; memo[key] = s; return true; }
const minute = () => Math.floor(Date.now() / 60000);

/* A node's name: isolated (<bdi>) so right-to-left text can't reorder what's around it. */
const nodeName = (name) => (name ? h('bdi', { class: 'nm', text: name }) : h('span', { class: 'nm muted', text: '(no name)' }));
/* Type marker: a shape AND a colour, so type never rests on colour alone. */
const SHAPES = { 'Repeater': 'circle', 'Chat Node': 'square', 'Room Server': 'diamond', 'Sensor': 'triangle' };
const r2 = (n) => Math.round(n * 100) / 100;
function shapeEl(type, x, y, r, extra) {
  const a = Object.assign({}, extra, { class: TYPE[type].cls + (extra && extra.class ? ' ' + extra.class : '') });
  const sh = SHAPES[type];
  if (sh === 'circle') return svg('circle', Object.assign(a, { cx: x, cy: y, r }));
  if (sh === 'square') { const q = r * 0.9; return svg('rect', Object.assign(a, { x: x - q, y: y - q, width: 2 * q, height: 2 * q })); }
  const pts = sh === 'diamond' ? [[x, y - r * 1.25], [x + r * 1.25, y], [x, y + r * 1.25], [x - r * 1.25, y]]
    : [[x, y - r * 1.2], [x + r * 1.15, y + r * 0.85], [x - r * 1.15, y + r * 0.85]];
  return svg('path', Object.assign(a, { d: 'M' + pts.map(([px, py]) => r2(px) + ' ' + r2(py)).join('L') + 'Z' }));
}
const typeKey = (type) => h('span', { class: 'tkey' },
  svg('svg', { width: 14, height: 14, viewBox: '0 0 14 14', 'aria-hidden': 'true', focusable: 'false' }, shapeEl(type, 7, 7, 4.5)), TYPE[type].one);

/* "Open in OpenStreetMap": the URL is built from two numbers we validated and formatted, never
 * from a mesh string. */
function osmUrl(lat, lon) {
  if (coord(lat, 90) === null || coord(lon, 180) === null) return null;
  const a = lat.toFixed(5), o = lon.toFixed(5);
  return 'https://www.openstreetmap.org/?mlat=' + a + '&mlon=' + o + '#map=15/' + a + '/' + o;
}
function osmLink(lat, lon, text) {
  const href = osmUrl(lat, lon);
  return href && h('a', { class: 'ext', href, target: '_blank', rel: 'noopener noreferrer' }, text, sr(' (opens OpenStreetMap in a new tab)'));
}
const fmtPos = (lat, lon, dp = 3) => lat.toFixed(dp) + ', ' + lon.toFixed(dp);
const unverified = () => h('p', { class: 'unverified small' }, h('span', { class: 'ico', 'aria-hidden': 'true', text: '!' }), UNVERIFIED);
/* Empty states share one look: what belongs here, and what to do about it. */
const empty = (title, msg, action) => h('div', { class: 'empty' }, h('p', { class: 'empty-title', text: title }), msg && h('p', { class: 'small muted', text: msg }), action);
const goSettings = (label) => h('button', { type: 'button', class: 'primary', text: label, on: { click: () => setTab('settings', true) } });
const stat = (value, label, cls) => h('div', { class: 'stat' + (cls ? ' ' + cls : '') }, h('span', { class: 'stat-v', text: value }), h('span', { class: 'stat-l', text: label }));

// ---------------------------------------------------------------- mailbox round trips
const resultFor = (id) => (rt && isObj(rt.mailbox) && isObj(rt.mailbox.results) && isObj(rt.mailbox.results[id]) ? rt.mailbox.results[id] : null);
async function waitResult(id, ms) {
  const until = Date.now() + ms;
  for (;;) {
    const r = resultFor(id);
    if (r || Date.now() > until) return r;
    await sleep(FAST_MS);
    await refreshRuntime();
  }
}
/* Send a command and wait for its answer; resolves with the result object or throws a sentence. */
async function runCmd(action, args, ms = CMD_WAIT_MS) {
  const id = await sendCmd(action, args);
  const r = await waitResult(id, ms);
  if (!r) throw new Error("Mesh Lens didn't answer within " + ms / 1000 + ' seconds. Check that the service is running, then try again.');
  if (r.ok !== true) throw new Error(str(r.error, 200) || 'The service refused the request.');
  return isObj(r.result) ? r.result : {};
}

// ---------------------------------------------------------------- tabs
const TABS = [['nodes', 'New nodes'], ['census', 'Census'], ['collisions', 'Collisions'], ['map', 'Map'], ['channels', 'Channels'], ['regions', 'Regions'], ['settings', 'Settings'], ['about', 'About']];
let tab = 'nodes';
const tabBtns = {}, tabPanels = {};
function buildTabs() {
  const list = h('div', { class: 'tabs', role: 'tablist', 'aria-label': 'Mesh Lens views' });
  for (const [id, label] of TABS) {
    tabBtns[id] = h('button', { type: 'button', role: 'tab', id: 'tab-' + id, 'aria-controls': 'panel-' + id, class: 'tab', text: label,
      on: { click: () => setTab(id, false), keydown: tabKey } });
    tabPanels[id] = h('div', { role: 'tabpanel', id: 'panel-' + id, 'aria-labelledby': 'tab-' + id, class: 'tabpanel', tabindex: -1, hidden: true });
    list.append(tabBtns[id]);
  }
  return list;
}
function tabKey(e) {
  const ids = TABS.map((t) => t[0]), i = ids.indexOf(tab);
  const j = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: ids.length - 1 }[e.key];
  if (j === undefined) return;
  e.preventDefault();
  setTab(ids[(j + ids.length) % ids.length], false);
  tabBtns[tab].focus();
}
function setTab(id, focusPanel) {
  if (!tabBtns[id]) return;
  tab = id;
  for (const [t] of TABS) {
    const on = t === id;
    tabBtns[t].setAttribute('aria-selected', String(on));
    tabBtns[t].tabIndex = on ? 0 : -1;
    tabPanels[t].hidden = !on;
  }
  try { history.replaceState(null, '', '#' + id); } catch (_) { /* sandboxed */ }
  tabBtns[id].scrollIntoView({ block: 'nearest', inline: 'nearest' });
  render();
  if (focusPanel) (id === 'settings' && els.connPrimary && els.connPrimary.isConnected ? els.connPrimary : tabPanels[id]).focus();
}

// ---------------------------------------------------------------- header pill and banners
function pillState() {
  const s = serviceStatus();
  if (s.level !== 'ok') return s;
  return { connected: { level: 'ok', pill: 'Connected' }, rejected: { level: 'bad', pill: 'Token rejected' },
    unreachable: { level: 'warn', pill: 'openHop unreachable' }, disconnected: { level: '', pill: 'Not connected' } }[conn().state];
}
function drawBanners() {
  const s = serviceStatus(), c = conn(), quiet = !!flow || Date.now() - flowEndedAt < 10000;
  if (!changed('banners', [s, c, tab, quiet, tidying, tidyMsg])) return;
  const out = [];
  if (s.level === 'bad' || s.level === 'load' && s.title) out.push(note(s.level === 'bad' ? 'bad' : '', s.title, s.msg, s.detail && h('p', { class: 'small muted', text: s.detail })));
  // While our own connect runs, the token is briefly in config.json by design (R2a).
  if (c.token_in_config && !quiet) {
    out.push(note('bad', 'An openHop API token is saved in Mesh Lens’s settings',
      'Anyone who can open the plugin settings can read it, and it gives full control of openHop. Remove it from the settings, then use Reconnect in Settings so the exposed token is replaced.',
      h('div', { class: 'actions' }, h('button', { type: 'button', class: 'primary', 'data-fk': 'tidy', text: tidying ? 'Removing…' : 'Remove token from settings', disabled: tidying, on: { click: tidyConfig } })),
      tidyMsg && h('p', { class: 'small', role: 'status', text: tidyMsg })));
  }
  if (s.level === 'ok' && tab !== 'settings') {
    if (c.state === 'disconnected') out.push(note('info', 'Mesh Lens isn’t connected to openHop', 'It needs an openHop API token to read what your repeater has heard.', h('div', { class: 'actions' }, goSettings('Connect in Settings'))));
    else if (c.state === 'rejected') out.push(note('bad', 'openHop rejected Mesh Lens’s token', 'The token was probably revoked in openHop. Reconnect to give Mesh Lens a new one. What’s shown below may be out of date.', h('div', { class: 'actions' }, goSettings('Reconnect in Settings'))));
    else if (c.state === 'unreachable') out.push(note('warn', 'Mesh Lens can’t reach openHop', (c.error ? c.error + '. ' : '') + 'It keeps trying on every poll. What’s shown below may be out of date.', h('div', { class: 'actions' }, goSettings('Open Settings'))));
  }
  rebuildKeep(els.banners, out);
}
/* The banner's fix: keep only the settings Mesh Lens knows, and drop any connect command. */
const CONFIG_KEYS = new Set(['schema_version', 'openhop_url', 'poll_minutes', 'map_tiles', 'companion_trails', 'channel_tags', '_cmd']);
let tidying = false, tidyMsg = '';
async function tidyConfig() {
  if (tidying) return;
  tidying = true; tidyMsg = ''; drawBanners();
  try {
    await saveConfig((c) => {
      for (const k of Object.keys(c)) if (!CONFIG_KEYS.has(k)) delete c[k];
      if (isObj(c._cmd) && c._cmd.action === 'connect') delete c._cmd;
    });
    tidyMsg = 'Removed. This warning clears once Mesh Lens re-reads its settings (a few seconds).';
  } catch (e) { tidyMsg = 'Not removed: ' + e.message; }
  tidying = false; drawBanners();
}

// ---------------------------------------------------------------- New nodes tab
const VIEWS = [['new_today', 'Today'], ['new_week', 'This week'], ['new_since_install', 'Since install'], ['all', 'All']];
const nodesQ = { view: 'new_week', type: 'all', offset: 0, sort: null, dir: null };
let nodesRes = null, nodesKey = '', nodesState = 'idle', nodesErr = '', nodesAt = 0, nodesPoll = null, nodesBusy = false;
const qKey = () => JSON.stringify(nodesQ);

function buildNodes() {
  els.nodesHead = h('div');
  els.viewSeg = h('fieldset', { class: 'seg' }, h('legend', { class: 'sr', text: 'Which nodes' }),
    VIEWS.map(([v, label]) => h('label', { class: 'seg-opt' },
      h('input', { type: 'radio', name: 'view', value: v, checked: nodesQ.view === v, on: { change: () => { nodesQ.view = v; nodesQ.offset = 0; loadNodes(); } } }),
      h('span', { 'data-view': v, text: label }))));
  els.typeSel = h('select', { id: 'f-type', on: { change: () => { nodesQ.type = els.typeSel.value; nodesQ.offset = 0; loadNodes(); } } },
    h('option', { value: 'all', text: 'All types' }), NODE_TYPES.map((t) => h('option', { value: t.id, text: t.many })));
  els.nodesBody = h('div', { class: 'nodes-body' });
  tabPanels.nodes.append(unverified(), panel('nodes', 'New nodes',
    'Nodes your repeater has heard, newest first unless you sort them. “First heard” is Mesh Lens’s own record; openHop’s date resets when it prunes old adverts after 31 days.',
    els.nodesHead,
    h('div', { class: 'controls' }, els.viewSeg, h('div', { class: 'field inline' }, h('label', { for: 'f-type', text: 'Type' }), els.typeSel)),
    els.nodesBody));
}
function drawNodesHead() {
  const s = summary();
  if (!changed('nodesHead', [s])) return;
  const counts = { new_today: s.new_today, new_week: s.new_week, all: s.nodes_total };
  for (const [v, label] of VIEWS) rebuild(els.viewSeg.querySelector('[data-view="' + v + '"]'), label, v in counts && h('span', { class: 'count', text: fmtN(counts[v]) }));
  rebuild(els.nodesHead, h('div', { class: 'stats' }, stat(fmtN(s.new_today), 'new today'), stat(fmtN(s.new_week), 'new this week'), stat(fmtN(s.nodes_total), 'nodes known')));
}
/* One query in flight at a time; if the user changes the view meanwhile, the latest wins. */
async function loadNodes() {
  if (nodesBusy) { nodesState = 'loading'; drawNodes(); return; }
  if (!running()) { drawNodes(); return; }
  nodesBusy = true;
  for (;;) {
    const k = qKey();
    nodesState = 'loading'; drawNodes();
    nodesPoll = conn().last_poll;
    try {
      const r = await runCmd('nodes', Object.assign({ view: nodesQ.view, type: nodesQ.type, offset: nodesQ.offset, limit: PAGE }, nodesQ.sort ? { sort: nodesQ.sort, dir: nodesQ.dir } : {}));
      if (k === qKey()) {
        nodesRes = { nodes: (Array.isArray(r.nodes) ? r.nodes : []).map(cleanNode).filter(Boolean), total: int0(r.total), offset: int0(r.offset) };
        nodesKey = k; nodesState = 'ok'; nodesAt = Date.now();
      }
    } catch (e) { if (k === qKey()) { nodesState = 'error'; nodesErr = e.message; } }
    if (k === qKey()) break;
  }
  nodesBusy = false;
  drawNodes();
}
/* Called on every render while the tab is open: query when nothing is loaded yet, the last
 * answer is old, or the service has polled openHop since. */
function maybeLoadNodes() {
  if (nodesBusy || !running()) return;
  if (nodesState === 'idle' || nodesState === 'ok' && (Date.now() - nodesAt > 5 * 60000 || conn().last_poll !== nodesPoll)) loadNodes();
}
function pageTo(off) { nodesQ.offset = Math.max(0, off); loadNodes(); }
function drawNodes() {
  const st = nodesState, res = nodesKey === qKey() || st === 'loading' ? nodesRes : null, c = conn();
  if (!changed('nodes', [st, nodesErr, nodesKey, nodesAt, running(), c.state, minute(), qKey()])) return;
  const out = [];
  if (st === 'error') {
    out.push(note('bad', 'Couldn’t load nodes', nodesErr, h('div', { class: 'actions' }, h('button', { type: 'button', 'data-fk': 'retry', text: 'Try again', on: { click: loadNodes } }))));
  } else if (!res) {
    out.push(running() || st === 'loading' ? h('p', { class: 'muted loading-block', role: 'status', text: 'Loading nodes…' })
      : empty('Nodes appear once the Mesh Lens service is running', 'Start it on openHop’s Plugins page.'));
  } else if (!res.nodes.length) {
    const tl = nodesQ.type === 'all' ? 'nodes' : TYPE[nodesQ.type].many.toLowerCase();
    const msg = { new_today: 'No new ' + tl + ' heard today yet', new_week: 'No new ' + tl + ' heard this week', new_since_install: 'No ' + tl + ' first heard since Mesh Lens was installed', all: 'No ' + tl + ' heard yet' }[nodesQ.view];
    out.push(empty(msg, c.state === 'connected' ? 'A node shows up here the first time your repeater hears its advert.' : 'Mesh Lens fills this in once it’s connected to openHop.',
      c.state === 'connected' ? null : goSettings(c.state === 'disconnected' ? 'Connect in Settings' : 'Open Settings')));
  } else {
    out.push(pager(res, 'top'), nodesTable(res.nodes), pager(res, 'bottom'));
  }
  els.nodesBody.setAttribute('aria-busy', String(st === 'loading'));
  els.nodesBody.classList.toggle('busy', st === 'loading' && !!res);
  rebuildKeep(els.nodesBody, out);
}
function pager(res, where) {
  const from = res.offset + 1, to = res.offset + res.nodes.length;
  return h('div', { class: 'pager ' + where },
    h('p', { class: 'small muted', text: fmtN(from) + '–' + fmtN(to) + ' of ' + fmtN(res.total) }),
    res.total > PAGE && h('div', { class: 'actions' },
      h('button', { type: 'button', 'data-fk': 'prev-' + where, text: 'Previous', disabled: res.offset <= 0 || nodesBusy, on: { click: () => pageTo(res.offset - PAGE) } }),
      h('button', { type: 'button', 'data-fk': 'next-' + where, text: 'Next', disabled: to >= res.total || nodesBusy, on: { click: () => pageTo(res.offset + PAGE) } })));
}
function nodesTable(nodes) {
  const th = (t, cls, sort) => h('th', { scope: 'col', class: cls, 'data-sort': sort, text: t });
  const table = h('table', { class: 'grid nodes' },
    h('caption', { class: 'sr', text: 'Nodes' }),
    h('thead', null, h('tr', null, th('Name'), th('Type'), th('First heard', null, 'date'), th('Last heard', null, 'date'), th('Position', null, 'none'), th('Adverts', 'num', 'num'))),
    h('tbody', null, nodes.map((n) => h('tr', null,
      h('td', { class: 'c-name', 'data-label': 'Name', 'data-v': n.name || '' }, nodeName(n.name)),
      h('td', { 'data-label': 'Type', 'data-v': n.type }, typeKey(n.type)),
      h('td', { 'data-label': 'First heard', 'data-v': sortTs(n.first_seen_ours) }, h('span', { class: 'strong', text: when(n.first_seen_ours) || '—' }),
        n.first_seen !== null && h('span', { class: 'sub', text: 'openHop: ' + when(n.first_seen) })),
      h('td', { 'data-label': 'Last heard', 'data-v': sortTs(n.last_seen), text: ago(n.last_seen) || '—' }),
      h('td', { 'data-label': 'Position' }, n.lat !== null ? osmLink(n.lat, n.lon, fmtPos(n.lat, n.lon)) : h('span', { class: 'muted' }, '—', sr('No position'))),
      h('td', { class: 'num', 'data-label': 'Adverts', 'data-v': n.advert_count === null ? '' : String(n.advert_count), text: n.advert_count === null ? '—' : fmtN(n.advert_count) })))));
  const wrap = h('div', { class: 'table-wrap' }, table);
  // Sorting happens in the service (the list is paged): a choice reloads the first page in that order.
  // Column index -> the service's sort name; Position can't be sorted.
  const SORT_BY = ['name', 'type', 'first_heard', 'last_heard', null, 'adverts'];
  sortable(table, 'nodes', {
    server: (col, dir) => { nodesQ.sort = col === null ? null : SORT_BY[col]; nodesQ.dir = col === null ? null : dir; nodesQ.offset = 0; loadNodes(); },
    initial: nodesQ.view === 'all' ? { col: 3, dir: 'desc' } : { col: 2, dir: 'desc' } });
  return wrap;
}

// ---------------------------------------------------------------- Collisions tab
let collSize = '1', collAll = false;
const SHOW_GROUPS = 12;
function buildCollisions() {
  els.collSeg = h('fieldset', { class: 'seg three' }, h('legend', { class: 'sr', text: 'Hash size' }),
    ['1', '2', '3'].map((k) => h('label', { class: 'seg-opt' },
      h('input', { type: 'radio', name: 'csize', value: k, checked: collSize === k, on: { change: () => { collSize = k; collAll = false; drawCollisions(); } } }),
      h('span', { 'data-size': k, text: bytesLabel(k) }))));
  els.collBody = h('div');
  tabPanels.collisions.append(unverified(), panel('coll', 'Hop-hash collisions',
    'A packet names each repeater on its path by only the first 1, 2 or 3 bytes of its public key. When two repeaters share those bytes, a route through either looks identical, so nobody can tell which one actually carried it.',
    h('div', { class: 'controls' }, els.collSeg), h('p', { class: 'small muted', text: 'Repeaters heard in the last 30 days. “Active” means heard in the last 7 days.' }), els.collBody));
}
function collGroups(k) {
  const c = sub('collisions'), PFX = new RegExp('^[0-9a-f]{' + 2 * Number(k) + '}$');
  return (Array.isArray(c[k]) ? c[k] : []).filter((g) => isObj(g) && typeof g.prefix === 'string' && PFX.test(g.prefix) && Array.isArray(g.nodes))
    .map((g) => ({ prefix: g.prefix, nodes: g.nodes.filter((n) => isObj(n) && typeof n.pubkey === 'string' && HEX64.test(n.pubkey) && n.pubkey.startsWith(g.prefix))
      .map((n) => ({ pubkey: n.pubkey, name: str(n.name, 64), last_seen: numOr(n.last_seen), active: n.active === true })) }))
    .filter((g) => g.nodes.length >= 2);
}
function drawCollisions() {
  const all = { 1: collGroups('1'), 2: collGroups('2'), 3: collGroups('3') };
  if (!changed('coll', [all, collSize, collAll, minute(), rtState])) return;
  for (const k of ['1', '2', '3']) rebuild(els.collSeg.querySelector('[data-size="' + k + '"]'), bytesLabel(k), h('span', { class: 'count', text: fmtN(all[k].length) }));
  const groups = all[collSize], hy = collSize + '-byte';
  if (rtState !== 'ok') { rebuild(els.collBody, h('p', { class: 'muted loading-block', text: rtState === 'loading' ? 'Loading…' : 'Collisions appear once the Mesh Lens service is running.' })); return; }
  if (!groups.length) {
    rebuild(els.collBody, empty('No repeaters share a ' + hy + ' prefix', 'Routes that use ' + bytesLabel(collSize) + ' hashes are unambiguous among the repeaters heard in the last 30 days.'));
    return;
  }
  const shown = collAll ? groups : groups.slice(0, SHOW_GROUPS);
  rebuildKeep(els.collBody,
    h('p', { class: 'small', text: plural(groups.length, 'group', 'groups') + ' of repeaters share a ' + hy + ' prefix' + (groups.length >= 200 ? ' (the first 200 are listed).' : '.') }),
    h('ul', { class: 'groups' }, shown.map((g) => {
      const act = g.nodes.filter((n) => n.active).length;
      return h('li', { class: 'group' },
        h('div', { class: 'group-head' }, h('span', { class: 'small muted', text: 'Prefix' }), h('code', { class: 'prefix', text: g.prefix.toUpperCase() }),
          h('span', { class: 'small muted', text: plural(g.nodes.length, 'repeater', 'repeaters') + ', ' + fmtN(act) + ' active' })),
        h('ul', { class: 'members' }, g.nodes.map((n) => h('li', null,
          h('span', { class: 'm-name' }, nodeName(n.name)),
          h('code', { class: 'key' }, h('mark', { text: n.pubkey.slice(0, g.prefix.length) }), n.pubkey.slice(g.prefix.length, 12) + '…'),
          h('span', { class: 'small muted m-seen', text: n.last_seen !== null ? 'heard ' + ago(n.last_seen) : '' }),
          n.active ? h('span', { class: 'badge ok', text: 'Active' }) : h('span', { class: 'badge', text: 'Quiet' })))));
    })),
    groups.length > SHOW_GROUPS && h('div', { class: 'actions gap-top' }, h('button', { type: 'button', 'data-fk': 'collall', text: collAll ? 'Show fewer' : 'Show all ' + fmtN(groups.length) + ' groups', on: { click: () => { collAll = !collAll; drawCollisions(); } } })));
}

// ---------------------------------------------------------------- Settings tab: connection (R2a, R11)
let flow = null, flowMsg = null, flowEndedAt = 0, confirming = null;
const ownIds = new Map();               // token id -> ms: tokens this page just created; not offered as leftovers yet
let tokens = null, tokensState = 'idle', tokensErr = '', tokensAt = 0;
const revoking = new Set();

function setFlow(level, text) { flowMsg = text ? { level, text } : null; drawConnection(); drawBanners(); }
async function loadTokens() {
  tokensState = 'loading'; tokensAt = Date.now();
  try { tokens = await listTokens(); tokensState = 'ok'; tokensErr = ''; }
  catch (e) { tokensState = 'error'; tokensErr = e.message; }
  tokensAt = Date.now();
  drawConnection();
}
const currentToken = () => (tokens && conn().token_id ? tokens.find((t) => t.id === conn().token_id) || null : null);
function orphans() {
  if (!tokens || flow) return [];
  const cur = conn().token_id, now = Date.now();
  return tokens.filter((t) => t.name.startsWith(TOKEN_PREFIX) && t.id !== cur && !(ownIds.has(t.id) && now - ownIds.get(t.id) < 60000));
}

/* Connect, or Reconnect when a token is already in use: create a token in openHop, hand it to
 * the service in one _cmd, take it straight back out of config.json, and revoke whichever token
 * lost. The token string lives only in local variables here; it is never shown, stored or logged. */
async function connectFlow() {
  if (flow || !running()) return;
  const c = conn(), oldId = c.state !== 'disconnected' ? c.token_id : null;
  flow = oldId ? 'reconnect' : 'connect'; confirming = null;
  setFlow('load', 'Creating an API token in openHop…');
  let tokenId = null, cmdId = null, sent = false, result = null, err = '';
  try {
    let created = await createToken();
    tokenId = created.token_id; ownIds.set(tokenId, Date.now());
    setFlow('load', 'Handing the token to Mesh Lens…');
    let args = { token: created.token, token_id: tokenId };
    created = null;
    sent = true;
    try { cmdId = await sendCmd('connect', args); } finally { args = null; }
    setFlow('load', 'Mesh Lens is checking the token with openHop…');
    result = await waitResult(cmdId, CONNECT_WAIT_MS);
  } catch (e) { err = e.message; }
  // R2a: whatever happened, the token leaves config.json now.
  let cleanErr = '';
  if (sent) {
    try { await clearConnectCmd(tokenId); } catch (e) { cleanErr = e.message; }
    if (!result && cmdId) { await refreshRuntime(); result = resultFor(cmdId); }
  }
  const ok = !!(result && result.ok === true && isObj(result.result) && result.result.connected === true);
  const msgs = [];
  if (ok) {
    msgs.push(oldId ? 'Reconnected with a new token.' : 'Connected. openHop accepted the token and Mesh Lens has stored it.');
    if (oldId && oldId !== tokenId) {
      try { await revokeToken(oldId); msgs.push('The old token is revoked.'); }
      catch (e) { msgs.push('The old token couldn’t be revoked (' + e.message + '); it’s listed under Leftover tokens.'); }
    }
  } else {
    msgs.push((oldId ? 'Not reconnected: ' : 'Not connected: ') + (err || (result ? str(result.error, 200) || 'Mesh Lens refused the token.' : 'Mesh Lens didn’t answer within ' + CONNECT_WAIT_MS / 1000 + ' seconds.')));
    if (tokenId) {
      ownIds.delete(tokenId);
      try { await revokeToken(tokenId); msgs.push('The new token was revoked again.'); }
      catch (e) { msgs.push('The new token couldn’t be revoked (' + e.message + '); revoke it under Leftover tokens.'); }
    }
    if (oldId) msgs.push('Mesh Lens keeps its previous token.');
  }
  if (cleanErr) msgs.push('Couldn’t re-save the settings without the token (' + cleanErr + '). Reload this page; if a warning about a token in the settings appears, use its Remove button.');
  flow = null; flowEndedAt = Date.now();
  await refreshRuntime();
  setFlow(ok && !cleanErr ? 'ok' : ok ? 'warn' : 'bad', msgs.join(' '));
  loadTokens();
  render();
}
/* Disconnect: revoke in openHop FIRST (if that fails, stay connected: forgetting a still-valid
 * token would strand it), then tell the service to delete its copy. */
async function disconnectFlow() {
  if (flow) return;
  confirming = null; flow = 'disconnect';
  const id = conn().token_id;
  setFlow('load', 'Revoking the token in openHop…');
  try { if (id) await revokeToken(id); }
  catch (e) { flow = null; setFlow('bad', 'Couldn’t revoke the token in openHop (' + e.message + '), so Mesh Lens is still connected. Try again.'); return; }
  setFlow('load', 'Telling Mesh Lens to delete its copy…');
  let level = 'ok', text = 'Disconnected. The token is revoked in openHop and deleted from Mesh Lens. Collected history is kept.';
  try { await runCmd('disconnect', {}); }
  catch (e) { level = 'warn'; text = 'The token is revoked in openHop, so it no longer works, but Mesh Lens didn’t confirm deleting its copy: ' + e.message; }
  flow = null; flowEndedAt = Date.now();
  await refreshRuntime();
  setFlow(level, text);
  loadTokens(); render();
}
async function refreshNow() {
  if (flow) return;
  flow = 'refresh'; setFlow('load', 'Asking Mesh Lens to poll openHop now…');
  let level = 'ok', text = 'Polled openHop just now.';
  try { await runCmd('refresh', {}); } catch (e) { level = 'bad'; text = 'Didn’t poll: ' + e.message; }
  flow = null; setFlow(level, text); render();
}
async function revokeOrphans(ids) {
  confirming = null;
  for (const id of ids) revoking.add(id);
  drawConnection();
  const failed = [];
  for (const id of ids) { try { await revokeToken(id); } catch (e) { failed.push(e.message); } revoking.delete(id); }
  setFlow(failed.length ? 'bad' : 'ok', failed.length ? 'Couldn’t revoke ' + plural(failed.length, 'token', 'tokens') + ': ' + failed[0]
    : 'Revoked ' + plural(ids.length, 'leftover token', 'leftover tokens') + '.');
  await loadTokens();
  if (els.orphansPanel.hidden) els.conn.querySelector('[role="status"]').focus();
}

const btn = (fk, label, cls, onClick, disabled) => h('button', { type: 'button', class: cls || null, 'data-fk': fk, text: label, disabled: !!disabled, on: { click: onClick } });
const ask = (key, root) => { confirming = key; drawConnection(); focusFk(root, 'no'); };
const cancelAsk = () => { confirming = null; drawConnection(); };
function confirmRow(question, yesLabel, onYes) {
  return h('div', { class: 'confirm', role: 'group', 'aria-label': 'Confirm' }, h('p', { class: 'small', text: question }),
    h('div', { class: 'actions' }, btn('yes', yesLabel, 'danger', onYes), btn('no', 'Cancel', null, cancelAsk)));
}
function drawConnection() {
  if (!els.conn) return;
  const c = conn(), s = serviceStatus(), cur = currentToken(), orph = orphans();
  if (!changed('conn', [c, s.level, flow, flowMsg, confirming, tokens, tokensState === 'error' && tokensErr, [...revoking], minute(), orph.map((t) => t.id)])) return;
  const busy = !!flow, live = s.level === 'ok', out = [];
  els.connPrimary = null;
  const primary = (b) => { els.connPrimary = b; return b; };
  const notLive = !live && h('p', { class: 'hint', text: 'Connecting and refreshing need the Mesh Lens service, and it isn’t running right now.' });

  if (c.state === 'disconnected') {
    out.push(h('p', { class: 'measure', text: 'Mesh Lens reads what your repeater has heard through openHop’s API, which needs an API token. Connecting creates a token named “' + TOKEN_PREFIX + ' ' + localDay() + '” and hands it straight to the Mesh Lens service, which keeps it in a private file. This page never shows it.' }),
      note('warn', 'openHop tokens can’t be limited', 'This token has full administrator access to openHop, just like your own sign-in. Mesh Lens uses it only to read adverts and stats.'),
      h('div', { class: 'actions gap-top' }, primary(btn('connect', flow === 'connect' ? 'Connecting…' : 'Connect to openHop', 'primary', connectFlow, busy || !live))), notLive);
  } else {
    if (c.state === 'rejected') out.push(note('bad', 'openHop rejected the token', 'It was probably revoked in openHop. Reconnect to create a new token for Mesh Lens.' + (c.error ? ' (' + c.error + ')' : '')));
    if (c.state === 'unreachable') out.push(note('warn', 'Mesh Lens can’t reach openHop', (c.error ? c.error + '. ' : '') + 'It tries again on every poll. If this persists, check that openHop is running.'));
    const used = tokensState === 'error' && !tokens ? 'Couldn’t read openHop’s token list' : !tokens ? 'Loading…'
      : !cur ? 'Not in openHop’s token list: it may have been revoked. Reconnect to replace it.' : cur.last_used ? ago(cur.last_used) + ' (openHop updates this at most every 5 min)' : 'Never';
    out.push(h('div', { class: 'gap-top' }, facts([
      ['Status', h('span', { class: 'badge ' + (c.state === 'connected' ? 'ok' : c.state === 'rejected' ? 'bad' : 'warn'), text: { connected: 'Connected', rejected: 'Token rejected', unreachable: 'openHop unreachable' }[c.state] })],
      ['Last poll', c.last_poll ? ago(c.last_poll) + ' (' + when(c.last_poll) + ')' : 'Not yet'],
      c.state === 'connected' && c.next_poll && ['Next poll', ago(c.next_poll)],
      ['Token', cur ? cur.name : c.token_id ? 'id ' + c.token_id : 'unknown'],
      ['Token last used', h('span', { class: tokens && !cur ? 'warn-ink' : null, text: used })],
    ])));
    if (confirming === 'disconnect') {
      out.push(confirmRow('Disconnect Mesh Lens? This revokes its token in openHop and stops polling. Collected history is kept.', 'Yes, disconnect', disconnectFlow));
    } else {
      const fix = c.state !== 'connected';    // rejected or unreachable: Reconnect leads
      const rec = btn('reconnect', flow === 'reconnect' ? 'Reconnecting…' : 'Reconnect', fix ? 'primary' : null, connectFlow, busy || !live);
      const ref = c.state !== 'rejected' ? btn('refresh', flow === 'refresh' ? 'Polling…' : 'Refresh now', fix ? null : 'primary', refreshNow, busy || !live) : null;
      const dis = btn('disconnect', flow === 'disconnect' ? 'Disconnecting…' : 'Disconnect', 'danger-ghost', () => ask('disconnect', els.conn), busy);
      out.push(h('div', { class: 'actions gap-top' }, fix ? [primary(rec), ref] : [primary(ref), rec], dis),
        h('p', { class: 'hint', text: (ref ? 'Refresh now polls openHop straight away (at most every 30 seconds). ' : '') + 'Reconnect replaces the token with a new one and revokes the old one.' }), notLive);
    }
  }
  out.push(h('p', { class: 'result ' + (flowMsg ? flowMsg.level : ''), role: 'status', tabindex: -1, text: flowMsg ? flowMsg.text : '' }));
  out.push(note('info', null, 'Disconnect before uninstalling Mesh Lens, or its token stays valid in openHop.'));
  rebuildKeep(els.conn, out);

  // Leftover tokens (R11): shown only when there are some, or the list couldn't be read.
  const left = [];
  if (tokensState === 'error') left.push(note('warn', 'Couldn’t list openHop’s API tokens', tokensErr + ' Leftover Mesh Lens tokens can’t be checked.', h('div', { class: 'actions' }, btn('tokretry', 'Try again', null, loadTokens))));
  else if (orph.length) {
    left.push(h('p', { class: 'small measure', text: 'These tokens were made for Mesh Lens but aren’t the one it uses now, perhaps from an earlier install or an interrupted connect. Each still has full access to openHop.' }),
      h('ul', { class: 'tokens' }, orph.map((t) => h('li', null,
        h('div', { class: 'tok-info' }, h('span', { class: 'strong', text: t.name }),
          h('span', { class: 'small muted', text: 'Created ' + (when(t.created_at) || 'unknown') + ' · last used ' + (t.last_used ? ago(t.last_used) : 'never') })),
        confirming === 'tok:' + t.id ? h('div', { class: 'actions' }, btn('yes', 'Revoke', 'danger', () => revokeOrphans([t.id])), btn('no', 'Cancel', null, cancelAsk))
          : btn('tok:' + t.id, revoking.has(t.id) ? 'Revoking…' : 'Revoke', 'danger-ghost', () => ask('tok:' + t.id, els.orphans), revoking.has(t.id) || busy)))),
      orph.length > 1 && (confirming === 'tok:all' ? confirmRow('Revoke all ' + orph.length + ' leftover Mesh Lens tokens? Anything still using them stops working.', 'Revoke all', () => revokeOrphans(orph.map((t) => t.id)))
        : h('div', { class: 'actions gap-top' }, btn('tokall', 'Revoke all ' + orph.length, 'danger-ghost', () => ask('tok:all', els.orphans), busy))));
  }
  els.orphansPanel.hidden = !left.length;
  rebuildKeep(els.orphans, left);
}

// ---------------------------------------------------------------- Settings tab: config.json
let cfgLoaded = false, cfgError = '', dirty = false, saving = false;
async function loadSettings() {
  cfgLoaded = true;
  try {
    const c = await fetchConfig(false);
    cfgError = '';
    if (!dirty) {
      els.poll.value = String(Number.isInteger(c.poll_minutes) ? c.poll_minutes : 5);
      els.tiles.checked = c.map_tiles === true; els.trails.checked = c.companion_trails === true; els.tags.checked = c.channel_tags === true;
    }
  } catch (e) { cfgError = e.message; cfgLoaded = false; }
  els.cfgErr.textContent = cfgError ? 'Couldn’t load the current settings: ' + cfgError : '';
}
function fieldError(input, errEl, msg) {
  errEl.textContent = msg;
  if (msg) input.setAttribute('aria-invalid', 'true'); else input.removeAttribute('aria-invalid');
  return !msg;
}
const pollMsg = () => { const n = Number(els.poll.value); return els.poll.value.trim() !== '' && Number.isInteger(n) && n >= 1 && n <= 60 ? '' : 'Enter a whole number of minutes from 1 to 60.'; };
async function saveSettings(ev) {
  ev.preventDefault();
  if (saving) return;
  if (!fieldError(els.poll, els.pollErr, pollMsg())) { els.poll.focus(); return; }
  saving = true; els.save.disabled = true; els.save.textContent = 'Saving…'; els.saveOut.className = 'result'; els.saveOut.textContent = '';
  try {
    const v = { poll_minutes: Number(els.poll.value), map_tiles: els.tiles.checked, companion_trails: els.trails.checked, channel_tags: els.tags.checked };
    await saveConfig((c) => Object.assign(c, v));
    dirty = false; els.saveOut.className = 'result ok'; els.saveOut.textContent = 'Saved. Mesh Lens picks the new settings up within a few seconds.';
  } catch (e) { els.saveOut.className = 'result bad'; els.saveOut.textContent = 'Not saved: ' + e.message; }
  saving = false; els.save.disabled = false; els.save.textContent = 'Save settings';
}
function buildSettings() {
  els.conn = h('div');
  els.orphans = h('div');
  els.orphansPanel = panel('orph', 'Leftover tokens', null, els.orphans);
  els.orphansPanel.hidden = true;
  const mark = () => { dirty = true; };
  els.poll = h('input', { type: 'number', id: 'f-poll', min: 1, max: 60, step: 1, inputmode: 'numeric', 'aria-describedby': 'f-poll-hint f-poll-err',
    on: { input: mark, blur: () => { if (els.poll.value !== '' || els.poll.getAttribute('aria-invalid')) fieldError(els.poll, els.pollErr, pollMsg()); } } });
  els.pollErr = h('p', { class: 'err', id: 'f-poll-err' });
  els.tiles = h('input', { type: 'checkbox', id: 'f-tiles', 'aria-describedby': 'f-tiles-hint', on: { change: mark } });
  els.trails = h('input', { type: 'checkbox', id: 'f-trails', 'aria-describedby': 'f-trails-hint', on: { change: mark } });
  els.tags = h('input', { type: 'checkbox', id: 'f-tags', 'aria-describedby': 'f-tags-hint', on: { change: mark } });
  els.cfgErr = h('p', { class: 'err', role: 'alert' });
  els.save = h('button', { type: 'submit', class: 'primary', text: 'Save settings' });
  els.saveOut = h('p', { class: 'result', role: 'status' });
  const form = h('form', { novalidate: true, on: { submit: saveSettings } }, els.cfgErr,
    h('div', { class: 'field' }, h('label', { for: 'f-poll', text: 'Poll interval (minutes)' }), els.poll, els.pollErr,
      h('p', { class: 'hint', id: 'f-poll-hint', text: 'How often Mesh Lens asks openHop for the adverts it has heard. 1 to 60.' })),
    h('div', { class: 'check' }, els.tiles, h('div', null, h('label', { for: 'f-tiles', text: 'Load OpenStreetMap map tiles' }),
      h('p', { class: 'hint', id: 'f-tiles-hint', text: 'Draws a street map under the Map tab’s nodes. Your browser then fetches map images from tile.openstreetmap.org, which sends OpenStreetMap your IP address, the area you’re viewing and this repeater’s web address (its origin, as OpenStreetMap’s tile policy requires). Off: nodes are drawn on a plain grid.' }))),
    h('div', { class: 'check' }, els.trails, h('div', null, h('label', { for: 'f-trails', text: 'Keep movement trails for companions and sensors (7 days)' }),
      h('p', { class: 'hint', id: 'f-trails-hint', text: 'Companions are usually people’s phones, so a companion’s trail shows where a person went. Off: trails are kept only for repeaters and room servers.' }))),
    h('div', { class: 'check' }, els.tags, h('div', null, h('label', { for: 'f-tags', text: 'Find channel names mentioned in chat' }),
      h('p', { class: 'hint', id: 'f-tags-hint', text: 'Reads the hashtags inside decrypted public-channel messages to learn new channel names. Only the hashtag is kept, never the message or who sent it. Names that look private are masked on the Channels tab until you reveal them. Off by default.' }))),
    h('div', { class: 'actions' }, els.save), els.saveOut);
  els.service = h('div');
  tabPanels.settings.append(unverified(),
    panel('conn', 'openHop connection', null, els.conn),
    els.orphansPanel,
    panel('prefs', 'Polling and privacy', 'Saved to Mesh Lens’s settings; other settings are left alone.', form),
    panel('svc', 'Service', null, els.service));
}
function drawService() {
  const s = serviceStatus(), m = sub('manager');
  const problems = rt && Array.isArray(rt.problems) ? rt.problems.map((p) => str(p)).filter(Boolean) : [];
  if (!changed('svc', [s, m, problems, rt && rt.version])) return;
  rebuild(els.service, facts([
    ['Service', s.pill],
    ['Plugin manager', m.reachable === false ? 'unreachable' : str(m.state) || 'unknown'],
    ['Version', str(rt && rt.version, 20) || 'unknown'],
  ]), m.reachable === false && note('warn', 'Can’t reach openHop’s plugin manager', str(m.error, 300) || null),
  problems.length && note('warn', 'Problems reported by the service', null, h('ul', null, problems.map((p) => h('li', { text: p })))));
}

// ---------------------------------------------------------------- render and polling
function render() {
  const p = pillState();
  els.pill.textContent = p.pill; els.pill.className = 'pill ' + p.level;
  drawBanners();
  if (tab === 'nodes') { drawNodesHead(); drawNodes(); maybeLoadNodes(); }
  else if (tab === 'census') drawCensus();
  else if (tab === 'collisions') drawCollisions();
  else if (tab === 'map') drawMap();
  else if (tab === 'channels') drawChannels();
  else if (tab === 'regions') drawRegions();
  else if (tab === 'about') renderAbout(tabPanels.about);
  else {
    drawConnection(); drawService();
    if (!cfgLoaded) loadSettings();
    if (tokensState !== 'loading' && Date.now() - tokensAt > 60000) loadTokens();
  }
}
async function refreshRuntime() {
  try {
    rt = await fetchRuntime(); rtState = Object.keys(rt).length ? 'ok' : 'empty'; rtError = '';
    if (rt.updated_at !== beatValue) { if (beatValue !== null) beatChanged = true; beatValue = rt.updated_at; beatSeenAt = Date.now(); }
  } catch (e) { rtState = 'error'; rtError = e.message; if (!rt) rt = {}; }
}
async function poll() {
  await refreshRuntime();
  render();   // each section redraws only when what it shows has changed
  setTimeout(poll, document.hidden ? 8000 : POLL_MS);
}

function boot() {
  els.pill = $('#pill');
  cmdCtx.now = repeaterNow;
  cmdCtx.isProcessed = (id) => !!(rt && isObj(rt.mailbox) && (isObj(rt.mailbox.results) && isObj(rt.mailbox.results[id]) || Array.isArray(rt.mailbox.processed) && rt.mailbox.processed.includes(id)));
  cmdCtx.refresh = refreshRuntime;
  const view = $('#view');
  els.banners = h('div', { class: 'banners' });
  view.append(buildTabs(), els.banners, ...TABS.map(([id]) => tabPanels[id]));
  buildNodes(); buildCensus(); buildCollisions(); buildMap(); buildChannels(); buildRegions(); buildSettings();
  // The census chart and the map are drawn at the width they have; redraw when it changes.
  let lastW = 0;
  new ResizeObserver(() => { const w = view.clientWidth; if (w !== lastW) { lastW = w; render(); } }).observe(view);
  const fromHash = () => { const w = location.hash.slice(1); return TABS.some((t) => t[0] === w) ? w : null; };
  window.addEventListener('hashchange', () => { const w = fromHash(); if (w && w !== tab) setTab(w, false); });
  setTab(fromHash() || 'nodes', false);
  loadTokens();   // R11: look for leftover tokens on every load
  poll();
}
boot();
