'use strict';
/* Mesh Lens page, part 2a: the Census tab. Headline counts, a hand-built SVG line chart of the
 * daily snapshots (no chart library), and the same numbers as a table for screen readers and
 * for anyone who wants exact values. Every SVG attribute is a number computed here. */

const DAY_RE = /^\d{4}-\d{2}-\d{2}$/;
const DAY_FMT = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', timeZone: 'UTC' });
const DAY_FMT_Y = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
const dayLabel = (d, year) => { const t = Date.parse(d + 'T00:00:00Z'); return isFinite(t) ? (year ? DAY_FMT_Y : DAY_FMT).format(t) : d; };

function censusDays() {
  const c = sub('census');
  return (Array.isArray(c.days) ? c.days : []).filter((d) => isObj(d) && typeof d.day === 'string' && DAY_RE.test(d.day))
    .map((d) => ({ day: d.day, v: Object.fromEntries(NODE_TYPES.map((t) => [t.id, int0(d[t.id])])) }))
    .sort((a, b) => (a.day < b.day ? -1 : a.day > b.day ? 1 : 0)).slice(-400);
}
/* A "nice" axis step (1, 2, 2.5 or 5 times a power of ten) giving about n intervals. */
function niceStep(max, n) {
  const raw = Math.max(max, 1e-9) / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
  return [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
}

function buildCensus() {
  els.censusStats = h('div');
  els.chartWrap = h('div', { class: 'chart' });
  els.legendDate = h('p', { class: 'small muted legend-date' });
  els.legend = h('ul', { class: 'legend' });
  els.censusTable = h('div');
  els.censusBody = h('div', null, els.legendDate, els.legend, els.chartWrap, els.censusTable);
  tabPanels.census.append(unverified(), panel('cen', 'Mesh census',
    'How many nodes of each type your repeater heard in the 24 hours before each daily snapshot. Mesh Lens takes one snapshot a day, on its first poll after midnight.',
    els.censusStats, els.censusBody));
}

function drawCensus() {
  const days = censusDays(), s = summary(), W = Math.floor(els.chartWrap.clientWidth || tabPanels.census.clientWidth - 48);
  if (!changed('census', [days, s, W, rtState])) return;
  rebuild(els.censusStats, h('div', { class: 'stats' },
    stat(fmtN(s.nodes_total), 'nodes known'), stat(fmtN(s.with_position), 'with a position'),
    NODE_TYPES.map((t) => h('div', { class: 'stat' }, h('span', { class: 'stat-v', text: fmtN(s.by_type[t.id]) }), h('span', { class: 'stat-l' }, typeKey(t.id))))));
  if (!days.length) {
    els.censusBody.hidden = true;
    rebuild(els.censusStats, els.censusStats.firstChild, rtState === 'ok'
      ? empty('No daily snapshots yet', 'The first one is taken on the first poll after midnight; the chart fills in from then on.')
      : h('p', { class: 'muted loading-block', text: rtState === 'loading' ? 'Loading…' : 'The census appears once the Mesh Lens service is running.' }));
    return;
  }
  els.censusBody.hidden = false;
  drawChart(days, Math.max(W, 260));
  if (changed('censusTable', days)) drawCensusTable(days);   // a resize must not close it
}

function drawChart(days, W) {
  const n = days.length, H = W < 520 ? 220 : 280;
  const m = { l: 44, r: 12, t: 12, b: 28 }, pw = W - m.l - m.r, ph = H - m.t - m.b;
  const max = Math.max(1, ...days.flatMap((d) => NODE_TYPES.map((t) => d.v[t.id])));
  const step = niceStep(max, 4), top = Math.ceil(max / step) * step;
  const x = (i) => m.l + (n === 1 ? pw / 2 : i * pw / (n - 1));
  const y = (v) => m.t + ph - v / top * ph;
  const g = [];
  // Grid and y labels.
  for (let v = 0; v <= top + step / 2; v += step) {
    g.push(svg('line', { class: 'grid-line', x1: m.l, x2: W - m.r, y1: y(v), y2: y(v) }),
      svg('text', { class: 'axis', x: m.l - 8, y: y(v) + 4, 'text-anchor': 'end', text: fmtN(Math.round(v)) }));
  }
  // X labels: about one per 90 px, first and last always.
  const nt = Math.max(2, Math.min(n, Math.floor(pw / 90)));
  const ticks = n === 1 ? [0] : [...new Set(Array.from({ length: nt }, (_, k) => Math.round(k * (n - 1) / (nt - 1))))];
  for (const i of ticks) {
    const anchor = n === 1 ? 'middle' : i === 0 ? 'start' : i === n - 1 ? 'end' : 'middle';
    g.push(svg('text', { class: 'axis', x: x(i), y: H - 8, 'text-anchor': anchor, text: dayLabel(days[i].day) }));
  }
  // One line per type (a single day is drawn as dots).
  for (const t of NODE_TYPES) {
    if (n === 1) g.push(shapeEl(t.id, x(0), y(days[0].v[t.id]), 4, { class: 'pt' }));
    else g.push(svg('path', { class: 'series ' + t.cls, d: 'M' + days.map((d, i) => r2(x(i)) + ' ' + r2(y(d.v[t.id]))).join('L') }));
  }
  // Hover: a cursor line and one marker per type; the legend shows that day's numbers.
  const cursor = svg('line', { class: 'cursor', x1: 0, x2: 0, y1: m.t, y2: m.t + ph, visibility: 'hidden' });
  const marks = NODE_TYPES.map((t) => shapeEl(t.id, 0, 0, 4, { class: 'pt', visibility: 'hidden' }));
  const hit = svg('rect', { class: 'hit', x: m.l, y: m.t, width: pw, height: ph });
  const first = days[0].day, last = days[n - 1].day;
  const titleText = 'Line chart of nodes heard per day, by type, ' + (n === 1 ? 'for ' + dayLabel(first, true) : 'from ' + dayLabel(first, true) + ' to ' + dayLabel(last, true))
    + '. Latest: ' + NODE_TYPES.map((t) => fmtN(days[n - 1].v[t.id]) + ' ' + t.many.toLowerCase()).join(', ') + '. The table below has every value.';
  const chart = svg('svg', { width: W, height: H, viewBox: '0 0 ' + W + ' ' + H, role: 'img', 'aria-labelledby': 'census-title', class: 'census-svg' },
    svg('title', { id: 'census-title', text: titleText }), g, cursor, marks, hit);
  const show = (i) => {
    const d = days[i];
    if (i === null) { cursor.setAttribute('visibility', 'hidden'); for (const mk of marks) mk.setAttribute('visibility', 'hidden'); }
    else {
      cursor.setAttribute('x1', String(r2(x(i)))); cursor.setAttribute('x2', String(r2(x(i)))); cursor.setAttribute('visibility', 'visible');
      NODE_TYPES.forEach((t, k) => { const mk = shapeEl(t.id, x(i), y(d.v[t.id]), 4, { class: 'pt' }); marks[k].replaceWith(mk); marks[k] = mk; });
    }
    legend(i === null ? days[n - 1] : d, i === null);
  };
  hit.addEventListener('pointermove', (e) => {
    const px = e.clientX - chart.getBoundingClientRect().left;
    show(n === 1 ? 0 : Math.max(0, Math.min(n - 1, Math.round((px - m.l) / (pw / (n - 1))))));
  });
  hit.addEventListener('pointerleave', () => show(null));
  rebuild(els.chartWrap, chart);
  legend(days[n - 1], true);
}
function legend(d, latest) {
  els.legendDate.textContent = (latest ? 'Latest snapshot, ' : '') + dayLabel(d.day, true);
  rebuild(els.legend, NODE_TYPES.map((t) => h('li', null, typeKey(t.id), h('span', { class: 'legend-v', text: fmtN(d.v[t.id]) }))));
}
function drawCensusTable(days) {
  const th = (t, cls, sort) => h('th', { scope: 'col', class: cls, 'data-sort': sort, text: t });
  const table = h('table', { class: 'grid compact' },
    h('caption', { class: 'sr', text: 'Nodes heard per day, by type, newest first' }),
    h('thead', null, h('tr', null, h('th', { scope: 'col', 'data-sort': 'date', 'data-sort-default': 'asc', text: 'Day' }), NODE_TYPES.map((t) => th(t.many, 'num', 'num')))),
    h('tbody', null, days.slice().reverse().map((d) => h('tr', null, h('th', { scope: 'row', 'data-v': String(Date.parse(d.day + 'T00:00:00Z')), text: dayLabel(d.day, true) }),
      NODE_TYPES.map((t) => h('td', { class: 'num', 'data-v': String(d.v[t.id]), text: fmtN(d.v[t.id]) }))))));
  rebuild(els.censusTable, h('details', { class: 'table-details' }, h('summary', { text: 'Show the numbers as a table' }),
    h('div', { class: 'table-wrap scroll-y' }, table)));
  sortable(table, 'census');
}
