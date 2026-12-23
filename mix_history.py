"""Listening history shared by the server and chronological My Mix replay."""
from collections import Counter

SESSION_GAP = 1800
LIMIT = 5000


def apply_history(by_id, plays, listens, now):
    """Apply newest-first events, with a two-week half-life."""
    for events, stamp in ((plays, "played_at"), (listens, "ended_at")):
        for event in events:
            t = by_id.get(event["track_id"])
            if t is None:
                continue
            at = event[stamp]
            score = 2 ** (-max(0, now - at) / (14 * 86400))
            if stamp == "played_at":
                hour = int(at // 3600 % 24)
                hours = t.setdefault("hourlyPlays", {})
                hours[hour] = hours.get(hour, 0) + score
            elif event["skipped"]:
                score *= -2
                t.setdefault("skippedUntil", at + 3600)
            else:
                score *= event["fraction"] * (2 if event["source"] == "manual" else 1)
            t["interest"] = t.get("interest", 0) + score


def sessions(events):
    """Split ordered intervals at 30 minutes of inactivity, including across devices."""
    end = None
    for event in events:
        start = event["start"]
        yield end is None or start - end > SESSION_GAP, event
        end = max(end or start, event["end"])


def observations(listens, plays=()):
    """Actual reactions, including first observed mix plays. Never count pending slots."""
    groups = {}
    seen = set()
    for event in listens:
        tid, source = event["track_id"], event["source"]
        labels = [source]
        if source == "mix" and tid not in seen:
            labels.append("firstMix")
        if source == "mix":
            seen.add(tid)
        for label in labels:
            group = groups.setdefault(label, dict(total=0, earlySkips=0, completed=0))
            group["total"] += 1
            group["earlySkips"] += event["skipped"]
            group["completed"] += int(event["fraction"] >= .9)

    # Prior to listening telemetry only history is available. Keep these pairs
    # separate and avoid counting history and listening for the same play.
    cutoff = listens[0]["start"] if listens else float("inf")
    legacy = [dict(track_id=p["track_id"], start=p["played_at"], end=p["played_at"],
                   source="unknown") for p in plays if p["played_at"] < cutoff and not p.get("play_id")]
    pairs = Counter()
    previous = None
    for new, event in sessions(legacy + listens):
        tid, source = event["track_id"], event["source"]
        if new:
            previous = None
        if event.get("skipped") or event.get("fraction", 1) < .5 or event.get("repeat_kind") == "auto":
            previous = None
            continue
        if previous and previous[0] != tid:
            # Keep generated transitions separate from independent choices.
            pairs[(*previous, tid, source)] += 1
        previous = (tid, source)
    return groups, pairs


def migrate(c):
    c.execute("""CREATE TABLE IF NOT EXISTS listening (
        id INTEGER PRIMARY KEY, track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
        ended_at REAL NOT NULL, source TEXT NOT NULL, seconds REAL NOT NULL,
        fraction REAL NOT NULL, skipped INTEGER NOT NULL
    )""")
    columns = dict(started_at="REAL", repeat_kind="TEXT", background="REAL", pauses="INTEGER",
                   seeks="INTEGER", reason="TEXT")
    for table, fields in (("history", {}), ("listening", columns)):
        existing = {row[1] for row in c.execute(f"PRAGMA table_info({table})")}
        for name, kind in dict(fields, play_id="TEXT").items():
            if name not in existing:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        c.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {table}_play_id ON {table}(play_id)")
    c.execute("CREATE INDEX IF NOT EXISTS listening_track ON listening(track_id)")
