"""
Minimal self-hosted music server.

Run:
    MUSIC_DIR=/path/to/music uvicorn app:app --host 0.0.0.0 --port 8000

Then open http://<this-machine-ip>:8000 on phone / PC / TV.
"""

import os
import re
import hmac
import time
import json
import hashlib
import struct
import shutil
import asyncio
import sqlite3
import threading
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import audio_analysis
import mix_history

from fastapi import FastAPI, HTTPException, Body, Request, Depends
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import queue as _queue

def _load_dotenv(path: Path):
    """Tiny .env reader (KEY=VALUE lines); real environment variables win."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip().removeprefix("export ").strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        os.environ.setdefault(k, v)

_load_dotenv(Path(__file__).parent / ".env")

# --- Configuration (override with env vars) --------------------------------
# PASSWORD (env or .env): when set, only people who enter it can change anything;
# everyone else is a read-only listener. Empty/unset = no login, everyone is an owner.
PASSWORD = os.environ.get("PASSWORD", "")
# REQUIRE_LOGIN (env or .env): true/1/yes/on + a PASSWORD = nobody gets past a login page (and no API
# read works) until they enter it. Unset/false = the guest-listening mode described above.
REQUIRE_LOGIN = os.environ.get("REQUIRE_LOGIN", "").strip().lower() in ("1", "true", "yes", "on")
if REQUIRE_LOGIN and not PASSWORD:
    print("WARNING: REQUIRE_LOGIN is set but PASSWORD is empty - ignoring REQUIRE_LOGIN")
    REQUIRE_LOGIN = False
# LISTEN_ONLY (env or .env): true/1/yes/on + a PASSWORD = visitors without the password can only listen
# along with whatever the owner plays (no picking songs, no local playback). It is a UI restriction:
# /api/stream stays readable, as in the plain guest mode.
LISTEN_ONLY = os.environ.get("LISTEN_ONLY", "").strip().lower() in ("1", "true", "yes", "on")
if LISTEN_ONLY and not PASSWORD:
    print("WARNING: LISTEN_ONLY is set but PASSWORD is empty - ignoring LISTEN_ONLY")
    LISTEN_ONLY = False
MUSIC_DIR = Path(os.environ.get("MUSIC_DIR", "./music")).expanduser().resolve()
DATA_DIR = Path(os.environ.get("DATA_DIR", "./data")).expanduser().resolve()
ART_DIR = DATA_DIR / "art"
PLCOVER_DIR = DATA_DIR / "plcover"          # playlist covers: <playlist id>.jpg (512x512), not part of the DB or its backups
DB_PATH = DATA_DIR / "library.db"
STATIC_DIR = Path(__file__).parent / "static"

def _env_num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default

# Automatic DB backups: BACKUP_DIR="" disables them, BACKUP_EVERY_HOURS=0 = manual only.
# Where the YouTube downloader (⚙ → Download music) saves songs: a flat folder of .m4a files,
# deliberately NOT the music folder -- you move what you like into it yourself.
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/mnt/videos/Loop")).expanduser()
BACKUP_DIR_RAW = os.environ.get("BACKUP_DIR", "/mnt/ssd/backups/mus").strip()
BACKUP_DIR = Path(BACKUP_DIR_RAW).expanduser() if BACKUP_DIR_RAW else None
BACKUP_EVERY_HOURS = max(0.0, _env_num("BACKUP_EVERY_HOURS", 48))
BACKUP_KEEP = max(1, int(_env_num("BACKUP_KEEP", 1)))

AUDIO_EXTS = {".m4a", ".mp3", ".flac", ".aac", ".ogg", ".opus", ".wav"}
MIME = {
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac",
    ".flac": "audio/flac", ".ogg": "audio/ogg", ".opus": "audio/ogg",
    ".wav": "audio/wav",
}

DATA_DIR.mkdir(parents=True, exist_ok=True)
ART_DIR.mkdir(parents=True, exist_ok=True)
PLCOVER_DIR.mkdir(parents=True, exist_ok=True)

# --- Auth (single shared password, no usernames) ---------------------------
# Logging in sets an HttpOnly cookie holding an HMAC derived from the password, so
# changing the password logs everybody out. Reads (library, art, audio, sync feed)
# stay open; every route that mutates anything depends on owner_only.
AUTH_COOKIE = "mus_auth"
_TOKEN = hmac.new(PASSWORD.encode(), b"mus-auth-v1", hashlib.sha256).hexdigest() if PASSWORD else ""
_AUTH_LOCK = threading.Lock()
_LOGIN_FAILS: dict[str, list[float]] = {}     # ip -> timestamps of recent bad passwords

def _is_owner(request: Request) -> bool:
    if not PASSWORD:
        return True
    return hmac.compare_digest(request.cookies.get(AUTH_COOKIE, ""), _TOKEN)

def owner_only(request: Request):
    if not _is_owner(request):
        raise HTTPException(401, "Listen-only — enter the password to change things")
OWNER = [Depends(owner_only)]

# --- Database --------------------------------------------------------------
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS tracks (
            id INTEGER PRIMARY KEY,
            path TEXT UNIQUE NOT NULL,
            title TEXT, artist TEXT, album TEXT, album_artist TEXT,
            track_no INTEGER, duration REAL DEFAULT 0,
            ext TEXT, size INTEGER, mtime REAL,
            has_art INTEGER DEFAULT 0, art_ext TEXT,
            added_at REAL, last_scan INTEGER DEFAULT 0,
            play_count INTEGER DEFAULT 0, liked INTEGER DEFAULT 0,
            last_played_at REAL,
            missing INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS playlists (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL, is_smart INTEGER DEFAULT 0,
            rules TEXT, created_at REAL
        );
        CREATE TABLE IF NOT EXISTS playlist_tracks (
            playlist_id INTEGER NOT NULL,
            track_id INTEGER NOT NULL,
            position INTEGER DEFAULT 0,
            PRIMARY KEY (playlist_id, track_id),
            FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE,
            FOREIGN KEY (track_id) REFERENCES tracks(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY,
            track_id INTEGER NOT NULL,
            played_at REAL,
            FOREIGN KEY (track_id) REFERENCES tracks(id) ON DELETE CASCADE
        );
        """)

