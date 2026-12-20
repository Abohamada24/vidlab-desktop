# VidLab Desktop (Windows)

A native Windows video player built on **libVLC 3** - the same playback engine VLC uses - wrapped in a
Qt window. It plays what VLC plays and, above all, it gets **Arabic subtitles right**: joined letters,
right-to-left order, correct punctuation.

No browser, no Electron, no web page: a real window, a real engine.

## Download

1. Open the [Releases](../../releases) page and download `VidLab-Windows-x64.zip`.
2. Unzip it anywhere (for example `C:\VidLab`). Keep the folder together - the player and its engine
   live inside it.
3. Run `VidLab.exe`. Nothing to install, no admin rights.

Windows 10/11 x64.

## Subtitles (the reason this exists)

- **Automatic**: open a video and any subtitle file sitting next to it loads by itself -
  `Movie.mkv` + `Movie.srt`, `Movie.ar.srt`, `Movie.eng.forced.srt`, or files inside a `Subs/` folder.
  Arabic is preferred over other languages when several are available.
- **Embedded tracks**: subtitle tracks inside MKV files are listed, and an Arabic one is selected
  automatically if the file has one.
- **Any file, any time**: Subtitle > Load subtitle file (Ctrl+L).
- **Timing off?** Subtitle > delay (G and H keys shift by 50 ms, Ctrl+0 resets). The choice is
  remembered per file.
- **Style**: Subtitle > Subtitle style (Ctrl+T) - size, colour, outline, background box, distance from
  the bottom, font and bold.
- **Track list**: the `CC` button in the bottom bar.

## Playback

- Toolbar: open file / open folder, playlist, subtitle style.
- Bottom bar: play, stop, previous/next file, seek, time, volume, `CC`, audio tracks, fullscreen.
- Space play/pause, F fullscreen, Esc leave fullscreen, arrows seek, Up/Down volume, M mute,
  N/P next/previous file, V next subtitle track, B next audio track, S screenshot.
- Audio tracks and audio delay, playback speed 0.5x-2x, always on top, drag and drop files or folders.
- A folder becomes a playlist; the next episode starts on its own.

## How it is built

- `vidlab_desktop.py` - the whole player (PySide6 + python-vlc).
- `vidlab.spec` - PyInstaller recipe; the VLC runtime is bundled inside the app folder.
- `.github/workflows/build-windows.yml` - builds the Windows zip on GitHub Actions and attaches it to
  the release.

Build locally on Windows:

```powershell
pip install -r requirements.txt
# put the VLC 3.0.21 win64 runtime in .\vlc (it must contain libvlc.dll and plugins\)
pyinstaller --noconfirm vidlab.spec
```

## Status of the sync feature in this build

Sync is **lookup and preview only**. A single switch, `LIVE_SYNC = False` in
`sync_providers.py`, forces every provider client into dry run, so this build cannot write
to a Simkl, AniList or AniDB account. Dry run still performs the real match lookup and shows
the exact request it would send.

- Every watched update requires explicit confirmation in the app: matched title, season and
  episode are shown, and ambiguous matches (several entries for one title), missing episode
  numbers and no-match results are refused rather than guessed.
- The update rules are non-destructive: existing progress is never lowered, and entries
  marked completed, dropped or paused are left alone. Simkl uses the explicit add-to-history
  call; no removal calls exist in the client.
- AniDB writes and AniDB password collection are disabled. AniDB's UDP AUTH command sends
  the account password in clear text with no TLS, so there is no supported way to
  authenticate without exposing it. Read-only matching only.

Credentials: OAuth tokens and passwords are stored in the OS credential store through
`keyring` (Windows Credential Manager / DPAPI). The app's settings file holds only
non-secret values - Simkl `client_id`, AniDB username and registered client name/version,
and the dry-run flag. No token or password is ever written to disk by the app.

Tests: `python test_sync.py` runs the sync suite against local mock AniList and Simkl
endpoints (18 checks covering matching, the confirmation gate, refusal to lower progress,
protection of completed/dropped/paused entries, and dry run issuing no writes). The Windows
build runs this suite plus a packaged-app self-test before publishing.

## Licences

The app's own code is MIT (see `LICENSE`). It links against libVLC 3 (LGPL-2.1-or-later), Qt 6 /
PySide6 (LGPL-3.0) and python-vlc (LGPL-2.1); those components are distributed unmodified, dynamically
linked, and their licences are in `NOTICE`.

## Watch sync (Simkl, AniList, AniDB)

Menu **Sync** -> *Watch sync settings*. Everything is off until you fill in your own
account details, and **dry run is on by default**: the app writes to the sync log what it
*would* send and sends nothing until you untick it.

What each service can actually do (checked against their own documentation):

| | Simkl | AniList | AniDB |
|---|---|---|---|
| Live progress while watching | yes - `/scrobble/start`, `/pause`, `/stop` with a 0-100 value | no scrobbling at all | no |
| Mark watched | yes - `/sync/history` (one episode, a season or the whole show) | yes - `SaveMediaListEntry` with `progress` and `status` | yes - `MYLISTADD ... generic=1&viewed=1` over the UDP API |
| Auth | OAuth 2.0 or the PIN/device flow (no client secret) | OAuth 2.0 implicit grant or auth-pin; token lasts about a year, no refresh, no scopes | account + a **registered** client name and version |
| Rate limits | 10 GET/s, 1 POST/s per client | 90 requests/min (30/min while the API is degraded) | ~1 UDP packet per 2 s, HTTP API one page per 2 s |
| Episode identity | Simkl IDs, IMDb/TMDB/TVDB/MAL/AniDB ids, anime uses AniDB-canonical numbering | AniList media id + episode number | anime id + episode number (or the file's ed2k hash) |

Setup:

- **Simkl**: create an app in your Simkl developer settings, paste the `client_id`, then use
  the PIN flow (the app shows the code, you approve it at simkl.com/pin).
- **AniList**: create an application in your AniList developer settings with the redirect
  `https://anilist.co/api/v2/oauth/pin`, authorise, and paste the token the page gives you.
- **AniDB**: needs a client name/version registered with AniDB (their client registration
  page) plus your account. Without that registration the UDP API refuses to authenticate,
  so AniDB stays read-only for matching until it is done.

Honest limits: AniList has no partial-progress reporting, so a file only lands on your list
once it passes the watched threshold; AniDB has no percentage either - an episode is viewed
or not; Simkl wants one call per user action (play, pause, stop) and no heartbeat.

## Licence

- The VidLab Desktop application code in this repository: MIT.
- Bundled runtime components, distributed unmodified and loaded dynamically:
  - libVLC 3.0.21 (VideoLAN, LGPL-2.1-or-later) - https://code.videolan.org/videolan/vlc
  - Qt 6 / PySide6 (The Qt Company, LGPL-3.0) - https://download.qt.io/official_releases/QtForPython/
  - python-vlc (LGPL-2.1-or-later)
  - Python (PSF License 2.0)
