'use strict';
/* Mesh Lens page, part 2b: the Map tab (DESIGN.md R8, R9). No map library. Without tiles the
 * nodes are drawn on an equirectangular projection with a graticule; with the map_tiles setting,
 * OpenStreetMap tiles are plain <img>s placed by our own Web Mercator maths. One view (a centre
 * in world units and a zoom) drives both: drag, wheel, pinch, double-click, the buttons and the
 * keyboard move it. During a gesture only two transforms change (the SVG layer and the tile
 * layer; dots counter-scale in CSS so they keep their size); dots, grid and tiles are redrawn when
 * the gesture settles, and only then are tiles requested. Clicking a node opens a card next to
 * it. Every coordinate on the page is a number computed here; a node's name only reaches the map
 * as text (an SVG <title>, or textContent in the card). */

const MAP_MAX = 2000, TILE = 256, TILE_HOST = 'https://tile.openstreetmap.org/';
const Z_MAX = 17, TILE_CAP = 64, SETTLE_MS = 200, NEAR_PX = 10, LIST_MAX = 50;
const mapSt = { sel: null, focus: null, all: false, trail: null, view: null, fitKey: '', pop: null, popFocus: false, popPanned: true, tilesFailed: false, tileZ: null };
// trail: {pubkey, state: 'loading' | 'ok' | 'error', points: [{ts, lat, lon}], error}
// view: {lon, lat, z}, kept across redraws; null = fit.  pop: {keys: [pubkey, nearest first], one: pubkey | null, more}
let M = null;                       // what is drawn: nodes, size, projection, bounds, screen positions (see drawMap)
let base = null, live = null;       // views {cx, cy, z} in world units: base = what the DOM is drawn for, live = where a gesture is now
const tileEls = new Map();          // 'z/x/y' -> {img, z, x, y, state}
const gest = { ptrs: new Map(), start: null, moved: false, on: false, dirty: false, raf: 0, settle: 0, anim: 0, animTo: null, tap: null, tapT: 0, touchAt: -1e9, quietUntil: -1e9 };

function mapNodes() {
  const m = sub('map');
  return (Array.isArray(m.nodes) ? m.nodes.slice(0, MAP_MAX) : []).map(cleanNode).filter((n) => n && n.lat !== null)
    .sort((a, b) => a.lon - b.lon || b.lat - a.lat);      // west to east: the arrow-key order
}
function quantile(sorted, q) {
  const i = (sorted.length - 1) * q, lo = Math.floor(i), hi = Math.ceil(i);
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (i - lo);
}
/* Fit to the nodes, leaving out ones far outside the main group (beyond half its 1-99% span): anyone can advertise any position, and one
 * fake node on the far side of the world must not shrink the real mesh to a dot. */
function fitBounds(nodes, all) {
  let use = nodes;
  if (!all && nodes.length >= 20) {
    const lats = nodes.map((n) => n.lat).sort((a, b) => a - b), lons = nodes.map((n) => n.lon).sort((a, b) => a - b);
    const s = quantile(lats, 0.01), n = quantile(lats, 0.99), w = quantile(lons, 0.01), e = quantile(lons, 0.99);
    const mLat = Math.max((n - s) * 0.5, 0.05), mLon = Math.max((e - w) * 0.5, 0.05);
    use = nodes.filter((x) => x.lat >= s - mLat && x.lat <= n + mLat && x.lon >= w - mLon && x.lon <= e + mLon);
  }
  let s = Math.min(...use.map((x) => x.lat)), n = Math.max(...use.map((x) => x.lat));
  let w = Math.min(...use.map((x) => x.lon)), e = Math.max(...use.map((x) => x.lon));
  const padLat = Math.max((n - s) * 0.06, 0.01), padLon = Math.max((e - w) * 0.06, 0.01);
  s = Math.max(-85, s - padLat); n = Math.min(85, n + padLat); w = Math.max(-180, w - padLon); e = Math.min(180, e + padLon);
  return { s, n, w, e };
}
const inside = (b, lat, lon) => lat >= b.s && lat <= b.n && lon >= b.w && lon <= b.e;
const clampN = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

/* Web Mercator, in pixels at zoom z (the same maths OSM's tiles use). */
const merc = (lon, lat, z) => {
  const size = TILE * Math.pow(2, z), phi = Math.max(-85.0511, Math.min(85.0511, lat)) * Math.PI / 180;
  return [(lon + 180) / 360 * size, (1 - Math.log(Math.tan(phi) + 1 / Math.cos(phi)) / Math.PI) / 2 * size];
};
/* World coordinates: Mercator pixels at zoom 0 with tiles; without, an equirectangular plane
 * (x = lon·cos(mid latitude), y = −lat). Screen px per world unit is unit·2^z, so a zoom z means
 * about the same scale either way (z 17 is street level). */
