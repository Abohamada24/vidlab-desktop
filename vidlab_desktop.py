#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VidLab Desktop - a native video player for Windows with Arabic-first subtitles.

The playback engine is libVLC 3 (the same engine VLC uses), embedded in a Qt
window, so every codec VLC plays, this plays - and subtitles are rendered by
libVLC's own text renderer (harfbuzz shaping + bidi), which is what makes Arabic
come out joined and right-to-left instead of broken and reversed.

Controls are in the toolbar and the menus; the video area stays clean.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import os
import re
import sys
import json
import tempfile
import urllib.parse
import threading
import queue as _queue

try:                                    # sync is optional; the player works without it
    import sync_providers as syncmod
except Exception:                       # noqa: BLE001
    syncmod = None
from pathlib import Path

from PySide6.QtCore import QSettings, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QDesktopServices,
    QFont,
    QIcon,
    QKeySequence,
    QPainter,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStyle,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

APP_NAME = "VidLab"
ORG_NAME = "Abohamada24"
APP_VERSION = "1.0.0"

VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".ts", ".m2ts", ".mts",
    ".wmv", ".flv", ".mpg", ".mpeg", ".ogv", ".3gp", ".divx", ".vob", ".rmvb",
    ".m2v", ".asf", ".f4v",
}
SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".smi", ".idx", ".ttml"}

ARABIC_TOKENS = {"ar", "ara", "arabic", "arabe", "عربي", "عربية", "arab"}
ENGLISH_TOKENS = {"en", "eng", "english"}

# ---------------------------------------------------------------- VLC loading


