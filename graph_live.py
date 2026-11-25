#!/usr/bin/env python3
"""
🔹---💠---🔹•MEMORY CORE LIVE FEED (2026-11-13)•🔹---💠---🔹
Myra: a postable live version of the Hologram, where memories Lang recalls flash and fire pulses along their
links, new memories bloom in, and the colours follow his state. "make sure the live view is censored."

The embed is public (no dashboard login), so it reads ONLY static files, never the DB:
  static/graph_embed_<bot>.json  nightly, from graph_layout.py: ids, types, importance, 3D positions, links
  static/live_<bot>.json         this script, every minute from cron
Neither holds memory text, names, user ids, channel ids or anything said. live_<bot>.json is:
  now      server epoch when written
  recalls  [[id, epoch], ...]  memories he recalled in the last WINDOW_S (last_accessed, set on every recall)
  born     [[id, epoch, type, importance, [3 nearest laid-out ids]], ...]  memories formed since the last
           nightly layout (they have no 3D spot yet; the page places them next to their nearest memories by
           embedding, and the ones formed inside WINDOW_S bloom in live)
  state    {stress, inhibition, coherence} + seeds: his state dials (see _state below)
  replies  [[epoch, mine], ...]  when he sent a reply in the last WINDOW_S; mine = 1 if it answered the creator
           (timestamps + that flag only, from active_conversations)
  acts     [[epoch, kind], ...]  things he did in the last WINDOW_S other than replying: searching the web, Moltbook,
           P2PCLAW, his paper, hearing audio, ... (Myra 2026-11-18). Read from the bot's activity_pulses.jsonl, which
           holds only {t, k}; a kind not in ACT_KINDS is dropped, so nothing else can ride along into the public file.

    python3 graph_live.py lang sydney     # one file per bot named
Cron: every minute. About 0.6 s of CPU a run; only failures are written to graph_live.log.
"""
import json, os, re, sys, threading, time
from datetime import datetime

# mysql.connector pulls in numpy, and numpy's BLAS spins up a thread per core: 2.8 s of CPU a run instead of 0.6
# (measured 2026-11-13). This runs every minute on the laptop, so keep it to one thread.
os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
os.environ.setdefault('OMP_NUM_THREADS', '1')
import mysql.connector
from dotenv import dotenv_values

HERE = os.path.dirname(os.path.abspath(__file__))
def _lang_sample(d):
    return d.get('state')


def _sydney_sample(d):   # her state_samples.jsonl lines are {"ts", "s", "i", "c"}
    return {'stress': d['s'], 'inhibition': d['i'], 'coherence': d['c']} if 's' in d else None