function worldOf(tiles, b) {
  if (tiles) return { unit: 1, fw: (lon, lat) => merc(lon, lat, 0), inv: (x, y) => [x / TILE * 360 - 180, Math.atan(Math.sinh(Math.PI * (1 - 2 * y / TILE))) * 180 / Math.PI] };
  const k0 = Math.cos((b.s + b.n) / 2 * Math.PI / 180);
  return { unit: TILE / 360 / k0, fw: (lon, lat) => [lon * k0, -lat], inv: (x, y) => [x / k0, -y] };
}
const scale = (z) => M.unit * Math.pow(2, z);
const toScreen = (v, x, y) => { const s = scale(v.z); return [M.W / 2 + (x - v.cx) * s, M.H / 2 + (y - v.cy) * s]; };
const toWorld = (v, px, py) => { const s = scale(v.z); return [v.cx + (px - M.W / 2) / s, v.cy + (py - M.H / 2) / s]; };
/* Zoom between the fitted view and street level; pan only as far as the fitted area's edges. */
function clampView(v) {
  const z = clampN(v.z, M.minZ, Z_MAX), s = scale(z), hw = M.W / 2 / s, hh = M.H / 2 / s;
  return { z, cx: M.x1 - M.x0 > 2 * hw ? clampN(v.cx, M.x0 + hw, M.x1 - hw) : (M.x0 + M.x1) / 2,
    cy: M.y1 - M.y0 > 2 * hh ? clampN(v.cy, M.y0 + hh, M.y1 - hh) : (M.y0 + M.y1) / 2 };
}
const fitView = () => ({ cx: (M.x0 + M.x1) / 2, cy: (M.y0 + M.y1) / 2, z: M.minZ });
/* The view after zooming to z while the point (px, py) stays put under the pointer. */
function zoomView(v, px, py, z) {
  const zz = clampN(z, M.minZ, Z_MAX), [wx, wy] = toWorld(v, px, py), s = scale(zz);
  return { cx: wx - (px - M.W / 2) / s, cy: wy - (py - M.H / 2) / s, z: zz };
}
const zStep = (z, dz) => (dz > 0 ? Math.floor(z + 1e-6) + dz : Math.ceil(z - 1e-6) + dz);   // whole zoom levels: crisp tiles
const fx = (n) => String(Number(n.toPrecision(6)));
const decimals = (s) => { for (let d = 0; d < 8; d++) if (Math.abs(Math.round(s * Math.pow(10, d)) - s * Math.pow(10, d)) < 1e-6) return d; return 8; };

function buildMap() {
  els.mapHead = h('div');
  els.mapTiles = h('div', { class: 'tiles', 'aria-hidden': 'true' });
  els.mapGrat = svg('g'); els.mapTrail = svg('g'); els.mapDots = svg('g', { class: 'dots' });
  els.mapView = svg('g', null, els.mapGrat, els.mapTrail, els.mapDots);
  els.mapSvg = svg('svg', { class: 'map-svg', role: 'group', tabindex: 0,
    'aria-label': 'Node map. Arrow keys move the map, plus and minus zoom. Press Tab to reach the nodes, then arrow keys move between them and Enter opens one.' }, els.mapView);
  const ctl = (fk, text, label, fn, cls) => h('button', { type: 'button', class: 'map-btn' + (cls ? ' ' + cls : ''), 'data-fk': fk, 'aria-label': label, title: label, text, on: { click: fn } });
  els.mapZin = ctl('zin', '+', 'Zoom in', () => zoomBy(1), 'zoom');
  els.mapZout = ctl('zout', '−', 'Zoom out', () => zoomBy(-1), 'zoom');
  els.mapFit = ctl('fit', 'Fit', 'Fit the map to the main group of nodes', () => refit(false));
  els.mapAll = ctl('all', 'Show all', 'Show all nodes, including far-off ones', () => refit(true));
  els.mapPop = h('div', { class: 'map-pop', role: 'dialog', 'aria-labelledby': 'map-pop-t', tabindex: -1, hidden: true, on: { keydown: popKey } });
  els.mapFrame = h('div', { class: 'map-frame' }, els.mapTiles, els.mapSvg,
    h('div', { class: 'map-ctl' }, els.mapZin, els.mapZout, els.mapFit, els.mapAll), els.mapPop);
  els.mapNote = h('div');
  els.mapAttr = h('p', { class: 'small muted map-attr' });
  tabPanels.map.append(unverified(), panel('map', 'Map',
    'Nodes with a position, heard in the last 30 days. Drag to move the map, scroll or pinch to zoom, and click a node to see what it is. On a keyboard: arrow keys move the map, + and − zoom, Tab reaches the nodes, Enter opens one.',
    els.mapHead, els.mapFrame, els.mapAttr, els.mapNote));
  const s = els.mapSvg;
  s.addEventListener('pointerdown', onDown);
  s.addEventListener('pointermove', onMove);
  s.addEventListener('pointerup', onUp);
  s.addEventListener('pointercancel', onUp);
  s.addEventListener('click', onClick);
  s.addEventListener('dblclick', onDbl);
  s.addEventListener('wheel', onWheel, { passive: false });
  s.addEventListener('keydown', onKey);
  // Escape closes the card from anywhere on the Map tab (a tap doesn't always leave focus in the map).
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !e.defaultPrevented && mapSt.pop && tab === 'map') { e.preventDefault(); closePop(els.mapFrame.contains(document.activeElement)); }
  });
}

