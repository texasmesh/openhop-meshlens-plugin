'use strict';
/* Mesh Lens page, part 2c: the Channels tab. Public hashtag channels this repeater has heard:
 * a table of names (or "?xx" for an unnamed hash), a 30-day sparkline, and the form to add a
 * name to look for. Names are mesh data: they only ever reach the DOM through h() as text, are
 * checked against the service's own patterns first, and the sparkline SVG is built from numbers
 * alone. Message text never exists on this page (DESIGN.md L1, L2, L10). */

const CH_NAME = /^#[A-Za-z0-9_-]{1,31}$/;        // L2: what a name can be
const CH_MASKED = /^#[A-Za-z0-9_-]{1,8}…$/;        // L2: a name hidden until the operator reveals it
const CH_HASH = /^[0-9a-f]{2}$/;
const chShow = () => (window.innerWidth <= 640 ? 8 : 25);   // rows before "Show all"; cards are tall
const SPARK_DAYS = 30;
const CH_STATE = { confirmed: ['ok', 'Confirmed'], candidate: ['warn', 'Candidate'], unnamed: ['', 'Unnamed'] };
const CH_SOURCE = { builtin: 'Built-in', operator: 'Added by you', tag: 'Found in chat', list: 'Name list', region: 'From a region name', search: 'Short-name search', dictionary: 'Dictionary', compound: 'Combined words' };

/* Discovery status: why names appear, and how far the short-name search has got. Every part is
 * optional, so an older service that sends neither shows nothing. The bar is SVG built from numbers. */
function discovery(d) {
  const s = d.search, pct = s && s.total ? Math.min(100, s.done / s.total * 100) : 0;
  const pctText = pct > 0 && pct < 1 ? 'under 1%' : Math.floor(pct) + '%';
  const lines = [];
  if (d.table) lines.push(h('p', { class: 'small', text: 'Trying ' + fmtN(d.table) + ' names from the built-in list, plus region names.' }));
  if (s) {
    const done = s.state === 'done', run = s.state === 'running';
    const text = done ? 'Short-name search finished, found ' + fmtN(s.found) + '.'
      : !run ? 'Short-name search has not started yet.'
        : s.length > 4 ? 'Short-name search: all names up to ' + (s.length - 1) + ' characters checked; now ' + s.length + ' characters, ' + pctText + ' done' + (s.found ? ', found ' + fmtN(s.found) + ' so far.' : '.')
          : 'Short-name search: checking names up to 4 characters, ' + pctText + ' done' + (s.found ? ', found ' + fmtN(s.found) + ' so far.' : '.');
    lines.push(h('p', { class: 'small', text }));
    if (run) lines.push(svg('svg', { class: 'progbar', width: '100%', height: 8, viewBox: '0 0 100 8', preserveAspectRatio: 'none', role: 'img' },
      svg('title', { text: 'Short-name search, ' + pctText + ' of ' + s.length + '-character names tried' }),
      svg('rect', { class: 'bar-un', x: 0, y: 0, width: 100, height: 8 }), pct > 0 && svg('rect', { class: 'bar-sc', x: 0, y: 0, width: Math.max(pct, 1), height: 8 })));
  }
  return lines.length ? h('div', { class: 'disc' }, h('h3', { class: 'sub-title', text: 'How names are found' }), lines) : null;
}
function cleanChannel(c) {
  if (!isObj(c) || typeof c.hash !== 'string' || !CH_HASH.test(c.hash)) return null;
  const hidden = c.hidden === true;
  let name = typeof c.name === 'string' ? c.name : null;
  const masked = name !== null && CH_MASKED.test(name);
  if (name !== null && !masked && !CH_NAME.test(name)) name = null;   // anything else is not a name we can show
  if (hidden) name = null;
  const days = (Array.isArray(c.days) ? c.days : []).filter((d) => isObj(d) && typeof d.day === 'string' && DAY_RE.test(d.day))
    .map((d) => ({ day: d.day, packets: int0(d.packets) }));
  return { hash: c.hash, name, masked, hidden, source: CH_SOURCE[c.source] ? c.source : null,
    state: CH_STATE[c.state] ? (name === null && !hidden ? 'unnamed' : c.state) : 'unnamed',
    p24: int0(c.packets_24h), p7: int0(c.packets_7d), first: numOr(c.first_heard), last: numOr(c.last_heard), days };
}
const cleanChanName = (v) => (typeof v === 'string' && CH_NAME.test(v) ? v : null);
function chanData() {
  const c = sub('channels'), r = isObj(c.retest) ? c.retest : {}, cand = isObj(c.candidates) ? c.candidates : {};
  const list = (Array.isArray(c.list) ? c.list : []).slice(0, 256).map(cleanChannel).filter(Boolean)
    .sort((a, b) => (a.hidden - b.hidden) || (b.p7 - a.p7) || ((b.last || 0) - (a.last || 0)));
  const s = isObj(c.search) ? c.search : null, t = isObj(c.table) ? c.table : null;
  const search = s && ['idle', 'running', 'done'].includes(s.state) ? { state: s.state, done: int0(s.done), total: int0(s.total), length: Number.isInteger(s.length) && s.length > 4 && s.length <= 31 ? s.length : 4, found: int0(s.found) } : null;
  return { tags: c.tags_enabled === true, list, search, table: t && int0(t.names) > 0 ? int0(t.names) : null,
    retest: { state: ['pending', 'running'].includes(r.state) ? r.state : 'idle', next_at: numOr(r.next_at) },
    operator: (Array.isArray(cand.operator) ? cand.operator : []).map(cleanChanName).filter(Boolean).slice(0, 100), pending: int0(cand.pending) };
}

