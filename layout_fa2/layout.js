// ForceAtlas2 layout for the memory graph (2026-10-25). networkx's spring layout squashed ~6k
// memories into one round blob ("it doesn't push them apart hard enough"); its own FA2 is pure
// Python and didn't finish in 20 min. This is graphology's FA2 with Barnes-Hut: same algorithm the
// page uses, seconds instead of minutes. LinLog mode is what pulls clusters apart from each other.
//
//   node layout.js in.json out.json [iterations]
// in.json:  {"nodes": [id, ...], "edges": [[source, target, weight], ...]}
// out.json: {"id": [x, y], ...}
const fs = require('fs');
const Graph = require('graphology');
const forceAtlas2 = require('graphology-layout-forceatlas2');

const [, , inPath, outPath, itArg] = process.argv;
const data = JSON.parse(fs.readFileSync(inPath, 'utf8'));
const iterations = parseInt(itArg || '600', 10);

const g = new Graph({type: 'undirected', multi: false});
// Deterministic start (same seed every night), so the web doesn't flip around between days.
let seed = 42;
const rand = () => { seed = (seed * 1103515245 + 12345) % 2147483648; return seed / 2147483648; };
for (const id of data.nodes) g.addNode(id, {x: rand() * 1000 - 500, y: rand() * 1000 - 500});
for (const [s, t, w] of data.edges) {
  if (s === t || !g.hasNode(s) || !g.hasNode(t) || g.hasEdge(s, t)) continue;
  g.addEdge(s, t, {weight: Math.max(0.05, w)});
}

const settings = Object.assign(forceAtlas2.inferSettings(g), {
  // Tuned 2026-10-25 by rendering variants of the real graph: LinLog and strong gravity both turned it
  // into an even disc; plain FA2 with this much repulsion is the one where clusters and arms separate.
  linLogMode: false,
  barnesHutOptimize: true,
  barnesHutTheta: 0.6,
  scalingRatio: 6,           // repulsion: higher = clusters further apart
  gravity: 1,
  strongGravityMode: false,
  outboundAttractionDistribution: false,
  edgeWeightInfluence: 1,
  adjustSizes: false,
  slowDown: 1,
}, process.env.FA2_SETTINGS ? JSON.parse(process.env.FA2_SETTINGS) : {});
const t0 = Date.now();
forceAtlas2.assign(g, {iterations, settings, getEdgeWeight: 'weight'});
const out = {};
g.forEachNode((id, a) => { out[id] = [a.x, a.y]; });
fs.writeFileSync(outPath, JSON.stringify(out));
console.log(`fa2: ${g.order} nodes, ${g.size} edges, ${iterations} iterations in ${((Date.now() - t0) / 1000).toFixed(1)}s`);