function drawMap() {
  if (gest.on || gest.settle || gest.anim) { gest.dirty = true; return; }      // not under a moving finger; redrawn when it settles
  const nodes = mapNodes(), tiles = rtSettings().map_tiles, W = Math.floor(els.mapFrame.clientWidth || tabPanels.map.clientWidth - 48);
  const H = Math.round(W < 520 ? clampN(innerHeight * 0.55, 320, 480) : clampN(W * 0.62, 280, 560));
  if (!changed('map', [nodes, tiles, W, H, mapSt.sel, mapSt.all, mapSt.trail, mapSt.pop, minute(), rtState])) return;
  if (!nodes.length) {
    M = null; mapSt.pop = null; dropTiles();
    rebuild(els.mapHead); rebuild(els.mapAttr);
    els.mapFrame.hidden = true;
    rebuild(els.mapNote, rtState === 'ok' ? empty('No nodes with a position yet', 'Nodes appear here when their adverts include a location. Many companions don’t share one.')
      : h('p', { class: 'muted loading-block', text: rtState === 'loading' ? 'Loading…' : 'The map appears once the Mesh Lens service is running.' }));
    return;
  }
  els.mapFrame.hidden = false;
  const b = fitBounds(nodes, mapSt.all), wd = worldOf(tiles, b), shown = nodes.filter((n) => inside(b, n.lat, n.lon));
  const bMain = mapSt.all ? fitBounds(nodes, false) : b, far = nodes.filter((n) => !inside(bMain, n.lat, n.lon)).length;
  const [x0, y0] = wd.fw(b.w, b.n), [x1, y1] = wd.fw(b.e, b.s);
  const fitZ = Math.log2(Math.min(W / (x1 - x0), H / (y1 - y0)) / wd.unit);
  M = { nodes, shown, tiles, W, H, far, x0, y0, x1, y1, unit: wd.unit, fw: wd.fw, inv: wd.inv, minZ: Math.min(fitZ, Z_MAX),
    pts: shown.map((n) => wd.fw(n.lon, n.lat)), index: new Map(shown.map((n, i) => [n.pubkey, i])), sx: [], sy: [], order: [] };
  const key = tiles + '|' + mapSt.all;
  if (key !== mapSt.fitKey) { mapSt.fitKey = key; mapSt.view = null; }
  const v = mapSt.view, c = v && wd.fw(v.lon, v.lat);
  base = live = clampView(v ? { cx: c[0], cy: c[1], z: v.z } : fitView());
  if (!M.index.has(mapSt.sel)) mapSt.sel = null;
  if (mapSt.pop) {
    const keys = mapSt.pop.keys.filter((k) => M.index.has(k)), one = M.index.has(mapSt.pop.one) ? mapSt.pop.one : null;
    mapSt.pop = keys.length ? Object.assign({}, mapSt.pop, { keys, one: one || (keys.length === 1 ? keys[0] : null) }) : null;
  }

  // Legend with counts per type.
  const per = Object.fromEntries(NODE_TYPES.map((t) => [t.id, 0]));
  for (const n of nodes) per[n.type]++;
  rebuild(els.mapHead, h('ul', { class: 'legend' }, NODE_TYPES.map((t) => h('li', null, typeKey(t.id), h('span', { class: 'legend-v', text: fmtN(per[t.id]) })))));

  els.mapFrame.style.height = H + 'px';                       // CSSOM with a number we computed
  els.mapAll.hidden = far === 0;
  drawLayers();
  drawPop();
  rebuild(els.mapAttr, tiles ? ['Map tiles © ', h('a', { href: 'https://www.openstreetmap.org/copyright', target: '_blank', rel: 'noopener noreferrer', text: 'OpenStreetMap contributors' }), '. ']
    : 'No map tiles: positions on a plain latitude/longitude grid. Street maps can be turned on in Settings. ',
  plural(shown.length, 'node', 'nodes') + ' on the map.');
  drawNote();
}
function drawNote() {
  if (!M) return;
  rebuild(els.mapNote, M.tiles && mapSt.tilesFailed && note('warn', 'Couldn’t load map tiles from OpenStreetMap', 'Check this browser’s internet connection. The nodes are still in the right places.'),
    !mapSt.all && M.far > 0 && note('info', null, plural(M.far, 'node is', 'nodes are') + ' far from the rest and left off, so the map stays readable.',
      h('div', { class: 'actions' }, h('button', { type: 'button', 'data-fk': 'mapall', text: 'Show all ' + fmtN(M.nodes.length), on: { click: () => refit(true) } }))));
}

