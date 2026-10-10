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
    pos = nx.spring_layout(g, k=None, iterations=80, weight='weight', seed=42)
    scale = 40 * max(10, len(ids)) ** 0.5
    out = {nid: {'x': round(float(p[0]) * scale, 1), 'y': round(float(p[1]) * scale, 1)} for nid, p in pos.items()}
    path = os.path.join(HERE, 'static', f'graph_layout_{bot}.json')
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump({'generated': int(time.time()), 'nodes': len(ids), 'links': len(keep), 'pos': out}, f)
    os.replace(tmp, path)
    print(f"[GRAPH LAYOUT] {bot}: {len(ids)} memories, {len(keep)} links laid out in {time.time() - t0:.0f}s -> {path}")


if __name__ == '__main__':
    build(sys.argv[1] if len(sys.argv) > 1 else 'lang')
