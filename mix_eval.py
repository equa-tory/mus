"""Replay a SQLite snapshot with the real JS picker. Never import or start the server."""
import argparse
from collections import deque, Counter
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess

from mix_history import LIMIT, apply_history, observations, sessions

ROOT = Path(__file__).resolve().parent
BASE = '2ef487cf624b2b59c34f9a0434ac888dc5aeb6d5'


def read_snapshot(path):
    c = sqlite3.connect(':memory:')
    src = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        src.backup(c)
    finally:
        src.close()
    c.row_factory = sqlite3.Row
    tracks = list(map(dict, c.execute('''SELECT id,artist,added_at FROM tracks
        WHERE missing=0 AND size>0 ORDER BY album_artist,album,track_no,title,id''')))
    plays = list(map(dict, c.execute('SELECT * FROM history WHERE played_at IS NOT NULL ORDER BY played_at,id')))
    listens = []
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='listening'").fetchone():
        for r in c.execute('SELECT * FROM listening ORDER BY ended_at,id'):
            e = dict(r)
            e.update(start=e.get('started_at') or e['ended_at'] - e['seconds'], end=e['ended_at'])
            listens.append(e)
    c.close()
    return tracks, plays, listens


def frames(plays, listens):
    # Before linked playback IDs existed, played_at is the earliest reliable timestamp.
    starts = {e['play_id']: e['start'] for e in listens if e.get('play_id')}
    targets = sorted((dict(p, start=min(p['played_at'], starts.get(p.get('play_id'), p['played_at'])),
                           end=p['played_at']) for p in plays), key=lambda p: p['start'])
    history, feedback = deque(maxlen=LIMIT), deque(maxlen=LIMIT)
    counts, last, signals = Counter(), {}, {}
    i = j = 0
    recent = []
    for first, target in sessions(targets):
        now = target['start']
        while i < len(plays) and plays[i]['played_at'] < now:
            p = plays[i]
            history.appendleft(p)
            counts[p['track_id']] += 1
            last[p['track_id']] = p['played_at']
            i += 1
        while j < len(listens) and listens[j]['ended_at'] < now:
            e = listens[j]
            feedback.appendleft(e)
            manual = e['source'] == 'manual'
            if e['skipped'] or e['fraction'] >= .7 or (manual and e['seconds'] >= 15):
                tid = e['track_id']
                signals.pop(tid, None)
                signals[tid] = dict(id=tid, at=e['ended_at'], value=-.85 if e['skipped'] else 1 if manual else .55)
            j += 1
        stats = {tid: dict(playCount=n, lastPlayedAt=last[tid]) for tid, n in counts.items()}
        for e in feedback:
            stats.setdefault(e['track_id'], {})
        apply_history(stats, history, feedback, now)
        if first:
            recent = []
        yield dict(at=now, target=target['track_id'], first=first, stats=stats,
                   recent=[tid for at, tid in recent[-30:] if at < now], signals=list(signals.values())[-5:])
        recent.append((now, target['track_id']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('--seed', type=int, default=42)
    args = parser.parse_args()
    tracks, plays, listens = read_snapshot(args.snapshot)
    reactions, pairs = observations(sorted(listens, key=lambda e: e['start']))
    digest = hashlib.sha256(json.dumps([tracks, plays, listens], sort_keys=True).encode()).hexdigest()
    baseline = subprocess.check_output(['git', 'show', BASE + ':static/mix.js'], cwd=ROOT, text=True)
    header = dict(tracks=tracks, seed=args.seed, baseline=baseline, version=BASE, dataset=digest,
                  reactions=reactions, repeatedPairs=sum(n >= 2 for n in pairs.values()))
    with subprocess.Popen(['node', ROOT / 'mix_eval.js'], stdin=subprocess.PIPE, text=True) as proc:
        with proc.stdin:
            print(json.dumps(header), file=proc.stdin)
            for row in frames(plays, listens):
                print(json.dumps(row, separators=(',', ':')), file=proc.stdin)
    raise SystemExit(proc.returncode)


if __name__ == '__main__':
    main()
