#!/usr/bin/env python3

import json, os, sys, time
from collections import defaultdict

import mysql.connector
import networkx as nx
from dotenv import dotenv_values

HERE = os.path.dirname(os.path.abspath(__file__))
TOP_SIM = 2                 # keep in step with TOP_SIM in static/graph.html
# keyword-backbone edge type per bot (same as _GRAPH_TUNING kw_etype in app.py): Lang 'shares_topic' (from
# backfill_memory_edges.py); Sydney's keyword backbone is 'relates_to', her semantic links 'similar_to'
KW_ETYPE = {'lang': 'shares_topic', 'sydney': 'relates_to'}
CHOSEN_ETYPE = 'lang_linked'   # links Lang made himself (Lang PR 53/41); never part of the layout
ENVS = {'lang': ('/home/lang/Downloads/LangFinal/Lang/.env', 'lang_memories'),
        'sydney': ('/home/lang/Downloads/SydneyFinal/Sydney-main/.env', 'sydney_memories')}


NODE_BIN = '/home/lang/.nvm/versions/node/v20.19.3/bin/node'   # cron has no nvm on PATH
FA2_SCRIPT = os.path.join(HERE, 'layout_fa2', 'layout.js')
FA2_ITERATIONS = 1500
D3_SCRIPT = os.path.join(HERE, 'layout_fa2', 'layout_d3.mjs')
# Per-bot physics overrides on layout_d3.mjs's defaults. Lang 2026-11-25 (Myra: "spread the brain out more...
# use the space more like real outer space", previewed at ?layout=test and approved): stronger and longer-reaching
# push, shorter tighter links inside clusters, almost no pull into a ball, so topics form separate clumps.
D3_TUNE_BY_BOT = {'lang': {'charge': 45, 'chargeImp': 220, 'reach2': 2500, 'reach3': 3500,
                           'radial2': 0.001, 'radial3': 0.0015, 'linkBase': 12, 'linkStretch': 70}}
_BOT = None   # set by build(): which bot's tuning _d3_layout uses
D3_TICKS = 400


def _fa2_layout(g):
    """ForceAtlas2 (LinLog, Barnes-Hut) via graphology in node (2026-10-25: Myra — the spring layout
    "doesn't push them apart hard enough"; it was one round blob, and networkx's own FA2 is pure Python
    and didn't finish in 20 min). Returns {id: (x, y)} or None on any failure."""
    import subprocess, tempfile
    try:
        with tempfile.TemporaryDirectory() as td:
            src, dst = os.path.join(td, 'in.json'), os.path.join(td, 'out.json')
            with open(src, 'w') as f:
                json.dump({'nodes': list(g.nodes()),
                           'edges': [[s, t, d.get('weight', 0.5)] for s, t, d in g.edges(data=True)]}, f)
            r = subprocess.run([NODE_BIN, FA2_SCRIPT, src, dst, str(FA2_ITERATIONS)],
                               capture_output=True, text=True, timeout=1800)
            if r.returncode != 0:
                print(f"[GRAPH LAYOUT] fa2 failed ({r.returncode}): {r.stderr.strip()[-300:]}")
                return None
            print(f"[GRAPH LAYOUT] {r.stdout.strip()}")
            with open(dst) as f:
                return {k: (v[0], v[1]) for k, v in json.load(f).items()}
    except Exception as e:
        print(f"[GRAPH LAYOUT] fa2 unavailable ({type(e).__name__}: {e}) — falling back to spring layout")
        return None


