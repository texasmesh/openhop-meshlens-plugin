'use strict';
/* Mesh Lens page, part 2b: the Map tab (DESIGN.md R8, R9). No map library. Without tiles the
 * nodes are drawn on an equirectangular projection fitted to them, with a graticule; with the
 * map_tiles setting, OpenStreetMap tiles are plain <img>s placed by our own Web Mercator math and
 * the nodes use the same projection. Every coordinate on the page is a number computed here; a
 * node's name only reaches the map as <title> text. */

const MAP_MAX = 2000, TILE = 256, TILE_HOST = 'https://tile.openstreetmap.org/', HIT_PX = 22;
const mapSt = { sel: null, focus: null, all: false, trail: null, tileFails: 0, tileCount: 0 };
// trail: {pubkey, state: 'loading' | 'ok' | 'error', points: [{ts, lat, lon}], error}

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

/* Web Mercator, in pixels at zoom z (the same maths OSM's tiles use). */
const merc = (lon, lat, z) => {
  const size = TILE * Math.pow(2, z), phi = Math.max(-85.0511, Math.min(85.0511, lat)) * Math.PI / 180;
  return [(lon + 180) / 360 * size, (1 - Math.log(Math.tan(phi) + 1 / Math.cos(phi)) / Math.PI) / 2 * size];
};
function projection(b, W, H, tiles) {
  if (tiles) {
    let z = 17;
    for (; z > 1; z--) {
      const [x0, y0] = merc(b.w, b.n, z), [x1, y1] = merc(b.e, b.s, z);
      if (x1 - x0 <= W && y1 - y0 <= H) break;
    }
    const [x0, y0] = merc(b.w, b.n, z), [x1, y1] = merc(b.e, b.s, z);
    const ox = (x0 + x1) / 2 - W / 2, oy = (y0 + y1) / 2 - H / 2;
    return { z, ox, oy, xy: (lon, lat) => { const [x, y] = merc(lon, lat, z); return [x - ox, y - oy]; } };
  }
  const k0 = Math.cos((b.s + b.n) / 2 * Math.PI / 180);
  const k = Math.min(W / ((b.e - b.w) * k0), H / (b.n - b.s));
  const ox = (W - (b.e - b.w) * k0 * k) / 2, oy = (H - (b.n - b.s) * k) / 2;
  return { xy: (lon, lat) => [ox + (lon - b.w) * k0 * k, oy + (b.n - lat) * k], k, k0 };
}

function buildMap() {
  els.mapHead = h('div');
  els.mapFrame = h('div', { class: 'map-frame' });
  els.mapNote = h('div');
  els.mapAttr = h('p', { class: 'small muted map-attr' });
  els.mapDetails = h('div', { class: 'map-details' });
  tabPanels.map.append(unverified(), panel('map', 'Map',
    'Nodes with a position, heard in the last 30 days. Select one (click it, or Tab to the map, move with the arrow keys and press Enter) to see its details.',
    els.mapHead, els.mapFrame, els.mapAttr, els.mapNote, els.mapDetails));
}