# Per bot: where its DB + state live, where its dials rest and how fast they drift home. Copied from each
# bot's app.py (read only): Lang STATE_SEEDS / STATE_DECAY_PER_HR, Sydney STATE_BASELINES / STATE_DECAY_PER_HR.
BOTS = {
    'lang': {'env': '/home/lang/Downloads/LangFinal/Lang/.env', 'db': 'lang_memories', 'persona': 'lang',
             'samples': '/home/lang/Downloads/LangFinal/Lang/state_samples.jsonl', 'sample': _lang_sample,
             'activity': '/home/lang/Downloads/LangFinal/Lang/activity_pulses.jsonl',
             'seeds': lambda env: {'stress': float(env.get('STATE_SEED_STRESS') or 0.20),
                                   'inhibition': float(env.get('STATE_SEED_INHIBITION') or 0.60),
                                   'coherence': float(env.get('STATE_SEED_COHERENCE') or 0.90)},
             'decay': {'stress': 0.03, 'inhibition': 0.02, 'coherence': 0.02}},
    # Sydney added 2026-11-13 (Myra: "can you hook one up to sydney"). Dashboard-side only; her bot is untouched.
    'sydney': {'env': '/home/lang/Downloads/SydneyFinal/Sydney-main/.env', 'db': 'sydney_memories', 'persona': 'sydney',
               'samples': '/home/lang/Downloads/SydneyFinal/Sydney-main/state_samples.jsonl', 'sample': _sydney_sample,
               'seeds': lambda env: {'stress': 0.45, 'inhibition': 0.55, 'coherence': 0.75},
               'decay': {'stress': 0.03, 'inhibition': 0.01 / 6, 'coherence': 0.0}},
}
WINDOW_S = 600          # how far back recalls / births are listed (the page plays them ~90 s behind real time)
MAX_RECALLS = 400
# Reply pulse colour per speaker (Myra 2026-11-14: "pulse a different color for each known user ... I will tell
# them privately what their color is"). Keyed by Discord ID, Lang only. Anyone not listed pulses the default green.
# Only the hex leaves this script (into the public live JSON), never the id or the text.
PULSE_COLORS = {
    'lang': {
        '966507927756234823': '#ff4fd8',    # Myra: pink
        '1192274251089199224': '#ff4fd8',   # Myra (alt): pink
        '1054583808575426630': '#ffffff',   # Foggy: white
        '1295428631799267512': '#3d7bff',   # Blue Hermit: blue
        '454484971470585857': '#c6ff1a',    # surjikal: lime green
        '335951430315671562': '#ff9a1f',    # KameKairos: orange
    },
}
_SPEAKER = re.compile(r'^\[[^\]\n]*\|\s*<@(\d+)>\]')   # stored user turns start "[name | <@id>]: ..."
MAX_BORN = 200
NEAREST = 3
# Same list as Lang/activity_pulse.py KINDS. The page draws one labelled node per kind around the core.
ACT_KINDS = ('web', 'moltbook', 'p2pclaw', 'research', 'making', 'own', 'self_note',
             'dreaming', 'voice', 'party', 'hearing', 'sight', 'restart')   # restart: feed line only (2026-11-25)
MAX_ACTS = 200


def _acts(cfg, now):
    """[[epoch, kind], ...] from the last WINDOW_S of the bot's activity file (its tail only; Lang trims it)."""
    path = cfg.get('activity')
    if not path:
        return []
    try:
        with open(path, 'rb') as f:
            f.seek(0, 2); f.seek(max(0, f.tell() - 32768))
            lines = f.read().decode('utf-8', 'ignore').splitlines()
    except FileNotFoundError:
        return []
    out = []
    for ln in lines:
        try:
            d = json.loads(ln)
            t, k = int(d['t']), d['k']
        except (ValueError, KeyError, TypeError):
            continue
        if k in ACT_KINDS and now - WINDOW_S <= t <= now + 60:
            out.append([t, k])
    return out[-MAX_ACTS:]


def _nearest_cache(bot):
    path = os.path.join(HERE, f'.graph_live_{bot}.json')   # not in static/: private working file
    try:
        with open(path) as f:
            return path, json.load(f)
    except Exception:
        return path, {}


def _nearest(cur, bot, born_ids, layout_ids):
    """3 nearest laid-out memories (cosine on the stored embeddings) for each newborn. Width is
    whatever the bot's model writes (Lang 512 since 2026-11-13, others 384) and is never assumed:
    the shape check below drops anything that disagrees with the laid-out matrix. Cached per id, so the
    full embedding pull only happens in a minute when a memory was just formed (~40 a day)."""
    path, cache = _nearest_cache(bot)
    need = [i for i in born_ids if i not in cache]
    if need and layout_ids:
        import numpy as np
        cur.execute("SELECT id, embedding FROM memory_nodes WHERE archived = 0 AND embedding IS NOT NULL")
        ids, vecs, newv = [], [], {}
        for nid, emb in cur.fetchall():
            if not emb or len(emb) % 4:
                continue
            v = np.frombuffer(emb, dtype=np.float32)
            if nid in need:
                newv[nid] = v
            if nid in layout_ids:
                ids.append(nid); vecs.append(v)
        if vecs:
            M = np.vstack(vecs)
            M = M / (np.linalg.norm(M, axis=1, keepdims=True) + 1e-9)
            for nid in need:
                v = newv.get(nid)
                if v is None or v.shape[0] != M.shape[1]:
                    cache[nid] = []
                    continue
                sims = M @ (v / (np.linalg.norm(v) + 1e-9))
                top = np.argsort(-sims)[:NEAREST]
                cache[nid] = [ids[k] for k in top]
        for nid in need:
            cache.setdefault(nid, [])
    keep = {i: cache[i] for i in born_ids if i in cache}   # forget memories that are now in the layout
    if need or len(keep) != len(cache):   # (cache was filled in place above, so compare by what changed)
        tmp = f'{path}.{os.getpid()}.{threading.get_ident()}.tmp'   # cron and the dashboard both write: no shared tmp
        with open(tmp, 'w') as f:
            json.dump(keep, f)
        os.replace(tmp, path)
    return keep