def _base_dir() -> Path:
    """Folder that holds the bundled vlc/ directory (frozen) or the source tree."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent


def _vlc_dir() -> Path | None:
    """Locate the libVLC runtime: bundled vlc/, env override, or the system one."""
    env = os.environ.get("VIDLAB_VLC_DIR")
    candidates = []
    if env:
        candidates.append(Path(env))
    base = _base_dir()
    candidates += [base / "vlc", base, base / "vlc" / "vlc-3.0.21"]
    for cand in candidates:
        if (cand / "plugins").is_dir():
            return cand
    return None


def load_libvlc():
    """Import python-vlc with the bundled libVLC, before anything else uses it."""
    vdir = _vlc_dir()
    if vdir is not None:
        os.environ["VLC_PLUGIN_PATH"] = str(vdir / "plugins")
        if os.name == "nt":
            try:
                os.add_dll_directory(str(vdir))
            except Exception:
                pass
            os.environ["PATH"] = str(vdir) + os.pathsep + os.environ.get("PATH", "")
            libname = "libvlc.dll"
        else:
            libname = "libvlc.so.5"
        lib = vdir / libname
        if lib.is_file():
            try:
                ctypes.CDLL(str(lib), mode=getattr(ctypes, "RTLD_GLOBAL", 0))
            except OSError:
                pass
            original = ctypes.util.find_library
            ctypes.util.find_library = lambda name: (
                str(lib) if name in ("vlc", "libvlc") else original(name)
            )
    import vlc  # noqa: WPS433  (import must happen after the environment is set)

    return vlc


vlc = load_libvlc()

# ---------------------------------------------------------------- helpers


def natural_key(path: Path):
    """Sort 'Episode 2' before 'Episode 10'."""
    return [
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"(\d+)", path.name)
    ]


def list_videos(folder: Path):
    try:
        files = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS]
    except OSError:
        return []
    return sorted(files, key=natural_key)


def decode(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def human_time(ms: int) -> str:
    if ms is None or ms < 0:
        ms = 0
    seconds = ms // 1000
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def subtitle_language(path: Path) -> str:
    """Guess the language tag of a sidecar subtitle from its filename."""
    tokens = re.split(r"[.\-_\s\[\]()]+", path.stem.lower())
    for token in tokens:
        if token in ARABIC_TOKENS:
            return "ar"
    for token in tokens:
        if token in ENGLISH_TOKENS:
            return "en"
    return ""


def find_sidecar_subtitles(video: Path):
    """Every subtitle that looks like it belongs to this video, best match first.

    Ranking: same name + Arabic tag, same name, name starts with the video name +
    Arabic tag, name starts with the video name. Files in a Subs/ or Subtitles/
    folder are included.
    """
    folders = [video.parent]
    for name in ("Subs", "subs", "Subtitles", "subtitles", "Sub", "sub"):
        candidate = video.parent / name
        if candidate.is_dir():
            folders.append(candidate)
    stem = video.stem.lower()
    found = []
    for folder in folders:
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file() or entry.suffix.lower() not in SUB_EXTS:
                continue
            name = entry.stem.lower()
            exact = name == stem
            prefix = name.startswith(stem)
            if not (exact or prefix):
                continue
            lang = subtitle_language(entry)
            if exact and lang == "ar":
                rank = 0
            elif exact:
                rank = 1
            elif lang == "ar":
                rank = 2
            else:
                rank = 3
            found.append((rank, len(entry.name), str(entry), lang))
    found.sort()
    return [(Path(path), lang) for _rank, _len, path, lang in found]


def utf8_subtitle_copy(path) -> str:
    """Return a path to a UTF-8 version of a subtitle file.

    VLC guesses UTF-8 and otherwise falls back to CP1252, which turns an Arabic
    subtitle saved in Windows-1256 into mojibake. Decode those here and hand VLC
    a UTF-8 copy instead.
    """
    source = Path(path)
    try:
        raw = source.read_bytes()
    except OSError:
        return str(source)
    for encoding in ("utf-8-sig", "utf-8"):
        try:
            raw.decode(encoding)
            return str(source)
        except UnicodeDecodeError:
            continue
    best = None
    for encoding in ("cp1256", "cp1252"):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        arabic = sum(1 for char in text if "\u0600" <= char <= "\u06ff")
        if arabic and (best is None or arabic > best[1]):
            best = (encoding, arabic, text)
    if best is None:
        return str(source)
    target = Path(tempfile.gettempdir()) / (source.stem + ".utf8" + source.suffix)
    try:
        target.write_text(best[2], encoding="utf-8")
    except OSError:
        return str(source)
    return str(target)


# VLC's --freetype-rel-fontsize is a denominator: 12 is VLC's own default,
# smaller numbers give bigger text. The UI exposes 1 (smallest) .. 10 (biggest).
SUB_SIZE_LEVELS = {1: 22, 2: 19, 3: 17, 4: 15, 5: 13, 6: 11, 7: 10, 8: 9, 9: 8, 10: 7}
DEFAULT_SUB_SIZE_LEVEL = 5


def rel_fontsize(level) -> int:
    try:
        level = int(level)
    except (TypeError, ValueError):
        level = DEFAULT_SUB_SIZE_LEVEL
    if level > 10:                      # old settings stored the raw rel value
        return max(4, level)
    return SUB_SIZE_LEVELS.get(level, SUB_SIZE_LEVELS[DEFAULT_SUB_SIZE_LEVEL])


DEFAULT_SUB_STYLE = {
    "size": DEFAULT_SUB_SIZE_LEVEL,
    "color": "#FFFFFF",
    "outline": 1,
    "bg_opacity": 0,
    "margin": 40,
    "font": "",          # empty = VLC default font
    "bold": False,
}


class Player:
    """Thin wrapper around one libVLC instance + media player."""

    def __init__(self, settings: QSettings):
        self.settings = settings
        self.inst = None
        self.mp = None
        self.media = None
        self._subtitle_file: str | None = None
        self.build()

    # -- instance ---------------------------------------------------------
    def sub_style(self) -> dict:
        style = dict(DEFAULT_SUB_STYLE)
        stored = self.settings.value("sub_style", None)
        if isinstance(stored, dict):
            style.update({k: v for k, v in stored.items() if k in DEFAULT_SUB_STYLE})
        elif isinstance(stored, str) and stored:
            import json

            try:
                style.update(json.loads(stored))
            except Exception:
                pass
        return style

    def _instance_args(self):
        style = self.sub_style()
        args = [
            "--intf=dummy",
            "--no-video-title-show",
            "--no-snapshot-preview",
            "--no-sub-autodetect-file",   # we do our own, Arabic first
            "--no-metadata-network-access",
            "--no-plugins-cache",
            "--sub-language=ar,ara,arabic,en,eng",
            f"--freetype-rel-fontsize={rel_fontsize(style['size'])}",
            f"--freetype-color={QColor(style['color']).rgb() & 0xFFFFFF}",
            f"--freetype-outline-thickness={int(style['outline'])}",
            f"--freetype-background-opacity={int(style['bg_opacity'])}",
            f"--sub-margin={int(style['margin'])}",
        ]
        if style.get("font"):
            args.append(f"--freetype-font={style['font']}")
        if style.get("bold"):
            args.append("--freetype-bold")
        log_file = os.environ.get("VIDLAB_VLC_LOG")
        if log_file:
            args += ["-vv", "--file-logging", f"--logfile={log_file}"]
        return args

    def build(self):
        self.inst = vlc.Instance(*self._instance_args())
        if self.inst is None:
            raise RuntimeError("libVLC could not be started")
        self.mp = self.inst.media_player_new()

    def shutdown(self):
        """Release the media player and the libVLC instance."""
        if self.mp is not None:
            try:
                self.mp.stop()
            except Exception:
                pass
            try:
                self.mp.release()
            except Exception:
                pass
            self.mp = None
        if self.inst is not None:
            try:
                self.inst.release()
            except Exception:
                pass
            self.inst = None

    def rebuild(self):
        """Recreate the instance so subtitle style changes take effect."""
        path = self.current_path()
        position = 0
        playing = False
        if self.mp is not None and path:
            position = max(self.mp.get_time(), 0)
            playing = self.mp.is_playing()
        delay = self.sub_delay()
        spu = self.current_spu()
        if self.mp is not None:
            try:
                self.mp.stop()
            except Exception:
                pass
            try:
                self.mp.release()
            except Exception:
                pass
            self.mp = None
        if self.inst is not None:
            try:
                self.inst.release()
            except Exception:
                pass
            self.inst = None
        self.build()
        if path:
            self.open(path, autoplay=playing)
            QTimer.singleShot(1500, lambda: self._restore(position, delay, spu))
        self.attach_target()

    def _restore(self, position, delay, spu):
        try:
            if spu is not None and spu >= 0:
                self.mp.video_set_spu(int(spu))
            if delay:
                self.mp.video_set_spu_delay(int(delay * 1000))
            if position > 0:
                self.mp.set_time(int(position))
        except Exception:
            pass

    # -- window handle ----------------------------------------------------
    def attach_target(self, widget=None):
        if widget is not None:
            self._target = widget
        target = getattr(self, "_target", None)
        if target is None:
            return
        wid = int(target.winId())
        if os.name == "nt":
            self.mp.set_hwnd(wid)
        else:
            self.mp.set_xwindow(wid)
        # Let the Qt window own the mouse/keyboard so shortcuts keep working.
        try:
            self.mp.video_set_mouse_input(False)
            self.mp.video_set_key_input(False)
        except Exception:
            pass

    # -- media ------------------------------------------------------------
    def current_path(self):
        """The playing file as a real filesystem path (MRLs are URL-escaped)."""
        if self.media is None:
            return None
        try:
            mrl = decode(self.media.get_mrl())
        except Exception:
            return None
        if mrl.startswith("file://"):
            mrl = mrl[7:]
        mrl = urllib.parse.unquote(mrl)
        if re.match(r"^/[A-Za-z]:", mrl):
            mrl = mrl[1:]
        return mrl

    def open(self, path: str, autoplay=True, subtitle_file=None):
        path = str(path)
        self.media = self.inst.media_new(path)
        self.media.add_option(":no-sub-autodetect-file")
        self.mp.set_media(self.media)
        self._subtitle_file = None
        self.attach_target()
        if autoplay:
            self.mp.play()
        if subtitle_file:
            self.load_subtitle(subtitle_file)

    def load_subtitle(self, path: str):
        try:
            uri = Path(utf8_subtitle_copy(path)).resolve().as_uri()
            self.mp.add_slave(vlc.MediaSlaveType.subtitle, uri, True)
            self._subtitle_file = str(path)
            return True
        except Exception:
            return False

    def play(self):
        self.mp.play()

    def pause(self):
        self.mp.pause()

    def toggle_pause(self):
        if self.mp.is_playing():
            self.mp.pause()
        else:
            self.mp.play()

    def stop(self):
        self.mp.stop()

    def is_playing(self):
        try:
            return bool(self.mp.is_playing())
        except Exception:
            return False

    def position(self):
        try:
            return self.mp.get_time()
        except Exception:
            return 0

    def length(self):
        try:
            return self.mp.get_length()
        except Exception:
            return 0

    def seek_to(self, ms):
        try:
            self.mp.set_time(int(ms))
        except Exception:
            pass

    def seek_by(self, delta_ms):
        self.seek_to(max(0, self.position() + delta_ms))

    def set_volume(self, volume):
        try:
            self.mp.audio_set_volume(int(volume))
        except Exception:
            pass

    def volume(self):
        try:
            return self.mp.audio_get_volume()
        except Exception:
            return 0

    def set_mute(self, muted):
        try:
            self.mp.audio_set_mute(bool(muted))
        except Exception:
            pass

    def is_muted(self):
        try:
            return bool(self.mp.audio_get_mute())
        except Exception:
            return False

    def set_rate(self, rate):
        try:
            self.mp.set_rate(float(rate))
        except Exception:
            pass

    def snapshot(self, path):
        try:
            return self.mp.video_take_snapshot(0, str(path), 0, 0) == 0
        except Exception:
            return False

    # -- tracks -----------------------------------------------------------
    def subtitle_tracks(self):
        out = []
        try:
            for track_id, name in self.mp.video_get_spu_description() or []:
                out.append((int(track_id), decode(name)))
        except Exception:
            pass
        return out

    def audio_tracks(self):
        out = []
        try:
            for track_id, name in self.mp.audio_get_track_description() or []:
                out.append((int(track_id), decode(name)))
        except Exception:
            pass
        return out

    def current_spu(self):
        try:
            return int(self.mp.video_get_spu())
        except Exception:
            return None

    def current_audio(self):
        try:
            return int(self.mp.audio_get_track())
        except Exception:
            return None

    def select_subtitle(self, track_id):
        try:
            self.mp.video_set_spu(int(track_id))
            return True
        except Exception:
            return False

    def select_audio(self, track_id):
        try:
            self.mp.audio_set_track(int(track_id))
            return True
        except Exception:
            return False

    # -- delays -----------------------------------------------------------
    def sub_delay(self):
        """Subtitle delay in milliseconds."""
        try:
            return int(round(self.mp.video_get_spu_delay() / 1000))
        except Exception:
            return 0

    def set_sub_delay(self, ms):
        try:
            self.mp.video_set_spu_delay(int(ms * 1000))
        except Exception:
            pass

    def audio_delay(self):
        try:
            return int(round(self.mp.audio_get_delay() / 1000))
        except Exception:
            return 0

    def set_audio_delay(self, ms):
        try:
            self.mp.audio_set_delay(int(ms * 1000))
        except Exception:
            pass

    def state(self):
        try:
            return self.mp.get_state()
        except Exception:
            return None


class VideoSurface(QWidget):
    """Black widget that libVLC draws into."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(QSize(320, 180))
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setAutoFillBackground(True)
        palette = self.palette()
        palette.setColor(self.backgroundRole(), QColor("black"))
        self.setPalette(palette)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)


