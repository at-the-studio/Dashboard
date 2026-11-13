// 🔹---💠---🔹•MEMORY GRAPH LAYOUT — importance physics (2026-11-12)•🔹---💠---🔹
// Myra 2026-11-12: memories "are still too bunched together too easily. They need to spread out and act
// differently based on the importance or weight of the memory." ForceAtlas2 (layout.js) had no idea what
// a memory's importance was and nothing stopped nodes sitting on top of each other. This is d3-force-3d,
// where every force can be set per node:
//   - charge:   important memories push harder, so they get room around them
//   - collide:  nothing overlaps; the no-go radius grows with importance
//   - links:    strong links rest short, weak links stretch out
//   - inertia:  important memories are heavy (move less), so their cluster settles around them
//   - radial:   a gentle pull to a shell by importance: minor memories drift to the rim, big ones sit inward
// It runs twice: 2D for the normal page and 3D for Hologram mode.
//
//   node layout_d3.mjs in.json out.json [ticks]
// in.json:  {"nodes": [id, ...], "imp": {id: importance}, "edges": [[source, target, weight], ...],
//            "init": {id: [x, y]}  (optional: the ForceAtlas2 layout to start from)}
// Starting from scratch spread everything into one even disc and lost the clusters (rendered 2026-11-12),
// so with "init" it starts from ForceAtlas2's clusters (rescaled so a typical link is ~45 units) and the
// importance forces loosen them from there at a lower starting heat.
// out.json: {"pos2": {id: [x, y]}, "pos3": {id: [x, y, z]}}
import fs from 'fs';
import {forceSimulation, forceManyBody, forceLink, forceCollide, forceRadial} from 'd3-force-3d';

const [, , inPath, outPath, tickArg] = process.argv;
const data = JSON.parse(fs.readFileSync(inPath, 'utf8'));
const TICKS = parseInt(tickArg || '400', 10);
// tuning knobs (env D3_OPTS='{"...": n}' overrides, for test renders)
// Chosen 2026-11-12 by rendering variants of Lang's real graph: these opened the core without merging clusters.
const O = Object.assign({charge: 25, chargeImp: 150, reach2: 1100, reach3: 1300, alpha2: 0.8, alpha3: 0.9,
                         radial2: 0.003, radial3: 0.01, linkBase: 22, linkStretch: 110, zSpread: 1.0, dims: [2, 3]},
                        process.env.D3_OPTS ? JSON.parse(process.env.D3_OPTS) : {});

const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
// importance runs 0.2 .. 1.6 (most sit at 0.2-0.3 or 0.8); 0 = minor, 1 = the most important
const impN = imp => clamp((Number(imp) - 0.2) / 0.9, 0, 1);

// ForceAtlas2 start, rescaled so the median link is ~45 units long
const INIT = data.init || null;
let initScale = 1;
if (INIT) {
  const ls = [];
  for (const [s, t] of data.edges) { const a = INIT[s], b = INIT[t]; if (a && b) ls.push(Math.hypot(a[0] - b[0], a[1] - b[1])); }
  ls.sort((x, y) => x - y);
  initScale = 45 / (ls[Math.floor(ls.length / 2)] || 45);
}
let initR90 = 1000;   // 90th-percentile radius of the (rescaled) start, for the 3D depth
if (INIT) {
  const pts = Object.values(INIT), cx = pts.reduce((a, p) => a + p[0], 0) / pts.length, cy = pts.reduce((a, p) => a + p[1], 0) / pts.length;
  const rs = pts.map(p => Math.hypot(p[0] - cx, p[1] - cy) * initScale).sort((a, b) => a - b);
  initR90 = rs[Math.floor(rs.length * 0.9)] || 1000;
}
let seed = 42;
const rand = () => { seed = (seed * 1103515245 + 12345) % 2147483648; return seed / 2147483648; };

// Connected groups, for the 3D lift. Lifting every memory to its own random depth is right for the main web
// (the forces pull linked memories back together), but a small detached group was packed into a tiny spot in
// 2D and has too few links to pull itself back: it came out as a tall thin column (Sydney, 2026-11-13, whose
// web is much sparser than Lang's). So a small group is lifted as one: one random depth for the group, each
// member jittered only by the group's own size.
const comp = new Map();
{
  const parent = new Map(data.nodes.map(id => [id, id]));
  const find = x => { while (parent.get(x) !== x) { parent.set(x, parent.get(parent.get(x))); x = parent.get(x); } return x; };
  for (const [s, t] of data.edges) if (parent.has(s) && parent.has(t)) parent.set(find(s), find(t));
  const members = new Map();
  data.nodes.forEach(id => { const r = find(id); (members.get(r) || members.set(r, []).get(r)).push(id); });
  let biggest = null;
  members.forEach((m, r) => { if (!biggest || m.length > members.get(biggest).length) biggest = r; });
  members.forEach((m, r) => {
    let cx = 0, cy = 0, n = 0;
    if (INIT) m.forEach(id => { const p = INIT[id]; if (p) { cx += p[0]; cy += p[1]; n++; } });
    let rad = 0;
    if (INIT && n) m.forEach(id => { const p = INIT[id]; if (p) rad = Math.max(rad, Math.hypot(p[0] - cx / n, p[1] - cy / n) * initScale); });
    const info = {main: r === biggest, rad: Math.max(rad, 4), z: null};
    m.forEach(id => comp.set(id, info));
  });
}