/* Draw everything for the base view: graticule, trail, dots, tiles. Runs on data changes and when a gesture settles. */
function drawLayers() {
  const { W, H, shown } = M, v = base;
  els.mapView.removeAttribute('transform'); els.mapSvg.style.removeProperty('--inv'); els.mapTiles.style.transform = '';
  els.mapSvg.setAttribute('width', String(W)); els.mapSvg.setAttribute('height', String(H));
  els.mapSvg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
  const sp = M.pts.map(([x, y]) => toScreen(v, x, y));
  M.sx = sp.map((p) => p[0]); M.sy = sp.map((p) => p[1]);

  // Graticule when there are no tiles, labelled for the area in view. Lines run well past the edges so a drag doesn't show their ends.
  const g = [];
  if (!M.tiles) {
    const [lonW, latN] = M.inv(...toWorld(v, 0, 0)), [lonE, latS] = M.inv(...toWorld(v, W, H));
    const stepLat = niceStep(latN - latS, 4), stepLon = niceStep(lonE - lonW, W < 520 ? 3 : 4);
    for (let k = Math.ceil(latS / stepLat); k * stepLat <= latN; k++) {
      const la = k * stepLat, [, yy] = toScreen(v, ...M.fw(lonW, la));
      g.push(svg('line', { class: 'grat', x1: -4 * W, x2: 5 * W, y1: yy, y2: yy }),
        svg('text', { class: 'axis cs', x: 6, y: yy - 4, text: Math.abs(la).toFixed(decimals(stepLat)) + '°' + (la >= 0 ? 'N' : 'S') }));
    }
    for (let k = Math.ceil(lonW / stepLon); k * stepLon <= lonE; k++) {
      const lo = k * stepLon, [xx] = toScreen(v, ...M.fw(lo, latS));
      g.push(svg('line', { class: 'grat', x1: xx, x2: xx, y1: -4 * H, y2: 5 * H }),
        svg('text', { class: 'axis cs', x: xx + 4, y: H - 6, text: Math.abs(lo).toFixed(decimals(stepLon)) + '°' + (lo >= 0 ? 'E' : 'W') }));
    }
  }
  rebuild(els.mapGrat, g);

  // Trail (selected node only), under the dots.
  const sel = mapSt.sel ? shown[M.index.get(mapSt.sel)] : null;
  const tr = mapSt.trail && sel && mapSt.trail.pubkey === sel.pubkey && mapSt.trail.state === 'ok' ? mapSt.trail.points : null;
  const tp = tr ? tr.map((p) => toScreen(v, ...M.fw(p.lon, p.lat))) : [];
  rebuild(els.mapTrail, tp.length && [svg('polyline', { class: 'trail', points: tp.map(([x, y]) => r2(x) + ',' + r2(y)).join(' ') }),
    tp.map(([x, y]) => svg('circle', { class: 'trail-pt cs', cx: x, cy: y, r: 2.5 }))]);

  // Dots: one tab stop for the whole set (roving tabindex) over the dots in view, west to east.
  M.order = shown.map((n, i) => i).filter((i) => M.sx[i] >= 0 && M.sx[i] <= W && M.sy[i] >= 0 && M.sy[i] <= H);
  if (!M.order.some((i) => shown[i].pubkey === mapSt.focus)) mapSt.focus = M.order.length ? shown[M.order[0]].pubkey : null;
  const a = document.activeElement, fk = a && els.mapDots.contains(a) ? a.getAttribute('data-fk') : null;
  const r = W < 520 ? 4.5 : 4;
  const dots = shown.map((n, i) => {
    const on = n.pubkey === mapSt.sel;
    const el = shapeEl(n.type, M.sx[i], M.sy[i], on ? r + 2.5 : r, { class: 'dot cs' + (on ? ' sel' : ''), role: 'button', 'aria-haspopup': 'dialog',
      tabindex: n.pubkey === mapSt.focus ? 0 : -1, 'data-i': i, 'data-fk': 'dot-' + n.pubkey });
    el.append(svg('title', { text: (n.name || '(no name)') + ', ' + TYPE[n.type].one + (on ? ', selected' : '') }));
    return el;
  });
  const si = sel ? M.index.get(sel.pubkey) : -1;
  if (si >= 0) dots.push(dots.splice(si, 1)[0]);              // selected on top
  rebuild(els.mapDots, dots);
  if (fk) {
    const i = M.index.get(fk.slice(4));
    if (i !== undefined && M.order.includes(i)) focusFk(els.mapDots, fk); else els.mapSvg.focus();
  }

  drawTiles();
  els.mapZin.setAttribute('aria-disabled', String(v.z >= Z_MAX - 1e-6));
  els.mapZout.setAttribute('aria-disabled', String(v.z <= M.minZ + 1e-6));
  placePop();
}

/* ---------------------------------------------------------------- tiles
 * Only the tiles in view at the current whole zoom, at most TILE_CAP, requested when a view
 * settles (OpenStreetMap's tile policy forbids bulk or prefetch). An <img> already loaded is
 * reused while panning; tiles from the previous zoom stay underneath until the new ones are in. */