class SubtitleStyleDialog(QDialog):
    def __init__(self, style: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Subtitle style")
        self.style = dict(style)
        form = QFormLayout(self)

        self.size = QSpinBox()
        self.size.setRange(1, 10)
        raw = self.style["size"]
        try:
            raw = int(raw)
        except (TypeError, ValueError):
            raw = DEFAULT_SUB_SIZE_LEVEL
        if raw > 10:  # old raw rel value -> nearest level
            raw = min(SUB_SIZE_LEVELS, key=lambda lvl: abs(SUB_SIZE_LEVELS[lvl] - raw))
        self.size.setValue(raw)
        self.size.setSuffix("   (1 = small, 10 = big)")
        form.addRow("Text size", self.size)

        self.color_button = QPushButton()
        self._paint_color_button()
        self.color_button.clicked.connect(self._pick_color)
        form.addRow("Text color", self.color_button)

        self.outline = QSpinBox()
        self.outline.setRange(0, 5)
        self.outline.setValue(int(self.style["outline"]))
        form.addRow("Outline", self.outline)

        self.bg = QSpinBox()
        self.bg.setRange(0, 255)
        self.bg.setValue(int(self.style["bg_opacity"]))
        form.addRow("Background box", self.bg)

        self.margin = QSpinBox()
        self.margin.setRange(0, 300)
        self.margin.setValue(int(self.style["margin"]))
        self.margin.setSuffix(" px from the bottom")
        form.addRow("Position", self.margin)

        self.font = QComboBox()
        self.font.setEditable(True)
        self.font.addItems([
            "", "Segoe UI", "Tahoma", "Arial", "Traditional Arabic",
            "Arabic Typesetting", "Simplified Arabic", "Noto Naskh Arabic",
        ])
        self.font.setCurrentText(self.style.get("font") or "")
        form.addRow("Font", self.font)

        self.bold = QCheckBox("Bold")
        self.bold.setChecked(bool(self.style.get("bold")))
        form.addRow("", self.bold)

        note = QLabel(
            "Applies right away; playback continues from the same second.\n"
            "Arabic text is shaped and right-aligned by the player automatically."
        )
        note.setWordWrap(True)
        form.addRow(note)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _paint_color_button(self):
        color = QColor(self.style["color"])
        self.color_button.setText(color.name().upper())
        self.color_button.setStyleSheet(
            f"background-color: {color.name()}; color: "
            f"{'black' if color.lightness() > 128 else 'white'};"
        )

    def _pick_color(self):
        color = QColorDialog.getColor(QColor(self.style["color"]), self, "Subtitle color")
        if color.isValid():
            self.style["color"] = color.name()
            self._paint_color_button()

    def result_style(self):
        return {
            "size": self.size.value(),
            "color": self.style["color"],
            "outline": self.outline.value(),
            "bg_opacity": self.bg.value(),
            "margin": self.margin.value(),
            "font": self.font.currentText().strip(),
            "bold": self.bold.isChecked(),
        }



class SyncSettingsDialog(QDialog):
    """Where the watch-sync accounts are set up. Nothing is stored in the repo."""

    def __init__(self, settings: QSettings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("Watch sync - Simkl, AniList, AniDB")
        self.resize(620, 460)
        outer = QVBoxLayout(self)

        intro = QLabel(
            "VidLab reports what you watch to these services. Each one needs its own "
            "app registration: Simkl needs a client ID from your developer settings, "
            "AniList needs an access token, AniDB needs your account plus a registered "
            "client name and version. Keys stay on this computer. This build previews "
            "matches only and cannot write to any account."
        )
        intro.setWordWrap(True)
        outer.addWidget(intro)

        form = QFormLayout()
        self.simkl_client = QLineEdit(str(settings.value("sync/simkl/client_id", "") or ""))
        form.addRow("Simkl client ID", self.simkl_client)
        self.simkl_token = QLineEdit(str(settings.value("sync/simkl/token", "") or ""))
        self.simkl_token.setEchoMode(QLineEdit.Password)
        form.addRow("Simkl token", self.simkl_token)
        self.anilist_token = QLineEdit(str(settings.value("sync/anilist/token", "") or ""))
        self.anilist_token.setEchoMode(QLineEdit.Password)
        form.addRow("AniList token", self.anilist_token)
        self.anidb_user = QLineEdit(str(settings.value("sync/anidb/username", "") or ""))
        form.addRow("AniDB user", self.anidb_user)
        self.anidb_pass = QLineEdit(str(settings.value("sync/anidb/password", "") or ""))
        self.anidb_pass.setEchoMode(QLineEdit.Password)
        form.addRow("AniDB password", self.anidb_pass)
        self.anidb_client = QLineEdit(str(settings.value("sync/anidb/client", "vidlab") or "vidlab"))
        form.addRow("AniDB client name", self.anidb_client)
        self.anidb_version = QSpinBox()
        self.anidb_version.setRange(1, 999)
        self.anidb_version.setValue(int(settings.value("sync/anidb/client_version", 1) or 1))
        form.addRow("AniDB client version", self.anidb_version)
        outer.addLayout(form)

        live_possible = bool(syncmod is not None and getattr(syncmod, "LIVE_SYNC", False))
        if not live_possible:
            # This build cannot write anywhere, so asking for tokens or an AniDB password
            # would collect secrets that have no use. Hide the fields and clear them.
            for widget in (self.simkl_token, self.anilist_token, self.anidb_pass):
                label = form.labelForField(widget)
                widget.clear()
                widget.setEnabled(False)
                widget.setVisible(False)
                if label is not None:
                    label.setVisible(False)
            live_note = QLabel(
                "Sign-in fields are hidden in this build because it cannot write to any "
                "account. They appear when live sync is enabled."
            )
            live_note.setWordWrap(True)
            outer.addWidget(live_note)
        self.dry_run = QCheckBox(
            "Dry run - log what would be sent, send nothing"
            if live_possible
            else "Dry run only - this build cannot write to your accounts"
        )
        self.dry_run.setChecked(True)
        self.dry_run.setEnabled(live_possible)
        outer.addWidget(self.dry_run)

        store = bool(syncmod is not None and syncmod.secret_store_available())
        note = QLabel(
            "Tokens and passwords go to the Windows credential store."
            if store else
            "Tokens and passwords are kept in memory for this session only (no credential "
            "store in this build), and are never written to disk."
        )
        note.setWordWrap(True)
        outer.addWidget(note)

        self.result_label = QLabel("")
        self.result_label.setWordWrap(True)
        outer.addWidget(self.result_label)

        test_button = QPushButton("Test AniList search (read-only)")
        test_button.clicked.connect(self._test_anilist)
        outer.addWidget(test_button)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

    def _test_anilist(self):
        if syncmod is None:
            self.result_label.setText("Sync module missing from this build.")
            return
        token = self.anilist_token.text().strip() if self.anilist_token.isEnabled() else ""
        client = syncmod.AniListClient(token=token, dry_run=True)
        guess = syncmod.parse_filename("Cowboy Bebop S01E01.mkv")
        try:
            found = client.search(guess)
        except Exception as error:                      # noqa: BLE001
            self.result_label.setText(f"AniList test failed: {error}")
            return
        if found:
            best = found[0]
            self.result_label.setText(
                f"AniList reachable. {guess.title!r} -> {best['title']} "
                f"(id {best['id']}, {best['episodes']} episodes)."
            )
        else:
            self.result_label.setText("AniList reachable but returned nothing.")

    def save(self):
        """Persist only non-secret identifiers; hand the secrets back for this session."""
        s = self.settings
        s.setValue("sync/simkl/client_id", self.simkl_client.text().strip())
        s.setValue("sync/anidb/username", self.anidb_user.text().strip())
        s.setValue("sync/anidb/client", self.anidb_client.text().strip() or "vidlab")
        s.setValue("sync/anidb/client_version", self.anidb_version.value())
        s.setValue("sync/dry_run", "true" if self.dry_run.isChecked() else "false")
        for stale in ("sync/simkl/token", "sync/anilist/token", "sync/anidb/password"):
            s.remove(stale)
        s.sync()
        live_possible = bool(syncmod is not None and getattr(syncmod, "LIVE_SYNC", False))
        secrets = {
            "simkl": self.simkl_token.text().strip() if live_possible else "",
            "anilist": self.anilist_token.text().strip() if live_possible else "",
            "anidb": "",
        }
        if live_possible and syncmod is not None and syncmod.secret_store_available():
            for name, value in (("simkl-token", secrets["simkl"]),
                                ("anilist-token", secrets["anilist"])):
                syncmod.save_secret(name, value)
        return secrets



class ConfirmMatchDialog(QDialog):
    """Nothing is written until the user agrees with this title and episode."""

    def __init__(self, path, guess, candidates, reason, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Confirm what will be marked watched")
        outer = QVBoxLayout(self)
        outer.addWidget(QLabel(f"<b>{Path(str(path)).name}</b>"))
        outer.addWidget(QLabel(f"Reason for asking: {reason}"))

        form = QFormLayout()
        self.candidates = QComboBox()
        for item in candidates[:5]:
            label = f"{item.get('title')} ({item.get('episodes') or '?'} episodes, {item.get('year') or '?'})"
            self.candidates.addItem(label, item)
        if not candidates:
            self.candidates.addItem("no candidate found", None)
        form.addRow("Title", self.candidates)

        self.season = QSpinBox()
        self.season.setRange(0, 200)
        self.season.setValue(int(guess.season or 1))
        form.addRow("Season", self.season)

        self.episode = QSpinBox()
        self.episode.setRange(0, 5000)
        self.episode.setValue(int(guess.episode or 0))
        form.addRow("Episode", self.episode)
        outer.addLayout(form)

        outer.addWidget(QLabel(
            "Check these against the file before confirming: split cours, specials and "
            "absolute numbering often differ between services."
        ))
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Confirm and mark watched")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

    def choice(self):
        return self.candidates.currentData(), self.season.value(), self.episode.value()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.settings = QSettings(ORG_NAME, APP_NAME)
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        self.setWindowIcon(make_icon())
        self.resize(1120, 680)

        self.player = Player(self.settings)
        self.sync = syncmod.SyncManager(self.settings, dry_run=self._dry_run()) if syncmod else None
        self._sync_queue = _queue.Queue()
        self._sync_log = []
        self._sync_was_playing = False
        self.playlist_files: list[Path] = []
        self.current_index = -1
        self._seeking = False
        self._pending_sub_pick = False
        self._auto_next = True

        self.video = VideoSurface(self)
        self.video.setMouseTracking(True)

        central = QWidget(self)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.video, 1)
        layout.addWidget(self._build_control_bar())
        self.setCentralWidget(central)

        self.playlist = QListWidget(self)
        self.playlist.setMinimumWidth(260)
        self.playlist.itemDoubleClicked.connect(self._playlist_activated)
        self.playlist_dock = self._wrap_dock("Playlist", self.playlist)
        self.addDockWidget(Qt.LeftDockWidgetArea, self.playlist_dock)
        self.playlist_dock.hide()

        self._build_actions()
        self._build_menus()
        self._build_toolbar()
        self.setAcceptDrops(True)

        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

        self.player.attach_target(self.video)
        self.set_volume(int(self.settings.value("volume", 80)))

        last = self.settings.value("last_folder", "")
        if last and Path(str(last)).is_dir():
            self._load_folder(Path(str(last)), autoplay=False)

    # -- chrome -----------------------------------------------------------
    def _wrap_dock(self, title, widget):
        from PySide6.QtWidgets import QDockWidget

        dock = QDockWidget(title, self)
        dock.setWidget(widget)
        return dock

    def _build_control_bar(self):
        bar = QFrame(self)
        bar.setFrameShape(QFrame.NoFrame)
        row = QHBoxLayout(bar)
        row.setContentsMargins(8, 4, 8, 6)
        row.setSpacing(8)

        self.btn_play = QToolButton()
        self.btn_play.setIcon(self.style().standardIcon(QStyle.SP_MediaPlay))
        self.btn_play.setToolTip("Play / Pause (Space)")
        self.btn_play.clicked.connect(self.toggle_pause)
        row.addWidget(self.btn_play)

        self.btn_stop = QToolButton()
        self.btn_stop.setIcon(self.style().standardIcon(QStyle.SP_MediaStop))
        self.btn_stop.setToolTip("Stop")
        self.btn_stop.clicked.connect(self.stop)
        row.addWidget(self.btn_stop)

        self.btn_prev = QToolButton()
        self.btn_prev.setIcon(self.style().standardIcon(QStyle.SP_MediaSkipBackward))
        self.btn_prev.setToolTip("Previous file (P)")
        self.btn_prev.clicked.connect(self.previous_file)
        row.addWidget(self.btn_prev)

        self.btn_next = QToolButton()
        self.btn_next.setIcon(self.style().standardIcon(QStyle.SP_MediaSkipForward))
        self.btn_next.setToolTip("Next file (N)")
        self.btn_next.clicked.connect(self.next_file)
        row.addWidget(self.btn_next)

        self.seek = QSlider(Qt.Horizontal)
        self.seek.setRange(0, 1000)
        self.seek.sliderPressed.connect(self._seek_pressed)
        self.seek.sliderReleased.connect(self._seek_released)
        self.seek.sliderMoved.connect(self._seek_moved)
        row.addWidget(self.seek, 1)

        self.time_label = QLabel("0:00 / 0:00")
        self.time_label.setMinimumWidth(110)
        row.addWidget(self.time_label)

        self.btn_volume = QToolButton()
        self.btn_volume.setIcon(self.style().standardIcon(QStyle.SP_MediaVolume))
        self.btn_volume.setToolTip("Mute (M)")
        self.btn_volume.clicked.connect(self.toggle_mute)
        row.addWidget(self.btn_volume)

        self.volume = QSlider(Qt.Horizontal)
        self.volume.setRange(0, 130)
        self.volume.setFixedWidth(110)
        self.volume.valueChanged.connect(self.set_volume)
        row.addWidget(self.volume)

        self.btn_subs = QToolButton()
        self.btn_subs.setText("CC")
        self.btn_subs.setToolTip("Subtitles")
        self.btn_subs.setPopupMode(QToolButton.InstantPopup)
        row.addWidget(self.btn_subs)

        self.btn_audio = QToolButton()
        self.btn_audio.setText("Audio")
        self.btn_audio.setPopupMode(QToolButton.InstantPopup)
        row.addWidget(self.btn_audio)

        self.btn_full = QToolButton()
        self.btn_full.setIcon(self.style().standardIcon(QStyle.SP_TitleBarMaxButton))
        self.btn_full.setToolTip("Fullscreen (F)")
        self.btn_full.clicked.connect(self.toggle_fullscreen)
        row.addWidget(self.btn_full)
        return bar

    def _build_actions(self):
        self.act_open = QAction("&Open file...", self, shortcut=QKeySequence.Open)
        self.act_open.triggered.connect(self.open_file_dialog)

        self.act_open_folder = QAction("Open &folder...", self, shortcut="Ctrl+Shift+O")
        self.act_open_folder.triggered.connect(self.open_folder_dialog)

        self.act_open_sub = QAction("Load subtitle &file...", self, shortcut="Ctrl+L")
        self.act_open_sub.triggered.connect(self.open_subtitle_dialog)

        self.act_quit = QAction("E&xit", self, shortcut="Ctrl+Q")
        self.act_quit.triggered.connect(self.close)

        self.act_play = QAction("&Play / Pause", self, shortcut="Space")
        self.act_play.triggered.connect(self.toggle_pause)

        self.act_stop = QAction("&Stop", self, shortcut="Ctrl+.")
        self.act_stop.triggered.connect(self.stop)

        self.act_next = QAction("&Next file", self, shortcut="N")
        self.act_next.triggered.connect(self.next_file)

        self.act_prev = QAction("&Previous file", self, shortcut="P")
        self.act_prev.triggered.connect(self.previous_file)

        self.act_fwd10 = QAction("Forward 10s", self, shortcut="Right")
        self.act_fwd10.triggered.connect(lambda: self.player.seek_by(10000))

        self.act_back10 = QAction("Back 10s", self, shortcut="Left")
        self.act_back10.triggered.connect(lambda: self.player.seek_by(-10000))

        self.act_fwd60 = QAction("Forward 1 min", self, shortcut="Shift+Right")
        self.act_fwd60.triggered.connect(lambda: self.player.seek_by(60000))

        self.act_back60 = QAction("Back 1 min", self, shortcut="Shift+Left")
        self.act_back60.triggered.connect(lambda: self.player.seek_by(-60000))

        self.act_full = QAction("&Fullscreen", self, shortcut="F")
        self.act_full.setCheckable(True)
        self.act_full.triggered.connect(self.toggle_fullscreen)

        self.act_mute = QAction("&Mute", self, shortcut="M")
        self.act_mute.triggered.connect(self.toggle_mute)

        self.act_snapshot = QAction("Save &screenshot", self, shortcut="S")
        self.act_snapshot.triggered.connect(self.snapshot)

        self.act_style = QAction("Subtitle &style...", self, shortcut="Ctrl+T")
        self.act_style.triggered.connect(self.edit_subtitle_style)

        self.act_sub_delay_up = QAction("Subtitle delay +50 ms", self, shortcut="H")
        self.act_sub_delay_up.triggered.connect(lambda: self.nudge_sub_delay(50))
        self.act_sub_delay_down = QAction("Subtitle delay -50 ms", self, shortcut="G")
        self.act_sub_delay_down.triggered.connect(lambda: self.nudge_sub_delay(-50))
        self.act_sub_delay_reset = QAction("Reset subtitle delay", self, shortcut="Ctrl+0")
        self.act_sub_delay_reset.triggered.connect(lambda: self.player.set_sub_delay(0))

        self.act_cycle_sub = QAction("Next subtitle track", self, shortcut="V")
        self.act_cycle_sub.triggered.connect(self.cycle_subtitle)
        self.act_cycle_audio = QAction("Next audio track", self, shortcut="B")
        self.act_cycle_audio.triggered.connect(self.cycle_audio)

        self.act_ontop = QAction("Always on top", self)
        self.act_ontop.setCheckable(True)
        self.act_ontop.toggled.connect(self._set_on_top)

        self.act_playlist = QAction("Show playlist", self, shortcut="Ctrl+P")
        self.act_playlist.setCheckable(True)
        self.act_playlist.toggled.connect(self.playlist_dock.setVisible)

        self.act_shortcuts = QAction("Keyboard shortcuts", self)
        self.act_shortcuts.triggered.connect(self.show_shortcuts)

        self.act_about = QAction(f"About {APP_NAME}", self)
        self.act_about.triggered.connect(self.show_about)

        self.act_fit = QAction("Fit window to video", self, shortcut="Ctrl+F")
        self.act_fit.triggered.connect(self.fit_window)

    def _build_menus(self):
        bar = self.menuBar()

        file_menu = bar.addMenu("&File")
        file_menu.addAction(self.act_open)
        file_menu.addAction(self.act_open_folder)
        file_menu.addAction(self.act_open_sub)
        self.recent_menu = file_menu.addMenu("Recent files")
        self._refresh_recent_menu()
        file_menu.addSeparator()
        file_menu.addAction(self.act_quit)

        play_menu = bar.addMenu("&Playback")
        play_menu.addAction(self.act_play)
        play_menu.addAction(self.act_stop)
        play_menu.addSeparator()
        play_menu.addAction(self.act_prev)
        play_menu.addAction(self.act_next)
        play_menu.addSeparator()
        play_menu.addAction(self.act_back10)
        play_menu.addAction(self.act_fwd10)
        play_menu.addAction(self.act_back60)
        play_menu.addAction(self.act_fwd60)
        play_menu.addSeparator()
        speed_menu = play_menu.addMenu("Speed")
        group = QActionGroup(self)
        for rate in (0.5, 0.75, 1.0, 1.25, 1.5, 2.0):
            action = QAction(f"{rate:g}x", self, checkable=True)
            action.setChecked(abs(rate - 1.0) < 0.01)
            action.triggered.connect(lambda _c=False, r=rate: self.player.set_rate(r))
            group.addAction(action)
            speed_menu.addAction(action)
        play_menu.addAction(self.act_playlist)
        play_menu.addSeparator()
        play_menu.addAction(self.act_full)
        play_menu.addAction(self.act_fit)
        play_menu.addAction(self.act_ontop)
        play_menu.addAction(self.act_snapshot)

        audio_menu = bar.addMenu("&Audio")
        self.audio_track_menu = audio_menu.addMenu("Audio track")
        self.audio_track_menu.aboutToShow.connect(self._fill_audio_menu)
        audio_menu.addAction(self.act_mute)
        delay_menu = audio_menu.addMenu("Audio delay")
        for label, delta in (("-100 ms", -100), ("-50 ms", -50), ("+50 ms", 50), ("+100 ms", 100)):
            action = QAction(label, self)
            action.triggered.connect(lambda _c=False, d=delta: self.nudge_audio_delay(d))
            delay_menu.addAction(action)
        reset_audio = QAction("Reset audio delay", self)
        reset_audio.triggered.connect(lambda: self.player.set_audio_delay(0))
        delay_menu.addAction(reset_audio)
        audio_menu.addAction(self.act_cycle_audio)

        sub_menu = bar.addMenu("&Subtitle")
        self.sub_track_menu = sub_menu.addMenu("Subtitle track")
        self.sub_track_menu.aboutToShow.connect(self._fill_sub_menu)
        sub_menu.addAction(self.act_open_sub)
        sub_menu.addSeparator()
        sub_menu.addAction(self.act_sub_delay_down)
        sub_menu.addAction(self.act_sub_delay_up)
        sub_menu.addAction(self.act_sub_delay_reset)
        sub_menu.addSeparator()
        sub_menu.addAction(self.act_style)
        sub_menu.addAction(self.act_cycle_sub)

        sync_menu = bar.addMenu("S&ync")
        self.act_sync_settings = QAction("Watch sync settings...", self)
        self.act_sync_settings.triggered.connect(self.open_sync_settings)
        sync_menu.addAction(self.act_sync_settings)
        self.act_mark_watched = QAction("Mark this file watched now", self, shortcut="Ctrl+M")
        self.act_mark_watched.triggered.connect(self.mark_watched_now)
        sync_menu.addAction(self.act_mark_watched)
        self.act_sync_log = QAction("Show sync log...", self)
        self.act_sync_log.triggered.connect(self.show_sync_log)
        sync_menu.addAction(self.act_sync_log)
        self.act_dry_run = QAction("Dry run (send nothing)", self, checkable=True)
        self.act_dry_run.setChecked(self._dry_run())
        self.act_dry_run.toggled.connect(self._set_dry_run)
        sync_menu.addAction(self.act_dry_run)

        help_menu = bar.addMenu("&Help")
        help_menu.addAction(self.act_shortcuts)
        help_menu.addAction(self.act_about)

        self.btn_subs.setMenu(self._build_subs_button_menu())
        self.btn_audio.setMenu(self._build_audio_button_menu())

        for action in (self.act_play, self.act_stop, self.act_next, self.act_prev,
                       self.act_fwd10, self.act_back10, self.act_fwd60, self.act_back60,
                       self.act_full, self.act_mute, self.act_snapshot, self.act_style,
                       self.act_sub_delay_up, self.act_sub_delay_down, self.act_sub_delay_reset,
                       self.act_cycle_sub, self.act_cycle_audio, self.act_playlist):
            self.addAction(action)

    def _build_subs_button_menu(self):
        menu = QMenu(self)
        menu.aboutToShow.connect(self._fill_subs_button_menu)
        return menu

    def _build_audio_button_menu(self):
        menu = QMenu(self)
        menu.aboutToShow.connect(self._fill_audio_button_menu)
        return menu

    def _fill_subs_button_menu(self):
        menu = self.btn_subs.menu()
        menu.clear()
        tracks = self.player.subtitle_tracks()
        if not tracks:
            action = menu.addAction("No subtitle tracks")
            action.setEnabled(False)
        for track_id, name in tracks:
            action = QAction(name or f"Track {track_id}", self, checkable=True)
            action.setChecked(track_id == self.player.current_spu())
            action.triggered.connect(
                lambda _c=False, t=track_id: self._choose_subtitle(t)
            )
            menu.addAction(action)
        menu.addSeparator()
        menu.addAction(self.act_open_sub)
        menu.addAction(self.act_style)
        delay = self.player.sub_delay()
        menu.addSeparator()
        header = menu.addAction(f"Subtitle delay: {delay:+d} ms")
        header.setEnabled(False)
        menu.addAction(self.act_sub_delay_down)
        menu.addAction(self.act_sub_delay_up)
        menu.addAction(self.act_sub_delay_reset)

    def _fill_audio_button_menu(self):
        menu = self.btn_audio.menu()
        menu.clear()
        for track_id, name in self.player.audio_tracks():
            action = QAction(name or f"Track {track_id}", self, checkable=True)
            action.setChecked(track_id == self.player.current_audio())
            action.triggered.connect(
                lambda _c=False, t=track_id: self.player.select_audio(t)
            )
            menu.addAction(action)
        menu.addSeparator()
        delay = self.player.audio_delay()
        header = menu.addAction(f"Audio delay: {delay:+d} ms")
        header.setEnabled(False)
        for label, delta in (("-100 ms", -100), ("+100 ms", 100)):
            action = menu.addAction(label)
            action.triggered.connect(lambda _c=False, d=delta: self.nudge_audio_delay(d))
        menu.addAction(self.act_mute)

    def _fill_sub_menu(self):
        menu = self.sub_track_menu
        menu.clear()
        tracks = self.player.subtitle_tracks()
        if not tracks:
            action = menu.addAction("No subtitle tracks")
            action.setEnabled(False)
        for track_id, name in tracks:
            action = QAction(name or f"Track {track_id}", self, checkable=True)
            action.setChecked(track_id == self.player.current_spu())
            action.triggered.connect(lambda _c=False, t=track_id: self._choose_subtitle(t))
            menu.addAction(action)

    def _fill_audio_menu(self):
        menu = self.audio_track_menu
        menu.clear()
        for track_id, name in self.player.audio_tracks():
            action = QAction(name or f"Track {track_id}", self, checkable=True)
            action.setChecked(track_id == self.player.current_audio())
            action.triggered.connect(lambda _c=False, t=track_id: self.player.select_audio(t))
            menu.addAction(action)

    def _build_toolbar(self):
        bar = QToolBar("Main", self)
        bar.setMovable(False)
        bar.setIconSize(QSize(20, 20))
        bar.addAction(self.act_open)
        bar.addAction(self.act_open_folder)
        bar.addAction(self.act_open_sub)
        bar.addSeparator()
        bar.addAction(self.act_playlist)
        bar.addAction(self.act_style)
        self.addToolBar(bar)
        self.toolbar = bar

    # -- watch sync -------------------------------------------------------
    def _dry_run(self):
        if syncmod is None or not getattr(syncmod, "LIVE_SYNC", False):
            return True
        return str(self.settings.value("sync/dry_run", "true")).lower() != "false"

    def _set_dry_run(self, on):
        if syncmod is None or not getattr(syncmod, "LIVE_SYNC", False):
            self.act_dry_run.setChecked(True)
            self.statusBar().showMessage(
                "This build is dry-run only: nothing is ever sent to your accounts", 6000
            )
            return
        self.settings.setValue("sync/dry_run", "true" if on else "false")
        if syncmod:
            self.sync = syncmod.SyncManager(self.settings, dry_run=on)
        self.statusBar().showMessage(
            "Sync dry run ON - nothing will be sent" if on else "Sync dry run OFF - calls are live", 5000
        )

    def open_sync_settings(self):
        if syncmod is None:
            QMessageBox.warning(self, APP_NAME, "This build has no sync module.")
            return
        dialog = SyncSettingsDialog(self.settings, self)
        if dialog.exec() == QDialog.Accepted:
            secrets = dialog.save()
            self.sync = syncmod.SyncManager(self.settings, dry_run=self._dry_run())
            self.sync.simkl.token = secrets.get("simkl", "")
            self.sync.anilist.token = secrets.get("anilist", "")
            self.sync.anidb.password = secrets.get("anidb", "")
            self.act_dry_run.setChecked(True)
            self.statusBar().showMessage(
                "Sync settings saved (tokens kept in memory only, dry run on)", 6000
            )

    def _sync_run(self, job, label):
        """Run a sync job off the GUI thread and report the outcome through the queue."""
        if self.sync is None:
            return

        def worker():
            try:
                events = job()
                if isinstance(events, dict):
                    events = [events]
                parts = []
                for event in events or []:
                    if hasattr(event, "provider"):
                        provider, action, ok, payload = event.provider, event.action, event.ok, event.payload
                    elif isinstance(event, dict) and "provider" in event:
                        provider, action, ok, payload = event["provider"], event["action"], True, None
                    else:
                        continue
                    text = f"{provider} {action} " + ("ok" if ok else "FAILED")
                    if isinstance(payload, dict):
                        body = payload.get("body") or payload.get("variables") or payload.get("packet")
                        if payload.get("dry_run") and body:
                            text += " [dry run] " + json.dumps(body)[:200]
                        elif isinstance(payload.get("status"), int):
                            text += f" (http {payload['status']})"
                    parts.append(text)
                self._sync_queue.put(f"{label}: " + ("; ".join(parts) if parts else "nothing to send"))
            except Exception as error:                  # noqa: BLE001
                self._sync_queue.put(f"{label}: error {error}")

        threading.Thread(target=worker, daemon=True).start()

    def _sync_fire(self, kind):
        path = self.player.current_path()
        if not path or self.sync is None:
            return
        position = max(self.player.position(), 0) / 1000.0
        duration = max(self.player.length(), 0) / 1000.0
        if kind == "play":
            self._sync_run(lambda: self.sync.on_play(path, position, duration), "Play")
        elif kind == "pause":
            self._sync_run(lambda: self.sync.on_pause(path, position, duration), "Pause")
        else:
            self._sync_run(lambda: self.sync.on_stop(path, position, duration), "Stop")

    def mark_watched_now(self):
        path = self.player.current_path()
        if not path or self.sync is None:
            return
        try:
            result = self.sync.match(path)
        except Exception as error:                      # noqa: BLE001
            self.statusBar().showMessage(f"Match failed: {error}", 6000)
            return
        guess = result["guess"]
        reason = self.sync.confirmation_needed(path)
        if reason:
            dialog = ConfirmMatchDialog(path, guess, result.get("anilist") or [], reason, self)
            if dialog.exec() != QDialog.Accepted:
                self.statusBar().showMessage("Not marked - cancelled", 4000)
                return
            media, season, episode = dialog.choice()
            if not media:
                self.statusBar().showMessage("Nothing to write without a confirmed title", 6000)
                return
            guess.episode = episode
            guess.season = season
            self.sync.confirm(path, media.get("id"), episode, season, media.get("title") or "")
            self.statusBar().showMessage(
                f"Confirmed: {media.get('title')} episode {episode}", 6000
            )
        self._sync_run(lambda: self.sync.mark_watched(path), "Mark watched")

    def _sync_match_file(self, path):
        if self.sync is None:
            return
        if str(path) in self.sync.matches:
            return

        def job():
            result = self.sync.match(path)
            guess = result["guess"]
            bits = [guess.title]
            if guess.season is not None and guess.episode is not None:
                bits.append(f"S{guess.season:02d}E{guess.episode:02d}")
            if result.get("anilist"):
                bits.append("AniList " + str(result["anilist"][0]["title"]))
            if result.get("simkl"):
                bits.append("Simkl match")
            return [{"provider": "Match", "action": " ".join(bits), "ok": True}]

        self._sync_run(job, "Match")

    def _sync_drain(self):
        while True:
            try:
                message = self._sync_queue.get_nowait()
            except _queue.Empty:
                return
            self._sync_log.append(message)
            self.statusBar().showMessage(message, 6000)

    def show_sync_log(self):
        if not self._sync_log:
            QMessageBox.information(self, "Sync log", "Nothing yet.")
            return
        QMessageBox.information(self, "Sync log", "\n".join(self._sync_log[-40:]))

    # -- playback ---------------------------------------------------------
    def open_file_dialog(self):
        start = str(self.settings.value("last_folder", str(Path.home())))
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Open video",
            start,
            "Video files (*.mp4 *.mkv *.avi *.mov *.webm *.m4v *.ts *.m2ts *.wmv *.flv *.mpg *.mpeg *.ogv *.3gp);;All files (*)",
        )
        if path:
            self.open_path(Path(path))

    def open_folder_dialog(self):
        start = str(self.settings.value("last_folder", str(Path.home())))
        folder = QFileDialog.getExistingDirectory(self, "Open folder", start)
        if folder:
            self._load_folder(Path(folder), autoplay=True)

    def open_subtitle_dialog(self):
        start = str(self.settings.value("last_folder", str(Path.home())))
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Load subtitle",
            start,
            "Subtitles (*.srt *.ass *.ssa *.vtt *.sub *.smi);;All files (*)",
        )
        if path:
            self._apply_subtitle(Path(path))

    def _load_folder(self, folder: Path, autoplay=True):
        files = list_videos(folder)
        self.playlist_files = files
        self.playlist.clear()
        for item in files:
            entry = QListWidgetItem(item.name)
            entry.setToolTip(str(item))
            self.playlist.addItem(entry)
        self.settings.setValue("last_folder", str(folder))
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION} - {folder.name}")
        if files:
            self.playlist_dock.show()
            self.act_playlist.setChecked(True)
            self.current_index = 0
            self.playlist.setCurrentRow(0)
            self._start_current(autoplay=autoplay)
        else:
            QMessageBox.information(self, APP_NAME, "No video files in that folder.")

    def open_path(self, path: Path, autoplay=True):
        if path.is_dir():
            self._load_folder(path, autoplay=autoplay)
            return
        if path.suffix.lower() in SUB_EXTS:
            self._apply_subtitle(path)
            return
        if path.parent != Path(self.settings.value("last_folder", "")):
            siblings = list_videos(path.parent)
            if len(siblings) > 1:
                self.playlist_files = siblings
                self.playlist.clear()
                for item in siblings:
                    entry = QListWidgetItem(item.name)
                    entry.setToolTip(str(item))
                    self.playlist.addItem(entry)
                self.settings.setValue("last_folder", str(path.parent))
        if not self.playlist_files:
            self.playlist_files = [path]
            self.playlist.clear()
            self.playlist.addItem(QListWidgetItem(path.name))
        try:
            self.current_index = self.playlist_files.index(path)
        except ValueError:
            self.playlist_files.append(path)
            self.playlist.addItem(QListWidgetItem(path.name))
            self.current_index = len(self.playlist_files) - 1
        self.playlist.setCurrentRow(self.current_index)
        self._start_current(autoplay=autoplay)

    def _start_current(self, autoplay=True):
        if not (0 <= self.current_index < len(self.playlist_files)):
            return
        path = self.playlist_files[self.current_index]
        sidecars = find_sidecar_subtitles(path)
        subtitle = sidecars[0][0] if sidecars else None
        self.player.open(str(path), autoplay=autoplay, subtitle_file=None)
        self._pending_sub_pick = True
        self._sub_pick_tries = 0
        self._restore_file_prefs(path)
        if subtitle is not None:
            QTimer.singleShot(300, lambda p=path, s=subtitle: self._apply_auto_subtitle(p, s))
        self._add_recent(path)
        self._sync_match_file(path)
        self._sync_was_playing = False
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION} - {path.name}")

    def _apply_auto_subtitle(self, video: Path, subtitle: Path):
        if not self.player.current_path() or Path(self.player.current_path()).name != video.name:
            return
        self._apply_subtitle(subtitle, quiet=True)

    def _apply_subtitle(self, path: Path, quiet=False):
        if self.player.load_subtitle(str(path)):
            self._remember_sub_choice(path)
            if not quiet:
                self.statusBar().showMessage(f"Subtitle loaded: {path.name}", 4000)
        elif not quiet:
            QMessageBox.warning(self, APP_NAME, f"Could not load {path.name}")

    def _auto_pick_embedded_subtitle(self):
        """While a freshly opened file has no subtitle showing, pick one.

        Prefers an Arabic embedded track, then any embedded track. External
        sidecar files are loaded separately and win because they arrive with
        select=True.
        """
        if not self._pending_sub_pick:
            return
        current = self.player.current_spu()
        if current not in (None, -1):
            self._pending_sub_pick = False
            return
        tracks = [(t, n) for t, n in self.player.subtitle_tracks() if t >= 0]
        if not tracks:
            return
        chosen = None
        for track_id, name in tracks:
            lowered = name.lower()
            if any(token in lowered for token in ("ara", "arab", "ar ")):
                chosen = track_id
                break
        if chosen is None:
            chosen = tracks[0][0]
        if os.environ.get("VIDLAB_DEBUG"):
            print(f"[debug] auto subtitle track {chosen} of {tracks}", file=sys.stderr, flush=True)
        self.player.select_subtitle(chosen)
        self._pending_sub_pick = False

    def _choose_subtitle(self, track_id):
        self.player.select_subtitle(track_id)
        path = self.player.current_path()
        if path:
            self.settings.setValue(self._file_key(path, "spu"), int(track_id))

    def _restore_file_prefs(self, path: Path):
        spu = self.settings.value(self._file_key(path, "spu"), None)
        delay = self.settings.value(self._file_key(path, "delay"), None)
        if delay is not None:
            self.player.set_sub_delay(int(delay))
        if spu is not None and int(spu) >= 0:
            QTimer.singleShot(900, lambda t=int(spu): self.player.select_subtitle(t))

    def _remember_sub_choice(self, path: Path):
        def save():
            spu = self.player.current_spu()
            if spu is not None and spu >= 0:
                self.settings.setValue(
                    self._file_key(self.player.current_path() or str(path), "spu"), spu
                )

        QTimer.singleShot(700, save)

    def _file_key(self, path, suffix):
        digest = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:16]
        return f"files/{digest}/{suffix}"

    def _add_recent(self, path: Path):
        stored = self.settings.value("recent", []) or []
        if isinstance(stored, str):
            stored = [stored]
        recent = [str(p) for p in stored]
        if str(path) in recent:
            recent.remove(str(path))
        recent.insert(0, str(path))
        self.settings.setValue("recent", recent[:12])
        self._refresh_recent_menu()

    def _refresh_recent_menu(self):
        self.recent_menu.clear()
        recent = self.settings.value("recent", []) or []
        if not recent:
            action = self.recent_menu.addAction("(nothing yet)")
            action.setEnabled(False)
            return
        for entry in recent:
            action = self.recent_menu.addAction(Path(entry).name)
            action.setToolTip(entry)
            action.triggered.connect(lambda _c=False, p=entry: self.open_path(Path(p)))

    def _playlist_activated(self, item: QListWidgetItem):
        row = self.playlist.row(item)
        if 0 <= row < len(self.playlist_files):
            self.current_index = row
            self._start_current(autoplay=True)

    def next_file(self):
        if not self.playlist_files:
            return
        self.current_index = (self.current_index + 1) % len(self.playlist_files)
        self.playlist.setCurrentRow(self.current_index)
        self._start_current(autoplay=True)

    def previous_file(self):
        if not self.playlist_files:
            return
        self.current_index = (self.current_index - 1) % len(self.playlist_files)
        self.playlist.setCurrentRow(self.current_index)
        self._start_current(autoplay=True)

    def toggle_pause(self):
        self.player.toggle_pause()

    def stop(self):
        self._sync_fire("stop")
        self.player.stop()
        self.seek.setValue(0)
        self.time_label.setText("0:00 / 0:00")

    def toggle_mute(self):
        self.player.set_mute(not self.player.is_muted())
        self._update_volume_icon()

    def set_volume(self, value):
        self.player.set_volume(value)
        if self.volume.value() != value:
            self.volume.setValue(value)
        self.settings.setValue("volume", int(value))
        self._update_volume_icon()

    def _update_volume_icon(self):
        if self.player.is_muted() or self.volume.value() == 0:
            icon = QStyle.SP_MediaVolumeMuted
        elif self.volume.value() > 70:
            icon = QStyle.SP_MediaVolume
        else:
            icon = QStyle.SP_MediaVolume
        self.btn_volume.setIcon(self.style().standardIcon(icon))

    def nudge_sub_delay(self, delta):
        delay = self.player.sub_delay() + delta
        self.player.set_sub_delay(delay)
        path = self.player.current_path()
        if path:
            self.settings.setValue(self._file_key(path, "delay"), delay)
        self.statusBar().showMessage(f"Subtitle delay {delay:+d} ms", 3000)

    def nudge_audio_delay(self, delta):
        delay = self.player.audio_delay() + delta
        self.player.set_audio_delay(delay)
        self.statusBar().showMessage(f"Audio delay {delay:+d} ms", 3000)

    def cycle_subtitle(self):
        tracks = [t for t, _n in self.player.subtitle_tracks()]
        if not tracks:
            return
        current = self.player.current_spu()
        try:
            index = tracks.index(current)
        except ValueError:
            index = -1
        nxt = tracks[(index + 1) % len(tracks)]
        self._choose_subtitle(nxt)

    def cycle_audio(self):
        tracks = [t for t, _n in self.player.audio_tracks()]
        if not tracks:
            return
        current = self.player.current_audio()
        try:
            index = tracks.index(current)
        except ValueError:
            index = -1
        self.player.select_audio(tracks[(index + 1) % len(tracks)])

    def snapshot(self):
        path = self.player.current_path()
        if not path:
            return
        target = Path(path).with_suffix("")
        target = target.parent / (target.name + "_shot.png")
        if self.player.snapshot(str(target)):
            self.statusBar().showMessage(f"Saved {target.name}", 4000)

    def edit_subtitle_style(self):
        dialog = SubtitleStyleDialog(self.player.sub_style(), self)
        if dialog.exec() == QDialog.Accepted:
            import json

            style = dialog.result_style()
            self.settings.setValue("sub_style", json.dumps(style))
            self._restart_with_new_style()
            self.statusBar().showMessage("Subtitle style applied", 4000)

    def _restart_with_new_style(self):
        """Reload the engine with the new subtitle style, resuming where it was.

        libVLC 3 reads the subtitle text renderer options when the engine starts,
        so the style cannot be changed on a live player. The engine is rebuilt
        onto a fresh video surface and playback continues from the same second.
        """
        path = self.player.current_path()
        position = self.player.position()
        was_playing = self.player.is_playing()
        spu = self.player.current_spu()
        delay = self.player.sub_delay()
        self.player.shutdown()
        layout = self.centralWidget().layout()
        old_surface = self.video
        self.video = VideoSurface(self)
        layout.insertWidget(0, self.video, 1)
        old_surface.setParent(None)
        old_surface.deleteLater()
        self.player.build()
        self.player.attach_target(self.video)
        if path:
            self._start_current(autoplay=was_playing)
            QTimer.singleShot(1400, lambda: self._restore_after_style(position, spu, delay))
        else:
            self.player.attach_target(self.video)

    def _restore_after_style(self, position, spu, delay):
        """Put the subtitle track, the delay and the position back after a style restart."""
        try:
            current = self.player.current_spu()
            if (current in (None, -1)) and spu is not None and int(spu) >= 0:
                self.player.select_subtitle(int(spu))
            if delay:
                self.player.set_sub_delay(int(delay))
            if position and position > 0:
                self.player.seek_to(int(position))
        except Exception:
            pass

    def _set_on_top(self, on):
        flags = self.windowFlags()
        if on:
            self.setWindowFlags(flags | Qt.WindowStaysOnTopHint)
        else:
            self.setWindowFlags(flags & ~Qt.WindowStaysOnTopHint)
        self.show()

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
            self.menuBar().show()
            self.toolbar.show()
            self.act_full.setChecked(False)
            self.video.setFocus()
        else:
            self.showFullScreen()
            self.menuBar().hide()
            self.toolbar.hide()
            self.act_full.setChecked(True)

    def fit_window(self):
        size = self.player.mp.video_get_size(0) if self.player.mp else (0, 0)
        width, height = size
        if width and height:
            scale = min(1.0, 1400 / width)
            self.resize(int(width * scale), int(height * scale) + 90)

    # -- ticking ----------------------------------------------------------
    def _seek_pressed(self):
        self._seeking = True

    def _seek_released(self):
        self._seeking = False
        self.player.seek_to(int(self.seek.value() / 1000 * max(self.player.length(), 1)))

    def _seek_moved(self, value):
        length = self.player.length()
        if length:
            self.time_label.setText(f"{human_time(int(value / 1000 * length))} / {human_time(length)}")

    def _tick(self):
        try:
            length = self.player.length()
            position = self.player.position()
            if length > 0:
                if not self._seeking:
                    self.seek.setValue(int(position / length * 1000))
                self.time_label.setText(f"{human_time(position)} / {human_time(length)}")
            playing = self.player.is_playing()
            icon = QStyle.SP_MediaPause if playing else QStyle.SP_MediaPlay
            self.btn_play.setIcon(self.style().standardIcon(icon))
            self._auto_pick_embedded_subtitle()
            self._sync_drain()
            if playing and not self._sync_was_playing:
                self._sync_fire("play")
            elif not playing and self._sync_was_playing:
                self._sync_fire("pause")
            self._sync_was_playing = playing
            state = self.player.state()
            if state == vlc.State.Ended:
                self._sync_fire("stop")
            if state == vlc.State.Ended and self._auto_next and self.playlist_files:
                self.next_file()
        except Exception:
            pass

    # -- drag and drop ----------------------------------------------------
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if not urls:
            return
        path = Path(urls[0].toLocalFile())
        if path.is_dir():
            self._load_folder(path)
        elif path.suffix.lower() in SUB_EXTS:
            self._apply_subtitle(path)
        else:
            self.open_path(path)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and self.isFullScreen():
            self.toggle_fullscreen()
            return
        super().keyPressEvent(event)

    # -- info -------------------------------------------------------------
    def show_shortcuts(self):
        QMessageBox.information(
            self,
            "Keyboard shortcuts",
            "\n".join([
                "Space        play / pause",
                "F or F11     fullscreen, Esc to leave",
                "Left/Right   10 seconds back / forward",
                "Shift+arrows 1 minute back / forward",
                "Up/Down      volume",
                "M            mute",
                "N / P        next / previous file",
                "V            next subtitle track",
                "B            next audio track",
                "G / H        subtitle delay -50 / +50 ms",
                "Ctrl+L       load a subtitle file",
                "Ctrl+T       subtitle style",
                "S            save a screenshot",
                "Ctrl+O       open file, Ctrl+Shift+O open folder",
            ]),
        )

    def show_about(self):
        QMessageBox.about(
            self,
            f"About {APP_NAME}",
            f"<b>{APP_NAME} {APP_VERSION}</b><br>"
            "Native video player built on libVLC 3 (the VLC engine) with "
            "Arabic-first subtitle handling.<br><br>"
            "Playback and subtitle rendering: libVLC 3, LGPL-2.1+.<br>"
            "Interface: PySide6 / Qt, LGPL-3.0.",
        )

    def closeEvent(self, event):
        self.settings.setValue("volume", self.volume.value())
        self.player.stop()
        super().closeEvent(event)