def _state(cur, cfg, seeds, now):
    """The bot's three dials. The bot keeps the live values in RAM; what's on disk is persona_state (written on every
    applied move) and state_samples.jsonl (the value at every evaluation). Take whichever is newer, then apply the
    bot's own drift back toward the seed for the time since. Stress is really derived from state-event memories in
    the bot; the flat drift here is a close enough stand-in for colouring a picture."""
    best, best_t = None, 0.0
    try:
        cur.execute("SELECT stress, inhibition, coherence, UNIX_TIMESTAMP(updated_at) FROM persona_state "
                    "WHERE persona_id = %s", (cfg['persona'],))
        r = cur.fetchone()
        if r and r[3]:
            best = {'stress': r[0], 'inhibition': r[1], 'coherence': r[2]}; best_t = float(r[3])
    except Exception:
        pass
    try:
        with open(cfg['samples'], 'rb') as f:
            f.seek(0, 2); f.seek(max(0, f.tell() - 8192))
            last = [ln for ln in f.read().decode('utf-8', 'ignore').splitlines() if ln.strip().startswith('{')][-1]
        d = json.loads(last)
        t, smp = datetime.fromisoformat(d['ts']).timestamp(), cfg['sample'](d)
        if smp and t > best_t:
            best, best_t = smp, t
    except Exception:
        pass
    st = {}
    hrs = max(0.0, (now - best_t) / 3600.0) if best_t else 0.0
    for k, seed in seeds.items():
        v = (best or {}).get(k)
        v = seed if v is None else float(v)
        rate = cfg['decay'].get(k, 0) * hrs
        v = max(seed, v - rate) if v > seed else min(seed, v + rate)
        st[k] = round(v, 3)
    return st