def _d3_layout(g, imp, init=None, dims=(2, 3)):
    """Importance physics via d3-force-3d (2026-11-12, Myra: "too bunched together... act differently based
    on the importance or weight of the memory"). Returns ({id: (x, y)} | None, {id: (x, y, z)} | None);
    a layout that wasn't asked for (dims) or failed comes back None."""
    import subprocess, tempfile
    try:
        with tempfile.TemporaryDirectory() as td:
            src, dst = os.path.join(td, 'in.json'), os.path.join(td, 'out.json')
            with open(src, 'w') as f:
                json.dump({'nodes': list(g.nodes()), 'imp': {str(k): v for k, v in imp.items()},
                           'edges': [[s, t, d.get('weight', 0.5)] for s, t, d in g.edges(data=True)],
                           'init': ({str(k): [p[0], p[1]] for k, p in init.items()} if init else None)}, f)
            r = subprocess.run([NODE_BIN, D3_SCRIPT, src, dst, str(D3_TICKS)],
                               capture_output=True, text=True, timeout=1800,
                               env=dict(os.environ, D3_OPTS=json.dumps({**D3_TUNE_BY_BOT.get(_BOT, {}), **json.loads(os.environ.get('D3_TUNE') or '{}'), 'dims': list(dims)})))   # D3_TUNE: test-render knob overrides
            if r.returncode != 0:
                print(f"[GRAPH LAYOUT] d3 failed ({r.returncode}): {r.stderr.strip()[-300:]}")
                return None, None
            print(f"[GRAPH LAYOUT] {r.stdout.strip()}")
            with open(dst) as f:
                d = json.load(f)
            return ({k: (v[0], v[1]) for k, v in d['pos2'].items()} if d.get('pos2') else None,
                    {k: (v[0], v[1], v[2]) for k, v in d['pos3'].items()} if d.get('pos3') else None)
    except Exception as e:
        print(f"[GRAPH LAYOUT] d3 unavailable ({type(e).__name__}: {e}) — falling back to ForceAtlas2")
        return None, None


def _pack_islands(g, pos):
    """FA2 flings the ~470 small disconnected groups far out, which shrinks the main web to a dot in the
    middle of the screen. Keep the main web as laid out; put each small group, shrunk, on a golden-angle
    spiral just outside it."""
    import math
    comps = sorted(nx.connected_components(g), key=len, reverse=True)
    if len(comps) < 2:
        return pos
    main = comps[0]
    cx = sum(pos[n][0] for n in main) / len(main); cy = sum(pos[n][1] for n in main) / len(main)
    rs = sorted(math.hypot(pos[n][0] - cx, pos[n][1] - cy) for n in main)
    R = rs[int(len(rs) * 0.90)] or 1.0
    out = {n: (pos[n][0] - cx, pos[n][1] - cy) for n in main}
    rest = comps[1:]
    for i, c in enumerate(rest):
        rr = R * (1.12 + 0.30 * math.sqrt((i + 1) / len(rest)))
        ang = i * 2.399963
        ccx = sum(pos[n][0] for n in c) / len(c); ccy = sum(pos[n][1] for n in c) / len(c)
        spread = max(math.hypot(pos[n][0] - ccx, pos[n][1] - ccy) for n in c)
        shrink = min(1.0, (R * 0.025) / (spread + 1e-9))
        for n in c:
            out[n] = (rr * math.cos(ang) + (pos[n][0] - ccx) * shrink, rr * math.sin(ang) + (pos[n][1] - ccy) * shrink)
    return out