def make_icon() -> QIcon:
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QPolygon

    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setBrush(QColor("#1f6feb"))
    painter.setPen(Qt.NoPen)
    painter.drawRoundedRect(2, 2, 60, 60, 12, 12)
    painter.setBrush(QColor("white"))
    painter.drawPolygon(QPolygon([QPoint(25, 18), QPoint(25, 46), QPoint(47, 32)]))
    painter.end()
    return QIcon(pixmap)


def _selftest() -> int:
    """--selftest: prove the shipped bundle can start libVLC and has the sync module.

    A windowed Windows build has no console, so the result goes to a file that the
    build workflow reads back.
    """
    report = {"sync": syncmod is not None, "app": APP_VERSION}
    if syncmod is not None:
        report["keystore"] = syncmod.secret_store_available()
    try:
        report["libvlc"] = vlc.libvlc_get_version()
        if isinstance(report["libvlc"], bytes):
            report["libvlc"] = report["libvlc"].decode("utf-8", "replace")
        instance = vlc.Instance("--intf=dummy")
        report["instance"] = instance is not None
        player = instance.media_player_new() if instance else None
        report["player"] = player is not None
        if player is not None:
            media = instance.media_new("")
            report["media_ok"] = media is not None
    except Exception as error:                          # noqa: BLE001
        report["error"] = str(error)
    if syncmod is not None:
        try:
            report["guess"] = syncmod.parse_filename("Show S01E02 1080p.mkv").episode
        except Exception as error:                      # noqa: BLE001
            report["sync_error"] = str(error)
    target = Path(tempfile.gettempdir()) / "vidlab_selftest.json"
    target.write_text(json.dumps(report), encoding="utf-8")
    return 0 if report.get("player") and report.get("sync") else 1


def main():
    if "--selftest" in sys.argv:
        return _selftest()
    QApplication.setApplicationName(APP_NAME)
    QApplication.setOrganizationName(ORG_NAME)
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    window = MainWindow()
    window.show()
    if len(sys.argv) > 1:
        target = Path(sys.argv[1])
        if target.exists():
            window.open_path(target)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
