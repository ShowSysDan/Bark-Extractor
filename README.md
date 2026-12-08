# Bark Extractor 🐾

**Version 1.3.1**

A yt-dlp powered MP3 downloader with a dark web UI. Download audio from YouTube and other supported sites, manage your library, and share access across multiple users — all from a browser on port **5100**.

## Features

- Paste any YouTube (or yt-dlp-supported) URL and extract MP3 in one click
- Concurrent downloads — multiple users can queue jobs simultaneously
- Live progress streaming via SSE (speed, ETA, current file)
- Stop button cancels a running or pending download and cleans up partial files
- Persistent MP3 library shared across all users — newest files listed first
- Checkbox selection for bulk download (as one ZIP), bulk convert, or bulk delete
- **Trim / fade editor** with a waveform view — drag to select, preview with
  fades, save as a new file (the original is kept)
- **Convert** any file to MP3, M4A, Opus, OGG, FLAC, WAV or AIFF
- **Peak-normalize** a copy to -5 dB, with progress shown live
- **Rename** files in place
- Waveform seek bar in the built-in player
- **System panel** (Settings → System): tool versions, "Update yt-dlp now",
  disk usage, and recent errors
- **Family sign-in** (optional): the same username and password as 321Theater
  and the other apps, with admin and read-only levels
- Runs as a systemd service — starts on boot, restarts on failure
- **Self-maintaining yt-dlp** — downloaded automatically when missing and
  self-updated overnight every few days, so YouTube extraction doesn't rot
- **Bundled JavaScript runtime** — Deno is installed automatically into the
  project's `bin/` folder (yt-dlp needs it to solve YouTube's player
  challenges; without it YouTube downloads fail with HTTP 403)
- Dark, dog-themed UI

## Prerequisites

