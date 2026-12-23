"""Moving songs must not lose likes, playlists, play counts or history (see _scan_worker)."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

TMP = tempfile.mkdtemp(prefix="mus-scan-test-")
os.environ.update(MUSIC_DIR=os.path.join(TMP, "music"), DATA_DIR=os.path.join(TMP, "data"), BACKUP_DIR="", PASSWORD="",
                  LISTEN_ONLY="", REQUIRE_LOGIN="")
os.makedirs(os.environ["MUSIC_DIR"])
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") is not None


def make_song(path, n):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency={300 + n * 40}:duration=1",
                    "-metadata", f"title=Song {n}", "-metadata", "artist=Art", "-metadata", f"album=Album {n}", path], check=True)


def scan():
    app.SCAN.update(running=True, scanned=0, total=0, added=0, updated=0, removed=0, moved=0, missing=0, merged=0, error=None)
    app._scan_worker()
    assert app.SCAN["error"] is None, app.SCAN["error"]
    return dict(app.SCAN)


def q(sql, *a):
    with app.db() as c:
        return [tuple(r) for r in c.execute(sql, a)]


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class MovingSongs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = os.environ["MUSIC_DIR"]
        for n in range(1, 5):
            make_song(f"{cls.m}/A/s{n}.m4a", n)
        scan()
        cls.ids = {r[1]: r[0] for r in q("SELECT id,title FROM tracks")}
        with app.db() as c:
            c.execute("INSERT INTO playlists(name,is_smart,created_at) VALUES('P',0,1)")
            for pos, t in enumerate(("Song 1", "Song 2", "Song 3")):
                c.execute("INSERT INTO playlist_tracks VALUES(1,?,?)", (cls.ids[t], pos))
            c.execute("UPDATE tracks SET liked=1 WHERE id=?", (cls.ids["Song 1"],))
            c.execute("UPDATE tracks SET play_count=3, last_played_at=5 WHERE id=?", (cls.ids["Song 2"],))
            c.execute("INSERT INTO history(track_id,played_at) VALUES(?,5)", (cls.ids["Song 2"],))

    def snapshot(self):
        return (q("SELECT track_id,position FROM playlist_tracks WHERE playlist_id=1 ORDER BY position"),
                q("SELECT liked FROM tracks WHERE title='Song 1' AND missing=0"),
                q("SELECT play_count FROM tracks WHERE title='Song 2'"), q("SELECT track_id FROM history"))

    def test_1_move_keeps_everything(self):
        before = self.snapshot()
        os.makedirs(f"{self.m}/B/deeper")
        shutil.move(f"{self.m}/A/s1.m4a", f"{self.m}/B/deeper/renamed.m4a")
        shutil.move(f"{self.m}/A/s2.m4a", f"{self.m}/B/s2.m4a")
        r = scan()
        self.assertEqual((r["moved"], r["removed"], r["missing"]), (2, 0, 0))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(q("SELECT id FROM tracks")), 4)
        self.assertEqual(q("SELECT path FROM tracks WHERE id=?", self.ids["Song 1"])[0][0], f"{self.m}/B/deeper/renamed.m4a")

    def test_2_missing_then_back(self):
        before = self.snapshot()
        shutil.move(f"{self.m}/A/s3.m4a", os.path.join(TMP, "outside.m4a"))      # leaves every folder
        shutil.move(f"{self.m}/B/s2.m4a", os.path.join(TMP, "outside2.m4a"))
        r = scan()
        self.assertEqual((r["missing"], r["removed"]), (2, 0))
        self.assertEqual(q("SELECT COUNT(*) FROM tracks WHERE missing=0")[0][0], 2)
        self.assertEqual(self.snapshot(), before)                                  # playlist rows untouched while missing
        self.assertEqual(q("SELECT COUNT(*) FROM tracks t JOIN playlist_tracks p ON p.track_id=t.id WHERE t.missing=1")[0][0], 2)
        os.makedirs(f"{self.m}/C")
        shutil.move(os.path.join(TMP, "outside.m4a"), f"{self.m}/C/back3.m4a")
        shutil.move(os.path.join(TMP, "outside2.m4a"), f"{self.m}/C/back2.m4a")
        r = scan()
        self.assertEqual((r["moved"], r["missing"]), (2, 0))
        self.assertEqual(q("SELECT COUNT(*) FROM tracks WHERE missing=0")[0][0], 4)
        self.assertEqual(self.snapshot(), before)

    def test_3_copy_first_then_delete_original(self):
        orig = q("SELECT path FROM tracks WHERE id=?", self.ids["Song 1"])[0][0]
        with app.db() as c:
            c.execute("UPDATE tracks SET added_at=1600000000 WHERE id=?", (self.ids["Song 1"],))
        os.makedirs(f"{self.m}/D")
        shutil.copy(orig, f"{self.m}/D/copy.m4a")                                 # new mtime, same bytes + tags
        scan()
        self.assertEqual(q("SELECT COUNT(*) FROM tracks WHERE title='Song 1'")[0][0], 2)
        os.remove(orig)
        r = scan()
        self.assertEqual(r["merged"], 1)
        self.assertEqual(q("SELECT COUNT(*) FROM tracks WHERE title='Song 1'")[0][0], 1)
        new_id = q("SELECT id FROM tracks WHERE title='Song 1'")[0][0]
        self.assertEqual(q("SELECT liked FROM tracks WHERE id=?", new_id)[0][0], 1)
        self.assertIn((new_id,), q("SELECT track_id FROM playlist_tracks WHERE playlist_id=1"))
        self.assertEqual(len(q("SELECT track_id FROM playlist_tracks WHERE playlist_id=1")), 3)
        self.assertEqual(q("SELECT added_at FROM tracks WHERE id=?", new_id)[0][0], 1600000000)   # the copy inherits the original's date

    def test_4_unused_deleted_song_is_removed(self):
        os.makedirs(f"{self.m}/E", exist_ok=True)
        make_song(f"{self.m}/E/tmp.m4a", 9)
        scan()
        os.remove(f"{self.m}/E/tmp.m4a")
        r = scan()
        self.assertEqual((r["removed"], r["missing"]), (1, 0))
        self.assertEqual(q("SELECT COUNT(*) FROM tracks WHERE title='Song 9'")[0][0], 0)

    def test_5_migration_adds_column(self):
        with app.db() as c:
            c.execute("ALTER TABLE tracks DROP COLUMN missing")
        app.migrate_db()
        self.assertEqual(q("SELECT COUNT(*) FROM tracks WHERE missing=0")[0][0], len(q("SELECT id FROM tracks")))

    def test_6_missing_folder_aborts_and_keeps_data(self):
        count = len(q("SELECT id FROM tracks"))
        app.roots.set_config([{"path": self.m}])
        os.makedirs(os.path.join(TMP, "other"))
        app.roots.set_config([{"path": self.m}, {"path": os.path.join(TMP, "other")}])
        os.rmdir(os.path.join(TMP, "other"))
        app.SCAN.update(error=None)
        app._scan_worker()
        self.assertIn("not found", app.SCAN["error"])
        self.assertEqual(len(q("SELECT id FROM tracks")), count)
        app.roots.set_config([])


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class AddedDate(unittest.TestCase):
    """'Recently added' follows the files' own dates (modified / created), not the scan time."""

    @classmethod
    def tearDownClass(cls):                       # leave the shared library as MovingSongs expects it
        shutil.rmtree(f"{os.environ['MUSIC_DIR']}/Old", ignore_errors=True)
        scan()

    def test_new_file_with_old_mtime_is_old(self):
        m = os.environ["MUSIC_DIR"]
        make_song(f"{m}/Old/old.m4a", 20)
        os.utime(f"{m}/Old/old.m4a", (1500000000, 1500000000))        # 2017, e.g. rsync -t from another machine
        make_song(f"{m}/Old/fresh.m4a", 21)
        scan()
        self.assertEqual(q("SELECT added_at FROM tracks WHERE title='Song 20'")[0][0], 1500000000)
        import time
        self.assertGreater(q("SELECT added_at FROM tracks WHERE title='Song 21'")[0][0], time.time() - 120)

    def test_migration_backfills_from_mtime_once(self):
        with app.db() as c:
            c.execute("INSERT INTO tracks(path,title,artist,album,size,mtime,added_at) VALUES('/x/y.m4a','Z','Z','Z',1,1400000000,1790000000)")
            c.execute("INSERT INTO tracks(path,title,artist,album,size,mtime,added_at,missing) VALUES('/x/junk.m4a','J','J','J',1,5,1790000000,1)")
            c.execute("DELETE FROM meta WHERE key='added_from_files'")
        app.migrate_db()
        self.assertEqual(q("SELECT added_at FROM tracks WHERE path='/x/y.m4a'")[0][0], 1400000000)
        self.assertEqual(q("SELECT added_at FROM tracks WHERE path='/x/junk.m4a'")[0][0], 1790000000)     # junk mtime ignored
        with app.db() as c:
            c.execute("UPDATE tracks SET added_at=1790000000 WHERE path='/x/y.m4a'")
        app.migrate_db()                                                                                  # runs only once
        self.assertEqual(q("SELECT added_at FROM tracks WHERE path='/x/y.m4a'")[0][0], 1790000000)
        with app.db() as c:
            c.execute("DELETE FROM tracks WHERE path LIKE '/x/%'")