/* ---------------------------------------------------------------- shared by Regions
 * A 30-day sparkline from a list of {day, packets}: a flat baseline when nothing was heard. */
function sparkValues(days) {
  const m = new Map(days.map((d) => [d.day, d.packets])), now = new Date(repeaterNow()), out = [];
  for (let i = SPARK_DAYS - 1; i >= 0; i--) out.push(m.get(new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() - i)).toISOString().slice(0, 10)) || 0);
  return out;
}
function sparkline(days) {
  const v = sparkValues(days), n = v.length, W = 96, H = 28, p = 3, max = Math.max(...v), total = v.reduce((a, b) => a + b, 0);
  const x = (i) => p + i * (W - 2 * p) / (n - 1), y = (q) => H - p - (max ? q / max * (H - 2 * p) : 0);
  const line = 'M' + v.map((q, i) => r2(x(i)) + ' ' + r2(y(q))).join('L');
  const label = max ? 'Last ' + SPARK_DAYS + ' days: ' + fmtN(total) + ' packets, busiest day ' + fmtN(max) + '.' : 'No packets in the last ' + SPARK_DAYS + ' days.';
  return svg('svg', { class: 'spark', width: W, height: H, viewBox: '0 0 ' + W + ' ' + H, role: 'img' },
    svg('title', { text: label }), svg('line', { class: 'spark-base', x1: p, x2: W - p, y1: H - p, y2: H - p }),
    max > 0 && svg('path', { class: 'spark-area', d: line + 'L' + r2(x(n - 1)) + ' ' + (H - p) + 'L' + r2(x(0)) + ' ' + (H - p) + 'Z' }),
    max > 0 && svg('path', { class: 'spark-line', d: line }),
    max > 0 && svg('circle', { class: 'spark-end', cx: x(n - 1), cy: y(v[n - 1]), r: 2.5 }));
}
const DAY_ONLY = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
const dayOnly = (v) => { const t = tsMs(v); return t === null ? '—' : DAY_ONLY.format(t); };
/* A caution line in the same look as the "unverified" strip on other tabs. */
const caution = (text) => h('p', { class: 'unverified small' }, h('span', { class: 'ico', 'aria-hidden': 'true', text: '!' }), text);
/* "Add a name" fields share one shape: a labelled input, a button, an error line. */
function addForm(id, label, hint, buttonLabel, onSubmit) {
  const input = h('input', { type: 'text', id: 'f-' + id, autocomplete: 'off', autocapitalize: 'none', spellcheck: 'false', maxlength: 40, placeholder: '#example',
    'aria-describedby': 'f-' + id + '-hint f-' + id + '-err' });
  const err = h('p', { class: 'err', id: 'f-' + id + '-err' });
  const button = h('button', { type: 'submit', text: buttonLabel });
  const form = h('form', { class: 'addform', novalidate: true, on: { submit: (e) => { e.preventDefault(); onSubmit(input, err, button); } } },
    h('div', { class: 'field' }, h('label', { for: 'f-' + id, text: label }),
      h('div', { class: 'addrow' }, input, button), err, h('p', { class: 'hint', id: 'f-' + id + '-hint', text: hint })));
  input.addEventListener('input', () => { if (input.getAttribute('aria-invalid')) fieldError(input, err, ''); });
  return { form, input, err, button };
}
/* A list of names the operator added, each with a Remove button that names what it removes. */
function nameChips(names, stateOf, busy, onRemove) {
  return h('ul', { class: 'chips' }, names.map((nm) => h('li', null, h('code', { class: 'chip-name', text: nm }),
    stateOf && h('span', { class: 'badge ' + (stateOf(nm) === 'confirmed' ? 'ok' : 'warn'), text: stateOf(nm) === 'confirmed' ? 'Confirmed' : 'Candidate' }),
    h('button', { type: 'button', class: 'sm', 'data-fk': 'rm-' + nm, disabled: busy, on: { click: () => onRemove(nm) } }, 'Remove', sr(' ' + nm)))));
}