def migrate_db():
    """Columns added after the first release (also needed after restoring an older backup)."""
    with db() as c:
        mix_history.migrate(c)
        if "pinned" not in {r[1] for r in c.execute("PRAGMA table_info(playlists)")}:
            c.execute("ALTER TABLE playlists ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        cols = {r[1] for r in c.execute("PRAGMA table_info(tracks)")}
        if "missing" not in cols:
            # missing=1: the file is gone but the row stays because likes / playlists / history hang on it
            c.execute("ALTER TABLE tracks ADD COLUMN missing INTEGER DEFAULT 0")
        audio_analysis.schedule(c, recover=True)
        # "Recently added" follows the files' dates, not the day they were first scanned (one-off backfill)
        if not c.execute("SELECT 1 FROM meta WHERE key='added_from_files'").fetchone():
            c.execute("UPDATE tracks SET added_at=MIN(COALESCE(added_at,mtime),mtime) WHERE mtime>?", (_MIN_SANE_TS,))
            c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('added_from_files','1')")

# --- Metadata reading (mutagen) -------------------------------------------
def read_metadata(path: str):
    """Return (title, artist, album, album_artist, track_no, duration, art_bytes, art_mime)."""
    from mutagen import File as MutagenFile
    title = artist = album = album_artist = None
    track_no = None
    duration = 0.0
    art = None
    art_mime = None

    try:
        easy = MutagenFile(path, easy=True)
        if easy is not None and easy.tags is not None:
            def g(k):
                v = easy.tags.get(k)
                return v[0] if v else None
            title = g("title"); artist = g("artist")
            album = g("album"); album_artist = g("albumartist")
            tn = g("tracknumber")
            if tn:
                try: track_no = int(str(tn).split("/")[0])
                except ValueError: pass
        if easy is not None and easy.info is not None:
            duration = float(getattr(easy.info, "length", 0) or 0)
    except Exception:
        pass

    try:
        raw = MutagenFile(path)
        if raw is not None:
            if not duration and raw.info is not None:
                duration = float(getattr(raw.info, "length", 0) or 0)
            tags = raw.tags
            if tags is not None:
                # MP4 / m4a cover art
                if "covr" in getattr(tags, "keys", lambda: [])():
                    covers = tags["covr"]
                    if covers:
                        cov = covers[0]
                        art = bytes(cov)
                        art_mime = "image/png" if getattr(cov, "imageformat", None) == 14 else "image/jpeg"
                # ID3 (mp3) cover art
                if art is None and hasattr(tags, "getall"):
                    apic = tags.getall("APIC")
                    if apic:
                        art = apic[0].data
                        art_mime = apic[0].mime or "image/jpeg"
                # FLAC / Ogg pictures
                if art is None and getattr(raw, "pictures", None):
                    pic = raw.pictures[0]
                    art = pic.data
                    art_mime = pic.mime or "image/jpeg"
    except Exception:
        pass

    return title, artist, album, album_artist, track_no, duration, art, art_mime

# --- Scanning --------------------------------------------------------------
SCAN = {"running": False, "scanned": 0, "total": 0, "added": 0,
        "updated": 0, "removed": 0, "moved": 0, "missing": 0, "merged": 0, "error": None, "finished_at": None}
SCAN_LOCK = threading.Lock()

# --- Cross-device sync ---
# One connected client ("output") owns audio playback; every other connected
# client is a "controller" that mirrors state and sends intent (commands).
# The server is the sole authority over who the output is, so a client can
# never accidentally steal or duplicate audio just by opening the page.
_SYNC_LOCK = threading.Lock()
_SYNC_CLIENTS: dict[str, _queue.Queue] = {}   # cid -> per-client event queue
_SYNC_LISTENERS: dict[str, _queue.Queue] = {}  # read-only guests: get state/role, never counted or output
_SYNC_OUTPUT: str | None = None               # cid that currently owns audio
_SYNC_STATE: dict = {}                        # last full state published by the output

_MIN_SANE_TS = 631152000        # 1990-01-01: older "dates" are junk (0, 1970, unset tags)

def _birth(path: str) -> float:
    """File creation time (ext4/xfs/btrfs/APFS via `stat`), 0 when the filesystem doesn't know it."""
    try:
        out = subprocess.run(["stat", "-c", "%W", "--", path], capture_output=True, text=True, timeout=5).stdout.strip()
        return float(out) if out.lstrip("-").isdigit() else 0.0
    except Exception:
        return 0.0

def _added_guess(path: str, st) -> float:
    """When a song really came into existence: the earliest of now, the file's modified and created
    times. Copies that keep times (rsync -t, mv) report the original date; a plain copy reports
    the copy time, which can only be later, so it never wins over an older date we already hold."""
    cands = [time.time()]
    for t in (st.st_mtime, _birth(path)):
        if t and t > _MIN_SANE_TS:
            cands.append(t)
    return min(cands)

def _fp(size, duration, title, artist, album):
    """What identifies a song when its path changes: same bytes + same tags (moves keep both)."""
    return (size, round(duration or 0, 1), title or "", artist or "", album or "")

def _scan_worker():
    """Index every file in the music folders.

    A song is a row that likes, playlists and history hang on, so it must survive being moved:
      * a file at a new path that matches a row whose file vanished (same size + tags, or same size
        and mtime) takes that row over -- same id, new path;
      * a row whose file is gone but which has likes / playlists / history is kept as missing=1
        (hidden from the library) and re-attaches when the file shows up again, wherever it is;
      * if a copy of such a song exists elsewhere (copied first, deleted the original later), the
        likes / playlist entries / history move over to the copy;
      * only rows with no user data at all are deleted.
    """
    global SCAN
    try:
        folders = roots.roots()
        for r in folders:          # a missing folder (unmounted drive) must abort: skipping it would drop its songs
            if not r.is_dir():
                raise FileNotFoundError(f"Music folder not found: {r} - fix or remove it in Settings → Music folders")

        files = [p for r in folders for p in r.rglob("*") if p.suffix.lower() in AUDIO_EXTS and p.is_file()]
        SCAN["total"] = len(files)

        conn = db()
        cur = conn.cursor()
        # strictly increasing: two scans within one second must not share an id, or the second couldn't
        # tell which rows the first one saw
        scan_id = max(int(time.time()), cur.execute("SELECT COALESCE(MAX(last_scan),0) FROM tracks").fetchone()[0] + 1)
        cur.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('last_scan',?)", (str(scan_id),))

        existing = {row["path"]: row for row in cur.execute(
            "SELECT path,id,mtime,size,has_art,art_ext,title,artist,album,duration,missing FROM tracks")}

        # rows whose file is not among the scanned ones: candidates for "this new file is that song, moved"
        file_set = {str(p) for p in files}
        lost = [row for path, row in existing.items() if path not in file_set]
        lost_fp, lost_stat, claimed = {}, {}, set()
        for row in lost:
            lost_fp.setdefault(_fp(row["size"], row["duration"], row["title"], row["artist"], row["album"]), []).append(row)
            lost_stat.setdefault((row["size"], row["mtime"]), []).append(row)
        if any(not r["missing"] for r in lost):
            try:                   # one rolling snapshot from before anything is touched
                snap = db(); keep = sqlite3.connect(DATA_DIR / "pre-scan.db")
                try:
                    snap.backup(keep)
                finally:
                    keep.close(); snap.close()
            except Exception:
                pass

        def claim(size, mtime, duration, title, artist, album):
            for r in lost_fp.get(_fp(size, duration, title, artist, album), ()):
                if r["id"] not in claimed:
                    claimed.add(r["id"]); return r
            for r in lost_stat.get((size, mtime), ()):          # tags edited while moving: same bytes-length + mtime
                if r["id"] not in claimed and abs((r["duration"] or 0) - (duration or 0)) < 1.0:
                    claimed.add(r["id"]); return r
            return None

        added = updated = moved = 0
        for p in files:
            SCAN["scanned"] += 1
            sp = str(p)
            st = p.stat()
            row = existing.get(sp)

            # Skip unchanged files (fast re-scan); just mark as seen (and bring back a row that was missing).
            if row and row["mtime"] == st.st_mtime and row["size"] == st.st_size:
                cur.execute("UPDATE tracks SET last_scan=?, missing=0 WHERE id=?", (scan_id, row["id"]))
                continue

            title, artist, album, album_artist, track_no, duration, art, art_mime = read_metadata(sp)
            title = title or p.stem
            artist = artist or "Unknown Artist"
            album = album or "Unknown Album"
            ext = p.suffix.lower()
            art_ext = None
            has_art = 0
            if art:
                has_art = 1
                art_ext = ".png" if art_mime == "image/png" else ".jpg"

            if row is None:
                row = claim(st.st_size, st.st_mtime, duration, title, artist, album)
                if row is not None:
                    moved += 1
            guess = _added_guess(sp, st)

            if row:  # update existing (or a moved song: same row, new path)
                cur.execute("""UPDATE tracks SET path=?,title=?,artist=?,album=?,album_artist=?,
                    track_no=?,duration=?,ext=?,size=?,mtime=?,has_art=?,art_ext=?,last_scan=?,missing=0,
                    added_at=MIN(COALESCE(added_at,?),?)
                    WHERE id=?""",
                    (sp, title, artist, album, album_artist, track_no, duration, ext,
                     st.st_size, st.st_mtime, has_art, art_ext, scan_id, guess, guess, row["id"]))
                tid = row["id"]
                if row["path"] == sp:  # changed in place, not a move claimed above
                    cur.execute("DELETE FROM audio_analysis WHERE track_id=?", (tid,))
                else:
                    # A pending read of the old path can fail after a rename.
                    cur.execute("DELETE FROM audio_analysis WHERE track_id=? AND status!='ready'", (tid,))
                # clear stale art if format changed / removed
                if row["has_art"] and row["art_ext"]:
                    old = ART_DIR / f"{tid}{row['art_ext']}"
                    if old.exists() and (not art or row["art_ext"] != art_ext):
                        old.unlink(missing_ok=True)
                updated += 1
            else:  # insert new
                cur.execute("""INSERT INTO tracks
                    (path,title,artist,album,album_artist,track_no,duration,ext,size,mtime,
                     has_art,art_ext,added_at,last_scan)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (sp, title, artist, album, album_artist, track_no, duration, ext,
                     st.st_size, st.st_mtime, has_art, art_ext, guess, scan_id))
                tid = cur.lastrowid
                added += 1

            if art and art_ext:
                (ART_DIR / f"{tid}{art_ext}").write_bytes(art)

            SCAN["added"], SCAN["updated"], SCAN["moved"] = added, updated, moved

        # Rows not seen this scan: delete the ones nothing hangs on, keep the rest as missing.
        gone = list(cur.execute("""SELECT id,art_ext,size,mtime,duration,title,artist,album,liked,play_count,
                last_played_at, added_at, missing,
                EXISTS(SELECT 1 FROM playlist_tracks WHERE track_id=tracks.id) AS in_pl,
                (EXISTS(SELECT 1 FROM history WHERE track_id=tracks.id) OR
                 EXISTS(SELECT 1 FROM listening WHERE track_id=tracks.id)) AS in_hist
            FROM tracks WHERE last_scan!=?""", (scan_id,)))
        alive_fp, alive_stat = {}, {}
        if gone:
            for a in cur.execute("SELECT id,size,mtime,duration,title,artist,album FROM tracks WHERE last_scan=?", (scan_id,)):
                alive_fp.setdefault(_fp(a["size"], a["duration"], a["title"], a["artist"], a["album"]), []).append(a["id"])
                alive_stat.setdefault((a["size"], a["mtime"]), []).append(a["id"])
        removed = kept = merged = 0
        for g in gone:
            sid = next(iter(alive_fp.get(_fp(g["size"], g["duration"], g["title"], g["artist"], g["album"]), [])
                            or alive_stat.get((g["size"], g["mtime"]), [])), None)
            if sid is None and not (g["liked"] or g["play_count"] or g["in_pl"] or g["in_hist"]):
                if g["art_ext"]:
                    (ART_DIR / f"{g['id']}{g['art_ext']}").unlink(missing_ok=True)
                cur.execute("DELETE FROM tracks WHERE id=?", (g["id"],))
                removed += 1
                continue
            if sid is not None:    # a copy of this song is in the library: hand everything over to it
                cur.execute("""UPDATE tracks SET liked=MAX(liked,?), play_count=play_count+?,
                    last_played_at=COALESCE(MAX(last_played_at,?), last_played_at, ?),
                    added_at=MIN(COALESCE(added_at,?),COALESCE(?,added_at,0)) WHERE id=?""",
                    (g["liked"] or 0, g["play_count"] or 0, g["last_played_at"], g["last_played_at"],
                     g["added_at"], g["added_at"], sid))
                cur.execute("UPDATE OR IGNORE playlist_tracks SET track_id=? WHERE track_id=?", (sid, g["id"]))
                audio_analysis.merge(cur, g["id"], sid)
                cur.execute("UPDATE listening SET track_id=? WHERE track_id=?", (sid, g["id"]))
                cur.execute("UPDATE history SET track_id=? WHERE track_id=?", (sid, g["id"]))
                if g["art_ext"]:
                    (ART_DIR / f"{g['id']}{g['art_ext']}").unlink(missing_ok=True)
                cur.execute("DELETE FROM tracks WHERE id=?", (g["id"],))     # cascades whatever was left over
                merged += 1
            else:
                cur.execute("UPDATE tracks SET missing=1 WHERE id=?", (g["id"],))
                kept += 1
        SCAN["removed"], SCAN["missing"], SCAN["merged"] = removed, kept, merged

        audio_analysis.schedule(conn)
        conn.commit()
        conn.close()
        audio_analysis.wake.set()
    except Exception as e:
        SCAN["error"] = str(e)
    finally:
        SCAN["running"] = False
        SCAN["finished_at"] = time.time()

# --- App -------------------------------------------------------------------
_OPEN_API = {"/api/auth", "/api/login", "/api/logout"}

def login_gate(request: Request):
    """REQUIRE_LOGIN: every API route (reads included) needs the cookie, except login itself."""
    path = request.url.path
    if REQUIRE_LOGIN and path.startswith("/api/") and path not in _OPEN_API and not _is_owner(request):
        raise HTTPException(401, "Log in first")

@asynccontextmanager
async def lifespan(app):
    stop = threading.Event()
    worker = threading.Thread(target=audio_analysis.worker, args=(db, stop), daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        audio_analysis.wake.set()
        worker.join(timeout=1)


app = FastAPI(title="Music", dependencies=[Depends(login_gate)], lifespan=lifespan)
init_db()
migrate_db()
import roots                                  # noqa: E402  (the library's music folders, see roots.py)
roots.init(MUSIC_DIR, db)
import ytdl                                   # noqa: E402  (needs init_db's connection helper)
ytdl.init(DATA_DIR, DOWNLOAD_DIR, db)

def track_dict(r: sqlite3.Row):
    return {
        "id": r["id"], "title": r["title"], "artist": r["artist"],
        "album": r["album"], "albumArtist": r["album_artist"],
        "trackNo": r["track_no"], "duration": r["duration"],
        "hasArt": bool(r["has_art"]), "addedAt": r["added_at"],
        "playCount": r["play_count"], "liked": bool(r["liked"]),
        "lastPlayedAt": r["last_played_at"], "ext": r["ext"],
        "broken": not r["size"],
        # Apple Lossless: played via the live ffmpeg transcode (cached lookup, see _alac_info)
        "alac": bool(r["size"]) and r["ext"] == ".m4a" and _alac_info(r["path"], r["mtime"]) is not None,
    }

@app.get("/api/tracks")
def get_tracks():
    with db() as c:
        rows = c.execute("SELECT * FROM tracks WHERE missing=0 ORDER BY album_artist, album, track_no, title")
        tracks = [track_dict(r) for r in rows]
        by_id = {t["id"]: t for t in tracks}
        mix_history.apply_history(
            by_id, c.execute("SELECT * FROM history ORDER BY id DESC LIMIT ?", (mix_history.LIMIT,)),
            c.execute("SELECT * FROM listening ORDER BY id DESC LIMIT ?", (mix_history.LIMIT,)), time.time())
        return tracks

# --- Live ALAC -> WAV transcode ---------------------------------------------
# Browsers (Chrome/Firefox) can't decode Apple Lossless. We serve those files as
# a *virtual* 16-bit PCM WAV: its exact length is known up front from the
# metadata, so the browser sees an ordinary fixed-size, seekable file, while the
# bytes are produced on the fly by ffmpeg (nothing is written to disk). A Range
# request starting mid-file just starts ffmpeg at the matching sample offset.
_ALAC_CACHE: dict = {}
_HAS_FFMPEG = shutil.which("ffmpeg") is not None

def _alac_info(path: str, mtime: float):
    """(sample_rate, channels, nsamples) if `path` is ALAC, else None."""
    key = (path, mtime)
    if key in _ALAC_CACHE:
        return _ALAC_CACHE[key]
    info = None
    try:
        from mutagen.mp4 import MP4
        i = MP4(path).info
        if getattr(i, "codec", None) == "alac" and i.sample_rate and i.channels:
            info = (int(i.sample_rate), int(i.channels), round(i.length * i.sample_rate))
    except Exception:
        pass
    _ALAC_CACHE[key] = info
    return info

def _warm_alac_cache():
    """Probe every m4a once in the background so the first /api/tracks isn't slow."""
    try:
        with db() as c:
            rows = c.execute("SELECT path,mtime FROM tracks WHERE ext='.m4a' AND size>0").fetchall()
        for r in rows:
            _alac_info(r["path"], r["mtime"])
    except Exception:
        pass
threading.Thread(target=_warm_alac_cache, daemon=True).start()

def _wav_header(sr: int, ch: int, nbytes: int) -> bytes:
    return (b"RIFF" + struct.pack("<I", 36 + nbytes) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, ch, sr, sr * ch * 2, ch * 2, 16) +
            b"data" + struct.pack("<I", nbytes))

async def _pcm_stream(path: str, sr: int, ch: int, total: int, start: int, end: int):
    """Yield bytes [start, end] (inclusive) of the virtual WAV."""
    remaining = end - start + 1
    if start < 44:
        hdr = _wav_header(sr, ch, total - 44)[start:end + 1]
        yield hdr
        remaining -= len(hdr)
        start = 44
    if remaining <= 0:
        return
    block = ch * 2
    sample0, skip = divmod(start - 44, block)
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-nostdin", "-ss", f"{sample0 / sr:.6f}", "-i", path,
        "-map", "0:a:0", "-vn", "-f", "s16le", "-ar", str(sr), "-ac", str(ch), "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        while remaining > 0:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            if skip:                       # land on the exact byte inside a sample frame
                drop = min(skip, len(chunk)); chunk = chunk[drop:]; skip -= drop
                if not chunk:
                    continue
            chunk = chunk[:remaining]
            remaining -= len(chunk)
            yield chunk
        while remaining > 0:               # ffmpeg ended early: pad so Content-Length holds
            n = min(remaining, 65536)
            remaining -= n
            yield bytes(n)
    finally:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()

def _parse_range(header: str | None, total: int):
    """Return (start, end) inclusive, None for no/invalid-format header, or False if unsatisfiable."""
    if not header or not header.startswith("bytes=") or "," in header:
        return None
    a, _, b = header[6:].strip().partition("-")
    try:
        if a == "":
            n = int(b)
            if n <= 0:
                return False
            start, end = max(0, total - n), total - 1
        else:
            start = int(a)
            end = int(b) if b else total - 1
    except ValueError:
        return None
    end = min(end, total - 1)
    if start > end or start >= total:
        return False
    return start, end

@app.get("/api/stream/{track_id}")
async def stream(track_id: int, request: Request):
    with db() as c:
        r = c.execute("SELECT path,ext,mtime FROM tracks WHERE id=?", (track_id,)).fetchone()
    if not r or not Path(r["path"]).exists():
        raise HTTPException(404, "Track not found")
    path = r["path"]
    if os.path.getsize(path) == 0:
        raise HTTPException(422, "Empty file")
    if r["ext"] == ".m4a" and _HAS_FFMPEG:
        info = await asyncio.to_thread(_alac_info, path, r["mtime"])
        if info:
            sr, ch, nsamples = info
            total = 44 + nsamples * ch * 2
            rng = _parse_range(request.headers.get("range"), total)
            headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-cache"}
            if rng is False:
                return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{total}"})
            if rng is None:
                start, end, status = 0, total - 1, 200
            else:
                (start, end), status = rng, 206
                headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            headers["Content-Length"] = str(end - start + 1)
            return StreamingResponse(_pcm_stream(path, sr, ch, total, start, end),
                                     status_code=status, media_type="audio/wav", headers=headers)
    return FileResponse(path, media_type=MIME.get(r["ext"], "application/octet-stream"))

@app.get("/api/art/{track_id}")
def art(track_id: int):
    with db() as c:
        r = c.execute("SELECT has_art,art_ext FROM tracks WHERE id=?", (track_id,)).fetchone()
    if not r or not r["has_art"]:
        raise HTTPException(404, "No art")
    p = ART_DIR / f"{track_id}{r['art_ext']}"
    if not p.exists():
        raise HTTPException(404, "No art")
    return FileResponse(p, media_type="image/png" if r["art_ext"] == ".png" else "image/jpeg")

@app.get("/api/auth")
def auth_status(request: Request):
    return {"required": bool(PASSWORD), "authed": _is_owner(request), "listenOnly": LISTEN_ONLY}

@app.post("/api/login")
def login(request: Request, response: Response, body: dict = Body(...)):
    if not PASSWORD:
        return {"ok": True}
    ip = request.client.host if request.client else "?"
    now = time.time()
    with _AUTH_LOCK:
        recent = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < 300]
        _LOGIN_FAILS[ip] = recent
        if len(recent) >= 5:
            raise HTTPException(429, "Too many attempts — try again in a few minutes")
    pw = body.get("password")
    if isinstance(pw, str) and hmac.compare_digest(pw.encode(), PASSWORD.encode()):
        with _AUTH_LOCK:
            _LOGIN_FAILS.pop(ip, None)
        response.set_cookie(AUTH_COOKIE, _TOKEN, max_age=365 * 86400, httponly=True,
                            samesite="lax", secure=request.url.scheme == "https")
        return {"ok": True}
    with _AUTH_LOCK:
        _LOGIN_FAILS[ip].append(now)
    raise HTTPException(401, "Wrong password")