function layout(dims) {
  seed = 42;
  const nodes = data.nodes.map(id => {
    const n = {id, k: impN((data.imp || {})[id] ?? 0.5)}, p = INIT && INIT[id];
    if (p) {
      n.x = p[0] * initScale; n.y = p[1] * initScale;
      // 3D: lift the flat start into depth comparable to its width (a ball, not a disc); the forces then
      // pull linked memories back together, so clusters come out as 3D blobs
      if (dims === 3) {
        const c = comp.get(id);
        if (!c || c.main) n.z = (rand() + rand() + rand() - 1.5) * initR90 * O.zSpread;
        else {
          if (c.z === null) c.z = (rand() + rand() + rand() - 1.5) * initR90 * O.zSpread;
          n.z = c.z + (rand() - 0.5) * 2 * c.rad;
        }
      }
    }
    return n;
  });
  const seen = new Set(), links = [];
  const idx = new Map(nodes.map((n, i) => [n.id, i]));
  for (const [s, t, w] of data.edges) {
    if (s === t || !idx.has(s) || !idx.has(t)) continue;
    const key = s < t ? s + '|' + t : t + '|' + s;
    if (seen.has(key)) continue;
    seen.add(key);
    links.push({source: s, target: t, w: clamp(Number(w) || 0.5, 0.05, 1)});
  }
  const deg = new Map();
  links.forEach(l => { deg.set(l.source, (deg.get(l.source) || 0) + 1); deg.set(l.target, (deg.get(l.target) || 0) + 1); });
  const R = 26 * Math.sqrt(nodes.length) * (dims === 3 ? 0.55 : 1);   // rough size of the whole web
  const reach = INIT ? (dims === 3 ? O.reach3 : O.reach2) : R * 0.6;   // how far a memory's push carries

  const sim = forceSimulation(nodes, dims)
    .force('charge', forceManyBody().strength(n => -(O.charge + O.chargeImp * n.k)).theta(0.9).distanceMax(reach))
    .force('link', forceLink(links).id(n => n.id)
      .distance(l => O.linkBase + O.linkStretch * (1 - l.w))
      .strength(l => (0.25 + 0.75 * l.w) / Math.min(deg.get(l.source.id ?? l.source) || 1, deg.get(l.target.id ?? l.target) || 1)))
    .force('collide', forceCollide(n => 5 + 11 * n.k).strength(0.85).iterations(1))
    .force('radial', forceRadial(n => R * (0.3 + 0.7 * (1 - n.k))).strength(INIT ? (dims === 3 ? O.radial3 : O.radial2) : 0.012))
    // runs last: an important memory keeps less of each tick's push, so it acts heavy
    .force('inertia', () => { for (const n of nodes) { const m = 1 / (1 + 1.6 * n.k); n.vx *= m; n.vy *= m; if (dims === 3) n.vz *= m; } })
    .alpha(INIT ? (dims === 3 ? O.alpha3 : O.alpha2) : 1)
    .alphaDecay(1 - Math.pow(0.001, 1 / TICKS))
    .velocityDecay(0.35)
    .stop();
  for (let i = 0; i < TICKS; i++) sim.tick();
  const out = {};
  nodes.forEach(n => { out[n.id] = dims === 3 ? [n.x, n.y, n.z] : [n.x, n.y]; });
  return {out, links: links.length};
}

const t0 = Date.now();
const a = O.dims.includes(2) ? layout(2) : {out: null, links: 0}; const t2 = Date.now();
const b = O.dims.includes(3) ? layout(3) : {out: null, links: 0};
fs.writeFileSync(outPath, JSON.stringify({pos2: a.out, pos3: b.out}));
console.log(`d3: ${data.nodes.length} nodes, ${a.links || b.links} links, ${TICKS} ticks: 2D ${((t2 - t0) / 1000).toFixed(1)}s, 3D ${((Date.now() - t2) / 1000).toFixed(1)}s`);
