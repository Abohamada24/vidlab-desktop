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

## Licences

The app's own code is MIT (see `LICENSE`). It links against libVLC 3 (LGPL-2.1-or-later), Qt 6 /
PySide6 (LGPL-3.0) and python-vlc (LGPL-2.1); those components are distributed unmodified, dynamically
linked, and their licences are in `NOTICE`.

## Licence

- The VidLab Desktop application code in this repository: MIT.
- Bundled runtime components, distributed unmodified and loaded dynamically:
  - libVLC 3.0.21 (VideoLAN, LGPL-2.1-or-later) - https://code.videolan.org/videolan/vlc
  - Qt 6 / PySide6 (The Qt Company, LGPL-3.0) - https://download.qt.io/official_releases/QtForPython/
  - python-vlc (LGPL-2.1-or-later)
  - Python (PSF License 2.0)