@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(AUTH_COOKIE)
    return {"ok": True}

def _start_scan() -> bool:
    with SCAN_LOCK:
        if SCAN["running"]:
            return False
        for k in ("scanned", "total", "added", "updated", "removed", "moved", "missing", "merged"):
            SCAN[k] = 0
        SCAN["error"] = None
        SCAN["finished_at"] = None
        SCAN["running"] = True
    threading.Thread(target=_scan_worker, daemon=True).start()
    return True

@app.post("/api/scan", dependencies=OWNER)
def scan():
    if not _start_scan():
        return JSONResponse({"status": "already running"}, status_code=409)
    return {"status": "started"}

@app.get("/api/scan/status")
def scan_status():
    return SCAN

# --- Backups ---------------------------------------------------------------
# Only library.db is backed up (library index, likes, playlists, history); cover art
# is rebuilt by a scan. Snapshots go through sqlite's online backup API, so they're
# consistent while the server is running.
BACKUP_RE = re.compile(r"^mus-\d{8}-\d{6}\.db$")
BACKUP_LOCK = threading.Lock()
BACKUP = {"error": None}
MAX_UPLOAD = 1 << 30

def _bdir() -> Path | None:
    """Backup folder: the one saved in Settings (meta `backup_dir`), else BACKUP_DIR from the environment."""
    with db() as c:
        row = c.execute("SELECT value FROM meta WHERE key='backup_dir'").fetchone()
    return Path(row[0]) if row and row[0] else BACKUP_DIR