function dropTiles() { for (const t of tileEls.values()) t.img.remove(); tileEls.clear(); mapSt.tileZ = null; }
function tileRange(v, z) {
  const tw = TILE / Math.pow(2, z), [wx0, wy0] = toWorld(v, 0, 0), [wx1, wy1] = toWorld(v, M.W, M.H);
  const r = { tx0: Math.floor(wx0 / tw), tx1: Math.floor((wx1 - 1e-9) / tw), ty0: Math.max(0, Math.floor(wy0 / tw)), ty1: Math.min(Math.pow(2, z) - 1, Math.floor((wy1 - 1e-9) / tw)) };
  r.n = (r.tx1 - r.tx0 + 1) * (r.ty1 - r.ty0 + 1);
  return r;
}
function placeTile(t) {
  const tw = TILE / Math.pow(2, t.z), [l, tp] = toScreen(base, t.x * tw, t.y * tw), [rr, bt] = toScreen(base, (t.x + 1) * tw, (t.y + 1) * tw);
  const L = Math.round(l), T = Math.round(tp);
  t.img.style.left = L + 'px'; t.img.style.top = T + 'px';      // CSSOM with numbers we computed
  t.img.style.width = (Math.round(rr) - L) + 'px'; t.img.style.height = (Math.round(bt) - T) + 'px';
  return !(rr < 0 || bt < 0 || l > M.W || tp > M.H);
}
function drawTiles() {
  if (!M.tiles) { dropTiles(); return; }
  let z = clampN(Math.round(base.z), 0, Z_MAX), r = tileRange(base, z);
  while (r.n > TILE_CAP && z > 0) r = tileRange(base, --z);
  const need = new Set();
  for (let ty = r.ty0; ty <= r.ty1; ty++) for (let tx = r.tx0; tx <= r.tx1; tx++) need.add(z + '/' + tx + '/' + ty);
  let old = 0;
  for (const [k, t] of tileEls) {
    if (need.has(k)) { t.img.classList.remove('old'); placeTile(t); continue; }
    // Another zoom's loaded tile, still on screen: keep it underneath until this zoom's tiles are in.
    if (t.z !== z && t.state === 'ok' && placeTile(t) && old < TILE_CAP) { t.img.classList.add('old'); old++; } else { t.img.remove(); tileEls.delete(k); }
  }
  const n2 = Math.pow(2, z);
  for (const k of need) {
    if (tileEls.has(k)) continue;
    const [, x, y] = k.split('/').map(Number), t = { z, x, y, state: 'loading', img: null };
    t.img = h('img', { class: 'tile', alt: '',
      // OpenStreetMap's tile policy requires a Referer from browsers; without one it serves an
      // 'Access blocked' tile. 'origin' sends only scheme://host:port, never the path.
      referrerpolicy: 'origin', decoding: 'async', draggable: 'false', src: TILE_HOST + z + '/' + (((x % n2) + n2) % n2) + '/' + y + '.png',
      on: { load: () => tileDone(t, 'ok'), error: () => tileDone(t, 'error') } });
    placeTile(t);
    tileEls.set(k, t); els.mapTiles.append(t.img);
  }
  mapSt.tileZ = z;
  tileDone(null);
}
function tileDone(t, state) {
  if (t) t.state = state;
  const cur = [...tileEls.values()].filter((x) => x.z === mapSt.tileZ);
  if (cur.every((x) => x.state !== 'loading')) for (const [k, x] of tileEls) if (x.z !== mapSt.tileZ) { x.img.remove(); tileEls.delete(k); }
  const failed = cur.length > 0 && cur.every((x) => x.state === 'error');
  if (t && failed !== mapSt.tilesFailed && (failed || state === 'ok')) { mapSt.tilesFailed = failed; drawNote(); }
}

/* ---------------------------------------------------------------- moving the view */
function framePt(e) {
  const rc = els.mapFrame.getBoundingClientRect();
  return [e.clientX - rc.left - els.mapFrame.clientLeft, e.clientY - rc.top - els.mapFrame.clientTop];
}
/* Show the live view by transforming the drawn layers (no rebuild); they're redrawn once it settles. */
function applyLive() {
  if (!M || !live) return;
  const d = Math.pow(2, live.z - base.z), s = scale(live.z);
  const tx = M.W / 2 * (1 - d) + (base.cx - live.cx) * s, ty = M.H / 2 * (1 - d) + (base.cy - live.cy) * s;
  els.mapView.setAttribute('transform', 'matrix(' + [d, 0, 0, d, tx, ty].map(fx).join(' ') + ')');
  els.mapSvg.style.setProperty('--inv', fx(1 / d));
  els.mapTiles.style.transform = 'translate(' + fx(tx) + 'px,' + fx(ty) + 'px) scale(' + fx(d) + ')';
  placePop();
}
function setLive(v) {
  live = clampView(v);
  if (!gest.raf) gest.raf = requestAnimationFrame(() => { gest.raf = 0; applyLive(); });
  clearTimeout(gest.settle);
  gest.settle = setTimeout(commit, SETTLE_MS);
}
function commit() {
  clearTimeout(gest.settle); gest.settle = 0;
  if (gest.raf) { cancelAnimationFrame(gest.raf); gest.raf = 0; }
  if (!M || !live) return;
  base = live;
  const [lon, lat] = M.inv(base.cx, base.cy);
  mapSt.view = { lon, lat, z: base.z };
  drawLayers();
  if (gest.dirty && !gest.on && !gest.anim) { gest.dirty = false; drawMap(); }
}
/* Interrupted (a click, a new gesture): land where the animation was going. */
function stopAnim() { if (gest.anim) { cancelAnimationFrame(gest.anim); gest.anim = 0; live = gest.animTo; } }
/* A discrete move (buttons, keys, double-click): a short animation, then redraw. */
function jump(v) {
  if (!M) return;
  stopAnim();
  const from = live || base, to = clampView(v);
  gest.animTo = to;
  if (window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches) { live = to; commit(); return; }
  const t0 = performance.now();
  const step = (now) => {
    const k = Math.min(1, (now - t0) / 180), e = 1 - Math.pow(1 - k, 3);
    if (k < 1) {
      live = { cx: from.cx + (to.cx - from.cx) * e, cy: from.cy + (to.cy - from.cy) * e, z: from.z + (to.z - from.z) * e };
      applyLive(); gest.anim = requestAnimationFrame(step);
    } else { gest.anim = 0; live = to; commit(); }
  };
  gest.anim = requestAnimationFrame(step);
}
function zoomBy(dz, i) {
  if (!M) return;
  const v = live || base, at = i !== undefined && i >= 0 ? [M.sx[i], M.sy[i]] : [M.W / 2, M.H / 2];
  jump(zoomView(v, at[0], at[1], zStep(v.z, dz)));
}
function refit(all) {
  mapSt.view = null;
  if (mapSt.all !== all || !M) { mapSt.all = all; drawMap(); return; }
  jump(fitView());
}