def _fit_scale(pos, half_extent):
    """Centre the layout and scale it so the bulk (98th percentile radius) spans ±half_extent —
    the same coordinate range the page has always been given, whatever the layout's own units."""
    if not pos:
        return pos
    xs = sorted(p[0] for p in pos.values()); ys = sorted(p[1] for p in pos.values())
    cx, cy = xs[len(xs) // 2], ys[len(ys) // 2]
    rs = sorted(((p[0] - cx) ** 2 + (p[1] - cy) ** 2) ** 0.5 for p in pos.values())
    r98 = rs[int(len(rs) * 0.98)] or 1.0
    k = half_extent / r98
    return {n: ((p[0] - cx) * k, (p[1] - cy) * k) for n, p in pos.items()}


def _fit_scale3(pos, half_extent):
    """_fit_scale for the 3D layout (Hologram mode)."""
    if not pos:
        return pos
    c = [sorted(p[i] for p in pos.values())[len(pos) // 2] for i in range(3)]
    rs = sorted(sum((p[i] - c[i]) ** 2 for i in range(3)) ** 0.5 for p in pos.values())
    k = half_extent / (rs[int(len(rs) * 0.98)] or 1.0)
    return {n: tuple((p[i] - c[i]) * k for i in range(3)) for n, p in pos.items()}


def _load(bot):
    """Memories + the links the page shows: (ids, imp, types, keep[(s, t, w, is_keyword)])."""
    env_path, default_db = ENVS[bot]
    env = dotenv_values(env_path)
    db = mysql.connector.connect(host=env.get('DB_HOST', 'localhost'), user=env.get('DB_USER', 'root'),
                                 password=env.get('DB_PASSWORD', ''), database=env.get('DB_NAME', default_db),
                                 port=int(env.get('DB_PORT', 3306)))
    cur = db.cursor()
    cur.execute("SELECT id, importance, node_type FROM memory_nodes")
    _rows = cur.fetchall()
    ids = [r[0] for r in _rows]
    imp = {r[0]: round(float(r[1] if r[1] is not None else 0.5), 2) for r in _rows}
    types = {r[0]: (r[2] or 'memory').lower() for r in _rows}
    cur.execute("SELECT source_id, target_id, weight, edge_type FROM memory_edges")
    edges = cur.fetchall()
    db.close()

    valid = set(ids)
    keep, sim_by_node, chosen = [], defaultdict(list), []
    for i, (s, t, w, et) in enumerate(edges):
        if s not in valid or t not in valid:
            continue
        if (et or '') == CHOSEN_ETYPE:
            # links Lang made himself: shown in the views, NOT used to place memories (that would
            # reshape the brain; Myra decides that separately, 2026-12-27)
            chosen.append((s, t, float(w or 0.5)))
            continue
        if (et or '') == KW_ETYPE.get(bot, 'shares_topic'):
            keep.append((s, t, float(w or 0.5), True))
        else:
            sim_by_node[s].append(i); sim_by_node[t].append(i)
    strong = set()
    for ix in sim_by_node.values():
        ix.sort(key=lambda i: float(edges[i][2] or 0), reverse=True)
        strong.update(ix[:TOP_SIM])
    keep += [(edges[i][0], edges[i][1], float(edges[i][2] or 0.5), False) for i in strong]
    return ids, imp, types, keep, chosen


def write_embed(bot, ids, imp, types, keep, pos3, generated, path=None, chosen=()):
    """static/graph_embed_<bot>.json: the PUBLIC data for the Hologram embed (2026-11-13, Myra wanted a live view
    she can post places). /static/ is served without the dashboard login, so this holds structure only:
    memory ids, types, importance, 3D positions and links. No content, no names, no people hubs.
      ids: [id, ...]   t: [type index]   types: [name, ...]   imp: [importance]
      p:   flat [x, y, z, x, y, z, ...] in pos3 units   l: flat [i, j, weight*100, keyword 0/1, ...]"""
    if not pos3:
        print(f"[GRAPH LAYOUT] {bot}: no 3D layout, embed file not written")
        return
    ids = [n for n in ids if n in pos3]
    ix = {n: i for i, n in enumerate(ids)}
    tnames = sorted({types.get(n, 'memory') for n in ids})
    tix = {t: i for i, t in enumerate(tnames)}
    p, l = [], []
    for n in ids:
        p.extend(round(float(v), 1) for v in pos3[n])
    for s, t, w, kw in keep:
        if s in ix and t in ix and s != t:
            l.extend((ix[s], ix[t], int(round(max(0.05, min(1.0, w)) * 100)), 1 if kw else 0))
    for s, t, w in chosen:   # flag 2 = a link he chose himself (graph3d.html draws these gold)
        if s in ix and t in ix and s != t:
            l.extend((ix[s], ix[t], int(round(max(0.05, min(1.0, w)) * 100)), 2))
    path = path or os.path.join(HERE, 'static', f'graph_embed_{bot}.json')
    with open(path + '.tmp', 'w') as f:
        json.dump({'generated': generated, 'bot': bot, 'ids': ids, 'types': tnames,
                   't': [tix[types.get(n, 'memory')] for n in ids], 'imp': [imp.get(n, 0.5) for n in ids],
                   'p': p, 'l': l}, f, separators=(',', ':'))
    os.replace(path + '.tmp', path)
    print(f"[GRAPH LAYOUT] {bot}: embed file {len(ids)} memories, {len(l) // 4} links -> {path}")


def build(bot):
    global _BOT
    _BOT = bot
    ids, imp, types, keep, chosen = _load(bot)
    g = nx.Graph()
    g.add_nodes_from(ids)
    for s, t, w, _kw in keep:
        g.add_edge(s, t, weight=max(0.05, w))
    t0 = time.time()
    half = 40 * max(10, len(ids)) ** 0.5
    # ForceAtlas2 finds the clusters; d3 then loosens them by importance (starting d3 from scratch lost the
    # clusters in one even disc, 2026-11-12). Either one failing falls back to what the other gave.
    # The small disconnected groups are packed in a ring AFTER d3, sized to the loosened main web; packing
    # first sized the ring to the tight FA2 core and left it no room to open up.
    fa2 = _fa2_layout(g)
    pos, _ = _d3_layout(g, imp, init=fa2, dims=(2,))
    engine = 'fa2+d3' if (pos and fa2) else 'd3' if pos else 'fa2' if fa2 else 'spring'
    if pos is None:
        pos = fa2 if fa2 is not None else nx.spring_layout(g, k=None, iterations=80, weight='weight', seed=42)
    if engine != 'spring':
        pos = _pack_islands(g, pos)
    pos = _fit_scale(pos, half)
    # 3D (Hologram mode) starts from the finished 2D map, lifted into depth (a disc otherwise, 2026-11-12)
    _, pos3 = _d3_layout(g, imp, init={str(k): v for k, v in pos.items()}, dims=(3,))
    out = {nid: {'x': round(float(p[0]), 1), 'y': round(float(p[1]), 1)} for nid, p in pos.items()}
    out3 = ({nid: [round(float(v), 1) for v in p] for nid, p in _fit_scale3(pos3, half).items()}
            if pos3 else None)
    path = os.environ.get('GRAPH_LAYOUT_OUT') or os.path.join(HERE, 'static', f'graph_layout_{bot}.json')
    tmp = path + '.tmp'
    generated = int(time.time())
    with open(tmp, 'w') as f:
        # pos: 2D (the page), pos3: 3D (Hologram mode; absent if d3 failed), imp: importance per memory
        json.dump({'generated': generated, 'engine': engine, 'nodes': len(ids), 'links': len(keep),
                   'pos': out, 'pos3': out3, 'imp': {str(k): v for k, v in imp.items()}}, f)
    os.replace(tmp, path)
    print(f"[GRAPH LAYOUT] {bot}: {len(ids)} memories, {len(keep)} links laid out in {time.time() - t0:.0f}s -> {path}")
    if not os.environ.get('GRAPH_LAYOUT_OUT'):   # test runs write elsewhere; leave the public embed alone
        write_embed(bot, ids, imp, types, keep, out3, generated, chosen=chosen)
    elif os.environ.get('GRAPH_EMBED_OUT'):       # test run with its own embed file, for a preview link
        write_embed(bot, ids, imp, types, keep, out3, generated, path=os.environ['GRAPH_EMBED_OUT'], chosen=chosen)


def embed_only(bot):
    """Rewrite the embed file from the CURRENT layout file without re-running the 5-minute layout."""
    with open(os.path.join(HERE, 'static', f'graph_layout_{bot}.json')) as f:
        lay = json.load(f)
    ids, imp, types, keep, chosen = _load(bot)
    write_embed(bot, ids, imp, types, keep, lay.get('pos3'), lay.get('generated'), chosen=chosen)


if __name__ == '__main__':
    _args = [a for a in sys.argv[1:] if not a.startswith('--')]
    _bot = _args[0] if _args else 'lang'
    embed_only(_bot) if '--embed-only' in sys.argv else build(_bot)
