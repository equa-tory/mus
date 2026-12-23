"""Durable local jobs. Each independently versioned analyzer owns one result per track."""
import json
import logging
import threading
import time
import uuid


def audio_format(path):
    """Read stream headers only. Signal analysis and models are separate jobs."""
    from mutagen import File

    audio = File(path)
    if audio is None or not hasattr(audio, "info"):
        raise ValueError("Unknown audio format")
    return {key: getattr(audio.info, key, None)
            for key in ("sample_rate", "channels", "bitrate", "length")}


ANALYZERS = {"format": ("1", audio_format)}
wake = threading.Event()


def schedule(c, recover=False):
    if recover:
        c.execute("""CREATE TABLE IF NOT EXISTS audio_analysis (
            track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
            analyzer TEXT NOT NULL, version TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', result TEXT, error TEXT, token TEXT,
            PRIMARY KEY (track_id, analyzer)
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS analysis_pending ON audio_analysis(status, track_id)")
        c.execute("UPDATE audio_analysis SET status='pending',token=NULL WHERE status='running'")
    for name, (version, _) in ANALYZERS.items():
        c.execute("""INSERT INTO audio_analysis(track_id, analyzer, version)
                     SELECT id, ?, ? FROM tracks WHERE missing=0 AND size>0
                     ON CONFLICT(track_id,analyzer) DO UPDATE SET version=excluded.version,
                       result=NULL, error=NULL, token=NULL, status='pending'
                     WHERE version!=excluded.version""", (name, version))


def merge(c, old, new):
    # Prefer a completed result over any pending/failed job on the surviving copy.
    c.execute("""INSERT INTO audio_analysis(track_id,analyzer,version,status,result)
                 SELECT ?,analyzer,version,status,result FROM audio_analysis
                 WHERE track_id=? AND status='ready'
                 ON CONFLICT(track_id,analyzer) DO UPDATE SET status='ready',result=excluded.result,
                   version=excluded.version,token=NULL,error=NULL WHERE status!='ready'""", (new, old))


def process_one(db):
    if not ANALYZERS:
        return False
    token = uuid.uuid4().hex
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        names = ",".join("?" for _ in ANALYZERS)
        job = c.execute(f"""SELECT track_id, analyzer, version, path FROM audio_analysis
                            JOIN tracks ON tracks.id=track_id WHERE missing=0 AND size>0
                            AND status='pending' AND analyzer IN ({names})
                            ORDER BY track_id LIMIT 1""", tuple(ANALYZERS)).fetchone()
        if job is None:
            return False
        tid, name, version, path = job
        c.execute("""UPDATE audio_analysis SET status='running',token=?
                     WHERE track_id=? AND analyzer=?""", (token, tid, name))
    # No SQLite lock during file access. A rescan/restore can invalidate the token.
    try:
        result = json.dumps(ANALYZERS[name][1](path), allow_nan=False)
        status, error = "ready", None
    except Exception as exc:
        status, result, error = "error", None, str(exc)[:500]
    with db() as c:
        c.execute("""UPDATE audio_analysis SET status=?,result=?,error=?,token=NULL
                     WHERE track_id=? AND analyzer=? AND version=? AND token=?""",
                  (status, result, error, tid, name, version, token))
    return True


def worker(db, stop):
    # Serial I/O, no GPU or decoder pool. Yield at least as long as the job took.
    while not stop.is_set():
        wake.clear()
        start = time.monotonic()
        try:
            if process_one(db):
                stop.wait(max(.25, time.monotonic() - start))
            else:
                wake.wait(60)
        except Exception:
            logging.exception("Audio analysis queue unavailable")
            stop.wait(5)
