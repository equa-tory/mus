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


def observations(listens):
    """Actual reactions, including first observed mix plays. Never count pending slots."""
    groups = {}
    seen = set()
    pairs = Counter()
    previous = None
    for new, event in sessions(listens):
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
        if new:
            previous = None
        if event["skipped"] or event["fraction"] < .5 or event.get("repeat_kind") == "auto":
            previous = None
            continue
        if previous and previous[0] != tid:
            # Keep generated transitions separate from independent choices.
            pairs[(*previous, tid, source)] += 1
        previous = (tid, source)
    return groups, pairs