function startGesture() {
  const v = live || base, p = [...gest.ptrs.values()];
  if (p.length === 1) gest.start = { v, x: p[0].x, y: p[0].y, pinch: false };
  else {
    const [a, b] = p;
    gest.start = { v, pinch: true, d: Math.max(1, Math.hypot(a.x - b.x, a.y - b.y)), w: toWorld(v, (a.x + b.x) / 2, (a.y + b.y) / 2) };
  }
}
function onDown(e) {
  if (!M || e.pointerType === 'mouse' && e.button !== 0) return;
  if (e.pointerType === 'touch') gest.touchAt = e.timeStamp;
  stopAnim();
  const [x, y] = framePt(e);
  if (gest.ptrs.size >= 2) return;
  gest.ptrs.set(e.pointerId, { x, y });
  startGesture();
}
function beginMove() {
  if (gest.moved) return;
  gest.moved = gest.on = true;
  els.mapSvg.classList.add('dragging');
  for (const id of gest.ptrs.keys()) { try { els.mapSvg.setPointerCapture(id); } catch (err) { /* pointer already gone */ } }
}
function onMove(e) {
  if (!gest.ptrs.has(e.pointerId) || !gest.start) return;
  const [x, y] = framePt(e), st = gest.start;
  gest.ptrs.set(e.pointerId, { x, y });
  if (!st.pinch) {
    const dx = x - st.x, dy = y - st.y;
    if (!gest.moved && Math.hypot(dx, dy) < (e.pointerType === 'mouse' ? 3 : 8)) return;
    beginMove();
    const s = scale(st.v.z);
    setLive({ cx: st.v.cx - dx / s, cy: st.v.cy - dy / s, z: st.v.z });
  } else {
    beginMove();
    const [a, b] = gest.ptrs.values(), mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
    const z = clampN(st.v.z + Math.log2(Math.max(1, Math.hypot(a.x - b.x, a.y - b.y)) / st.d), M.minZ, Z_MAX), s = scale(z);
    setLive({ cx: st.w[0] - (mx - M.W / 2) / s, cy: st.w[1] - (my - M.H / 2) / s, z });
  }
}
function onUp(e) {
  if (!gest.ptrs.has(e.pointerId)) return;
  const moved = gest.moved, [x, y] = framePt(e);
  gest.ptrs.delete(e.pointerId);
  if (gest.ptrs.size) { startGesture(); return; }            // a pinch became a drag: carry on from here
  gest.on = gest.moved = false; gest.start = null;
  els.mapSvg.classList.remove('dragging');
  const quiet = () => { gest.quietUntil = e.timeStamp + 500; };   // the click that follows a drag or double-tap isn't a pick (touch clicks come late)
  if (moved) { quiet(); commit(); return; }
  if (e.type !== 'pointerup' || e.pointerType === 'mouse') return;
  // Double-tap on a touch screen zooms in (a mouse gets dblclick).
  if (gest.tap && e.timeStamp - gest.tap.t < 320 && Math.hypot(x - gest.tap.x, y - gest.tap.y) < 30) {
    gest.tap = null; quiet(); clearTimeout(gest.tapT);
    const v = live || base;
    jump(zoomView(v, x, y, zStep(v.z, 1)));
  } else gest.tap = { t: e.timeStamp, x, y };
}
function onDbl(e) {
  if (!M || e.timeStamp - gest.touchAt < 800) return;
  e.preventDefault();
  const [x, y] = framePt(e), v = live || base;
  jump(zoomView(v, x, y, zStep(v.z, e.shiftKey ? -1 : 1)));
}
function onWheel(e) {
  if (!M) return;
  const v = live || base, dz = clampN(-e.deltaY * (e.deltaMode === 1 ? 0.05 : e.deltaMode === 2 ? 1 : e.ctrlKey ? 0.01 : 0.002), -1, 1);
  if (dz < 0 && v.z <= M.minZ + 1e-6) return;                // fully zoomed out: let the page scroll on
  e.preventDefault();
  stopAnim();
  const [x, y] = framePt(e);
  setLive(zoomView(v, x, y, v.z + dz));
}