function drawMap() {
  const nodes = mapNodes(), tiles = rtSettings().map_tiles, W = Math.floor(els.mapFrame.clientWidth || tabPanels.map.clientWidth - 48);
  if (!changed('map', [nodes, tiles, W, mapSt.sel, mapSt.all, mapSt.trail, minute(), rtState])) return;
  if (!nodes.length) {
    rebuild(els.mapHead); rebuild(els.mapDetails); rebuild(els.mapAttr); rebuild(els.mapNote);
    els.mapFrame.hidden = true;
    rebuild(els.mapNote, rtState === 'ok' ? empty('No nodes with a position yet', 'Nodes appear here when their adverts include a location. Many companions don’t share one.')
      : h('p', { class: 'muted loading-block', text: rtState === 'loading' ? 'Loading…' : 'The map appears once the Mesh Lens service is running.' }));
    return;
  }
  els.mapFrame.hidden = false;
  const H = Math.round(Math.max(280, Math.min(560, W * 0.62)));
  const b = fitBounds(nodes, mapSt.all), P = projection(b, W, H, tiles);
  const shown = nodes.filter((n) => inside(b, n.lat, n.lon)), hidden = nodes.length - shown.length;
  if (!shown.some((n) => n.pubkey === mapSt.focus)) mapSt.focus = shown.length ? shown[0].pubkey : null;
  const sel = nodes.find((n) => n.pubkey === mapSt.sel) || null;
  if (!sel) mapSt.sel = null;

  // Legend with counts per type.
  const per = Object.fromEntries(NODE_TYPES.map((t) => [t.id, 0]));
  for (const n of nodes) per[n.type]++;
  rebuild(els.mapHead, h('ul', { class: 'legend' }, NODE_TYPES.map((t) => h('li', null, typeKey(t.id), h('span', { class: 'legend-v', text: fmtN(per[t.id]) })))));

  // Tiles (opt-in): integer tile coordinates from our own maths; plain <img>, no referrer.
  const layers = [];
  mapSt.tileFails = 0; mapSt.tileCount = 0;
  if (tiles) {
    const n2 = Math.pow(2, P.z), tl = h('div', { class: 'tiles', 'aria-hidden': 'true' });
    for (let ty = Math.max(0, Math.floor(P.oy / TILE)); ty <= Math.min(n2 - 1, Math.floor((P.oy + H) / TILE)); ty++) {
      for (let tx = Math.floor(P.ox / TILE); tx <= Math.floor((P.ox + W) / TILE); tx++) {
        const wx = ((tx % n2) + n2) % n2;
        const img = h('img', { class: 'tile', src: TILE_HOST + P.z + '/' + wx + '/' + ty + '.png', alt: '', width: TILE, height: TILE,
          // OpenStreetMap's tile policy requires a Referer from browsers; without one it serves an
          // 'Access blocked' tile. 'origin' sends only scheme://host:port, never the path.
          referrerpolicy: 'origin', decoding: 'async', draggable: 'false', on: { error: tileFailed } });
        img.style.left = Math.round(tx * TILE - P.ox) + 'px';   // CSSOM with numbers we computed
        img.style.top = Math.round(ty * TILE - P.oy) + 'px';
        tl.append(img); mapSt.tileCount++;
      }
    }
    layers.push(tl);
  }

  // Graticule when there are no tiles, so the plain map still has a sense of place.
  const g = [];
  if (!tiles) {
    const stepLat = niceStep(b.n - b.s, 4), stepLon = niceStep(b.e - b.w, 4);
    const dp = (s) => Math.max(0, -Math.floor(Math.log10(s) + 1e-9));
    for (let la = Math.ceil(b.s / stepLat) * stepLat; la <= b.n; la += stepLat) {
      const [, yy] = P.xy(b.w, la);
      g.push(svg('line', { class: 'grat', x1: 0, x2: W, y1: yy, y2: yy }),
        svg('text', { class: 'axis', x: 6, y: yy - 4, text: Math.abs(la).toFixed(dp(stepLat)) + '°' + (la >= 0 ? 'N' : 'S') }));
    }
    for (let lo = Math.ceil(b.w / stepLon) * stepLon; lo <= b.e; lo += stepLon) {
      const [xx] = P.xy(lo, b.s);
      g.push(svg('line', { class: 'grat', x1: xx, x2: xx, y1: 0, y2: H }),
        svg('text', { class: 'axis', x: xx + 4, y: H - 6, text: Math.abs(lo).toFixed(dp(stepLon)) + '°' + (lo >= 0 ? 'E' : 'W') }));
    }
  }

  // Trail (selected node only), under the dots.
  const tr = mapSt.trail && sel && mapSt.trail.pubkey === sel.pubkey && mapSt.trail.state === 'ok' ? mapSt.trail.points : null;
  if (tr && tr.length) {
    const pts = tr.map((p) => P.xy(p.lon, p.lat));
    g.push(svg('polyline', { class: 'trail', points: pts.map(([x, y]) => r2(x) + ',' + r2(y)).join(' ') }),
      pts.map(([x, y]) => svg('circle', { class: 'trail-pt', cx: x, cy: y, r: 2.5 })));
  }

  // Dots: one tab stop for the whole map (roving tabindex), arrows move, Enter selects.
  const r = W < 520 ? 4.5 : 4;
  const dots = shown.map((n, i) => {
    const [x, y] = P.xy(n.lon, n.lat);
    const el = shapeEl(n.type, x, y, n.pubkey === mapSt.sel ? r + 2.5 : r, { class: 'dot' + (n.pubkey === mapSt.sel ? ' sel' : ''), role: 'button',
      tabindex: n.pubkey === mapSt.focus ? 0 : -1, 'data-i': i, 'data-fk': 'dot-' + n.pubkey });
    el.append(svg('title', { text: (n.name || '(no name)') + ', ' + TYPE[n.type].one + (n.pubkey === mapSt.sel ? ', selected' : '') }));
    return el;
  });
  const selIdx = shown.findIndex((n) => n.pubkey === mapSt.sel);
  if (selIdx >= 0) dots.push(dots.splice(selIdx, 1)[0]);          // selected on top
  const dotLayer = svg('g', { class: 'dots' }, dots);
  const map = svg('svg', { class: 'map-svg', width: W, height: H, viewBox: '0 0 ' + W + ' ' + H, role: 'group', 'aria-label': 'Node map. Use the arrow keys to move between nodes and Enter to select one.' },
    tiles ? null : svg('rect', { class: 'map-bg', x: 0, y: 0, width: W, height: H }), g, dotLayer);
  const pick = (i) => { const n = shown[i]; if (n) { mapSt.sel = n.pubkey; mapSt.focus = n.pubkey; drawMap(); } };
  map.addEventListener('click', (e) => {
    const d = e.target.closest && e.target.closest('[data-i]');
    if (d) { pick(Number(d.getAttribute('data-i'))); return; }
    // Small dots are hard to hit, on a phone especially: take the nearest one within HIT_PX.
    const rc = map.getBoundingClientRect(), px = e.clientX - rc.left, py = e.clientY - rc.top;
    let best = -1, bd = HIT_PX * HIT_PX;
    shown.forEach((n, i) => { const [x, y] = P.xy(n.lon, n.lat), dd = (x - px) ** 2 + (y - py) ** 2; if (dd < bd) { bd = dd; best = i; } });
    if (best >= 0) pick(best);
  });
  map.addEventListener('keydown', (e) => {
    const d = e.target.closest && e.target.closest('[data-i]');
    if (!d) return;
    const i = Number(d.getAttribute('data-i'));
    const j = { ArrowRight: i + 1, ArrowDown: i + 1, ArrowLeft: i - 1, ArrowUp: i - 1, Home: 0, End: shown.length - 1 }[e.key];
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(i); return; }
    if (j === undefined) return;
    e.preventDefault();
    const k = Math.max(0, Math.min(shown.length - 1, j)), next = map.querySelector('[data-i="' + k + '"]');
    d.setAttribute('tabindex', '-1'); next.setAttribute('tabindex', '0'); next.focus();
    mapSt.focus = shown[k].pubkey;
  });
  els.mapFrame.style.height = H + 'px';
  layers.push(map);
  rebuildKeep(els.mapFrame, layers);

  rebuild(els.mapAttr, tiles ? ['Map tiles © ', h('a', { href: 'https://www.openstreetmap.org/copyright', target: '_blank', rel: 'noopener noreferrer', text: 'OpenStreetMap contributors' }), '. ']
    : 'No map tiles: positions on a plain latitude/longitude grid. Street maps can be turned on in Settings. ',
  plural(shown.length, 'node', 'nodes') + ' shown.');
  rebuild(els.mapNote, hidden > 0 && note('info', null, plural(hidden, 'node is', 'nodes are') + ' far from the rest and not shown, so the map stays readable.',
    h('div', { class: 'actions' }, h('button', { type: 'button', 'data-fk': 'mapall', text: 'Show all ' + fmtN(nodes.length), on: { click: () => { mapSt.all = true; drawMap(); } } }))),
  mapSt.all && nodes.length >= 20 && h('div', { class: 'actions' }, h('button', { type: 'button', 'data-fk': 'mapfit', text: 'Fit to the main group', on: { click: () => { mapSt.all = false; drawMap(); } } })));
  drawMapDetails(sel);
}
function tileFailed() {
  mapSt.tileFails++;
  if (mapSt.tileFails === mapSt.tileCount) rebuild(els.mapNote, note('warn', 'Couldn’t load map tiles from OpenStreetMap', 'Check this browser’s internet connection. The nodes are still in the right places.'));
}

