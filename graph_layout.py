#!/usr/bin/env python3
"""
🔹---💠---🔹•MEMORY GRAPH LAYOUT (server-side)•🔹---💠---🔹
The browser can't lay out ~6k memories / ~24k links in time (2026-10-10, after the recovery): it hit the
60 s freeze while every node still sat in its random starting square, so the web drew as a square block.
This computes the layout once with networkx and writes static/graph_layout_<bot>.json; graph.html places
memories there and skips the in-browser simulation. Same links the page shows by default: every keyword
link plus each memory's TOP_SIM strongest similarity links.

    python3 graph_layout.py            # lang
    python3 graph_layout.py sydney
Runs nightly from cron after the edge rebuild.
"""
import json, os, sys, time
from collections import defaultdict

import mysql.connector
import networkx as nx
from dotenv import dotenv_values

HERE = os.path.dirname(os.path.abspath(__file__))
TOP_SIM = 2                 # keep in step with TOP_SIM in static/graph.html
KW_ETYPE = 'shares_topic'   # keyword-backbone edge type written by backfill_memory_edges.py
ENVS = {'lang': ('/home/lang/Downloads/LangFinal/Lang/.env', 'lang_memories'),
        'sydney': ('/home/lang/Downloads/SydneyFinal/Sydney-main/.env', 'sydney_memories')}


NODE_BIN = '/home/lang/.nvm/versions/node/v20.19.3/bin/node'   # cron has no nvm on PATH
FA2_SCRIPT = os.path.join(HERE, 'layout_fa2', 'layout.js')
FA2_ITERATIONS = 1500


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


def build(bot):
    env_path, default_db = ENVS[bot]
    env = dotenv_values(env_path)
    db = mysql.connector.connect(host=env.get('DB_HOST', 'localhost'), user=env.get('DB_USER', 'root'),
                                 password=env.get('DB_PASSWORD', ''), database=env.get('DB_NAME', default_db),
                                 port=int(env.get('DB_PORT', 3306)))
    cur = db.cursor()
    cur.execute("SELECT id FROM memory_nodes")
    ids = [r[0] for r in cur.fetchall()]
    cur.execute("SELECT source_id, target_id, weight, edge_type FROM memory_edges")
    edges = cur.fetchall()
    db.close()

    valid = set(ids)
    keep, sim_by_node = [], defaultdict(list)
    for i, (s, t, w, et) in enumerate(edges):
        if s not in valid or t not in valid:
            continue
        if (et or '') == KW_ETYPE:
            keep.append((s, t, float(w or 0.5)))
        else:
            sim_by_node[s].append(i); sim_by_node[t].append(i)
    strong = set()
    for ix in sim_by_node.values():
        ix.sort(key=lambda i: float(edges[i][2] or 0), reverse=True)
        strong.update(ix[:TOP_SIM])
    keep += [(edges[i][0], edges[i][1], float(edges[i][2] or 0.5)) for i in strong]

    g = nx.Graph()
    g.add_nodes_from(ids)
    for s, t, w in keep:
        g.add_edge(s, t, weight=max(0.05, w))
    t0 = time.time()
    pos = _fa2_layout(g)
    if pos is None:   # node/graphology unavailable → the old spring layout (a blob, but a layout)
        pos = nx.spring_layout(g, k=None, iterations=80, weight='weight', seed=42)
    else:
        pos = _pack_islands(g, pos)
    pos = _fit_scale(pos, 40 * max(10, len(ids)) ** 0.5)
    out = {nid: {'x': round(float(p[0]), 1), 'y': round(float(p[1]), 1)} for nid, p in pos.items()}
    path = os.path.join(HERE, 'static', f'graph_layout_{bot}.json')
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump({'generated': int(time.time()), 'nodes': len(ids), 'links': len(keep), 'pos': out}, f)
    os.replace(tmp, path)
    print(f"[GRAPH LAYOUT] {bot}: {len(ids)} memories, {len(keep)} links laid out in {time.time() - t0:.0f}s -> {path}")


if __name__ == '__main__':
    build(sys.argv[1] if len(sys.argv) > 1 else 'lang')