/* ---------------------------------------------------------------- the tab */
let chanMenu = null, chanAsk = null, chanBusy = null, chanMsg = null, chanAll = false, addBusy = false, addMsg = null;

function buildChannels() {
  els.chanStats = h('div');
  els.chanDisc = h('div');
  els.chanBody = h('div');
  els.chanMsg = h('p', { class: 'result', role: 'status', tabindex: -1 });
  const add = addForm('chan', 'Channel name', 'A # followed by 1 to 31 letters, numbers, hyphens or underscores, like #weather. Capitals matter: #LongFast and #longfast are different channels. Mesh Lens checks it against what it heard in the last 31 days.', 'Add name', addChannel);
  els.chanInput = add.input; els.chanErr = add.err; els.chanAddBtn = add.button;
  els.chanPending = h('div', { role: 'status' });
  els.chanChips = h('div');
  els.chanAddMsg = h('p', { class: 'result', role: 'status', tabindex: -1 });
  tabPanels.channels.append(
    panel('chan', 'Channels', 'Public hashtag channels heard by this repeater. Mesh Lens only counts them; it never keeps what people say.', els.chanStats, els.chanDisc, els.chanBody, els.chanMsg),
    panel('chanadd', 'Add a channel name to look for', 'Public channels are named by a hashtag, but a packet carries only a one-byte hash of it. Mesh Lens can name a channel only by trying names against what it heard.',
      add.form, els.chanPending, els.chanAddMsg, els.chanChips,
      note('info', null, 'Private channels can’t be named. They stay as ?xx, the first byte of their key hash, and several channels can share one. Hashtag channels with an uncommon or long name may also stay unnamed; adding the name here finds them.')));
  document.addEventListener('click', (e) => { if (chanMenu && !(e.target instanceof Element && e.target.closest('.rowact'))) { chanMenu = null; chanAsk = null; drawChannels(); } });
}

