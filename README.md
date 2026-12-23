# mus
local self-hosted music streaming

## Install

```bash
git clone https://github.com/equa-tory/mus && cd mus
./install.sh --music /path/to/music        # add --port 8881 to change the port; -y to skip prompts
```

The script installs `python3`/`venv`/`ffmpeg` if missing (apt, dnf or pacman), builds a virtualenv,
installs the Python deps, writes `/etc/systemd/system/mus.service` (from `mus.service`), enables it on boot,
and starts the first library scan. Re-run it any time to update. `./install.sh --help` lists the options
(`--no-service`, `--dry-run`).

`ffmpeg` is required for playing Apple Lossless (ALAC) files, which are transcoded live.

## Password (optional)

Put one line in `.env` next to `app.py` (see `.env.example`) and restart (`sudo systemctl restart mus`):

```
PASSWORD=your-password
```

No username. With no `PASSWORD` line (or an empty one) there is no login and everyone can do everything.

To make the login mandatory — a login page before anything else, no guest browsing or listening — add `REQUIRE_LOGIN=true` next to it. Without that line (or with `false`) visitors can still listen as guests.

For a third mode, add `LISTEN_ONLY=true` (also needs `PASSWORD`): visitors without the password can *only* listen along with what you play — no picking songs, skipping, seeking or playing locally, and no Stop button. It is a UI restriction; the audio endpoints stay readable.
With one set, anyone can open the site and play any song, but only people who enter the password
(🔒 Log in, top right) can change anything — likes, playlists, scan, output/remote control. Visitors who
haven't logged in get a small corner panel that starts out **listening along** with whatever you're
playing (same track, same position, follows pause/skip/seek); **Stop** lets them play their own music
locally, which is never saved to the server.

## Pull music from another computer

⚙ Settings → **Pull from another computer** copies songs that aren't in the library yet from a folder on another machine (default: the Apple Music folder on the Mac, `equa@192.168.1.73:/Users/equa/Music/Music/Media.localized/Music/`) and rescans. Change the source to any `user@ip:/full/path`. It uses `rsync` over `ssh`, so the server's user needs key-based ssh access to that machine (`ssh-copy-id user@ip`); nothing is ever deleted or overwritten.

## Moving songs around

Move or rename song files freely (between folders, or inside one), then press **Scan** (or let a folder change / pull do it). The scan recognises a moved song by its size and tags, keeps its library entry, and so keeps likes, playlist membership and order, play counts and history. A song whose file isn't in any music folder at that moment stays in its playlists as *missing* (shown as "N missing" on the playlist) and comes back when the file reappears. Songs you never liked, queued in a playlist or played are simply forgotten when their file goes. A snapshot of the database from before every such scan is kept in `data/pre-scan.db`. **Recently added** uses the file's own modified / created date (the earliest of them, and never later than a date the library already knows), so songs copied with new timestamps don't jump to the top.

## Music folders

⚙ Settings → **Music folders** lists the folders the library reads from (by default the one you installed with). Add as many as you like with their full path, mark one as **main** (new songs pulled from another computer are saved there) or remove one. Removing only stops reading it - no files are deleted - but its songs leave the library, along with likes and playlist entries for them. A folder that isn't there (e.g. an unmounted drive) stops the scan with an error instead of silently emptying the library.

## Backups

The database (library index, likes, playlists, history) is backed up automatically: by default every 48 h into `/mnt/backup/mus` (change the folder in ⚙ Settings → Backups) (change the folder in ⚙ Settings → Backups), keeping the newest 1. Override in `.env` (see `.env.example`): `BACKUP_DIR` (empty = off), `BACKUP_EVERY_HOURS` (`0` = manual only), `BACKUP_KEEP`. The ⚙ button in the header lists the backups and lets you download or restore one, restore from an uploaded file, or back up right now. Cover art isn't included — a scan rebuilds it. Make sure the service user can write to the backup folder (`install.sh` creates the default one).

## Authors

The **Authors** tab groups tracks by artist. If one artist field holds several names (e.g. `name1 / name2`), set the separator under ⚙ Settings → Authors (default `/`, a few characters are fine) and each name becomes its own author. Tap ★ to follow an author — followed authors are listed first. Inside an author, Shuffle play plays a random mix of their tracks (on phones it's the floating button at the bottom).

## Download music from YouTube

⚙ Settings → **Download music → Download from YouTube…** (owner only). Save a playlist or individual video link, press **Fetch list**, and every song gets a status: *new*, *in folder* / *downloaded* (already saved), *in library* (mus already has it), *skipped* or *unavailable*. Tick the songs you want and press **Download**; or tick many and press **Skip selected** to hide them for good (shift-click selects a range, "Select all new", and a from–to position range help with long playlists; **Un-skip** brings them back).

The comparison with your library is by name and deliberately forgiving: a library title that appears inside the YouTube title counts as *in library* when one of that track's artists also appears in the title or channel, and as *maybe in library* (its own filter, with the matched track shown as `≈ Artist - Title`) when only the title lines up. Your own **Skip** marks beat the "maybe" guess.

Songs are saved as `.m4a` with the cover embedded and **artist / album / title** tags filled in — from YouTube Music's own data when it has it (several artists joined with ` / `), otherwise from an `Artist - Title` video name or the channel name. They go flat into the download folder (default `/mnt/videos/Loop`; change it in ⚙ Settings → Download music, or set `DOWNLOAD_DIR` in `.env` for the default), **not** into the music folder; move them over yourself and run Scan.

YouTube needs your login cookies to allow downloads: the dialog accepts JSON exports from phone cookie extensions (such as Cookie-Editor), Netscape cookies.txt, or a Cookie: header. On your phone, export the youtube.com cookies as JSON, paste the whole export into the box, and press **Save cookies**. The dialog includes phone instructions and a **Paste from clipboard** button where supported; use a private tab/window when exporting so YouTube doesn't rotate the saved copy. They're stored on the server only, and mus tells you when they've expired or stopped working. `./install.sh` also installs Deno (needed by yt-dlp to solve YouTube's challenge) into `./.deno`; update yt-dlp itself from the dialog when downloads start failing. Tests: `venv/bin/python -m unittest test_ytdl`.

If downloads work in a terminal but fail with HTTP 503 or timeouts in the service,
check its network route: systemd does not inherit your shell's proxy variables.
Use **Download proxy** in the download dialog: choose HTTP or SOCKS5 and enter a server address such as `127.0.0.1:1081` (HTTP) or `127.0.0.1:1080` (SOCKS5). Save an empty address for a direct connection. The saved setting in `data/ytdl/proxy.txt` takes precedence over `MUS_DOWNLOAD_PROXY` and applies to fetching, cookie checks, downloads and updates.


Keyboard playback controls work when buttons or sliders have focus: **Space** pauses/resumes, **Left/Right** seeks 10 seconds, **Ctrl+Left/Right** changes tracks, and **Up/Down** changes volume by 5 percentage points. Text fields keep normal typing behavior.