| Tool | Install |
|------|---------|
| Python 3.9+ | [python.org](https://www.python.org/downloads/) |
| FFmpeg | `sudo apt install ffmpeg` / `brew install ffmpeg` |
| curl | usually pre-installed |

FFmpeg must be on your `PATH` (or set `FFMPEG_PATH` in `.env`).

`yt-dlp` and `Deno` are **not** prerequisites — the app manages both itself
(see [External tools & auto-update](#external-tools--auto-update)). If a
system-wide `deno` is already on `PATH` it is used instead of the local copy.

## Quick Start

```bash
git clone https://github.com/ShowSysDan/Bark-Extractor.git
cd Bark-Extractor
bash setup.sh
```

`setup.sh` will:
1. Install FFmpeg (Debian/Ubuntu/macOS/Fedora/Arch)
2. Create a Python virtual environment in `.venv/`
3. Install Python dependencies
4. Download `yt-dlp` and the Deno JavaScript runtime (into the project folder)
5. Create `downloads/` and `sessions/` directories
6. Copy `.env.example` → `.env` (only if `.env` doesn't already exist —
   existing settings are never overwritten)
7. Install, enable, and start a **systemd service** (`bark-extractor`)

After setup completes, open **http://localhost:5100** in your browser.

## Updating the App

```bash
cd Bark-Extractor
git pull
sudo systemctl restart bark-extractor
```

That's it — `git pull` and a restart is the whole update; you don't need to
re-run `setup.sh`. Every startup re-checks all dependencies: directories are
created, FFmpeg presence is verified, and `yt-dlp`/`Deno` are downloaded if
missing. Your `.env` (including syslog settings saved from the web UI) is
gitignored; an update only ever **appends** settings it is missing (with a
comment explaining each), never changes existing lines.

> **Upgrading to v1.3.0 (family sign-in):** after the restart, `.env` gains
> `AUTH_DB_SCHEMA=shared` and an empty `DATABASE_URL=`, and the log says the
> family sign-in is OFF. Nothing else changes until you fill in
> `DATABASE_URL` and restart again — see [Sign-in](#sign-in). When it is
> configured and the PostgreSQL driver (`psycopg2-binary`) is not yet in
> `.venv`, the app installs `requirements.txt` into its own venv on start;
> if that fails it logs the fix and answers 503 to everything rather than
> running without a login. Bark has no database tables of its own, so there
> are no migrations to run.
>
> If `.env` is owned by root (older installs: `setup.sh` runs under `sudo`),
> 1.3.1 and later rewrite it as the service user so the keys still get added.
> If even that is impossible, the journal shows
> `could not add sign-in settings … Fix: sudo chown <user> .env`.

> **One-time note for upgrading to v1.1.0:** `yt-dlp` used to be tracked in
> git and is now managed by the app instead. If you previously ran
> `./yt-dlp -U` on your server, the tracked file was modified and `git pull`
> will refuse the merge. Fix with:
> ```bash
> git checkout -- yt-dlp yt-dlp.exe 2>/dev/null; git pull
> sudo systemctl restart bark-extractor   # re-downloads the latest yt-dlp
> ```

## External Tools & Auto-Update

YouTube changes constantly, and two things broke the old setup: the `yt-dlp`
binary pinned in git went stale, and modern yt-dlp needs a JavaScript runtime
to run YouTube's player code (without one, only unsigned legacy formats are
offered and YouTube rejects them with HTTP 403).

The app now manages both tools itself:

- **On every startup** — if `yt-dlp` (at `YTDLP_PATH`) or Deno is missing,
  the latest release is downloaded automatically. Deno lives in the project's
  `bin/` folder (nothing is installed system-wide) and is put on the app's
  `PATH` so yt-dlp finds it.
- **Overnight auto-update** — a background scheduler self-updates `yt-dlp`
  every `YTDLP_UPDATE_INTERVAL_DAYS` days (default 3) during the
  `YTDLP_UPDATE_HOUR` local-time window (default 3 a.m.). If the box was off
  during the window, the update runs shortly after the next startup instead.
- **Release channel** — defaults to `nightly`, which is where YouTube fixes
  land first (and what the yt-dlp project recommends). Switch to `stable`
  with `YTDLP_UPDATE_CHANNEL=stable` in `.env`.
- Updates are safe while downloads are running (the binary is replaced
  atomically; in-flight downloads keep their already-running copy), and a
  failed self-update falls back to a fresh download of the latest release.

Check what's live at any time: `curl http://localhost:5100/api/version`
returns the app, yt-dlp, and Deno versions, and the web UI footer shows the
app version.

## Service Management

```bash
# Check status
sudo systemctl status bark-extractor

# View live logs
sudo journalctl -u bark-extractor -f

# Restart after config change
sudo systemctl restart bark-extractor

# Stop the service
sudo systemctl stop bark-extractor

# Disable auto-start on boot
sudo systemctl disable bark-extractor
```

### Manual Start (without systemd)

```bash
source .venv/bin/activate
./BarkExtractor
```

## Sign-in

Bark has two modes.

**Family sign-in** (on when both `AUTH_DB_SCHEMA` and `DATABASE_URL` are set):
a real username/password login against the family's PostgreSQL database —
the same account as 321Theater and the other apps.

- Users are read (never written) from `"<AUTH_DB_SCHEMA>".users`; 321Theater
  manages them. Sessions are rows of `"<AUTH_DB_SCHEMA>".app_sessions`, and the
  `session` cookie holds only a random id (HttpOnly, SameSite=Lax, 12 hours,
  slid forward as you use the app). Signing in to any family app on the same
  host signs you in here, and **Sign out** signs you out of all of them.
- Bark never creates or alters anything in that schema. Its database role
  needs `USAGE` on the schema, `SELECT` on `users` and
  `SELECT, INSERT, UPDATE, DELETE` on `app_sessions`; when something is
  missing, sign-in answers 503 and the log prints the exact `GRANT`.
- If the database can't be reached, every page and API answers 503 —
  nobody gets in without a login.
- Who may do what (re-checked against the database every 5 minutes, whichever
  app the session was made in):

  | Level | Who | Can |
  |-------|-----|-----|
  | Sign in | `is_app_user`, `is_app_admin` or role `admin` (and no pending password change) | browse, play and download files from the library, see the queue |
  | Operate | signed in and not `is_readonly` | start downloads, stop jobs, normalize / trim / convert / rename / delete files |
  | Admin | `is_app_admin` or role `admin` | the Settings gear: syslog settings and test, System panel, "Update yt-dlp now" |

  A user without access sees "Your account does not have access to Bark
  Extractor" and stays signed in to the other apps.
- `/login` is rate-limited to 15 attempts per minute per IP. Every
  state-changing request must come from Bark's own page (its `Origin` /
  `Referer` must name this host), so other sites — including sister apps on
  another port — can't act for you.
- Set `SESSION_COOKIE_SECURE=1` when the site is served over HTTPS, and
  `SESSION_COOKIE_DOMAIN` only to share the sign-in across subdomains.

**Enter gate** (when the family sign-in is off): the previous passwordless
gate — click **Enter** to start a session (`AUTH_ENABLED=true`, the default),
or no gate at all with `AUTH_ENABLED=false`. It stops the APIs being hit
directly but is not a password; use it only on a trusted network.

### Syslog events

With syslog on (Settings → Syslog), every event is one UDP line tagged
`bark-extractor:`. Sending happens on a background thread, so a slow or
unreachable syslog server never holds up a request (lines are dropped if it
falls far behind). Passwords are never logged.

| Event | Fields | When |
|-------|--------|------|
| `service_started` | | the app started |
| `download_started` / `_completed` / `_failed` / `_cancelled` / `_stop_requested` | `id`, `url`, ... | download jobs (also `normalize_`, `trim_`, `convert_`) |
| `file_downloaded`, `file_renamed`, `file_deleted`, `files_zipped` | `file`, ... | library actions |
| `settings_saved`, `syslog_test` | | Settings |
| `session_started` | | Enter gate: someone clicked Enter |
| `login` | `user`, `ip` | family sign-in succeeded |
| `login_failed` | `user`, `ip` | wrong username or password |
| `login_refused` | `user`, `ip`, `reason` (`no_access` / `must_change_password`) | right password, but no access to Bark |
| `login_rate_limited` | `user`, `ip` | more than 15 attempts a minute from one IP |
| `logout` | `user`, `ip` | Sign out (signs out of every family app) |
| `access_denied` | `reason` (`admin_only` / `read_only` / `no_access` / `must_change_password`), `user`, `ip`, `method`, `path` | a signed-in user was refused |
| `request_refused` | `reason` (`cross_origin` / `cross_origin_login`), `user`, `ip`, `method`, `path`, `origin` | a state-changing request or sign-in from another site |
| `signin_unavailable` | `reason` (`database_unreachable` / `shared_tables` / `driver_missing` / `invalid_schema_name`) | sign-in can't work (at most once a minute per reason) |
| `env_keys_added` | `keys` | settings appended to `.env` at startup |
| `env_keys_failed` | `keys`, `error` | `.env` could not be updated (see the journal for the `chown` fix) |
| `deps_install` | `result` (`ok` / `failed`), `package` | the start-up install of the PostgreSQL driver |

## Configuration

All settings live in `.env` (created from `.env.example` by `setup.sh`):

| Variable | Default | Description |
|----------|---------|-------------|
| `PORT` | `5100` | HTTP port to listen on |
| `DOWNLOADS_DIR` | `./downloads` | Where MP3s are saved |
| `SESSIONS_DIR` | `./sessions` | Flask session storage (unused with the family sign-in) |
| `FFMPEG_PATH` | `ffmpeg` | Path to ffmpeg binary |
| `YTDLP_PATH` | `./yt-dlp` | Path to yt-dlp binary (auto-downloaded when missing) |
| `YTDLP_AUTO_UPDATE` | `true` | Self-update yt-dlp overnight |
| `YTDLP_UPDATE_INTERVAL_DAYS` | `3` | Days between yt-dlp updates |
| `YTDLP_UPDATE_HOUR` | `3` | Local hour (0–23) of the update window |
| `YTDLP_UPDATE_CHANNEL` | `nightly` | yt-dlp channel: `nightly`, `stable`, `master` |
| `SECRET_KEY` | random | Flask session secret |
| `AUTH_DB_SCHEMA` | `shared` (appended) | Schema with the family's `users` / `app_sessions` tables |
| `DATABASE_URL` | empty | `postgresql://user:password@host:5432/db`; the family sign-in is on once this and `AUTH_DB_SCHEMA` are set |
| `SESSION_COOKIE_SECURE` | off | `1` when served over HTTPS |
| `SESSION_COOKIE_DOMAIN` | unset | Cookie domain, only to share sign-in across subdomains |
| `AUTH_ENABLED` | `true` | Enter gate, used only while the family sign-in is off |
| `FLASK_DEBUG` | `false` | Enable Flask debug mode |

New variables are optional — an existing `.env` without them keeps working
with the defaults above. On startup the app appends any missing auto-update
and sign-in keys to `.env` with their default values so they're easy to find and edit on
the server; existing keys, values, and comments are never modified. Syslog
settings saved from the web UI are stored in `.env` and are preserved across
updates.

## Project Structure

```
Bark-Extractor/
├── BarkExtractor            # Main executable (Flask app, routes, SSE logic)
├── bark_extractor/
│   ├── downloader.py        # Job manager: yt-dlp downloads + ffmpeg processing jobs
│   ├── file_manager.py      # MP3 listing, serving, deletion
│   ├── audio_ops.py         # ffmpeg normalize / trim / convert / waveform helpers
│   ├── family_auth.py       # Family sign-in: shared users/sessions in PostgreSQL
│   ├── syslog_sender.py     # Optional UDP syslog integration (non-blocking)
│   └── tool_manager.py      # yt-dlp/Deno download, startup checks, auto-update
├── templates/
│   ├── index.html           # Single-page UI
│   ├── login.html           # Sign-in (family) or Enter (gate) page
│   └── auth_message.html    # "No access" / "unavailable" page
├── static/
│   ├── css/style.css        # Dark theme
│   └── js/app.js            # Frontend logic (SSE, file table, forms)
├── bark-extractor.service   # systemd unit file (template)
├── bin/                     # Deno runtime (auto-downloaded, gitignored)
├── yt-dlp                   # yt-dlp binary (auto-downloaded, gitignored)
├── setup.sh                 # One-shot install script
├── requirements.txt         # Python dependencies
└── .env.example             # Environment variable template
```

## Usage

1. Paste a YouTube URL into the **YouTube URL** field
2. Choose audio quality (0 = best, 9 = lowest)
3. Optionally enable **Download entire playlist** and folder organisation
4. Click **Extract MP3** — the download card appears with live progress
5. Click **Stop** at any time to cancel and clean up partial files
6. Completed files appear in the **Downloaded MP3s** table
7. Click the download icon to save a file to your computer, or select multiple files and use **Download Selected**
8. The **⋯** menu on each file offers:
   - **Download normalized (-5dB peak)** — progress shows under **Active Jobs**
     and the file downloads when ready; the copy is kept as `<name>_normalized.<ext>`
     (normalized copies can't be normalized again)
   - **Trim / fade…** — waveform editor; drag across it to select, drag the
     edges to adjust, click to set the playhead, preview with fades, then save
     as a new file (default `<name>_trimmed.<ext>`)
   - **Rename…**
   - **Convert to** MP3 / M4A / Opus / OGG / FLAC / WAV (16-bit) / AIFF (16-bit)
9. Select several files and use **Download Selected** to get them as one ZIP
   (folders preserved), or its dropdown to normalize or convert them all
10. **Settings → System** shows tool versions, disk space and recent errors, and
    can trigger a yt-dlp update immediately

## Changelog

### 1.3.1 (2026-12-08)
- **Fixed:** the sign-in settings (`AUTH_DB_SCHEMA`, `DATABASE_URL`, …) were
  not added to `.env` on installs where `setup.sh` (run with `sudo`) had
  created `.env` as root: the service runs as the install user and could not
  append to it. The app now writes the file anew in its own folder (same
  permissions, now owned by the service user) when it can't append, and
  logs the exact `chown` fix plus an `env_keys_failed` syslog event when it
  can't do either. `setup.sh` now makes `.env` the service user's (mode 600).
- A key only counts as present when it starts its own line (a mention inside
  another comment no longer hides it).

### 1.3.0 (2026-12-08)
- **Family sign-in**: with `DATABASE_URL` + `AUTH_DB_SCHEMA` set, Bark uses
  the shared username/password login of 321Theater and the other apps
  (users read from the shared schema, sessions in its `app_sessions` table,
  one `session` cookie for every app). It replaces the Enter gate and
  Flask-Session while on; with `DATABASE_URL` empty nothing changes
- Admin-only Settings gear (syslog, System panel, yt-dlp update); read-only
  users can browse and download files but not start jobs or change files
- State-changing requests must come from Bark's own page (Origin/Referer check)
  while the family sign-in is on
- Signed-in name and **Sign out** in the header
- Updates stay `git pull` + restart: missing sign-in keys are appended to
  `.env`, and the PostgreSQL driver is installed into the venv on start when
  needed (fails closed if it can't be)
- Syslog: sign-in events (login, failures, refusals, logout, rate limits,
  unavailable, `.env` keys added, driver install); syslog sending moved to a
  background thread so it never blocks a request

### 1.2.0
- **Trim / fade editor** with waveform: select a region by dragging, adjust
  the edges, preview it (fades included), and save it as a new file
- **Convert** files to MP3, M4A, Opus, OGG, FLAC, WAV or AIFF (new files; the
  original is kept). Lossy targets use high-quality presets (MP3 V0, AAC
  256k, Opus 160k, Vorbis q6); WAV/AIFF are 16-bit
- **Rename** files from the library (normalized copies keep their marker)
- **Download Selected** now delivers several files as a single ZIP, streamed
  without a temp file and keeping playlist folders; bulk convert added
- **Waveform seek bar** in the player
- **System panel** in Settings: app / yt-dlp / Deno / FFmpeg versions,
  auto-update schedule, "Update yt-dlp now", disk usage, recent errors
- Added OGG and WAV to the download format list. Fixed OGG downloads, which
  yt-dlp rejected (it calls the format "vorbis")
- Trim / convert / normalize share a job queue (2 at a time) with live
  progress, cancel, and logs in Active Jobs

### 1.1.1
- **Normalization now runs as a background job with a progress bar** in the
  Active Jobs panel (two passes: measure peak, apply gain); the file downloads
  automatically when it's ready, and a reload re-attaches to running jobs
- Normalized copies (`*_normalized.*`) are tagged **NORM** in the library and
  can no longer be normalized again (UI hides the option; the API refuses it)
- Fixed normalization not doing what it says: the old single-pass `loudnorm`
  targeted -24 LUFS with dynamic compression (peaks ended far below -5 dB) and
  resampled FLAC/WAV to 192 kHz. It is now a true peak normalize to -5 dB at
  the source sample rate and bitrate
- Normalized output is written to a temp file and renamed into place, so a
  failed/timed-out run can no longer leave a truncated file that was later
  served as the "cached" copy; concurrent requests for the same file share
  one job, and at most two normalizations run at once
- Cancelling a download no longer deletes other users' in-progress partial
  files (cleanup is limited to the cancelled job's own files)
- Jobs that finish (or fail) before the browser's progress stream connects
  no longer leave a card stuck on "pending"
- File list: 30-second auto-refresh no longer flickers or clears checkbox
  selections; "Select All" only selects rows visible under the search filter
  (and filtering deselects hidden rows) so bulk delete can't hit hidden files;
  bulk delete asks for confirmation once instead of once per file
- The Extract button keeps the selected format's label after submitting

### 1.1.0 (2026-09-08)
- **Fixed YouTube downloads failing with HTTP 403** — two causes: the yt-dlp
  binary tracked in git had gone stale, and no JavaScript runtime was
  available for yt-dlp to solve YouTube's player challenges
- yt-dlp and Deno are no longer tracked in git; both are downloaded
  automatically on startup when missing (`setup.sh` also primes them)
- Removed the bundled Windows binary (`yt-dlp.exe`) and Windows-specific
  code — the app targets Linux (and macOS for development)
- yt-dlp now self-updates overnight (default: every 3 days around 3 a.m.,
  nightly channel) — configurable via `YTDLP_AUTO_UPDATE`,
  `YTDLP_UPDATE_INTERVAL_DAYS`, `YTDLP_UPDATE_HOUR`, `YTDLP_UPDATE_CHANNEL`
- Startup now verifies all dependencies (directories, FFmpeg, yt-dlp, Deno),
  so `git pull` + service restart is a complete update
- Memory-leak fixes: finished download jobs are now purged from memory an
  hour after completion (previously they accumulated forever), finished jobs
  release their subprocess handles immediately, and abandoned SSE stream
  registrations are cleaned up
- Added `/api/version` endpoint and version display in the UI footer
- Missing auto-update settings are appended to `.env` on startup (defaults
  only; existing entries are never touched)

### 1.0.0
- Initial release: MP3 extraction with live progress, shared library,
  playlist support, audio normalization, syslog logging, systemd service
