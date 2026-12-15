'use strict';
/* Mesh Lens page, part 2d: the Regions tab. Three views of the same question, kept apart because
 * they have different trust: what neighbours SAY they serve (unverified), what real traffic
 * CARRIES (anyone can use a public name), and how much traffic is scoped at all. Region names are
 * mesh data: validated, then text only. The share bar is SVG built from numbers (DESIGN.md L6, L8, L10). */

const RG_NAME = /^#?[a-z0-9_-]{1,30}$/;         // L6
const NEIGH_SHOW = 3;
const rgName = (v) => (typeof v === 'string' && RG_NAME.test(v) ? v : null);

function regionData() {
  const r = sub('regions'), sh = isObj(r.scope_share) ? r.scope_share : {}, sm = isObj(r.sampled) ? r.sampled : {};
  const days = (a) => (Array.isArray(a) ? a : []).filter((d) => isObj(d) && typeof d.day === 'string' && DAY_RE.test(d.day)).map((d) => ({ day: d.day, packets: int0(d.packets) }));
  const declared = (Array.isArray(r.declared) ? r.declared : []).filter((d) => isObj(d) && rgName(d.name)).map((d) => ({
    name: d.name, served: d.served_here === true,
    neighbours: (Array.isArray(d.neighbours) ? d.neighbours : []).filter((n) => isObj(n) && typeof n.pubkey === 'string' && HEX64.test(n.pubkey))
      .map((n) => ({ pubkey: n.pubkey, name: str(n.name, 64), at: numOr(n.responded_at) })).sort((a, b) => (b.at || 0) - (a.at || 0)).slice(0, 16) }))
    .sort((a, b) => b.neighbours.length - a.neighbours.length).slice(0, 64);
  const traffic = (Array.isArray(r.traffic) ? r.traffic : []).filter((t) => isObj(t) && rgName(t.name)).map((t) => ({
    name: t.name, p24: int0(t.packets_24h), p7: int0(t.packets_7d), last: numOr(t.last_seen), days: days(t.days) }))
    .sort((a, b) => (b.p7 - a.p7) || (b.p24 - a.p24)).slice(0, 64);
  return { served: (Array.isArray(r.served) ? r.served : []).map(rgName).filter(Boolean).slice(0, 64), declared, traffic,
    scoped: int0(sh.scoped_7d), unscoped: int0(sh.unscoped_7d), operator: (Array.isArray(r.operator) ? r.operator : []).map(rgName).filter(Boolean).slice(0, 64),
    sampled: { total: int0(sm.total_7d), unmatched: int0(sm.unmatched_7d) } };
}

let rgBusy = false, rgMsg = null;
function buildRegions() {
  els.rgDeclared = h('div'); els.rgTraffic = h('div'); els.rgShare = h('div'); els.rgChips = h('div'); els.rgFoot = h('p', { class: 'small muted' });
  const add = addForm('region', 'Region name', 'Letters, numbers, hyphens or underscores, up to 30, like #tx-dfw. Mesh Lens then counts packets that carry it.', 'Add region', addRegion);
  els.rgInput = add.input; els.rgAddBtn = add.button;
  els.rgMsg = h('p', { class: 'result', role: 'status', tabindex: -1 });
  tabPanels.regions.append(
    panel('rgd', 'Declared by neighbours', 'Regions that neighbouring repeaters say they serve, as they answered when Mesh Lens asked.', caution('Declared by neighbour, unverified: a repeater can claim any region.'), els.rgDeclared),
    panel('rgt', 'Seen on traffic', 'Regions that real packets carried, counted from packet headers.', caution('Seen on traffic: anyone can use a public region name.'), els.rgTraffic),
    panel('rgs', 'Region use', 'How much of what this repeater heard in the last 7 days named a region at all.', els.rgShare),
    panel('rga', 'Add a region to look for', 'Mesh Lens only recognises region names it knows. It learns them from neighbours and from this repeater; add one here if you know a name that’s missing.', add.form, els.rgMsg, els.rgChips),
    h('div', { class: 'foot' }, els.rgFoot));
}