function drawChannels() {
  const d = chanData(), c = conn(), up = rtState === 'ok';
  if (!changed('channels', [d, chanMenu, chanAsk, chanBusy, chanMsg, chanAll, addBusy, addMsg, up, rtState, c.state, minute()])) return;
  const named = d.list.filter((x) => x.state === 'confirmed').length;
  rebuild(els.chanStats, d.list.length && h('div', { class: 'stats' }, stat(fmtN(d.list.length), 'channels heard'), stat(fmtN(named), 'with a confirmed name'),
    stat(fmtN(d.list.filter((x) => x.state === 'unnamed').length), 'unnamed'), stat(fmtN(d.list.reduce((a, x) => a + x.p24, 0)), 'packets in 24 h')));
  rebuild(els.chanDisc, up && discovery(d));
  if (!up) rebuild(els.chanBody, h('p', { class: 'muted loading-block', text: rtState === 'loading' ? 'Loading…' : 'Channels appear once the Mesh Lens service is running.' }));
  else if (!d.list.length) rebuild(els.chanBody, empty('No channels heard yet', c.state === 'connected'
    ? 'A channel shows up here the first time your repeater hears a public group message on it.' : 'Mesh Lens fills this in once it’s connected to openHop.',
  c.state === 'connected' ? null : goSettings(c.state === 'disconnected' ? 'Connect in Settings' : 'Open Settings')), chanTagsNote(d));
  else {
    const rows = chanAll ? d.list : d.list.slice(0, chShow());
    rebuildKeep(els.chanBody, caution('Confirmed means packets decrypt with that public name’s key. Anyone can use a public name, so it says nothing about who sent them.'),
      chanTable(rows),
      d.list.length > chShow() && h('div', { class: 'actions gap-top' }, btn('chanall', chanAll ? 'Show fewer' : 'Show all ' + fmtN(d.list.length) + ' channels', null, () => { chanAll = !chanAll; drawChannels(); })),
      chanTagsNote(d));
  }
  els.chanMsg.className = 'result ' + (chanMsg ? chanMsg.level : ''); els.chanMsg.textContent = chanMsg ? chanMsg.text : '';
  els.chanAddMsg.className = 'result ' + (addMsg ? addMsg.level : ''); els.chanAddMsg.textContent = addMsg ? addMsg.text : '';
  const pend = d.retest.state !== 'idle' || d.pending > 0;
  rebuild(els.chanPending, pend && note('info', d.retest.state === 'running' ? 'Checking against the last 31 days…' : plural(d.pending || 1, 'name is', 'names are') + ' waiting to be checked',
    d.retest.state === 'running' ? 'Mesh Lens is trying ' + plural(d.pending || 1, 'name', 'names') + ' against recent packets. This can take a few minutes.'
      : 'The check runs at most once an hour' + (d.retest.next_at ? '; the next one is ' + (ago(d.retest.next_at) || 'due') + '.' : '.')));
  const stateOf = (nm) => { const m = d.list.find((x) => x.name === nm); return m ? m.state : 'candidate'; };
  rebuildKeep(els.chanChips, d.operator.length && h('div', { class: 'gap-top' }, h('h3', { class: 'sub-title', text: 'Names you added (' + d.operator.length + ')' }),
    nameChips(d.operator, stateOf, addBusy || !!chanBusy, (nm) => removeName(nm))));
  els.chanAddBtn.disabled = addBusy; els.chanAddBtn.textContent = addBusy ? 'Adding…' : 'Add name';
}
const chanTagsNote = (d) => h('p', { class: 'hint gap-top' }, d.tags ? 'Finding channel names mentioned in chat is on.' : 'Finding channel names mentioned in chat is off. ',
  !d.tags && h('a', { href: '#settings', text: 'Change it in Settings' }), !d.tags && '.');

/* Every column sorts; the sparkline by its 30-day total. Hidden channels have no sort name, so they
 * stay at the end of a name sort. The Actions column (and any menu open in it) never sorts. */