def _backup_files() -> list[Path]:
    bd = _bdir()
    if not bd or not bd.is_dir():
        return []
    fs = [p for p in bd.iterdir() if BACKUP_RE.match(p.name) and p.is_file()]
    return sorted(fs, key=lambda p: p.name, reverse=True)

def _make_backup() -> Path:
    bd = _bdir()
    if not bd:
        raise HTTPException(400, "Backups are disabled (no backup folder set)")
    with BACKUP_LOCK:
        try:
            bd.mkdir(parents=True, exist_ok=True)
            final = bd / datetime.now().strftime("mus-%Y%m%d-%H%M%S.db")
            tmp = final.with_name(final.name + ".tmp")
            src = db(); dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
            finally:
                dst.close(); src.close()
            os.replace(tmp, final)
            for old in _backup_files()[BACKUP_KEEP:]:
                old.unlink(missing_ok=True)
            BACKUP["error"] = None
            return final
        except Exception as e:
            BACKUP["error"] = f"{type(e).__name__}: {e}"
            raise HTTPException(500, f"Backup failed: {e}")

def _backup_loop():
    while True:
        wait = 3600.0
        if _bdir() and BACKUP_EVERY_HOURS > 0:
            fs = _backup_files()
            age = time.time() - fs[0].stat().st_mtime if fs else float("inf")
            due = BACKUP_EVERY_HOURS * 3600 - age
            if due <= 0:
                try:
                    _make_backup(); fs = _backup_files(); due = BACKUP_EVERY_HOURS * 3600
                except HTTPException:
                    due = 3600           # e.g. drive not mounted: retry in an hour
            wait = min(max(due, 5), 3600)
        time.sleep(wait)
threading.Thread(target=_backup_loop, daemon=True).start()