/* "Seen on traffic": sortable on every column; the 30-day sparkline sorts by its total. */
function rgTrafficTable(traffic) {
  const table = h('table', { class: 'grid cardtable' },
    h('caption', { class: 'sr', text: 'Regions seen on traffic, busiest first' }),
    h('thead', null, h('tr', null, h('th', { scope: 'col', text: 'Region' }), h('th', { scope: 'col', class: 'num', 'data-sort': 'num', text: 'Packets 24 h' }), h('th', { scope: 'col', class: 'num', 'data-sort': 'num', text: 'Packets 7 d' }),
      h('th', { scope: 'col', 'data-sort': 'num', text: 'Last 30 days' }), h('th', { scope: 'col', 'data-sort': 'date', text: 'Last seen' }))),
    h('tbody', null, traffic.map((t) => h('tr', null,
      h('td', { class: 'c-name', 'data-label': 'Region', 'data-v': t.name }, h('code', { class: 'region', text: t.name })),
      h('td', { class: 'num', 'data-label': 'Packets 24 h', 'data-v': String(t.p24), text: fmtN(t.p24) }), h('td', { class: 'num', 'data-label': 'Packets 7 d', 'data-v': String(t.p7), text: fmtN(t.p7) }),
      h('td', { class: 'c-spark', 'data-label': 'Last 30 days', 'data-v': String(sparkValues(t.days).reduce((a, b) => a + b, 0)) }, sparkline(t.days)),
      h('td', { 'data-label': 'Last seen', 'data-v': sortTs(t.last), text: ago(t.last) || '—' })))));
  const wrap = h('div', { class: 'table-wrap' }, table);
  sortable(table, 'regions');
  return wrap;
}