class MixSignals(unittest.TestCase):
    def test_hourly_history_uses_utc_and_decays(self):
        from unittest.mock import patch
        now = 20000 * 86400 + 3600
        with app.db() as c:
            tid = c.execute("INSERT INTO tracks(path,title,size) VALUES('hours-test','Hours',1)").lastrowid
            c.executemany("INSERT INTO history(track_id,played_at) VALUES(?,?)",
                          [(tid, now), (tid, now - 14 * 86400)])
        try:
            with patch.object(app.time, "time", return_value=now):
                track = next(t for t in app.get_tracks() if t["id"] == tid)
            self.assertEqual(track["hourlyPlays"], {1: 1.5})
        finally:
            with app.db() as c:
                c.execute("DELETE FROM tracks WHERE id=?", (tid,))

    def test_feedback_survives_reload_without_counting_an_extra_play(self):
        with app.db() as c:
            tid = c.execute("INSERT INTO tracks(path,title,size) VALUES('mix-test','Mix',1)").lastrowid
        try:
            def read():
                return next(t for t in app.get_tracks() if t["id"] == tid)
            app.record_listening(tid, dict(source="manual", seconds=90, fraction=.9, skipped=False))
            self.assertAlmostEqual(read()["interest"], 1.8, places=3)
            app.record_listening(tid, dict(source="mix", seconds=3, fraction=.03, skipped=True))
            track = read()
            self.assertLess(track["interest"], 0)
            self.assertGreater(track["skippedUntil"], 0)
            self.assertEqual(track["playCount"], 0)
            with self.assertRaises(app.HTTPException):
                app.record_listening(tid, dict(source="mix", seconds=1, fraction=2, skipped=False))
        finally:
            with app.db() as c:
                c.execute("DELETE FROM tracks WHERE id=?", (tid,))