def _restore_from(path: Path):
    """Validate a sqlite file and copy its contents over the live database."""
    if SCAN["running"]:
        raise HTTPException(409, "A scan is running — try again when it finishes")
    try:
        src = sqlite3.connect(f"file:{path}?immutable=1", uri=True)
        try:
            if src.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("integrity check failed")
            have = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"tracks", "playlists", "playlist_tracks", "history"} <= have:
                raise ValueError("not a mus database")
        except sqlite3.DatabaseError as e:
            src.close()
            raise ValueError(str(e))
        except ValueError:
            src.close()
            raise
    except ValueError as e:
        raise HTTPException(400, f"Not a valid backup: {e}")
    except sqlite3.Error as e:
        raise HTTPException(400, f"Not a valid backup: {e}")
    with BACKUP_LOCK:
        live = db(); keep = sqlite3.connect(DATA_DIR / "pre-restore.db")
        try:
            live.backup(keep)               # safety net: what was there before
            src.backup(live)
        finally:
            keep.close(); live.close(); src.close()
    migrate_db()                            # an older backup may predate newer columns
    audio_analysis.wake.set()

def _backup_info(p: Path) -> dict:
    st = p.stat()
    return {"name": p.name, "size": st.st_size, "mtime": st.st_mtime}

@app.get("/api/backups", dependencies=OWNER)
def backups_list():
    items = [_backup_info(p) for p in _backup_files()]
    last = items[0]["mtime"] if items else None
    nxt = last + BACKUP_EVERY_HOURS * 3600 if last and BACKUP_EVERY_HOURS else None
    return {"enabled": bool(_bdir()), "dir": str(_bdir() or ""), "custom": _bdir() != BACKUP_DIR,
            "default": str(BACKUP_DIR or ""), "everyHours": BACKUP_EVERY_HOURS,
            "keep": BACKUP_KEEP, "error": BACKUP["error"], "last": last, "next": nxt, "items": items}

@app.put("/api/backups/dir", dependencies=OWNER)
def backups_set_dir(body: dict = Body(...)):
    """Where backups go. "" = back to BACKUP_DIR from the environment."""
    raw = body.get("path", "")
    if not isinstance(raw, str):
        raise HTTPException(400, "path must be text")
    raw = raw.strip()
    if raw:
        if len(raw) > 500 or "\n" in raw or "\x00" in raw:
            raise HTTPException(400, "That doesn't look like a folder path")
        p = Path(os.path.normpath(os.path.expanduser(raw)))
        if not p.is_absolute():
            raise HTTPException(400, "Use a full path (start it with /)")
        try:
            p.mkdir(parents=True, exist_ok=True)
            probe = p / ".mus-write-test"
            probe.write_bytes(b"x"); probe.unlink()
        except OSError as e:
            raise HTTPException(400, f"Can't write to {p}: {e.strerror or e}")
    with db() as c:
        if raw:
            c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('backup_dir',?)", (str(p),))
        else:
            c.execute("DELETE FROM meta WHERE key='backup_dir'")
    BACKUP["error"] = None
    return backups_list()

@app.post("/api/backups", dependencies=OWNER)
def backups_now():
    return _backup_info(_make_backup())

# declared before /{name} routes so "upload" isn't taken for a backup name
@app.post("/api/backups/upload", dependencies=OWNER)
async def backups_upload(request: Request):
    tmp = DATA_DIR / "upload-restore.tmp"
    n = 0
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                n += len(chunk)
                if n > MAX_UPLOAD:
                    raise HTTPException(413, "File too large")
                f.write(chunk)
        await asyncio.to_thread(_restore_from, tmp)
    finally:
        tmp.unlink(missing_ok=True)
    return {"ok": True}

def _named_backup(name: str) -> Path:
    bd = _bdir()
    p = bd / name if bd else None
    if not p or not BACKUP_RE.match(name) or not p.is_file():
        raise HTTPException(404, "No such backup")
    return p

@app.get("/api/backups/{name}", dependencies=OWNER)
def backups_download(name: str):
    return FileResponse(_named_backup(name), media_type="application/octet-stream", filename=name)

@app.post("/api/backups/{name}/restore", dependencies=OWNER)
def backups_restore(name: str):
    _restore_from(_named_backup(name))
    return {"ok": True}

# --- Settings (stored in the meta table, so they sync across devices and are backed up) ---
# authorSep: text that splits a track's artist into several authors ("a / b" with "/").
# following: lower-cased author keys pinned to the top of the Authors tab.
DEFAULT_AUTHOR_SEP = "/"
# tabOrder: order of the top tabs (same on every device); always returns every tab exactly once.
TAB_IDS = ["home", "library", "authors", "recent", "liked", "most", "history", "playlists"]
_SETTINGS_LOCK = threading.Lock()

def _norm_tabs(raw) -> list[str]:
    seen = [t for t in (raw if isinstance(raw, list) else []) if t in TAB_IDS]
    seen = list(dict.fromkeys(seen))
    return seen + [t for t in TAB_IDS if t not in seen]

def _norm_hidden(raw) -> list[str]:
    return [t for t in TAB_IDS if t in (raw if isinstance(raw, list) else [])]

def _read_settings(c) -> dict:
    m = {r["key"]: r["value"] for r in c.execute(
        "SELECT key,value FROM meta WHERE key IN ('author_sep','following','tab_order','tab_hidden','volume_curve')")}
    try:
        tabs = _norm_tabs(json.loads(m.get("tab_order") or "[]"))
    except ValueError:
        tabs = list(TAB_IDS)
    try:
        hidden = _norm_hidden(json.loads(m.get("tab_hidden") or "[]"))
    except ValueError:
        hidden = []
    if len(hidden) >= len(TAB_IDS):
        hidden = []                      # never leave the app without a tab
    try:
        following = [k for k in json.loads(m.get("following") or "[]") if isinstance(k, str)]
    except ValueError:
        following = []
    try:
        curve = json.loads(m.get("volume_curve") or '{"position":75,"volume":50}')
    except ValueError:
        curve = {"position": 75, "volume": 50}
    return {"volumeCurve": curve, "authorSep": m.get("author_sep", DEFAULT_AUTHOR_SEP), "following": following, "tabOrder": tabs, "hiddenTabs": hidden}

@app.get("/api/settings")
def get_settings():
    with db() as c:
        return _read_settings(c)

@app.put("/api/settings", dependencies=OWNER)
def put_settings(body: dict = Body(...)):
    """Partial update: send any of authorSep, tabOrder, hiddenTabs, volumeCurve."""
    sep, tabs, hid = body.get("authorSep"), body.get("tabOrder"), body.get("hiddenTabs")
    curve = body.get("volumeCurve")
    if curve is not None and (not isinstance(curve, dict) or
            any(type(curve.get(k)) not in (int, float) or not 1 <= curve[k] <= 99
                for k in ("position", "volume"))):
        raise HTTPException(400, "Volume curve position and volume must be between 1 and 99")
    if sep is None and tabs is None and hid is None and curve is None:
        raise HTTPException(400, "Nothing to change")
    if hid is not None and (not isinstance(hid, list) or not all(isinstance(t, str) for t in hid)):
        raise HTTPException(400, "hiddenTabs must be a list of tab names")
    if hid is not None and len(_norm_hidden(hid)) >= len(TAB_IDS):
        raise HTTPException(400, "Keep at least one tab visible")
    if sep is not None and (not isinstance(sep, str) or len(sep.strip()) > 20):
        raise HTTPException(400, "authorSep must be text of up to 20 characters")
    if tabs is not None and (not isinstance(tabs, list) or not all(isinstance(t, str) for t in tabs)):
        raise HTTPException(400, "tabOrder must be a list of tab names")
    with _SETTINGS_LOCK, db() as c:
        if curve is not None:
            c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('volume_curve',?)",
                      (json.dumps({k: curve[k] for k in ("position", "volume")}),))
        if sep is not None:
            c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('author_sep',?)", (sep.strip(),))
        if hid is not None:
            hs = _norm_hidden(hid)
            if hs:
                c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('tab_hidden',?)", (json.dumps(hs),))
            else:
                c.execute("DELETE FROM meta WHERE key='tab_hidden'")
        if tabs is not None:
            order = _norm_tabs(tabs)
            if order == TAB_IDS:
                c.execute("DELETE FROM meta WHERE key='tab_order'")        # default = nothing stored
            else:
                c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('tab_order',?)", (json.dumps(order),))
        return _read_settings(c)