/* ---------------------------------------------------------------- selecting */
function onClick(e) {
  if (e.timeStamp < gest.quietUntil || !M) return;
  if (gest.settle || gest.anim) { stopAnim(); commit(); }
  const touch = e.pointerType === 'touch' || e.timeStamp - gest.touchAt < 800, [px, py] = framePt(e), R = touch ? 28 : 20;
  // Small dots are hard to hit, on a phone especially: take the nearest within R, plus any close enough to it to be mistaken for it.
  const hits = [];
  M.shown.forEach((n, i) => { const d = Math.hypot(M.sx[i] - px, M.sy[i] - py); if (d <= R) hits.push([d, i]); });
  hits.sort((a, b) => a[0] - b[0]);
  const keys = hits.length ? hits.filter(([d]) => d <= Math.min(R, hits[0][0] + NEAR_PX)).map(([, i]) => M.shown[i].pubkey) : [];
  const pick = () => { if (keys.length) openPop(keys, keys.length === 1 ? keys[0] : null, false); else if (mapSt.pop) closePop(false); };
  // On a touch screen wait a moment: a second tap makes it a double-tap zoom instead.
  clearTimeout(gest.tapT);
  if (touch) gest.tapT = setTimeout(pick, 280); else pick();
}
function onKey(e) {
  if (!M) return;
  const d = e.target.closest && e.target.closest('[data-i]'), i = d ? Number(d.getAttribute('data-i')) : -1;
  if (e.key === 'Escape' && mapSt.pop) { e.preventDefault(); closePop(true); return; }
  if (e.key === '+' || e.key === '=') { e.preventDefault(); zoomBy(1, i); return; }
  if (e.key === '-' || e.key === '_') { e.preventDefault(); zoomBy(-1, i); return; }
  if (!d) {
    const st = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key];
    if (!st || e.target !== els.mapSvg) return;
    e.preventDefault();
    const v = live || base, s = scale(v.z);
    jump({ cx: v.cx + st[0] * M.W / 5 / s, cy: v.cy + st[1] * M.H / 5 / s, z: v.z });
    return;
  }
  if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openPop([M.shown[i].pubkey], M.shown[i].pubkey, true); return; }
  const o = M.order, at = Math.max(0, o.indexOf(i));
  const j = { ArrowRight: at + 1, ArrowDown: at + 1, ArrowLeft: at - 1, ArrowUp: at - 1, Home: 0, End: o.length - 1 }[e.key];
  if (j === undefined || !o.length) return;
  e.preventDefault();
  const k = o[clampN(j, 0, o.length - 1)], next = els.mapDots.querySelector('[data-i="' + k + '"]');
  d.setAttribute('tabindex', '-1'); next.setAttribute('tabindex', '0'); next.focus();
  mapSt.focus = M.shown[k].pubkey;
}

/* ---------------------------------------------------------------- the popup card */
function openPop(keys, one, focus) {
  mapSt.pop = { keys: keys.slice(0, LIST_MAX), one, more: Math.max(0, keys.length - LIST_MAX) };
  mapSt.sel = one; mapSt.focus = one || keys[0]; mapSt.popFocus = focus; mapSt.popPanned = false;
  if (mapSt.trail && mapSt.trail.pubkey !== one) mapSt.trail = null;
  drawMap();
}
function closePop(returnFocus) {
  const p = mapSt.pop, pk = p && (p.one || p.keys[0]);
  mapSt.pop = null; mapSt.sel = null; mapSt.trail = null;
  if (pk) mapSt.focus = pk;                                   // the roving tab stop lands on the dot the card was for
  drawMap();
  if (!returnFocus) return;
  const i = M ? M.index.get(pk) : undefined;
  if (i !== undefined && M.order.includes(i)) focusFk(els.mapDots, 'dot-' + pk); else els.mapSvg.focus();
}
function popKey(e) {
  if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closePop(true); }
}
const popHead = (title) => h('div', { class: 'pop-head' }, title,
  h('button', { type: 'button', class: 'pop-x', 'data-fk': 'popx', 'aria-label': 'Close', title: 'Close (Esc)', text: '×', on: { click: () => closePop(true) } }));
const shapeIcon = (type) => svg('svg', { width: 14, height: 14, viewBox: '0 0 14 14', 'aria-hidden': 'true', focusable: 'false' }, shapeEl(type, 7, 7, 4.5));