function drawMapDetails(n) {
  if (!n) { rebuild(els.mapDetails, h('p', { class: 'small muted', text: 'No node selected.' })); return; }
  const t = mapSt.trail && mapSt.trail.pubkey === n.pubkey ? mapSt.trail : null;
  let trailUi;
  if (!n.has_trail) {
    trailUi = h('p', { class: 'hint', text: (n.type === 'Chat Node' || n.type === 'Sensor') && !rtSettings().companion_trails
      ? 'No trail: trails for companions and sensors are off in Settings.' : 'No trail: this node hasn’t moved since Mesh Lens started recording.' });
  } else if (t && t.state === 'ok') {
    const pts = t.points;
    trailUi = [h('p', { class: 'small', role: 'status', text: pts.length ? plural(pts.length, 'position', 'positions') + ', ' + when(pts[0].ts) + ' to ' + when(pts[pts.length - 1].ts) + '.' : 'No trail is kept for this node.' }),
      btn('trail', 'Hide trail', null, () => { mapSt.trail = null; drawMap(); })];
  } else {
    trailUi = [btn('trail', t && t.state === 'loading' ? 'Loading trail…' : 'Show trail', null, () => loadTrail(n.pubkey), t && t.state === 'loading' || !running()),
      t && t.state === 'error' && h('p', { class: 'err', role: 'alert', text: 'Couldn’t load the trail: ' + t.error })];
  }
  rebuildKeep(els.mapDetails, h('h3', { class: 'detail-title' }, nodeName(n.name)),
    facts([['Type', typeKey(n.type)], ['Position', fmtPos(n.lat, n.lon, 5)], ['Last heard', (ago(n.last_seen) || 'unknown') + (n.last_seen ? ' (' + when(n.last_seen) + ')' : '')]]),
    h('div', { class: 'actions gap-top' }, osmLink(n.lat, n.lon, 'Open in OpenStreetMap'), trailUi));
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