class PlaybackData(unittest.TestCase):
    """Use an independent database, including for backup restore and destructive scan tests."""
    def setUp(self):
        from pathlib import Path
        from unittest.mock import patch
        folder = tempfile.TemporaryDirectory(dir=TMP)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.music = self.root / 'music'
        self.music.mkdir()
        for patcher in (patch.multiple(app, DATA_DIR=self.root, DB_PATH=self.root/'lib.db'),
                        patch.object(app.roots, 'roots', return_value=[self.music])):
            patcher.start()
            self.addCleanup(patcher.stop)
        app.init_db()
        app.migrate_db()

    def test_one_play_and_feedback_across_outputs_and_page_exit(self):
        with app.db() as c:
            c.execute("INSERT INTO tracks(id,path,size) VALUES(1,'one',1)")
        for _ in range(2):
            app.play(1, 'unique')
        first = dict(source='mix', skipped=False, seconds=12, fraction=.12, playId='unique', reason='exit')
        app.record_listening(1, first)
        app.record_listening(1, dict(first, seconds=96, elapsed=105, fraction=.96, pauses=2,
                                     seeks=1, background=81, repeatKind='auto', reason='crossfade'))
        app.record_listening(1, first)
        self.assertEqual(q("SELECT play_count FROM tracks"), [(1,)])
        self.assertEqual(q("SELECT play_id FROM history"), [('unique',)])
        self.assertEqual(q("SELECT seconds,pauses,seeks,background,reason FROM listening"),
                         [(96, 2, 1, 81, 'crossfade')])
        for changes in [dict(background=30), dict(pauses=-1), dict(playId=[]), dict(repeatKind='bad')]:
            with self.assertRaises(app.HTTPException):
                app.record_listening(1, dict(first, **changes))

    def test_restore_pre_analysis_backup_and_restart_job(self):
        import sqlite3
        old = self.root/'old.db'
        with app.db() as c:
            c.execute("INSERT INTO tracks(id,path,size) VALUES(1,'one',1)")
            c.execute("DROP TABLE audio_analysis")
            c.execute("DROP TABLE listening")
            c.execute("DROP INDEX history_play_id")
            c.execute("ALTER TABLE history DROP COLUMN play_id")
            c.execute("INSERT INTO history(track_id,played_at) VALUES(1,1)")
        with app.db() as src, sqlite3.connect(old) as dst:
            src.backup(dst)
        app._restore_from(old)
        self.assertTrue((self.root/'pre-restore.db').exists())
        self.assertEqual(q("SELECT play_id FROM history"), [(None,)])
        self.assertEqual(q("SELECT status FROM audio_analysis"), [('pending',)])
        with app.db() as c:
            c.execute("UPDATE audio_analysis SET status='running',token='stale'")
        app.migrate_db()
        self.assertEqual(q("SELECT status,token FROM audio_analysis"), [('pending', None)])

    def test_failure_isolated_version_change_and_unavailable_analyzer(self):
        from unittest.mock import patch
        import audio_analysis as audio
        def read(path):
            if path == 'broken':
                raise ValueError("bad file")
            return [42]
        with app.db() as c:
            c.execute("INSERT INTO tracks(id,path,size) VALUES(1,'broken',1),(2,'good',1)")
        with patch.dict(audio.ANALYZERS, {}, clear=True):
            self.assertFalse(audio.process_one(app.db))
            self.assertEqual(len(app.get_tracks()), 2)
            audio.ANALYZERS.update(a=('1', read), b=('1', read))
            app.migrate_db()
            self.assertTrue(audio.process_one(app.db))
            self.assertEqual(len(app.get_tracks()), 2)
            for _ in range(3):
                self.assertTrue(audio.process_one(app.db))
            self.assertFalse(audio.process_one(app.db))
            self.assertEqual(q("SELECT track_id,status,result FROM audio_analysis WHERE analyzer='a' ORDER BY track_id"),
                             [(1, 'error', None), (2, 'ready', '[42]')])
            audio.ANALYZERS['a'] = ('2', read)
            app.migrate_db()
            self.assertEqual(q("SELECT analyzer,version,status,result FROM audio_analysis WHERE track_id=2 ORDER BY analyzer"),
                             [('a', '2', 'pending', None), ('b', '1', 'ready', '[42]')])

    def test_stale_job_cannot_overwrite_a_new_version(self):
        import audio_analysis as audio
        from unittest.mock import patch

        def upgrade(path):
            audio.ANALYZERS["test"] = ("2", lambda path: "fresh")
            app.migrate_db()
            return "stale"

        with app.db() as c:
            c.execute("INSERT INTO tracks(id,path,size) VALUES(1,'input',1)")
        with patch.dict(audio.ANALYZERS, {"test": ("1", upgrade)}, clear=True):
            app.migrate_db()
            audio.process_one(app.db)
            self.assertEqual(q("SELECT version,status,result FROM audio_analysis"), [('2', 'pending', None)])
            audio.process_one(app.db)
            self.assertEqual(q("SELECT result FROM audio_analysis"), [('"fresh"',)])

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_real_format_job_move_change_and_copy_merge(self):
        import audio_analysis as audio
        song = self.music/'a.m4a'
        make_song(str(song), 5)
        scan()
        self.assertTrue(audio.process_one(app.db))
        ready = q("SELECT status,result FROM audio_analysis")
        self.assertEqual(ready[0][0], 'ready')
        self.assertIn('sample_rate', ready[0][1])
        song = song.rename(self.music/'renamed.m4a')
        scan()
        self.assertEqual(q("SELECT status,result FROM audio_analysis"), ready)
        copy = self.music/'copy.m4a'
        shutil.copy(song, copy)
        scan()
        song.unlink()
        scan()
        self.assertEqual(q("SELECT status,result FROM audio_analysis"), ready)
        make_song(str(copy), 6)
        scan()
        self.assertEqual(q("SELECT status,result FROM audio_analysis"), [('pending', None)])


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