@app.post("/api/authors/follow", dependencies=OWNER)
def follow_author(body: dict = Body(...)):
    key, on = body.get("key"), body.get("follow")
    if not isinstance(key, str) or not key.strip() or len(key) > 300 or not isinstance(on, bool):
        raise HTTPException(400, "Need key (text) and follow (true/false)")
    key = key.strip().lower()
    with _SETTINGS_LOCK, db() as c:
        cur = _read_settings(c)["following"]
        nxt = [k for k in cur if k != key] + ([key] if on else [])
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('following',?)", (json.dumps(nxt),))
        return _read_settings(c)

# --- Music folders (owner only; logic in roots.py) ------------------------------
def _folders_info():
    with db() as c:
        out = []
        for f in roots.config():
            pre = f["path"].rstrip("/") + "/"
            n = c.execute("SELECT COUNT(*) FROM tracks WHERE missing=0 AND substr(path,1,?)=?", (len(pre), pre)).fetchone()[0]
            out.append({**f, "exists": os.path.isdir(f["path"]), "tracks": n})
        missing = c.execute("SELECT COUNT(*) FROM tracks WHERE missing=1").fetchone()[0]
    return {"folders": out, "custom": roots.is_custom(), "default": str(MUSIC_DIR), "missing": missing}

@app.get("/api/folders", dependencies=OWNER)
def folders_list():
    return _folders_info()

@app.put("/api/folders", dependencies=OWNER)
def folders_set(body: dict = Body(...)):
    if SCAN["running"]:
        raise HTTPException(409, "A scan is running - try again when it finishes")
    try:
        roots.set_config(body.get("folders", []))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _folders_info()

# --- Pull new songs from another machine over ssh (owner only; logic in macpull.py) ---
import macpull                                # noqa: E402
macpull.init(DATA_DIR, roots.main_root, db, after=_start_scan, roots=roots.roots)   # new songs landed -> rescan

@app.get("/api/pull", dependencies=OWNER)
def pull_info():
    return macpull.source_info()

@app.put("/api/pull/source", dependencies=OWNER)
def pull_set_source(body: dict = Body(...)):
    src = body.get("source", "")
    if not isinstance(src, str):
        raise HTTPException(400, "source must be text")
    try:
        return macpull.set_source(src)                 # "" = back to the default
    except ValueError as e:
        raise HTTPException(400, str(e))

@app.post("/api/pull/start", dependencies=OWNER)
def pull_start():
    ok, err = macpull.start()
    if not ok:
        raise HTTPException(409 if "already running" in err else 400, err)
    return {"ok": True, "job": macpull.job_state()}

@app.get("/api/pull/job", dependencies=OWNER)
def pull_job():
    return {"job": macpull.job_state()}

@app.post("/api/pull/cancel", dependencies=OWNER)
def pull_cancel():
    macpull.cancel()
    return {"ok": True}

# --- Download music from YouTube (owner only; logic in ytdl.py) ----------------
def _dl(fn, *a, **kw):
    """Run a ytdl call, turning its ValueError/LookupError into 400/404."""
    try:
        return fn(*a, **kw)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))

def _ids(body) -> list[str]:
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or len(ids) > ytdl.MAX_IDS:
        raise HTTPException(400, "ids must be a list of video ids")
    return ids

@app.get("/api/dl/tools", dependencies=OWNER)
def dl_tools():
    return ytdl.tools_state()

@app.get("/api/dl/dir", dependencies=OWNER)
def dl_dir():
    return ytdl.dir_info()

@app.put("/api/dl/dir", dependencies=OWNER)
def dl_set_dir(body: dict = Body(...)):
    path = body.get("path", "")
    if not isinstance(path, str):
        raise HTTPException(400, "path must be text")
    return _dl(ytdl.set_download_dir, path)           # "" = back to the default folder

@app.get("/api/dl/proxy", dependencies=OWNER)
def dl_proxy():
    return ytdl.proxy_info()

@app.put("/api/dl/proxy", dependencies=OWNER)
def dl_set_proxy(body: dict = Body(...)):
    return _dl(ytdl.set_proxy, body.get("url", ""))

@app.post("/api/dl/cookies", dependencies=OWNER)
def dl_cookies(body: dict = Body(...)):
    if body.get("action") == "clear":
        ytdl.clear_cookies()
    else:
        _dl(ytdl.save_cookies, body.get("text", ""))
        ytdl.check_cookies_async()           # say soon if they don't work
    return {"ok": True, "cookies": ytdl.cookie_status()}

@app.post("/api/dl/cookies/check", dependencies=OWNER)
def dl_cookies_check():
    ytdl.check_cookies_async()
    return {"ok": True}

@app.post("/api/dl/update", dependencies=OWNER)
def dl_update():
    if not ytdl.start_update():
        raise HTTPException(409, "An update is already running")
    return {"ok": True}

@app.post("/api/dl/sources", dependencies=OWNER)
def dl_add_source(body: dict = Body(...)):
    sid = _dl(ytdl.add_source, body.get("url", ""), body.get("name", ""))
    return {"ok": True, "id": sid, "sources": ytdl.list_sources()}

@app.delete("/api/dl/sources/{sid}", dependencies=OWNER)
def dl_delete_source(sid: int):
    _dl(ytdl.delete_source, sid)
    return {"ok": True, "sources": ytdl.list_sources()}

@app.get("/api/dl/sources/{sid}", dependencies=OWNER)
def dl_source(sid: int):
    return _dl(ytdl.source_state, sid)

@app.post("/api/dl/sources/{sid}/fetch", dependencies=OWNER)
def dl_fetch(sid: int):
    _dl(ytdl.fetch_source, sid)
    return _dl(ytdl.source_state, sid)

@app.post("/api/dl/sources/{sid}/skip", dependencies=OWNER)
def dl_skip(sid: int, body: dict = Body(...)):
    _dl(ytdl.mark, sid, _ids(body), True)
    return _dl(ytdl.source_state, sid)

@app.post("/api/dl/sources/{sid}/unskip", dependencies=OWNER)
def dl_unskip(sid: int, body: dict = Body(...)):
    _dl(ytdl.mark, sid, _ids(body), False)
    return _dl(ytdl.source_state, sid)

@app.post("/api/dl/sources/{sid}/start", dependencies=OWNER)
def dl_start(sid: int, body: dict = Body(...)):
    ok, err = _dl(ytdl.start_job, sid, _ids(body))
    if not ok:
        raise HTTPException(409 if "already running" in err else 400, err)
    return {"ok": True, "job": ytdl.job_state()}

@app.get("/api/dl/job", dependencies=OWNER)
def dl_job():
    return {"job": ytdl.job_state()}

@app.post("/api/dl/job/cancel", dependencies=OWNER)
def dl_cancel():
    return {"ok": ytdl.cancel_job(), "job": ytdl.job_state()}

@app.post("/api/like/{track_id}", dependencies=OWNER)
def like(track_id: int):
    with db() as c:
        r = c.execute("SELECT liked FROM tracks WHERE id=?", (track_id,)).fetchone()
        if not r:
            raise HTTPException(404, "Track not found")
        new = 0 if r["liked"] else 1
        c.execute("UPDATE tracks SET liked=? WHERE id=?", (new, track_id))
    return {"liked": bool(new)}