def build_live(bot):
    cfg = BOTS[bot]
    env = dotenv_values(cfg['env'])
    seeds = cfg['seeds'](env)
    try:
        with open(os.path.join(HERE, 'static', f'graph_layout_{bot}.json')) as f:
            lay = json.load(f)
        layout_ids, laid_at = set((lay.get('pos3') or {}).keys()), int(lay.get('generated') or 0)
    except Exception:
        layout_ids, laid_at = set(), 0
    db = mysql.connector.connect(host=env.get('DB_HOST', 'localhost'), user=env.get('DB_USER', 'root'),
                                 password=env.get('DB_PASSWORD', ''), database=env.get('DB_NAME', cfg['db']),
                                 port=int(env.get('DB_PORT', 3306)))
    try:
        cur = db.cursor()
        cur.execute("SELECT UNIX_TIMESTAMP(NOW())")
        now = int(cur.fetchone()[0])
        cur.execute("SELECT id, UNIX_TIMESTAMP(last_accessed) FROM memory_nodes WHERE archived = 0 "
                    "AND last_accessed >= NOW() - INTERVAL %s SECOND ORDER BY last_accessed DESC LIMIT %s",
                    (WINDOW_S, MAX_RECALLS))
        recalls = [[r[0], int(r[1])] for r in cur.fetchall()]
        # everything formed since the nightly layout (no 3D spot yet), newest first
        cur.execute("SELECT id, UNIX_TIMESTAMP(created_at), node_type, importance FROM memory_nodes WHERE archived = 0 "
                    "AND created_at >= FROM_UNIXTIME(%s) ORDER BY created_at DESC LIMIT %s",
                    (max(laid_at, now - 3 * 86400), MAX_BORN))
        brows = [r for r in cur.fetchall() if r[0] not in layout_ids]
        near = _nearest(cur, bot, [r[0] for r in brows], layout_ids)
        born = [[r[0], int(r[1]), (r[2] or 'memory').lower(), round(float(r[3] if r[3] is not None else 0.5), 2),
                 near.get(r[0], [])] for r in brows]
        state = _state(cur, cfg, seeds, now)
        # every reply he sent, timestamps only (no text, no channel): a turn that pulled no memories still ran on
        # his character, and the page pulses the core for it (Myra 2026-11-14: "if it doesnt access memories,
        # just make the middle circle core pulse")
        # Each entry is [epoch, mine]: mine = 1 when the message he answered was from the creator (CREATOR_ID in the
        # bot's .env), so the page can pulse pink for her (Myra 2026-11-14: "When I talk to him, have the center
        # pulse bright pink"). Only the 0/1 flag leaves this script, never the id or the text.
        try:
            cur.execute("SELECT id, channel_id, message_role, UNIX_TIMESTAMP(created_at), message_content FROM active_conversations "
                        "WHERE created_at >= NOW() - INTERVAL %s SECOND ORDER BY created_at, id", (WINDOW_S + 300,))
            creator = (env.get('CREATOR_ID') or '').strip()
            colors = PULSE_COLORS.get(bot, {})
            last_user, seen_t, replies = {}, set(), []
            for _id, ch, role, t, txt in cur.fetchall():
                if role == 'user':
                    last_user[ch] = txt or ''
                elif role == 'assistant' and t >= now - WINDOW_S:
                    m = _SPEAKER.match(last_user.get(ch, ''))
                    if colors:   # second field: the speaker's hex colour, or 0 for the default green
                        mine = colors.get(m.group(1), 0) if m else 0
                    else:        # bots without a colour list keep the old 0/1 creator flag
                        mine = 1 if creator and f'<@{creator}>' in last_user.get(ch, '') else 0
                    key = (int(t), mine)
                    if key not in seen_t:
                        seen_t.add(key); replies.append([int(t), mine])
            replies = replies[-MAX_RECALLS:]
        except mysql.connector.Error:
            replies = []
    finally:
        db.close()
    out = {'now': now, 'window': WINDOW_S, 'recalls': recalls, 'born': born, 'state': state, 'seeds': seeds, 'replies': replies,
           'acts': _acts(cfg, now)}
    path = os.path.join(HERE, 'static', f'live_{bot}.json')
    tmp = f'{path}.{os.getpid()}.{threading.get_ident()}.tmp'   # cron and the dashboard both write: no shared tmp
    with open(tmp, 'w') as f:
        json.dump(out, f, separators=(',', ':'))
    os.replace(tmp, path)
    return out


def _arg(name, default):
    return float(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else default


if __name__ == '__main__':
    # one process for every bot named (python startup is most of the cost); one failing doesn't stop the others.
    # --loop S --every N: keep rebuilding every N seconds for S seconds (cron starts one a minute under flock), so the
    # page is near real time (Myra 2026-11-14: "MAKE IT REAL TIME"). Without --loop: one pass, as before.
    _bots = [a for i, a in enumerate(sys.argv[1:], 1) if not a.startswith('-') and sys.argv[i - 1] not in ('--loop', '--every')] or ['lang']
    _until, _every = time.time() + _arg('--loop', 0), _arg('--every', 2)
    _bad = 0
    while True:
        _t0 = time.time()
        for _bot in _bots:
            try:
                o = build_live(_bot)
                if '-v' in sys.argv:
                    print(f"[LIVE] {_bot}: recalls {len(o['recalls'])}, born {len(o['born'])}, replies {len(o['replies'])}, "
                          f"acts {len(o['acts'])}, state {o['state']}")
            except Exception as e:   # cron log: only failures are written
                _bad += 1
                print(f"[LIVE] {datetime.now():%Y-%m-%d %H:%M:%S} {_bot} failed: {type(e).__name__}: {e}")
        if time.time() + _every > _until:
            break
        time.sleep(max(0.2, _every - (time.time() - _t0)))
    sys.exit(1 if _bad else 0)