function drawRegions() {
  const d = regionData(), up = rtState === 'ok';
  if (!changed('regions', [d, rgBusy, rgMsg, up, rtState, minute()])) return;
  const wait = (txt) => h('p', { class: 'muted loading-block', text: rtState === 'loading' ? 'Loading…' : txt });
  // Declared by neighbours
  rebuild(els.rgDeclared, !up ? wait('Regions appear once the Mesh Lens service is running.')
    : [h('p', { class: 'small' }, h('span', { class: 'muted', text: 'This repeater serves: ' }), d.served.length ? d.served.map((s, i) => [i > 0 && ', ', h('code', { text: s })]) : h('span', { class: 'muted', text: 'nothing it has reported' })),
      d.declared.length ? h('ul', { class: 'groups' }, d.declared.map(declaredItem))
        : empty('No neighbour has declared a region', 'Neighbouring repeaters report the regions they serve when Mesh Lens asks on each poll. None have yet, or your neighbours don’t use regions.')]);
  // Seen on traffic
  rebuild(els.rgTraffic, !up ? wait('Regions appear once the Mesh Lens service is running.')
    : d.traffic.length ? rgTrafficTable(d.traffic)
      : empty('No region seen on traffic yet', 'A region appears here when packets carry a name Mesh Lens knows. Packets sent without a region are counted under Region use.'));
  // Region use
  rebuild(els.rgShare, !up ? wait('Region use appears once the Mesh Lens service is running.') : shareView(d));
  // Add a region
  rebuildKeep(els.rgChips, d.operator.length && h('div', { class: 'gap-top' }, h('h3', { class: 'sub-title', text: 'Regions you added (' + d.operator.length + ')' }),
    nameChips(d.operator, null, rgBusy, removeRegion)));
  els.rgMsg.className = 'result ' + (rgMsg ? rgMsg.level : ''); els.rgMsg.textContent = rgMsg ? rgMsg.text : '';
  els.rgAddBtn.disabled = rgBusy; els.rgAddBtn.textContent = rgBusy ? 'Adding…' : 'Add region';
  els.rgFoot.textContent = up && d.sampled.total ? 'Checked ' + plural(d.sampled.total, 'packet header', 'packet headers') + ' in 7 days. ' + fmtN(d.sampled.unmatched)
    + ' matched no region Mesh Lens knows, or more than one, so they aren’t counted under a region. Region counts come from a sample, not every packet.'
    : up ? 'Checked 0 packet headers in 7 days.' : '';
}
function declaredItem(g) {
  const shown = g.neighbours.slice(0, NEIGH_SHOW), more = g.neighbours.slice(NEIGH_SHOW);
  const li = (n) => h('li', null, h('span', { class: 'm-name' }, nodeName(n.name)), h('span', { class: 'small muted', text: n.at ? 'answered ' + ago(n.at) : 'no answer time' }));
  return h('li', { class: 'group' },
    h('div', { class: 'group-head' }, h('code', { class: 'prefix', text: g.name }), h('span', { class: 'badge ' + (g.served ? 'ok' : ''), text: g.served ? 'Served here' : 'Not served here' }),
      h('span', { class: 'small muted', text: 'declared by ' + plural(g.neighbours.length, 'neighbour', 'neighbours') })),
    h('ul', { class: 'neigh' }, shown.map(li)),
    more.length > 0 && h('details', { class: 'table-details' }, h('summary', { text: 'and ' + plural(more.length, 'more neighbour', 'more neighbours') }), h('ul', { class: 'neigh' }, more.map(li))));
}
function shareView(d) {
  const total = d.scoped + d.unscoped;
  if (!total) return empty('No packets counted yet', 'Once Mesh Lens has polled openHop, this shows how much traffic names a region.');
  const pct = d.scoped / total * 100, p = (v) => (v >= 9.5 || v === 0 ? Math.round(v) : Math.round(v * 10) / 10) + '%';
  const sc = 'With a region ' + p(pct) + ', without ' + p(100 - pct);
  const key = (cls, label, n, share) => h('li', null, svg('svg', { width: 14, height: 14, viewBox: '0 0 14 14', 'aria-hidden': 'true', focusable: 'false' }, svg('rect', { class: cls, x: 1, y: 1, width: 12, height: 12, rx: 3 })),
    h('span', null, label), h('span', { class: 'legend-v', text: fmtN(n) }), h('span', { class: 'small muted', text: p(share) }));
  return h('div', null,
    svg('svg', { class: 'sharebar', width: '100%', height: 20, viewBox: '0 0 100 20', preserveAspectRatio: 'none', role: 'img' },
      svg('title', { text: 'Last 7 days, ' + fmtN(total) + ' packets. ' + sc + '.' }),
      svg('rect', { class: 'bar-un', x: 0, y: 0, width: 100, height: 20 }), pct > 0 && svg('rect', { class: 'bar-sc', x: 0, y: 0, width: pct, height: 20 })),
    h('ul', { class: 'legend sharekey' }, key('bar-sc', 'With a region', d.scoped, pct), key('bar-un', 'Without a region', d.unscoped, 100 - pct)),
    h('p', { class: 'small muted', text: 'Out of ' + plural(total, 'packet', 'packets') + ' in 7 days. Counted from every packet, not a sample.' }));
}
async function addRegion(input, err) {
  if (rgBusy) return;
  let v = input.value.trim().toLowerCase();
  if (v && v[0] !== '#') v = '#' + v;
  const d = regionData();
  const msg = !v || v === '#' ? 'Enter a region name, like #tx-dfw.' : !RG_NAME.test(v) ? 'Use letters, numbers, hyphens or underscores, up to 30, like #tx-dfw.'
    : d.operator.includes(v) ? v + ' is already in your list.' : '';
  if (!fieldError(input, err, msg)) { input.focus(); return; }
  rgBusy = true; rgMsg = null; drawRegions();
  try { await runCmd('add_region', { name: v }); await refreshRuntime(); input.value = ''; rgMsg = { level: 'ok', text: 'Added ' + v + '. Packets that carry it are counted from the next poll.' }; }
  catch (e) { rgMsg = { level: 'bad', text: 'Not added: ' + e.message }; input.focus(); }
  rgBusy = false; drawRegions();
}
async function removeRegion(nm) {
  if (rgBusy) return;
  rgBusy = true; rgMsg = null; drawRegions();
  try { const r = await runCmd('remove_region', { name: nm }); await refreshRuntime(); rgMsg = { level: 'ok', text: r.removed === false ? nm + ' was already gone.' : 'Removed ' + nm + '.' }; }
  catch (e) { rgMsg = { level: 'bad', text: 'Not removed: ' + e.message }; }
  rgBusy = false; drawRegions();
  els.rgMsg.focus();
}