def _check_play_id(play_id):
    if play_id is not None and (not isinstance(play_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", play_id)):
        raise HTTPException(400, "Invalid play id")


@app.post("/api/listening/{track_id}", dependencies=OWNER)
def record_listening(track_id: int, body: dict = Body(...)):
    play_id = body.get("playId")
    _check_play_id(play_id)
    source, skipped = body.get("source"), body.get("skipped")
    seconds, fraction = body.get("seconds"), body.get("fraction")
    repeat, reason = body.get("repeatKind"), body.get("reason")
    pauses, seeks = body.get("pauses", 0), body.get("seeks", 0)
    background, elapsed = body.get("background", 0), body.get("elapsed", seconds)
    if (source not in ("manual", "mix", "queue") or not isinstance(skipped, bool)
            or type(seconds) not in (int, float) or not 0 <= seconds <= 86400
            or type(fraction) not in (int, float) or not 0 <= fraction <= 1
            or type(background) not in (int, float) or not 0 <= background <= seconds
            or type(elapsed) not in (int, float) or not seconds <= elapsed <= 365 * 86400
            or any(type(n) is not int or not 0 <= n <= 1000000 for n in (pauses, seeks))
            or repeat not in (None, "none", "auto", "manual")
            or reason not in (None, "manual", "skip", "end", "exit", "auto", "crossfade")):
        raise HTTPException(400, "Invalid listening event")
    now = time.time()
    with db() as c:
        if not c.execute("SELECT 1 FROM tracks WHERE id=?", (track_id,)).fetchone():
            raise HTTPException(404, "Track not found")
        # Resuming after pagehide may extend a previously submitted play.
        c.execute("""INSERT INTO listening(track_id, ended_at, source, seconds, fraction, skipped,
                       play_id, started_at, repeat_kind, background, pauses, seeks, reason)
                     VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(play_id) DO UPDATE SET ended_at=excluded.ended_at,
                       seconds=excluded.seconds, fraction=excluded.fraction, skipped=excluded.skipped,
                       background=excluded.background, pauses=excluded.pauses, seeks=excluded.seeks,
                       reason=excluded.reason
                     WHERE listening.track_id=excluded.track_id AND excluded.seconds>listening.seconds""",
                  (track_id, now, source, seconds, fraction, skipped, play_id, now-elapsed, repeat,
                   background, pauses, seeks, reason))
    return {"ok": True}


@app.post("/api/play/{track_id}", dependencies=OWNER)
def play(track_id: int, play_id: str | None = None):
    _check_play_id(play_id)
    now = time.time()
    with db() as c:
        if not c.execute("SELECT 1 FROM tracks WHERE id=?", (track_id,)).fetchone():
            raise HTTPException(404, "Track not found")
        inserted = c.execute("""INSERT INTO history(track_id,played_at,play_id) VALUES(?,?,?)
                                ON CONFLICT(play_id) DO NOTHING""", (track_id, now, play_id))
        if inserted.rowcount:
            c.execute("UPDATE tracks SET play_count=play_count+1, last_played_at=? WHERE id=?",
                      (now, track_id))
    return {"ok": True}

HISTORY_MAX = 20

@app.get("/api/history")
def history(limit: int = HISTORY_MAX):
    limit = max(1, min(limit, HISTORY_MAX))     # phones choked on long lists
    with db() as c:
        rows = c.execute("""SELECT h.played_at, t.* FROM history h
            JOIN tracks t ON t.id=h.track_id WHERE t.missing=0 ORDER BY h.played_at DESC LIMIT ?""", (limit,))
        out = []
        for r in rows:
            d = track_dict(r)
            d["playedAt"] = r["played_at"]
            out.append(d)
        return out

# --- Playlists -------------------------------------------------------------
@app.get("/api/playlists")
def list_playlists():
    with db() as c:
        pls = c.execute("SELECT * FROM playlists ORDER BY name").fetchall()
        out = []
        for p in pls:
            d = {"id": p["id"], "name": p["name"], "isSmart": bool(p["is_smart"]), "pinned": bool(p["pinned"]),
                 "rules": json.loads(p["rules"]) if p["rules"] else None}
            cp = PLCOVER_DIR / f"{p['id']}.jpg"
            d["cover"] = int(cp.stat().st_mtime) if cp.is_file() else None      # cache-buster for /cover, or null
            if not p["is_smart"]:
                tids = [row["track_id"] for row in c.execute(
                    "SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY position",
                    (p["id"],))]
                d["trackIds"] = tids
                d["missing"] = c.execute("""SELECT COUNT(*) FROM playlist_tracks pt JOIN tracks t ON t.id=pt.track_id
                    WHERE pt.playlist_id=? AND t.missing=1""", (p["id"],)).fetchone()[0]
            out.append(d)
        return out

@app.post("/api/playlists", dependencies=OWNER)
def create_playlist(body: dict = Body(...)):
    name = (body.get("name") or "Untitled").strip()
    is_smart = 1 if body.get("isSmart") else 0
    rules = json.dumps(body.get("rules")) if body.get("rules") is not None else None
    with db() as c:
        cur = c.execute("INSERT INTO playlists(name,is_smart,rules,created_at) VALUES(?,?,?,?)",
                        (name, is_smart, rules, time.time()))
        return {"id": cur.lastrowid}

@app.put("/api/playlists/{pid}", dependencies=OWNER)
def update_playlist(pid: int, body: dict = Body(...)):
    with db() as c:
        if "pinned" in body:
            if not isinstance(body["pinned"], bool):
                raise HTTPException(400, "Expected a boolean for pinned")
            if not c.execute("UPDATE playlists SET pinned=? WHERE id=?", (body["pinned"], pid)).rowcount:
                raise HTTPException(404, "Playlist not found")
        if "name" in body:
            c.execute("UPDATE playlists SET name=? WHERE id=?", (body["name"].strip(), pid))
        if "rules" in body:
            c.execute("UPDATE playlists SET rules=? WHERE id=?", (json.dumps(body["rules"]), pid))
    return {"ok": True}

@app.delete("/api/playlists/{pid}", dependencies=OWNER)
def delete_playlist(pid: int):
    with db() as c:
        c.execute("DELETE FROM playlists WHERE id=?", (pid,))
    (PLCOVER_DIR / f"{pid}.jpg").unlink(missing_ok=True)
    return {"ok": True}

# --- Playlist covers: upload / collage of four of its songs' covers / remove ---
COVER_PX = 512
MAX_COVER_UPLOAD = 12 * 1024 * 1024

def _playlist_exists(pid: int):
    with db() as c:
        if not c.execute("SELECT 1 FROM playlists WHERE id=?", (pid,)).fetchone():
            raise HTTPException(404, "No such playlist")

def _ffmpeg(args: list[str]):
    if not shutil.which("ffmpeg"):
        raise HTTPException(500, "ffmpeg isn't installed on the server")
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-nostdin", *args], capture_output=True, timeout=60)
    if r.returncode != 0:
        raise HTTPException(400, "Couldn't process that image: " + (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["ffmpeg failed"])[-1][:200])

def _save_cover(pid: int, args_before_out: list[str]):
    out = PLCOVER_DIR / f"{pid}.jpg"
    tmp = PLCOVER_DIR / f"{pid}.tmp.jpg"
    try:
        _ffmpeg([*args_before_out, "-frames:v", "1", "-q:v", "3", str(tmp)])
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return int(out.stat().st_mtime)

@app.get("/api/playlists/{pid}/cover")
def playlist_cover(pid: int):
    p = PLCOVER_DIR / f"{pid}.jpg"
    if not p.is_file():
        raise HTTPException(404, "No cover")
    return FileResponse(p, media_type="image/jpeg")

@app.post("/api/playlists/{pid}/cover", dependencies=OWNER)
async def playlist_cover_upload(pid: int, request: Request):
    _playlist_exists(pid)
    tmp = DATA_DIR / f"cover-upload-{pid}.tmp"
    n = 0
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                n += len(chunk)
                if n > MAX_COVER_UPLOAD:
                    raise HTTPException(413, "Image too large (12 MB max)")
                f.write(chunk)
        sq = f"scale={COVER_PX}:{COVER_PX}:force_original_aspect_ratio=increase,crop={COVER_PX}:{COVER_PX}"
        v = await asyncio.to_thread(_save_cover, pid, ["-i", str(tmp), "-vf", sq])
    finally:
        tmp.unlink(missing_ok=True)
    return {"ok": True, "cover": v}

@app.post("/api/playlists/{pid}/cover/generate", dependencies=OWNER)
def playlist_cover_generate(pid: int, body: dict = Body(...)):
    """2x2 collage of four songs' album covers. The client sends the playlist's track ids (smart
    playlists are only evaluated client-side), already shuffled: the first four that have art win;
    fewer than four distinct covers are cycled so every corner is filled."""
    _playlist_exists(pid)
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
        raise HTTPException(400, "ids must be a list of track ids")
    arts, seen = [], set()
    with db() as c:
        for tid in ids[:400]:
            r = c.execute("SELECT has_art,art_ext,album FROM tracks WHERE id=?", (tid,)).fetchone()
            if not r or not r["has_art"]:
                continue
            f = ART_DIR / f"{tid}{r['art_ext']}"
            key = (r["album"] or "", f.stat().st_size) if f.is_file() else None
            if key is None or key in seen:                   # prefer four different albums over four copies of one
                continue
            seen.add(key); arts.append(f)
            if len(arts) == 4:
                break
    if not arts:
        raise HTTPException(400, "None of this playlist's songs have cover art")
    h = COVER_PX // 2
    corners = [arts[i % len(arts)] for i in range(4)]
    args = ["-f", "lavfi", "-i", f"color=c=black:s={COVER_PX}x{COVER_PX}"]
    for f in corners:
        args += ["-i", str(f)]
    fit = f"scale={h}:{h}:force_original_aspect_ratio=increase,crop={h}:{h},setsar=1,format=yuv420p"
    # overlay onto a canvas (not hstack/vstack): tolerant of covers with different sizes and pixel formats
    filt = ";".join(f"[{i + 1}:v]{fit}[c{i}]" for i in range(4)) + (
        f";[0:v][c0]overlay=0:0[s1];[s1][c1]overlay={h}:0[s2];[s2][c2]overlay=0:{h}[s3];[s3][c3]overlay={h}:{h},format=yuv420p[out]")
    v = _save_cover(pid, [*args, "-filter_complex", filt, "-map", "[out]"])
    return {"ok": True, "cover": v, "songs": len(arts)}

@app.delete("/api/playlists/{pid}/cover", dependencies=OWNER)
def playlist_cover_remove(pid: int):
    (PLCOVER_DIR / f"{pid}.jpg").unlink(missing_ok=True)
    return {"ok": True}

@app.post("/api/playlists/{pid}/tracks", dependencies=OWNER)
def add_to_playlist(pid: int, body: dict = Body(...)):
    tid = body["trackId"]
    with db() as c:
        pos = c.execute("SELECT COALESCE(MAX(position),0)+1 AS n FROM playlist_tracks WHERE playlist_id=?",
                        (pid,)).fetchone()["n"]
        c.execute("INSERT OR IGNORE INTO playlist_tracks(playlist_id,track_id,position) VALUES(?,?,?)",
                  (pid, tid, pos))
    return {"ok": True}

@app.delete("/api/playlists/{pid}/tracks/{tid}", dependencies=OWNER)
def remove_from_playlist(pid: int, tid: int):
    with db() as c:
        c.execute("DELETE FROM playlist_tracks WHERE playlist_id=? AND track_id=?", (pid, tid))
    return {"ok": True}

def _sync_send(msg: dict, exclude: str | None = None):
    """Broadcast msg to every connected client except `exclude`, dropping dead queues.
    Read-only listeners get everything except controller commands."""
    with _SYNC_LOCK:
        for group in (_SYNC_CLIENTS, _SYNC_LISTENERS):
            if group is _SYNC_LISTENERS and msg.get("type") == "cmd":
                continue
            dead = []
            for cid, cq in group.items():
                if cid == exclude:
                    continue
                try: cq.put_nowait(msg)
                except _queue.Full: dead.append(cid)
            for cid in dead: group.pop(cid, None)

def _sync_roles():
    with _SYNC_LOCK:
        peers = len(_SYNC_CLIENTS)
    _sync_send({"type": "role", "output": _SYNC_OUTPUT, "peers": peers})

@app.get("/api/sync/events")
def sync_events(request: Request, cid: str, want: str = "controller"):
    global _SYNC_OUTPUT
    owner = _is_owner(request)
    cq: _queue.Queue = _queue.Queue(maxsize=50)
    with _SYNC_LOCK:
        claimed_output = False
        if owner:
            _SYNC_CLIENTS[cid] = cq
            if want == "output" and _SYNC_OUTPUT in (None, cid):
                _SYNC_OUTPUT = cid
                claimed_output = True
        else:
            _SYNC_LISTENERS[cid] = cq     # guests can watch, never drive
        peers = len(_SYNC_CLIENTS)
    cq.put_nowait({"type": "hello", "output": _SYNC_OUTPUT, "state": _SYNC_STATE, "peers": peers})
    if claimed_output:
        _sync_roles()
    def gen():
        try:
            yield "data: connected\n\n"
            while True:
                try:
                    msg = cq.get(timeout=25)
                    if not owner and "state" in msg:
                        # Playback ranges and page visibility belong to the owner's devices.
                        state = dict(msg["state"])
                        state.pop("listening", None)
                        msg = dict(msg, state=state)
                    yield f"data: {json.dumps(msg)}\n\n"
                except _queue.Empty:
                    yield ": ka\n\n"
        finally:
            global _SYNC_OUTPUT
            was_output = False
            with _SYNC_LOCK:
                (_SYNC_CLIENTS if owner else _SYNC_LISTENERS).pop(cid, None)
                if owner and _SYNC_OUTPUT == cid:
                    _SYNC_OUTPUT = None
                    was_output = True
            if was_output:
                _sync_roles()
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

@app.post("/api/sync/state", dependencies=OWNER)
def sync_state(body: dict = Body(...)):
    global _SYNC_STATE
    cid = body.get("cid")
    if cid != _SYNC_OUTPUT:
        return {"ok": False, "output": _SYNC_OUTPUT}
    state = body.get("state") or {}
    _SYNC_STATE = dict(state)
    _sync_send({"type": "state", "state": _SYNC_STATE}, exclude=cid)
    return {"ok": True}

_SETTINGS_CMDS = {"volume", "crossfade", "shuffle", "repeat", "sleep"}

@app.post("/api/sync/cmd", dependencies=OWNER)
def sync_cmd(body: dict = Body(...)):
    global _SYNC_STATE
    cid = body.get("cid")
    cmd = body.get("cmd") or {}
    name = cmd.get("name")
    if name in _SETTINGS_CMDS and isinstance(cmd.get("value"), (int, float, bool, str, type(None), dict)):
        _SYNC_STATE = {**_SYNC_STATE, name: cmd.get("value")}
    _sync_send({"type": "cmd", "from": cid, "cmd": cmd}, exclude=cid)
    return {"ok": True}

@app.post("/api/sync/claim", dependencies=OWNER)
def sync_claim(body: dict = Body(...)):
    global _SYNC_OUTPUT
    cid = body.get("cid")
    with _SYNC_LOCK:
        if cid not in _SYNC_CLIENTS:
            return {"ok": False}
        _SYNC_OUTPUT = cid
    _sync_roles()
    return {"ok": True, "output": _SYNC_OUTPUT}

@app.post("/api/sync/release", dependencies=OWNER)
def sync_release(body: dict = Body(...)):
    global _SYNC_OUTPUT
    cid = body.get("cid")
    changed = False
    with _SYNC_LOCK:
        if _SYNC_OUTPUT == cid:
            _SYNC_OUTPUT = None
            changed = True
    if changed:
        _sync_roles()
    return {"ok": True}

@app.post("/api/sync/leave", dependencies=OWNER)
def sync_leave(body: dict = Body(...)):
    global _SYNC_OUTPUT
    cid = body.get("cid")
    changed = False
    with _SYNC_LOCK:
        _SYNC_CLIENTS.pop(cid, None)
        if _SYNC_OUTPUT == cid:
            _SYNC_OUTPUT = None
            changed = True
    if changed:
        _sync_roles()
    return {"ok": True}

# Serve the single-page frontend (declared last so /api/* wins).
def _page(request: Request):
    # with REQUIRE_LOGIN the library page itself is withheld: visitors get the login page instead
    if REQUIRE_LOGIN and not _is_owner(request):
        return FileResponse(STATIC_DIR / "login.html", headers={"Cache-Control": "no-store"})
    return FileResponse(STATIC_DIR / "index.html")

@app.get("/", include_in_schema=False)
def page_root(request: Request):
    return _page(request)

@app.get("/index.html", include_in_schema=False)
def page_index(request: Request):
    return _page(request)

app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