function drawPop() {
  const p = mapSt.pop, el = els.mapPop;
  if (!p || !M) { el.hidden = true; rebuild(el); return; }
  el.hidden = false;
  const inPop = el.contains(document.activeElement);
  if (p.one) rebuildKeep(el, popCard(M.shown[M.index.get(p.one)], p.keys.length > 1 ? p.keys.length + p.more : 0));
  else rebuildKeep(el, popList(p.keys.map((k) => M.shown[M.index.get(k)]), p.more));
  placePop();
  if (mapSt.popFocus || inPop && !el.contains(document.activeElement)) { mapSt.popFocus = false; el.focus(); }
  if (!mapSt.popPanned) { mapSt.popPanned = true; fitPop(); }
}
function popList(ns, more) {
  const keys = ns.map((n) => n.pubkey);
  return [popHead(h('h3', { class: 'pop-title', id: 'map-pop-t', text: plural(ns.length + more, 'node', 'nodes') + ' here' })),
    h('p', { class: 'hint', text: 'Too close together to pick on the map. Choose one, or zoom in to separate them.' }),
    h('div', { class: 'actions pop-zoom' }, btn('pzoom', 'Zoom in here', null, () => zoomToKeys(keys))),
    h('ul', { class: 'pop-list' }, ns.map((n) => h('li', null, h('button', { type: 'button', class: 'pop-item', 'data-fk': 'pi-' + n.pubkey,
      on: { click: () => openPop(keys, n.pubkey, els.mapPop.contains(document.activeElement)) } },
    shapeIcon(n.type), nodeName(n.name), h('span', { class: 'small muted', text: TYPE[n.type].one }))))),
    more > 0 && h('p', { class: 'hint', text: 'And ' + fmtN(more) + ' more. Zoom in to see them.' })];
}
function zoomToKeys(keys) {
  const pts = keys.map((k) => M.pts[M.index.get(k)]), xs = pts.map((q) => q[0]), ys = pts.map((q) => q[1]), v = live || base;
  const dx = Math.max(...xs) - Math.min(...xs), dy = Math.max(...ys) - Math.min(...ys);
  const z = Math.max(zStep(v.z, 2), Math.log2(Math.min(M.W * 0.4 / Math.max(dx, 1e-12), M.H * 0.4 / Math.max(dy, 1e-12)) / M.unit));
  jump({ cx: (Math.max(...xs) + Math.min(...xs)) / 2, cy: (Math.max(...ys) + Math.min(...ys)) / 2, z: Math.min(z, Z_MAX) });
}
function popCard(n, of) {
  const t = mapSt.trail && mapSt.trail.pubkey === n.pubkey ? mapSt.trail : null;
  let trailUi = null;
  if (n.has_trail && t && t.state === 'ok') {
    const pts = t.points;
    trailUi = [btn('trail', 'Hide trail', null, () => { mapSt.trail = null; drawMap(); }),
      h('p', { class: 'small pop-wide', role: 'status', text: pts.length ? plural(pts.length, 'position', 'positions') + ', ' + when(pts[0].ts) + ' to ' + when(pts[pts.length - 1].ts) + '.' : 'No trail is kept for this node.' })];
  } else if (n.has_trail) {
    trailUi = [btn('trail', t && t.state === 'loading' ? 'Loading trail…' : 'Show trail', null, () => loadTrail(n.pubkey), t && t.state === 'loading' || !running()),
      t && t.state === 'error' && h('p', { class: 'err pop-wide', role: 'alert', text: 'Couldn’t load the trail: ' + t.error })];
  }
  // The map payload (DESIGN.md) has no first_seen or advert_count; the rows appear if the service ever sends them.
  const first = n.first_seen_ours || n.first_seen;
  return [of > 1 && h('button', { type: 'button', class: 'pop-back', 'data-fk': 'pback', text: '‹ All ' + of + ' nodes here',
    on: { click: () => openPop(mapSt.pop.keys, null, els.mapPop.contains(document.activeElement)) } }),
  popHead(h('h3', { class: 'pop-title', id: 'map-pop-t' }, nodeName(n.name))),
  facts([['Type', typeKey(n.type)], ['Key', h('code', { class: 'key', text: n.pubkey.slice(0, 12) + '…' })],
    ['Last heard', (ago(n.last_seen) || 'unknown') + (n.last_seen ? ' (' + when(n.last_seen) + ')' : '')],
    first && ['First heard', when(first)], n.advert_count !== null && ['Adverts', fmtN(n.advert_count)],
    ['Position', fmtPos(n.lat, n.lon, 5)]]),
  h('div', { class: 'actions' }, trailUi, osmLink(n.lat, n.lon, 'Open in OpenStreetMap'))];
}
/* Beside the dot (right, else left); if the map is too narrow for that, below it (else above). Always inside the frame. */
function placePop() {
  const p = mapSt.pop, el = els.mapPop;
  if (!p || el.hidden || !M) return null;
  const i = M.index.get(p.one || p.keys[0]);
  if (i === undefined) return null;
  const [ax, ay] = toScreen(live || base, M.pts[i][0], M.pts[i][1]), { W, H } = M, m = 8, gap = 14, cw = el.offsetWidth, ch = el.offsetHeight;
  let x, y, covers = false;
  if (ax + gap + cw <= W - m) x = ax + gap;
  else if (ax - gap - cw >= m) x = ax - gap - cw;
  if (x !== undefined) y = clampN(ay - 24, m, H - ch - m);
  else {
    x = clampN(ax - cw / 2, m, W - cw - m);
    if (ay + gap + ch <= H - m) y = ay + gap;
    else if (ay - gap - ch >= m) y = ay - gap - ch;
    else { y = clampN(ay + gap, m, H - ch - m); covers = true; }
  }
  el.style.left = Math.round(x) + 'px'; el.style.top = Math.round(y) + 'px';     // CSSOM with numbers we computed
  el.classList.toggle('off', ax < -4 || ay < -4 || ax > W + 4 || ay > H + 4);
  return { ay, ch, covers };
}
/* On a small map the card can cover its own dot: move the map once so the dot sits above the card. */
function fitPop() {
  const r = placePop();
  if (!r || !r.covers || r.ch + 14 + 40 > M.H) return;
  jump({ cx: base.cx, cy: base.cy + (r.ay - 24) / scale(base.z), z: base.z });
}

async function loadTrail(pubkey) {
  if (!HEX64.test(pubkey)) return;
  mapSt.trail = { pubkey, state: 'loading', points: [] };
  drawMap();
  try {
    const r = await runCmd('trail', { pubkey });
    const points = (Array.isArray(r.points) ? r.points : []).filter((p) => isObj(p) && coord(p.lat, 90) !== null && coord(p.lon, 180) !== null && numOr(p.ts) !== null)
      .map((p) => ({ ts: p.ts, lat: p.lat, lon: p.lon })).sort((a, b) => a.ts - b.ts);
    if (mapSt.trail && mapSt.trail.pubkey === pubkey) mapSt.trail = { pubkey, state: 'ok', points };
  } catch (e) {
    if (mapSt.trail && mapSt.trail.pubkey === pubkey) mapSt.trail = { pubkey, state: 'error', points: [], error: e.message };
  }
  drawMap();
}