function chanTable(rows) {
  const SORTS = ['text', 'text', 'text', 'num', 'num', 'num', 'date', 'date'];
  const table = h('table', { class: 'grid cardtable chan' },
    h('caption', { class: 'sr', text: 'Public channels heard by this repeater, busiest first' }),
    h('thead', null, h('tr', null, ['Channel', 'Name status', 'Source', 'Packets 24 h', 'Packets 7 d', 'Last 30 days', 'First heard', 'Last heard'].map((t, i) => h('th', { scope: 'col', class: i === 3 || i === 4 ? 'num' : null, 'data-sort': SORTS[i], text: t })), h('th', { scope: 'col', 'data-sort': 'none' }, sr('Actions')))),
    h('tbody', null, rows.map(chanRow)));
  const wrap = h('div', { class: 'table-wrap' }, table);
  sortable(table, 'channels');
  return wrap;
}

function chanRow(c) {
  const label = c.hidden ? 'hidden channel ?' + c.hash : c.name || '?' + c.hash, busy = chanBusy === c.hash;
  const [bcls, btext] = CH_STATE[c.state], q = (c.name && !c.masked) ? { name: c.name } : { hash: c.hash };
  return h('tr', { class: c.hidden ? 'is-hidden' : null },
    h('td', { class: 'c-name', 'data-label': 'Channel', 'data-v': c.hidden ? '' : c.name || '?' + c.hash },
      c.hidden ? [h('span', { class: 'nm muted', text: 'Hidden channel' }), h('span', { class: 'sub', text: '?' + c.hash })]
        : c.name ? [h('bdi', { class: 'nm', text: c.name }), h('span', { class: 'sub', text: c.masked ? '?' + c.hash + ' · looks private, masked' : '?' + c.hash }),
          c.masked && h('button', { type: 'button', class: 'sm gap-top-s', 'data-fk': 'reveal-' + c.hash, disabled: !!chanBusy, on: { click: () => chanCmd(c.hash, 'reveal', q, 'Revealed the name of ?' + c.hash + '. It stays visible from now on.') } }, 'Reveal', sr(' name of channel ?' + c.hash))]
          : [h('code', { class: 'qhash', text: '?' + c.hash }), h('span', { class: 'sub', text: 'unknown name' })]),
    h('td', { 'data-label': 'Name status', 'data-v': btext }, h('span', { class: 'badge ' + bcls, text: btext })),
    h('td', { 'data-label': 'Source', 'data-v': c.source ? CH_SOURCE[c.source] : '', text: c.source ? CH_SOURCE[c.source] : '—' }),
    h('td', { class: 'num', 'data-label': 'Packets 24 h', 'data-v': String(c.p24), text: fmtN(c.p24) }),
    h('td', { class: 'num', 'data-label': 'Packets 7 d', 'data-v': String(c.p7), text: fmtN(c.p7) }),
    h('td', { class: 'c-spark', 'data-label': 'Last 30 days', 'data-v': String(sparkValues(c.days).reduce((a, b) => a + b, 0)) }, sparkline(c.days)),
    h('td', { 'data-label': 'First heard', 'data-v': sortTs(c.first), text: dayOnly(c.first) }),
    h('td', { 'data-label': 'Last heard', 'data-v': sortTs(c.last), text: ago(c.last) || '—' }),
    h('td', { class: 'c-act' }, chanActions(c, label, q, busy)));
}
function chanActions(c, label, q, busy) {
  const open = chanMenu === c.hash, canRemove = c.source === 'operator' && c.name && !c.masked && !c.hidden;
  const trigger = h('button', { type: 'button', class: 'sm', 'data-fk': 'menu-' + c.hash, 'aria-expanded': String(open), 'aria-controls': 'cm-' + c.hash, disabled: !!chanBusy,
    on: { click: () => { chanMenu = open ? null : c.hash; chanAsk = null; drawChannels(); } } }, busy ? 'Working…' : 'Actions', sr(' for ' + label));
  const items = [];
  if (open && chanAsk === c.hash) items.push(h('p', { class: 'small', text: 'Stop looking for ' + c.name + '? Counts already kept stay.' }),
    h('div', { class: 'actions' }, btn('yes', 'Yes, remove', 'danger sm', () => chanCmd(c.hash, 'remove_name', { name: c.name }, 'Removed ' + c.name + '.')),
      btn('no', 'Cancel', 'sm', () => { chanAsk = null; drawChannels(); focusFk(els.chanBody, 'menu-' + c.hash); })));
  else if (open) items.push(c.hidden ? btn('unhide', 'Unhide', 'sm', () => chanCmd(c.hash, 'reveal', q, 'Unhid ?' + c.hash + '.'))
    : btn('hide', 'Hide', 'sm', () => chanCmd(c.hash, 'hide', q, 'Hid ' + label + '. Find it again at the end of the table.')),
  canRemove && btn('remove', 'Remove…', 'danger-ghost sm', () => { chanAsk = c.hash; drawChannels(); focusFk(els.chanBody, 'no'); }));
  return h('div', { class: 'rowact', on: { keydown: (e) => { if (e.key === 'Escape' && chanMenu === c.hash) { chanMenu = null; chanAsk = null; drawChannels(); focusFk(els.chanBody, 'menu-' + c.hash); } } } },
    trigger, open && h('div', { class: 'rowmenu', id: 'cm-' + c.hash, role: 'group', 'aria-label': 'Actions for ' + label }, items));
}
/* One command at a time; the table redraws from the fresh runtime.json, and focus goes back to the
 * row's Actions button, or to the status line if the row is gone. */
async function chanCmd(hash, action, args, okMsg) {
  if (chanBusy) return;
  chanBusy = hash; chanMenu = null; chanAsk = null; chanMsg = null; drawChannels();
  try { await runCmd(action, args); await refreshRuntime(); chanMsg = { level: 'ok', text: okMsg }; }
  catch (e) { chanMsg = { level: 'bad', text: 'Not done: ' + e.message }; }
  chanBusy = null; drawChannels();
  const b = [...els.chanBody.querySelectorAll('[data-fk]')].find((x) => x.getAttribute('data-fk') === 'menu-' + hash);
  (b || els.chanMsg).focus();
}
async function addChannel(input, err) {
  if (addBusy) return;
  let v = input.value.trim();
  if (v && v[0] !== '#') v = '#' + v;
  const d = chanData();
  const msg = !v || v === '#' ? 'Enter a channel name, like #weather.' : !CH_NAME.test(v) ? 'Use a # followed by 1 to 31 letters, numbers, hyphens or underscores, like #weather.'
    : d.operator.includes(v) || d.list.some((x) => x.name === v) ? v + ' is already in the list.' : '';
  if (!fieldError(input, err, msg)) { input.focus(); return; }
  addBusy = true; addMsg = null; drawChannels();
  try {
    const r = await runCmd('add_name', { name: v });
    await refreshRuntime();
    input.value = '';
    addMsg = { level: 'ok', text: 'Added ' + v + (r.state === 'confirmed' ? ', already confirmed.' : '. It’s a candidate until two different packets match it.') };
  } catch (e) { addMsg = { level: 'bad', text: 'Not added: ' + e.message }; input.focus(); }
  addBusy = false; drawChannels();
}
async function removeName(nm) {
  if (addBusy || chanBusy) return;
  addBusy = true; addMsg = null; drawChannels();
  try { const r = await runCmd('remove_name', { name: nm }); await refreshRuntime(); addMsg = { level: 'ok', text: r.removed === false ? nm + ' was already gone.' : 'Removed ' + nm + '.' }; }
  catch (e) { addMsg = { level: 'bad', text: 'Not removed: ' + e.message }; }
  addBusy = false; drawChannels();
  els.chanAddMsg.focus();
}
