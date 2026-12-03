#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 S. Hambrick
"""
ProofMark — darkroom contact-sheet proofing with wax grease-pencil marks.

Target : Fedora Linux (Wayland / X11)
Stack  : Python 3, PySide6 (Qt 6), Pillow, rawpy (optional, for RAW files)
Extras : exiftool (optional) to read RAW EXIF when seeding RapidRAW sidecars; originals are never written

Module order (top-down execution safety):
  1. Data models, emulsion presets, equipment config, grease shader
  2. Dialogs / custom widgets (equipment manager, profile)
  3. Background workers (image loader, rapid sync)
  4. Contact sheet canvas
  5. Roll page + main window + desktop integration
"""
from __future__ import annotations

import faulthandler
import hashlib
import io
import json
import math
import os
import queue
import random
import re
import shutil
import signal
import subprocess
import sys
import traceback
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from xml.sax.saxutils import escape, quoteattr

CONFIG_DIR = Path.home() / ".config" / "proofmark"
CONFIG_FILE = CONFIG_DIR / "config.json"
SESSION_FILE = CONFIG_DIR / "last_session.json"
CRASH_LOG = CONFIG_DIR / "crash.log"
RUNNING_FLAG = CONFIG_DIR / "running"  # present while ProofMark is open; left behind if it crashes


def missing_library_help(exc: ImportError) -> str:
    """What to tell the person when a library ProofMark needs is missing or broken."""
    name = (exc.name or str(exc)).lower()
    if name.startswith("pil"):
        pkg = "python3-pillow"
    elif "pyside" in name or "shiboken" in name or "qt" in name:
        pkg = "python3-pyside6"
    else:
        pkg = "python3-pyside6 python3-pillow"
    return (f"ProofMark can't start because a library it needs is missing or broken:\n\n{exc}\n\n"
            f"To fix it, open a Terminal and run:\n\n    sudo dnf install {pkg}\n\n"
            f"Then open ProofMark again.")


def _startup_failed(exc: ImportError) -> None:
    """Started from the app icon there is no terminal, so say what is wrong in a window and in crash.log."""
    text = missing_library_help(exc)
    print(text, file=sys.stderr)
    try:
        details = "".join(traceback.format_exception(exc))
    except Exception:  # Python 3.15 may fail formatting an import error for a module that can't load
        details = f"{type(exc).__name__}: {exc}\n"
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with CRASH_LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"\n=== {APP_START} start-up ===\n{details}")
    except OSError:
        pass
    for cmd in (["zenity", "--error", "--title=ProofMark", "--no-markup", f"--text={text}"],
                ["notify-send", "--app-name=ProofMark", "ProofMark can't start", text]):
        try:
            subprocess.run(cmd, check=False, timeout=600)
            break
        except (OSError, subprocess.SubprocessError):
            continue
    raise SystemExit(1)


def _now() -> str:
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


APP_START = _now()

try:
    from PIL import Image, ImageChops, ImageFilter, ImageOps
    import PySide6.QtWidgets  # noqa: F401  (checked here so a broken Qt gets a clear message)
except ImportError as _exc:
    _startup_failed(_exc)

try:
    import rawpy  # type: ignore
except ImportError:  # RAW support degrades gracefully
    rawpy = None

from PySide6.QtCore import QMarginsF, QProcess, QSizeF, QUrl
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtGui import QDesktopServices, QPageLayout, QPageSize
from PySide6.QtWidgets import QCheckBox, QColorDialog, QFontComboBox, QPlainTextEdit, QTextBrowser, QToolButton

try:  # print support ships with PySide6 on Fedora; degrade gracefully if missing
    from PySide6.QtPrintSupport import QPrintDialog, QPrinter
except ImportError:  # pragma: no cover
    QPrintDialog = None  # type: ignore[assignment,misc]
    QPrinter = None  # type: ignore[assignment,misc]

from PySide6.QtCore import (QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QThread,
                            QTimer, QtMsgType, Signal, qInstallMessageHandler)
from PySide6.QtGui import (QAction, QActionGroup, QColor, QFont, QFontMetrics,
                           QIcon, QLinearGradient, QImage, QPainter, QPainterPath, QPen,
                           QPixmap, QTransform, QRegion, QCursor, QMouseEvent, QWheelEvent)
from PySide6.QtWidgets import (QAbstractItemView, QAbstractScrollArea, QApplication, QComboBox,
                               QCompleter, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QFrame, QHBoxLayout,
                               QInputDialog, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMainWindow, QMenu,
                               QMessageBox, QProgressDialog, QPushButton, QRadioButton, QSizePolicy, QSlider,
                               QSpinBox,
                               QStackedWidget, QStyle, QStyleOptionSlider, QSystemTrayIcon, QTabWidget,
                               QVBoxLayout, QWidget)

Image.MAX_IMAGE_PIXELS = None

# ════════════════════════════════════════════════════════════════════════════
# 1. DATA MODELS, PRESETS, CONFIG, SHADER
# ════════════════════════════════════════════════════════════════════════════

APP_NAME = "ProofMark"
APP_VERSION = "1.6.1"
BUILD_NUMBER = 16
BUILD_DATE = "2026-12-03"
RELEASE_CHANNEL = "stable"
APP_ID = "io.github.shammer03.ProofMark"  # reverse-DNS id used by Flatpak / AppStream; change to your own
UPDATE_REPO = "shammer03/ProofMark"  # GitHub "owner/repo" that publishes releases (or set it in Settings ▸ Updates)
SCRIPT_DIR = Path(__file__).resolve().parent

# Newest first. `release.py bump` inserts new entries at the marker.
CHANGELOG: list[tuple[str, str, list[str]]] = [
    # <changelog-insert>
    ("1.6.1", "2026-12-03", [
        "A RapidRAW album for each job: the photos of the current round in RapidRAW's ProofMark group, to edit one after another without hunting across rolls (nothing is copied)",
        'The album follows Next Round, the round stars and Ctrl+R; Send to RapidRAW on the job bar updates it any time',
        'Job bar lists roll numbers only (films and folders in its tooltip)']),
    ("1.6.0", "2026-12-03", [
        "Jobs: several rolls of one shoot on one sheet (New Job), each frame keeping its own roll's film and gear",
        'Star rounds: the sheet is in the round of its lowest stars, K keeps a photo (K again undoes), Next Round moves on when you click it',
        'Group Similar toolbar toggle puts look-alike shots side by side; press again for the old order',
        "Your RapidRAW edits on the sheet (RapidRAW's own preview, else an export), stars changed in RapidRAW come back, Ctrl+R opens a photo in RapidRAW",
        'Toolbars fit smaller screens; View and Show are compact dropdowns; round counter and sync in the status bar',
        'No restore pop-up at start: Reopen Last Session is in the File menu',
        'Fixed: the start-up error message on Python 3.15']),
    ("1.5.1", "2026-10-09", [
        'Wax colours run Green, Silver, Yellow, Red; Star ratings follow (5, 4, 3, 2)',
        "Choose the pencil's starting colour in Settings ▸ Contact Sheet",
        'Problems are saved to a crash log; a missing library names the package to install',
        'After an unexpected close, ProofMark asks before reopening the previous rolls']),
    ("1.5.0", "2026-10-01", [
        'Thicker grease marks that look hand-drawn',
        'Drag the mark you just drew to move it',
        'Marks can cover the whole frame and run onto the film',
        'Stars and rejects can be drawn as large as the frame',
        'Window title shows the roll; recent rolls show short names']),
    ("1.4.0", "2026-10-01", [
        'New app icon',
        'Import several rolls at once; Import button and welcome screen',
        'The wheel scrolls the sheet; Ctrl+wheel zooms',
        'Show scanned negatives as positives',
        'Faster reopening of rolls']),
    ("1.3.1", "2026-10-01", [
        'Toolbar icons with hover descriptions',
        'Double-click removes a mark again in Mark mode',
        'Save Ink When Printing in the File menu',
        'Vertical frames lie sideways on printed sheets by default']),
    ("1.3.0", "2026-10-01", [
        'Export sheets as JPEG, TIFF or PNG',
        'Choose an export folder; PDF and images go there',
        'Roll Info: title, shot date, lab, keywords and notes',
        'Reorder, hide and add frames; drag and drop',
        'Frame numbering styles; vertical frames can lie sideways',
        'Colour labels synced to RapidRAW and XMP',
        'Loupe histogram, clipping warnings and focus highlighting']),
    ("1.2.1", "2026-10-01", [
        'Loupe and Mark modes with the same viewing controls',
        'Wheel grows the loupe to 95%, then zooms the photo to 200%',
        'Click zooms; drag draws (Mark) or moves the photo (Loupe)',
        'Sync modes: auto, on close or manual',
        'Line stabiliser and rebalanced brush sizes',
        'Undo / redo and rotate buttons; full lens names',
        'Fixes: font setting, quitting with a window open']),
    ("1.2.0", "2026-10-01", [
        'Keyboard culling: ratings, rejects and frame notes',
        'Undo and redo for all edits',
        'Show filter and optional marked contact sheets',
        'Pen styles and print-size views (4x6, 5x7, 8x10)',
        'Export selects, roll notes and recent rolls',
        'Sync Data button; ratings and tags sync to RapidRAW and XMP',
        'Larger loupe that opens beside the frame']),
    ("1.1.2", "2026-09-30", [
        'Non-destructive sidecars: original files are never modified',
        'Metadata sync to RapidRAW (.rrdata)',
        'Existing .xmp files from other apps are preserved']),
    ("1.1.1", "2026-09-30", [
        'Print and PDF margin fix',
        'Clearer handling of unreadable images',
        'Stability and Wayland fixes']),
    ("1.1.0", "2026-09-30", [
        'Resizable crop and ring marks',
        'Adjust tool for moving and resizing marks',
        'Print and PDF export',
        'Settings, version history and update check']),
    ("1.0.3", "2026-09", [
        'About pages and click-drag mark sizing']),
    ("1.0.2", "2026-09", [
        'Brush size and wax colours; equipment favorites']),
    ("1.0.1", "2026-09", [
        'Equipment inventory and desktop launcher']),
    ("1.0.0", "2026-09", [
        'First release']),
]


def parse_version(text: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", text.strip().lstrip("vV").split("-")[0])
    return tuple(int(n) for n in nums) or (0,)


_GIT_HASH: Optional[str] = None


def git_hash() -> str:
    """Short commit hash when running from a git checkout, else an empty string."""
    global _GIT_HASH
    if _GIT_HASH is None:
        _GIT_HASH = ""
        if (SCRIPT_DIR / ".git").exists() and shutil.which("git"):
            try:
                out = subprocess.run(["git", "-C", str(SCRIPT_DIR), "rev-parse", "--short", "HEAD"],
                                     capture_output=True, text=True, timeout=3, check=False)
                if out.returncode == 0:
                    _GIT_HASH = out.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
    return _GIT_HASH


def version_string(full: bool = False) -> str:
    text = f"{APP_VERSION} (build {BUILD_NUMBER})"
    if full:
        text += f" · {RELEASE_CHANNEL} · {BUILD_DATE}"
        if git_hash():
            text += f" · {git_hash()}"
    return text


def install_kind() -> str:
    """flatpak | system (RPM etc.) | git (checkout) | script (loose file)."""
    if os.environ.get("FLATPAK_ID") or Path("/.flatpak-info").exists():
        return "flatpak"
    here = Path(__file__).resolve()
    if (here.parent / ".git").exists():
        return "git"
    if str(here).startswith(("/usr/", "/opt/")):
        return "system"
    return "script"
# Fill these in to personalise Help ▸ About the Developer.
# If "name" is blank, the Photographer / Artist name from your User Profile is used.
DEV_INFO = {
    "name": "S. Hambrick",
    "role": "Photographer & developer",
    "location": "Tennessee",
    "website": "https://github.com/shammer03/ProofMark",
    "email": "",  # GitHub is the only contact; leave blank
    "bio": ("Career Army veteran and lifelong photographer based in Tennessee. I built ProofMark because "
            "nothing on the computer felt like proofing a roll of film the traditional way: laying out "
            "the contact sheet and marking stars, rejects and crops with a grease pencil. ProofMark "
            "brings that workflow to the screen."),
}
THUMB_W, THUMB_H = 450, 320
PREVIEW_W, PREVIEW_H = 1920, 1440

C_BASE = QColor("#0A0A0A")
C_BAR = QColor("#141414")
C_TEXT = QColor("#FFFFFF")
C_AMBER = QColor("#FFA726")
C_AMBER_DIM = QColor(255, 167, 38, 170)
ACCENT_HEX = "#FFA726"
REBATE_SCALE = 1.0


def set_accent(hex_color: str) -> None:
    """Change the amber accent used by painting code and the stylesheet."""
    global C_AMBER, C_AMBER_DIM, ACCENT_HEX
    c = QColor(hex_color)
    if c.isValid():
        ACCENT_HEX = c.name().upper()
        C_AMBER = QColor(c)
        C_AMBER_DIM = QColor(c.red(), c.green(), c.blue(), 170)


def set_rebate_scale(percent: int) -> None:
    global REBATE_SCALE
    REBATE_SCALE = max(0.5, min(2.0, percent / 100.0))
C_FILM = QColor("#050505")
C_GREASE = QColor("#FF3B30")

RAW_EXTS = {".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2", ".raf",
            ".pef", ".srw", ".x3f"}
STD_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"}
ALL_EXTS = RAW_EXTS | STD_EXTS

# Tool identifiers
T_INSPECT = "inspect"
T_STAR = "star"
T_REJECT = "reject"
T_PUSH = "push"
T_PULL = "pull"
T_CROP = "crop"
T_LINE = "line"
T_ARROW = "arrow"
T_RING = "ring"
T_ADJUST = "adjust"
BRUSH_COLORS = [("Toxic Green", "#39FF14"), ("Silver", "#E6E6EA"),
                ("Yellow", "#FFE600"), ("Red", "#FF3B30")]   # best to worst; keys 1-4
DEFAULT_BRUSH_COLOR = "#39FF14"  # the pencil ProofMark starts with (Settings ▸ Contact Sheet)
MARK_COLOR_FALLBACK = "#FF3B30"  # marks saved before wax colours existed were red
# Rating a Star mark gives, by wax colour (Settings ▸ Files & Sync can change these)
DEFAULT_STAR_RATINGS = {"#39FF14": 5, "#E6E6EA": 4, "#FFE600": 3, "#FF3B30": 2}
OLD_STAR_RATINGS = {"#FF3B30": 5, "#39FF14": 5, "#FFE600": 4, "#E6E6EA": 3}  # defaults up to v1.5.0
STAR_RATINGS: dict[str, int] = dict(DEFAULT_STAR_RATINGS)
PEN_STYLES = [("wax", "Wax pencil"), ("china", "China marker"), ("marker", "Felt marker"), ("standard", "Standard")]
PEN_NAMES = dict(PEN_STYLES)
DEFAULT_PEN = "wax"
POINT_TOOLS = {T_STAR, T_REJECT, T_PUSH, T_PULL}   # click places, drag outward sizes
BOX_TOOLS = {T_CROP, T_RING}                      # drag a box; click places a default box
DRAG_TOOLS = {T_LINE, T_ARROW, T_CROP, T_RING}

TOOL_LIST = [
    (T_INSPECT, "◎ Loupe", "V", "Loupe mode  (V / Esc): hover to magnify, click to enlarge. Marking tools are off"),
    (T_STAR, "★ Star", "P", "Star  (* / P)"),
    (T_REJECT, "☒ Reject", "X", "Boxed reject  (X)"),
    (T_PUSH, "+ Push", "+", "Exposure push  (+)"),
    (T_PULL, "− Pull", "-", "Exposure pull  (-)"),
    (T_CROP, "# Crop", "#", "Crop box  (#) — drag a box, then drag its handles to adjust"),
    (T_LINE, "✎ Line", "L", "Freehand grease line  (L)"),
    (T_ARROW, "→ Arrow", "A", "Grease arrow  (A)"),
    (T_RING, "◯ Ring", "R", "Squircle ring  (R) — drag it out, then drag its handles to adjust"),
    (T_ADJUST, "✥ Adjust", "E", "Adjust  (E): select a mark, drag to move, drag handles to resize, Del removes"),
]

BALANCE_TAGS = {
    "D": "Daylight",
    "T": "Tungsten",
    "Pan": "Panchromatic",
    "Ortho": "Orthochromatic",
    "IR": "Infrared",
}

# Barcode alphabet:  '|' wide bar  '!' narrow bar  ' ' wide gap  '.' narrow gap
# NOTE: edge prefixes / DX values are representative and fully editable in the
# Equipment Manager; verify against your own film boxes for archival accuracy.
EMULSION_EDGE_DATA: dict[str, dict[str, Any]] = {
    "Kodak Tri-X 400": {"edge": "KODAK TRI-X 400", "dx": "DX 5063 TX", "iso": 400, "balance": "Pan",
                        "barcode": "|!| |!!| ! |.|!| |!|!| |!! |"},
    "Kodak T-Max 100": {"edge": "KODAK T-MAX 100", "dx": "DX 5052 TMX", "iso": 100, "balance": "Pan",
                        "barcode": "!|! |.|!| ||! |!| !|!| |.|"},
    "Kodak T-Max 400": {"edge": "KODAK T-MAX 400", "dx": "DX 5053 TMY", "iso": 400, "balance": "Pan",
                        "barcode": "|!|! |!| . |!!| |!| ! ||!"},
    "Kodak Portra 160": {"edge": "KODAK PORTRA 160", "dx": "DX 5160 PRT", "iso": 160, "balance": "D",
                         "barcode": "!| |!| ||.| !|! |!| .|!|"},
    "Kodak Portra 400": {"edge": "KODAK PORTRA 400", "dx": "DX 5405 PRT", "iso": 400, "balance": "D",
                         "barcode": "|!! |!|. |!| ||! |.|! |!|"},
    "Kodak Portra 800": {"edge": "KODAK PORTRA 800", "dx": "DX 5800 PRT", "iso": 800, "balance": "D",
                         "barcode": "||! |!| !|! |.| |!!| |!|!"},
    "Kodak Ektar 100": {"edge": "KODAK EKTAR 100", "dx": "DX 5100 EKT", "iso": 100, "balance": "D",
                        "barcode": "!|!| |!| |.|! !|| |!| |!!|"},
    "Kodak Gold 200": {"edge": "KODAK GOLD 200", "dx": "DX 5200 GLD", "iso": 200, "balance": "D",
                       "barcode": "|.|! |!| ||! !|! |!|. |!|"},
    "Cinestill 800T": {"edge": "CINESTILL 800T", "dx": "DX 5800 CST", "iso": 800, "balance": "T",
                       "barcode": "|!|! ||. |!| !|!| |.|! ||"},
    "Cinestill 50D": {"edge": "CINESTILL 50D", "dx": "DX 5050 CSD", "iso": 50, "balance": "D",
                      "barcode": "!||! |!| .|!| |!!| |.|! |"},
    "Ilford HP5 Plus 400": {"edge": "ILFORD HP5 PLUS", "dx": "DX 4005 HP5", "iso": 400, "balance": "Pan",
                            "barcode": "|!| ||! |!|. !|! |!| |.|!"},
    "Ilford FP4 Plus 125": {"edge": "ILFORD FP4 PLUS", "dx": "DX 4125 FP4", "iso": 125, "balance": "Pan",
                            "barcode": "!|! |!!| |.| ||! |!|! |"},
    "Ilford Delta 100": {"edge": "ILFORD DELTA 100", "dx": "DX 4100 DLT", "iso": 100, "balance": "Pan",
                         "barcode": "|.|! !|| |!| ||!| !|! |"},
    "Ilford Delta 400": {"edge": "ILFORD DELTA 400", "dx": "DX 4400 DLT", "iso": 400, "balance": "Pan",
                         "barcode": "|!|. |!! |!| |.|! ||! !|"},
    "Fujifilm Acros 100 II": {"edge": "FUJIFILM ACROS 100", "dx": "DX 6100 ACR", "iso": 100, "balance": "Pan",
                              "barcode": "!|!| ||. |!| |!!| .|!"},
    "Fujifilm Velvia 50": {"edge": "FUJICHROME VELVIA 50", "dx": "DX 6050 RVP", "iso": 50, "balance": "D",
                           "barcode": "|!| !|.| |!!| |!| ||! |."},
    "Fujifilm Provia 100F": {"edge": "FUJICHROME PROVIA 100F", "dx": "DX 6100 RDP", "iso": 100, "balance": "D",
                             "barcode": "!||! |!| |.|! !|!| |!"},
    "Rollei Infrared 400": {"edge": "ROLLEI IR 400", "dx": "DX 7400 IR", "iso": 400, "balance": "IR",
                            "barcode": "|!|! !|| .|!| |!|! ||"},
    "Ilford Ortho Plus 80": {"edge": "ILFORD ORTHO PLUS", "dx": "DX 4080 ORT", "iso": 80, "balance": "Ortho",
                             "barcode": "!|!| |.|! ||! |!| !|"},
}

LENS_MAKERS = [
    "Pentax", "Nikon", "Canon", "Leica", "Zeiss", "Carl Zeiss Jena",
    "Schneider-Kreuznach", "Rodenstock", "Fujinon", "Mamiya", "Hasselblad",
    "Olympus", "Minolta", "Voigtländer", "Sigma", "Tamron", "Tokina",
    "Cooke", "Angénieux", "Wollensak", "Kodak", "Sinar", "Contax", "Yashica",
    "Zenza Bronica", "Chinon", "Sears",
]
LENS_SERIES: dict[str, list[str]] = {
    "Pentax": ["SMC Pentax-M", "SMC Pentax-A", "SMC Pentax", "SMC Pentax-FA",
               "SMC Pentax-67", "SMC Pentax-D FA", "SMC Pentax-A Zoom", "SMC Pentax-A*",
               "Super-Takumar", "Takumar", "SMC Takumar", "Super-Multi-Coated Takumar"],
    "Zenza Bronica": ["Zenzanon-S", "Zenzanon-PS", "Zenzanon-MC"],
    "Chinon": ["Auto", "Auto Chinon"],
    "Sears": ["Auto", "MC Auto"],
    "Yashica": ["Yashinon", "ML", "Yashikor"],
    "Nikon": ["Nikkor", "Nikkor-W", "Nikkor-M", "Nikkor-SW", "Nikkor-AM",
              "AI-S Nikkor", "AF Nikkor", "AF-S Nikkor"],
    "Schneider-Kreuznach": ["Symmar-S", "Symmar", "Apo-Symmar", "Super-Angulon",
                            "Apo-Digitar", "Xenar", "Xenotar", "Tele-Xenar"],
    "Rodenstock": ["Sironar-N", "Sironar-S", "Apo-Sironar", "Grandagon-N",
                   "Apo-Ronar", "Geronar", "Imagon"],
    "Leica": ["Summicron", "Summilux", "Elmar", "Elmarit", "Summaron", "Noctilux"],
    "Zeiss": ["Planar", "Sonnar", "Distagon", "Biogon", "Tessar", "Ultron"],
    "Carl Zeiss Jena": ["Tessar", "Biotar", "Flektogon", "Pancolar"],
    "Fujinon": ["Fujinon-W", "Fujinon-A", "Fujinon-C", "Fujinon-SW"],
    "Mamiya": ["Sekor", "Sekor C", "Sekor Z", "Sekor E"],
    "Canon": ["FD", "New FD", "FL", "EF"],
    "Hasselblad": ["Planar CF", "Sonnar CF", "Distagon CF", "Zeiss Planar T*"],
}

GEAR_VERSION = 2
MOUNT_CHOICES = ["K-mount", "KA-mount", "M42 Screw", "SQ Mount", "TLR", "Fixed", "Other"]

# Original placeholder examples (removed automatically when migrating an old config)
LEGACY_CAMERAS = ["Pentax 67", "Pentax K1000", "Nikon F3", "Hasselblad 500C/M",
                  "Leica M6", "Mamiya RB67", "Toyo 45A (4x5)"]
LEGACY_LENSES = ["Pentax SMC Pentax-M 50mm f/1.7", "Nikon Nikkor 50mm f/1.4",
                 "Schneider-Kreuznach Symmar-S 150mm f/5.6", "Nikon Nikkor-W 150mm f/5.6"]

# Owner's inventory (duplicates merged). (name, mount)
USER_CAMERAS = [
    ("Pentax LX", "KA-mount"), ("Pentax Super-A", "KA-mount"),
    ("Pentax Super Program", "KA-mount"), ("Pentax K1000", "K-mount"),
    ("Pentax Spotmatic SP", "M42 Screw"), ("Pentax ES Spotmatic", "M42 Screw"),
    ("Pentax Spotmatic", "M42 Screw"), ("Yashica Electro 35 GT", "Fixed"),
    ("Yashica Mat EM", "TLR"), ("Minolta Hi-Matic AF", "Fixed"),
    ("Zenza Bronica SQ", "SQ Mount"),
]
USER_LENSES = [
    ("Pentax SMC Pentax-M 50mm f/1.7", "K-mount"),
    ("Pentax SMC Pentax-M 50mm f/1.2", "K-mount"),
    ("Pentax SMC Pentax-M f/2.8", "K-mount"),
    ("Pentax SMC Pentax-A 50mm f/1.7", "KA-mount"),
    ("Pentax SMC Pentax-A* f/1.4", "K-mount"),
    ("Pentax SMC Pentax-A Zoom 35~70mm f/4", "KA-mount"),
    ("Pentax Takumar (Bayonet)", "K-mount"),
    ("Pentax Super-Takumar 50mm f/1.4", "M42 Screw"),
    ("Pentax Super-Takumar 35mm f/3.5", "M42 Screw"),
    ("Pentax Super-Takumar 300mm f/4", "M42 Screw"),
    ("Chinon Auto 50mm f/1.9", "KA-mount"),
    ("Sears Auto 55mm f/1.4", "KA-mount"),
    ("Zenza Bronica Zenzanon-S 80mm f/2.8", "SQ Mount"),
]
DEFAULT_CAMERAS = [n for n, _m in USER_CAMERAS]
DEFAULT_LENSES = [n for n, _m in USER_LENSES]
DEFAULT_MOUNTS = {n: m for n, m in USER_CAMERAS + USER_LENSES}


def natural_key(name: str) -> list[Any]:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def generate_barcode(seed_text: str) -> str:
    """Deterministic ASCII barcode for user-defined stocks."""
    rng = random.Random(zlib.crc32(seed_text.encode("utf-8")))
    out: list[str] = []
    for _ in range(14):
        out.append(rng.choice("||!!!"))
        if rng.random() < 0.6:
            out.append(rng.choice("!|"))
        out.append(rng.choice(" .."))
    return "".join(out).strip()


@dataclass
class Mark:
    """A single grease-pencil mark. Points are normalised to the image rect."""
    kind: str
    pts: list[list[float]]
    seed: int
    size: float = 1.0
    color: str = MARK_COLOR_FALLBACK
    style: str = DEFAULT_PEN

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "pts": [[round(x, 5), round(y, 5)] for x, y in self.pts], "seed": self.seed,
                "size": round(self.size, 3), "color": self.color, "style": self.style}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Mark":
        style = str(d.get("style", DEFAULT_PEN))
        return Mark(str(d["kind"]), [[float(p[0]), float(p[1])] for p in d.get("pts", [])],
                    int(d.get("seed", 1)), float(d.get("size", 1.0)), str(d.get("color", MARK_COLOR_FALLBACK)),
                    style if style in PEN_NAMES else DEFAULT_PEN)


class Frame:
    """One image on the roll."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.name = path.name
        self.thumb: Optional[QPixmap] = None
        self.preview: Optional[QImage] = None
        self.aspect: float = THUMB_W / THUMB_H
        self.marks: list[Mark] = []
        self.error: str = ""  # set when the file could not be decoded
        self.user_rating: Optional[int] = None  # set with the 1-5 keys; None = from the Star marks
        self.note: str = ""                     # darkroom note
        self.rotation: int = 0                  # quarter turns clockwise, display only
        self.label: str = ""                    # colour label: red / yellow / green / blue / purple
        self.thumb0: Optional[QImage] = None    # as decoded, before rotation
        self.preview0: Optional[QImage] = None
        self.pos0: Optional[tuple[QImage, QImage]] = None  # thumb0 / preview0 as a positive
        self.pos_lut: Optional[list[int]] = None           # the levels that made them
        self.edit0: Optional[tuple[QImage, QImage]] = None  # your RapidRAW edit (thumb, preview), when found
        self.edit_path: Optional[Path] = None
        self.edit_source = ""                               # "rapidraw" (its own preview) or "export"

    @property
    def rejected(self) -> bool:
        return any(m.kind == T_REJECT for m in self.marks)

    @property
    def starred(self) -> bool:
        return any(m.kind == T_STAR for m in self.marks)

    @property
    def rating(self) -> int:
        """-1 rejected, else 0-5: the keyboard rating, or the best Star by its wax colour."""
        if self.rejected:
            return -1
        if self.user_rating is not None:
            return self.user_rating
        return max((STAR_RATINGS.get(m.color.upper(), 5) for m in self.marks if m.kind == T_STAR), default=0)

    def extras(self) -> dict[str, Any]:
        """Per-frame data besides marks, as stored in .pmdata and the session."""
        return {"user_rating": self.user_rating, "note": self.note, "rotation": self.rotation, "label": self.label}

    def apply_extras(self, d: dict[str, Any]) -> None:
        r = d.get("user_rating")
        self.user_rating = int(r) if isinstance(r, (int, float)) and 0 <= r <= 5 else None
        self.note = str(d.get("note") or "")
        self.rotation = int(d.get("rotation") or 0) % 4
        label = str(d.get("label") or "")
        self.label = label if label in LABEL_COLORS else ""

    @property
    def sidecar(self) -> Path:
        return pm_sidecar_path(self.path)


NUMBER_STYLES = [("edge", "Film edge  (12A)"), ("edge0", "Film edge, two digits  (01A)"),
                 ("simple", "Simple  (#12)"), ("none", "No frame numbers")]
NUMBERING = {"style": "edge", "start": 1}  # set from Settings ▸ Contact Sheet
LABEL_COLORS = {"red": "#E5484D", "yellow": "#F5D90A", "green": "#46A758", "blue": "#3E63DD", "purple": "#8E4EC6"}


def format_frame_number(n: int) -> str:
    style = NUMBERING.get("style", "edge")
    if style == "none":
        return ""
    if style == "simple":
        return f"#{n:02d}"
    return f"{n:02d}A" if style == "edge0" else f"{n}A"


_BRANDS = {"kodak", "fujifilm", "fuji", "ilford", "cinestill", "rollei", "agfa", "foma", "fomapan", "lomography",
           "kentmere", "adox", "harman", "fujichrome", "plus", "ii", "film", "the"}


def iso_text(iso: int, push: int = 0) -> str:
    """'ISO 400', or 'ISO 400+, pushed +1' / 'ISO 400-, pulled -1' for film developed off box speed."""
    if not push:
        return f"ISO {iso}"
    return f"ISO {iso}{'+' if push > 0 else '-'}, {'pushed' if push > 0 else 'pulled'} {push:+d}"


def parse_folder_info(name: str, film_names: list[str],
                      aliases: Optional[dict[str, list[str]]] = None) -> tuple[str, str]:
    """(shot date "YYYY-MM-DD", film) read from a roll folder name like 2026-08-20_Kodak-Portra-400.

    A film's own aliases (archive codes such as "LomoColor92") win outright; "Ektacolor400" counts as
    "ektacolor" + "400", so a listed film beats a lab's wrong name later in the folder name."""
    date = ""
    m = re.search(r"(19|20)\d\d[-_. ]?(0[1-9]|1[0-2])[-_. ]?(0[1-9]|[12]\d|3[01])", name)
    if m:
        digits = re.sub(r"\D", "", m.group(0))
        date = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    parts = [w for w in re.split(r"[\s_\-.]+", name.lower().replace("'", "")) if w]
    for film, names in (aliases or {}).items():
        if any(a.lower().replace("'", "") in parts for a in names if a.strip()):
            return date, film
    words = set(parts)
    for w in parts:  # ektacolor400 → ektacolor, 400
        words.update(x for x in re.findall(r"[a-z]+|\d+", w) if x)
    best, best_score = "", 0.0
    for film in film_names:
        need = [w for w in re.split(r"[\s\-]+", film.lower().replace("'", "")) if w and w not in _BRANDS]
        names = [w for w in need if not w.isdigit()]       # gold, portra, hp5, 320t, tri, x ...
        hit = [w for w in names if w in words and (len(w) >= 3 or any(c.isdigit() for c in w) or len(names) > 1)]
        if not hit:  # an ISO number alone never identifies a film
            continue
        score = 2 * len(hit) + sum(1 for w in need if w.isdigit() and w in words) - 0.5 * (len(names) - len(hit))
        if score > best_score:
            best, best_score = film, score
    return date, best


class Roll:
    """A folder of frames plus its equipment, roll info, frame order and hidden frames."""

    def __init__(self, folder: Path, film: str, camera: str, lens: str) -> None:
        self.folder = folder
        self.film = film
        self.camera = camera
        self.lens = lens
        try:
            info = json.loads(self.note_file.read_text(encoding="utf-8"))
            info = info if isinstance(info, dict) else {}
        except (OSError, ValueError):
            info = {}
        self.title = str(info.get("title") or "")
        self.shot_date = str(info.get("shot_date") or "")
        self.lab = str(info.get("lab") or "")
        self.note = str(info.get("note") or "")
        self.keywords = [str(k) for k in info.get("keywords") or [] if str(k).strip()]
        self.positive = bool(info.get("positive"))  # scanned negatives shown as positives
        # Gear chosen for this roll is kept with the roll, so reopening it never falls back to a guess.
        self.film = str(info.get("film") or film)
        self.camera = str(info.get("camera") or camera)
        self.lens = str(info.get("lens") or lens)
        self.push = int(info.get("push") or 0)  # stops pushed (+) or pulled (-) in development
        files = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in ALL_EXTS]
        files.sort(key=lambda p: natural_key(p.name))
        extra = [Path(x) for x in info.get("extra") or []]
        files += [x for x in extra if x.is_file() and x.suffix.lower() in ALL_EXTS and x.parent != folder]
        self.frames: list[Frame] = [Frame(p) for p in files]
        # Display order and hidden frames are kept by file key, so they survive files being added.
        pos = {k: n for n, k in enumerate(info.get("order") or [])}
        self.order = sorted(range(len(self.frames)), key=lambda i: (pos.get(self.key(i), 10 ** 6), i))
        hidden = set(info.get("hidden") or [])
        self.hidden = {i for i in range(len(self.frames)) if self.key(i) in hidden}
        self._load_cull_state(info)

    def _load_cull_state(self, info: dict[str, Any]) -> None:
        """The order before Group Similar (None = not grouped) and the star round in progress."""
        ug = info.get("ungrouped")
        self.ungrouped: Optional[list[str]] = [str(k) for k in ug] if isinstance(ug, list) else None
        rd = info.get("round")
        self.round_state: dict[str, Any] = rd if isinstance(rd, dict) else {}

    def cull_state(self) -> dict[str, Any]:
        return {"ungrouped": self.ungrouped, "round": self.round_state or None}

    @property
    def note_file(self) -> Path:
        return self.folder / ".proofmark-roll.json"

    def key(self, i: int) -> str:
        p = self.frames[i].path
        return p.name if p.parent == self.folder else str(p)

    @property
    def display_title(self) -> str:
        return self.title or self.folder.name

    def number(self, i: int) -> int:
        """Frame number: position in the roll's order, hidden frames skipped."""
        shown = [j for j in self.order if j not in self.hidden]
        return (shown.index(i) if i in shown else len(shown)) + int(NUMBERING.get("start", 1))

    def label(self, i: int) -> str:
        return format_frame_number(self.number(i)) if i not in self.hidden else "—"

    def add_files(self, paths: list[Path]) -> list[int]:
        have = {fr.path.resolve() for fr in self.frames}
        new = []
        for p in paths:
            if p.is_file() and p.suffix.lower() in ALL_EXTS and p.resolve() not in have:
                self.frames.append(Frame(p))
                self.order.append(len(self.frames) - 1)
                new.append(len(self.frames) - 1)
                have.add(p.resolve())
        return new

    def save_info(self) -> None:
        try:
            atomic_write_json(self.note_file, {
                "version": 2, "title": self.title, "shot_date": self.shot_date, "lab": self.lab,
                "note": self.note, "keywords": self.keywords, "positive": self.positive,
                "film": self.film, "camera": self.camera, "lens": self.lens, "push": self.push,
                "order": [self.key(i) for i in self.order], "hidden": sorted(self.key(i) for i in self.hidden),
                "extra": [str(fr.path) for fr in self.frames if fr.path.parent != self.folder], **self.cull_state()})
        except OSError:
            pass

    save_note = save_info

    def load_sidecar_marks(self) -> None:
        for fr in self.frames:
            # ProofMark <= 1.1.1 kept its marks in <image>.rrdata, the file RapidRAW owns;
            # read them from there until the next sync moves them into <image>.pmdata.
            for path in (fr.sidecar, rr_sidecar_path(fr.path)):
                try:
                    if path.exists():
                        data = json.loads(path.read_text(encoding="utf-8"))
                        if isinstance(data, dict) and "marks" in data:
                            fr.marks = [Mark.from_dict(m) for m in data["marks"]]
                            if path == fr.sidecar:
                                fr.apply_extras(data)
                            break
                except (OSError, ValueError, KeyError, TypeError):
                    continue

    def apply_marks(self, table: dict[str, list[dict[str, Any]]],
                    extras: Optional[dict[str, dict[str, Any]]] = None) -> None:
        for fr in self.frames:
            if fr.name in table:
                try:
                    fr.marks = [Mark.from_dict(m) for m in table[fr.name]]
                except (KeyError, TypeError, ValueError):
                    continue
            if extras and isinstance(extras.get(fr.name), dict):
                fr.apply_extras(extras[fr.name])

    def marks_table(self) -> dict[str, list[dict[str, Any]]]:
        return {fr.name: [m.to_dict() for m in fr.marks] for fr in self.frames if fr.marks}

    def extras_table(self) -> dict[str, dict[str, Any]]:
        return {fr.name: fr.extras() for fr in self.frames
                if fr.user_rating is not None or fr.note or fr.rotation or fr.label}

    # A roll is its frames' own source. A job (JobRoll) answers these from each frame's real roll,
    # so film, gear and sidecar data always come from where the photo actually lives.
    def source_of(self, fr: Frame) -> "Roll":
        return self

    def frame_film(self, i: int) -> str:
        return self.film

    def frame_positive(self, fr: Frame) -> bool:
        return self.positive

    def caption(self, i: int) -> str:
        """Extra words beside a frame's name in Compare (a job names the frame's roll and film)."""
        return ""


def prepare_roll(cfg: "ConfigStore", folder: Path, film: str = "", camera: str = "", lens: str = "") -> Roll:
    """A roll as ProofMark opens it: saved gear first, else a film in the folder name, else your defaults."""
    prof = cfg.profile
    roll = Roll(folder, film, camera or prof.get("camera", ""), lens or prof.get("lens", ""))
    guess_date, guess_film = parse_folder_info(folder.name, [f["name"] for f in cfg.films],
                                               {f["name"]: list(f.get("aliases") or []) for f in cfg.films})
    if not roll.film:  # no film saved for this roll: a listed film in the folder name, else your default
        roll.film = guess_film or prof.get("film", "")
    if not roll.shot_date:
        roll.shot_date = guess_date
    return roll


JOB_FILE = ".proofmark-job.json"
JOB_RULES = [("rated", "Stars & ratings (1 ★ and up)"), ("3up", "3 ★ and up"),
             ("norejects", "Every frame except rejects")]


def is_job_folder(folder: Path) -> bool:
    return (folder / JOB_FILE).is_file()


def roll_tag(folder: Path) -> str:
    """Short name for a roll on a job's film strip: "063" for 2026-063_…, else the folder name."""
    m = re.match(r"^\d{4}-(\d{2,4})(?:\D|$)", folder.name)
    return m.group(1) if m else folder.name[:10]


class JobRoll(Roll):
    """
    A job: the chosen frames of several rolls on one sheet (e.g. every starred frame of a 5-roll shoot).

    Frames are not copied. Each Frame object belongs to its real roll and is shared with that roll's
    tab when both are open, so a star given here is the same star there. Sidecars are written next to
    the photo with its own roll's film and gear. The job keeps only its own file, <job folder>/.proofmark-job.json:
    title, notes, which rolls, the rule for which frames, and the job's frame order (by full path).
    """

    def __init__(self, folder: Path, get_source: Callable[[Path], Roll]) -> None:
        self.folder = folder
        try:
            info = json.loads(self.note_file.read_text(encoding="utf-8"))
            info = info if isinstance(info, dict) else {}
        except (OSError, ValueError):
            info = {}
        self.info = info
        self.title = str(info.get("title") or folder.name)
        self.shot_date = str(info.get("shot_date") or "")
        self.note = str(info.get("note") or "")
        self.client = str(info.get("client") or "")
        self.lab = ""
        self.keywords: list[str] = []
        self.positive = False
        self.camera = self.lens = ""
        self.push = 0
        self.rule = str(info.get("rule") or "rated")
        if self.rule not in dict(JOB_RULES):
            self.rule = "rated"
        self.source_folders = [Path(x) for x in info.get("rolls") or []]
        self.pinned = [Path(x) for x in info.get("pinned") or []]
        self.get_source = get_source
        self.sources: dict[str, Roll] = {}      # resolved roll folder -> its Roll (shared with an open tab)
        self._src: dict[int, tuple[Roll, int]] = {}  # id(frame) -> (its roll, index there)
        self.frames = []
        self.order = []
        self.hidden = set()
        self.missing: list[str] = []            # rolls that could not be found (unplugged drive…)
        self._load_cull_state(info)
        self.gather(list(info.get("order") or []), set(info.get("hidden") or []))

    @property
    def note_file(self) -> Path:
        return self.folder / JOB_FILE

    def _source(self, folder: Path) -> Optional[Roll]:
        key = str(folder.resolve())
        if key not in self.sources:
            if not folder.is_dir():
                return None
            self.sources[key] = self.get_source(folder)
        return self.sources[key]

    def gather(self, order: Optional[list[str]] = None, hidden: Optional[set[str]] = None) -> list[int]:
        """
        Collect the frames the rule picks from every roll (plus photos added by hand). Frames already in
        the job stay, so nothing vanishes from under you mid-cull; returns the indices of new frames.
        """
        if order is None:
            order = [self.key(i) for i in self.order]
        if hidden is None:
            hidden = {self.key(i) for i in self.hidden}
        have = {str(fr.path.resolve()) for fr in self.frames}
        pinned = {str(p.resolve()) for p in self.pinned if p.exists()}
        new: list[int] = []
        self.missing = []

        def take(src: Roll, j: int) -> None:
            fr = src.frames[j]
            real = str(fr.path.resolve())
            if real in have:
                return
            have.add(real)
            self._src[id(fr)] = (src, j)
            self.frames.append(fr)
            new.append(len(self.frames) - 1)

        for folder in self.source_folders:
            src = self._source(folder)
            if src is None:
                self.missing.append(str(folder))
                continue
            for j in src.order:
                fr = src.frames[j]
                if str(fr.path.resolve()) in pinned or frame_passes(fr, self.rule):
                    take(src, j)
        for p in self.pinned:  # photos added by hand, from any folder
            if not p.is_file():
                continue
            src = self._source(p.parent)
            if src is None:
                continue
            for j, fr in enumerate(src.frames):
                if fr.path.resolve() == p.resolve():
                    take(src, j)
        if new and len(new) == len(self.frames):  # first gathering: the saved order, if any
            pos = {k: n for n, k in enumerate(order)}
            self.order = sorted(range(len(self.frames)), key=lambda i: (pos.get(self.key(i), 10 ** 6), i))
            self.hidden = {i for i in range(len(self.frames)) if self.key(i) in hidden}
        else:
            self.order += new
        return new

    def key(self, i: int) -> str:
        return str(self.frames[i].path)

    @property
    def display_title(self) -> str:
        return self.title or self.folder.name

    def source_of(self, fr: Frame) -> Roll:
        src = self._src.get(id(fr))
        return src[0] if src else self

    def frame_film(self, i: int) -> str:
        return self.source_of(self.frames[i]).film

    def frame_positive(self, fr: Frame) -> bool:
        src = self.source_of(fr)
        return src.positive if src is not self else False

    def source_label(self, i: int) -> str:
        src, j = self._src.get(id(self.frames[i]), (self, -1))
        return src.label(j) if src is not self and 0 <= j < len(src.frames) else "?"

    def label(self, i: int) -> str:
        """On a job's film strip: the frame's roll and its number there, e.g. "063·14"."""
        src = self.source_of(self.frames[i])
        return f"{roll_tag(src.folder)}·{self.source_label(i)}"

    def caption(self, i: int) -> str:
        src = self.source_of(self.frames[i])
        return "  ·  ".join(x for x in (src.display_title if src.title else src.folder.name, src.film) if x)

    @property
    def film(self) -> str:  # for the printed header: every film in the job
        films: list[str] = []
        for src in self.sources.values():
            if src.film and src.film not in films:
                films.append(src.film)
        return " / ".join(films)

    @film.setter
    def film(self, _value: str) -> None:  # a job has no film of its own; each frame keeps its roll's
        pass

    def add_files(self, paths: list[Path]) -> list[int]:
        for p in paths:
            if p.is_file() and p.suffix.lower() in ALL_EXTS and all(p.resolve() != q.resolve() for q in self.pinned):
                self.pinned.append(p)
        return self.gather()

    def save_info(self) -> None:
        """Writes only the job's own file, never anything in a roll folder."""
        try:
            atomic_write_json(self.note_file, {
                "version": 1, "kind": "proofmark-job", "title": self.title, "client": self.client,
                "shot_date": self.shot_date, "note": self.note, "rule": self.rule,
                "rolls": [str(f) for f in self.source_folders], "pinned": [str(p) for p in self.pinned],
                "order": [self.key(i) for i in self.order], "hidden": sorted(self.key(i) for i in self.hidden),
                **self.cull_state()})
        except OSError:
            pass

    save_note = save_info

    def marks_table(self) -> dict[str, list[dict[str, Any]]]:
        return {str(fr.path): [m.to_dict() for m in fr.marks] for fr in self.frames if fr.marks}

    def extras_table(self) -> dict[str, dict[str, Any]]:
        return {str(fr.path): fr.extras() for fr in self.frames
                if fr.user_rating is not None or fr.note or fr.rotation or fr.label}

    def apply_marks(self, table: dict[str, list[dict[str, Any]]],
                    extras: Optional[dict[str, dict[str, Any]]] = None, only: Optional[set[str]] = None) -> None:
        """Session marks by full path; `only` limits them to rolls this job read from disk itself."""
        for fr in self.frames:
            key = str(fr.path)
            src = self.source_of(fr)
            if only is not None and str(src.folder.resolve()) not in only:
                continue
            if key in table:
                try:
                    fr.marks = [Mark.from_dict(m) for m in table[key]]
                except (KeyError, TypeError, ValueError):
                    continue
            if extras and isinstance(extras.get(key), dict):
                fr.apply_extras(extras[key])


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


# ── Non-destructive metadata: originals are never written to ────────────────
# ProofMark keeps its own data in <image>.pmdata. Artist, copyright and film / gear notes go into
# the "exif" map of RapidRAW's <image>.rrdata sidecar, which RapidRAW applies when it exports.

def pm_sidecar_path(image: Path) -> Path:
    return image.with_name(image.name + ".pmdata")


def rr_sidecar_path(image: Path) -> Path:
    return image.with_name(image.name + ".rrdata")


# EXIF tag id -> key RapidRAW uses in its "exif" map (kamadak-exif tag names).
RR_EXIF_KEYS = {
    0x010E: "ImageDescription", 0x010F: "Make", 0x0110: "Model", 0x0131: "Software", 0x0132: "DateTime",
    0x013B: "Artist", 0x8298: "Copyright", 0x829A: "ExposureTime", 0x829D: "FNumber",
    0x8827: "PhotographicSensitivity", 0x9003: "DateTimeOriginal", 0x9004: "DateTimeDigitized",
    0x9204: "ExposureBiasValue", 0x920A: "FocalLength", 0xA405: "FocalLengthIn35mmFilm",
    0xA433: "LensMake", 0xA434: "LensModel",
}
# exiftool names (used for RAW files) that differ from RapidRAW's
_EXIFTOOL_RENAMES = {"ISO": "PhotographicSensitivity", "ExposureCompensation": "ExposureBiasValue",
                     "ModifyDate": "DateTime", "CreateDate": "DateTimeDigitized"}


def _rr_format(key: str, value: Any) -> str:
    """Format a value the way RapidRAW displays it (e.g. "1/125 s", "f/2.8", "50 mm")."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if isinstance(value, tuple):
        value = value[0] if value else ""
    if isinstance(value, str):
        return value.replace("\x00", "").strip()  # dates stay "YYYY:MM:DD hh:mm:ss", as RapidRAW stores them
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    if key == "ExposureTime":
        return f"1/{round(1 / num)} s" if 0 < num < 1 else f"{num:g} s"
    if key == "FNumber":
        return f"f/{num:g}"
    if key == "FocalLength":
        return f"{num:g} mm"
    return f"{num:g}"


def read_rr_exif(image: Path) -> Optional[dict[str, str]]:
    """The image's own EXIF keyed like RapidRAW's map. {} = no EXIF; None = couldn't be read."""
    out: dict[str, str] = {}
    try:
        if image.suffix.lower() in RAW_EXTS:
            tool = shutil.which("exiftool")
            if not tool:
                return None
            res = subprocess.run([tool, "-j", "-n", "-EXIF:all", str(image)],
                                 capture_output=True, text=True, timeout=30, check=False)
            if res.returncode != 0:
                return None
            rows = json.loads(res.stdout or "[]")
            wanted = set(RR_EXIF_KEYS.values())
            for name, value in (rows[0] if rows else {}).items():
                key = _EXIFTOOL_RENAMES.get(name, name)
                if key in wanted:
                    out[key] = _rr_format(key, value)
            if not out:
                return None  # every real RAW file has EXIF: exiftool couldn't read this one
        else:
            with Image.open(image) as img:
                exif = img.getexif()
                tags = dict(exif)
                tags.update(exif.get_ifd(0x8769))
            for tag, key in RR_EXIF_KEYS.items():
                if tag in tags:
                    out[key] = _rr_format(key, tags[tag])
    except (OSError, ValueError, subprocess.SubprocessError, IndexError):
        return None
    return {k: v for k, v in out.items() if v}


# Marks that become RapidRAW tags ("user:" is RapidRAW's prefix for your own tags; "color:" is its labels).
MARK_TAGS = {T_STAR: "user:star", T_REJECT: "user:rejected", T_PUSH: "user:push", T_PULL: "user:pull",
             T_CROP: "user:crop"}


def rapidraw_rating_change(fr: "Frame") -> Optional[int]:
    """
    The star rating you gave this photo in RapidRAW since ProofMark last wrote one, or None.
    RapidRAW still showing what ProofMark wrote (or nothing at all) is not a change.
    """
    rr = rr_sidecar_path(fr.path)
    if fr.rejected or not rr.exists():
        return None
    try:
        data = json.loads(rr.read_text(encoding="utf-8"))
        rating = int(data.get("rating") or 0) if isinstance(data, dict) else -1
    except (OSError, ValueError, TypeError):
        return None
    if not 0 <= rating <= 5 or rating == max(0, fr.rating):
        return None
    owned: Any = None
    try:
        pmd = json.loads(pm_sidecar_path(fr.path).read_text(encoding="utf-8"))
        owned = (pmd.get("rapidraw") or {}).get("rating") if isinstance(pmd, dict) else None
    except (OSError, ValueError, AttributeError):
        pass
    if owned is not None and str(owned) == str(rating):
        return None  # RapidRAW still has ProofMark's rating: a change made here is on its way there
    if owned is None and rating == 0:
        return None
    return rating


def _owned_rating_ok(current: Any, owned: Any) -> bool:
    """ProofMark may set a rating only if there is none yet, or it is still the one ProofMark set."""
    return current in (None, 0, "0", "") or (owned is not None and str(current) == str(owned))


def merge_rapidraw(image: Path, exif_values: dict[str, str], rating: int, tags: set[str],
                   owned: dict[str, Any], label: str = "") -> Optional[dict[str, Any]]:
    """
    Merge ProofMark's data into RapidRAW's <image>.rrdata, keeping everything else in the file:
    `exif_values` into its "exif" map, `rating` (0-5) and `tags`. Each field is only written when it
    is empty or still holds what ProofMark wrote last time (`owned`), so anything you change in
    RapidRAW wins. Returns what ProofMark now owns, or None if the sidecar was left alone (unreadable).
    """
    path = rr_sidecar_path(image)
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None  # never overwrite a sidecar we can't parse
        if not isinstance(data, dict):
            return None
        if "marks" in data and "adjustments" not in data:
            data = {}  # written by ProofMark <= 1.1.1; its marks now live in .pmdata
    before = json.dumps(data, sort_keys=True)
    new_owned: dict[str, Any] = {"exif": {}, "rating": None, "tags": []}

    exif = data.get("exif")
    if not isinstance(exif, dict):
        # RapidRAW shows this map instead of the file's EXIF once it exists, so start from the file's.
        # If the file's EXIF can't be read, leave the map out: RapidRAW fills it in itself.
        exif = read_rr_exif(image)
    if exif is not None:
        old = owned.get("exif") or {}
        for key, value in exif_values.items():
            current = str(exif.get(key, "")).replace('"', "").strip()
            if value and (not current or current == "..." or current.startswith("0x") or current == old.get(key)):
                exif[key] = value
                new_owned["exif"][key] = value

    current_rating = data.get("rating", 0)
    if _owned_rating_ok(current_rating, owned.get("rating")):
        data["rating"] = rating
        new_owned["rating"] = rating or None
    elif str(current_rating) == str(rating):  # taken from RapidRAW, or both agree: ProofMark may change it later
        new_owned["rating"] = rating or None

    current_tags = [t for t in (data.get("tags") or []) if isinstance(t, str)]
    ours = set(owned.get("tags") or [])
    if label:  # RapidRAW shows one colour label: only add ours if you haven't set one there
        if not any(t.startswith("color:") and t not in ours for t in current_tags):
            tags = tags | {f"color:{label}"}
    kept = [t for t in current_tags if not (t in ours and t not in tags)]  # drop our tags for removed marks
    added = sorted(t for t in tags if t not in kept)
    new_owned["tags"] = sorted((ours & tags & set(kept)) | set(added))
    final_tags = sorted(set(kept) | set(added))
    if final_tags or data.get("tags"):
        data["tags"] = final_tags or None

    anything = new_owned["exif"] or new_owned["rating"] or new_owned["tags"]
    if not path.exists() and not anything:
        return new_owned  # nothing to hand over: don't create a sidecar
    data.setdefault("version", 1)
    data.setdefault("rating", 0)
    data.setdefault("adjustments", None)
    if exif is not None and (exif or "exif" in data):
        data["exif"] = exif
    if json.dumps(data, sort_keys=True) != before:
        atomic_write_json(path, data)
    return new_owned


_XMP_RATING_ATTR = re.compile(r'xmp:Rating\s*=\s*"([^"]*)"')
_XMP_RATING_TAG = re.compile(r"<xmp:Rating\s*>([^<]*)</xmp:Rating>")


def merge_xmp_prop(xmp: Path, prop: str, value: str, owned: Any) -> tuple[bool, Any]:
    """
    Update xmp:<prop> (Rating, or Label for a Lightroom colour label) in another app's .xmp,
    leaving the rest of the file as it is. Only replaces a value that is unset, empty / 0, or still
    the one ProofMark wrote. Returns (file changed, value ProofMark now owns).
    """
    text = xmp.read_text(encoding="utf-8", errors="replace")
    attr = re.compile(rf'xmp:{prop}\s*=\s*"([^"]*)"')
    tag = re.compile(rf"<xmp:{prop}\s*>([^<]*)</xmp:{prop}>")
    m = attr.search(text) or tag.search(text)
    current = m.group(1).strip() if m else None
    empty = "0" if prop == "Rating" else ""
    if not (current in (None, "", empty) or (owned is not None and current == str(owned))):
        return False, None
    if (current or empty) == value:
        return False, (value if value != empty else None)
    if attr.search(text):
        text = attr.sub(f'xmp:{prop}="{value}"', text, count=1)
    elif tag.search(text):
        text = tag.sub(f"<xmp:{prop}>{value}</xmp:{prop}>", text, count=1)
    elif value == empty:
        return False, None
    elif "</rdf:Description>" in text:
        i = text.rfind("</rdf:Description>")
        ns = "" if "xmlns:xmp=" in text else ' xmlns:xmp="http://ns.adobe.com/xap/1.0/"'
        text = text[:i] + f" <xmp:{prop}{ns}>{value}</xmp:{prop}>\n" + text[i:]
    else:
        return False, None
    tmp = xmp.with_name(xmp.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, xmp)
    return True, (value if value != empty else None)


def merge_xmp_rating(xmp: Path, rating: int, owned: Any) -> tuple[bool, Any]:
    changed, now = merge_xmp_prop(xmp, "Rating", str(rating), None if owned is None else str(owned))
    return changed, (int(now) if now not in (None, "") else None)


DEFAULT_SETTINGS: dict[str, Any] = {
    "font_family": "", "font_size": 10, "ui_scale": 100, "accent": "#FFA726",
    "menu_mode": "top", "toolbar_area": "top", "rebate_scale": 100,
    "default_columns": 6, "hover_loupe": True,
    "show_edits": True, "edits_folder": "",
    "autosave_secs": 4, "sync_mode": "auto", "sync_delay": 2, "rapidraw_exif": True, "xmp_sync": True,
    "star_ratings": dict(DEFAULT_STAR_RATINGS), "brush_color": DEFAULT_BRUSH_COLOR, "print_marks": False, "tray_icon": True,
    "sideways_verticals": True, "number_style": "edge", "number_start": 1,
    "export_mode": "ask", "export_folder": str(Path.home() / "Pictures" / "Contact Sheets"),
    "export_format": "jpg", "export_size": 8000, "export_fullres": False,
    "histogram": False, "clipping": False, "peaking": False, "toolbar_style": "icons",
    "print_direct": False, "print_ink_saver": False, "print_header": True,
    "auto_update_check": True, "update_repo": "",
}


SYNC_MODES = [("auto", "Auto-sync"), ("close", "Sync on close"), ("manual", "Manual only")]
SYNC_MODE_NAMES = dict(SYNC_MODES)


class ConfigStore:
    """Persistent equipment inventory + user profile (~/.config/proofmark/config.json)."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = self._defaults()
        self.renames: list[tuple[str, str, str]] = []  # (kind, old, new) pending for open rolls
        self.load()
        self._migrate_gear()
        self._migrate_star_ratings()

    @staticmethod
    def _defaults() -> dict[str, Any]:
        films = []
        for name, meta in EMULSION_EDGE_DATA.items():
            films.append({"name": name, "iso": meta["iso"], "balance": meta["balance"],
                          "edge": meta["edge"], "dx": meta["dx"], "barcode": meta["barcode"],
                          "favorite": False})
        return {
            "films": films,
            "cameras": list(DEFAULT_CAMERAS),
            "lenses": list(DEFAULT_LENSES),
            "mounts": dict(DEFAULT_MOUNTS),
            "gear_version": GEAR_VERSION,
            "desktop_shortcut_made": False,
            "profile": {"artist": "", "copyright": "", "film": "", "camera": "", "lens": ""},
            "last_import_parent": str(Path.home() / "Pictures"),
        }

    def load(self) -> None:
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            for key, value in loaded.items():
                self.data[key] = value
            self.data["gear_version"] = loaded.get("gear_version", 0)
        except (OSError, ValueError):
            pass

    def _migrate_gear(self) -> None:
        """Replace the original placeholder gear with the owner's inventory (keeps custom additions)."""
        if self.data.get("gear_version", 0) >= GEAR_VERSION:
            return
        for key, legacy, mine in (("cameras", LEGACY_CAMERAS, DEFAULT_CAMERAS),
                                  ("lenses", LEGACY_LENSES, DEFAULT_LENSES)):
            kept = [x for x in self.data.get(key, []) if x not in legacy]
            self.data[key] = kept + [x for x in mine if x not in kept]
        mounts = self.data.setdefault("mounts", {})
        for name, mount in DEFAULT_MOUNTS.items():
            mounts.setdefault(name, mount)
        for k in ("camera", "lens"):
            if self.profile.get(k) in LEGACY_CAMERAS + LEGACY_LENSES:
                self.profile[k] = ""
        self.data["gear_version"] = GEAR_VERSION
        self.save()

    def _migrate_star_ratings(self) -> None:
        """Untouched old star ratings move to the new Green 5 → Red 2 scale; custom ones are kept."""
        settings = self.data.setdefault("settings", {})
        saved = settings.get("star_ratings")
        if isinstance(saved, dict) and {str(k).upper(): v for k, v in saved.items()} == OLD_STAR_RATINGS:
            settings["star_ratings"] = dict(DEFAULT_STAR_RATINGS)
            self.save()

    @property
    def mounts(self) -> dict[str, str]:
        return self.data.setdefault("mounts", {})

    @property
    def favs(self) -> list[str]:
        return self.data.setdefault("fav_gear", [])

    def is_fav(self, name: str) -> bool:
        return name in self.favs

    def is_favorite(self, kind: str, name: str) -> bool:
        if kind == "film":
            return bool(self.film_meta(name).get("favorite", False))
        return self.is_fav(name)

    def toggle_favorite(self, kind: str, name: str) -> bool:
        """Pin / unpin an item. Returns the new favorite state."""
        if kind == "film":
            for f in self.films:
                if f["name"] == name:
                    f["favorite"] = not f.get("favorite", False)
                    self.save()
                    return bool(f["favorite"])
            return False
        if name in self.favs:
            self.favs.remove(name)
            state = False
        else:
            self.favs.append(name)
            state = True
        self.save()
        return state

    def sorted_gear(self, items: list[str]) -> list[str]:
        return sorted(items, key=lambda s: (s not in self.favs, s.lower()))

    def note_rename(self, kind: str, old: str, new: str) -> None:
        if kind != "film":
            if old in self.mounts:
                self.mounts[new] = self.mounts.pop(old)
            if old in self.favs:
                self.favs[self.favs.index(old)] = new
        if self.profile.get(kind) == old:
            self.profile[kind] = new
        self.renames.append((kind, old, new))

    def setting(self, key: str) -> Any:
        settings = self.data.setdefault("settings", {})
        if key == "sync_mode" and "sync_mode" not in settings and "sync_enabled" in settings:
            # 1.2.0 had two switches; map them onto the three sync modes
            settings["sync_mode"] = ("auto" if settings.get("sync_enabled", True)
                                     else "close" if settings.get("sync_on_exit", True) else "manual")
        return settings.get(key, DEFAULT_SETTINGS[key])

    def set_setting(self, key: str, value: Any) -> None:
        self.data.setdefault("settings", {})[key] = value

    def forget_gear(self, name: str) -> None:
        self.mounts.pop(name, None)
        if name in self.favs:
            self.favs.remove(name)

    def save(self) -> None:
        try:
            atomic_write_json(CONFIG_FILE, self.data)
        except OSError:
            pass

    # -- accessors -----------------------------------------------------------
    @property
    def films(self) -> list[dict[str, Any]]:
        return self.data["films"]

    @property
    def cameras(self) -> list[str]:
        return self.data["cameras"]

    @property
    def lenses(self) -> list[str]:
        return self.data["lenses"]

    @property
    def profile(self) -> dict[str, str]:
        return self.data["profile"]

    def sorted_films(self) -> list[dict[str, Any]]:
        return sorted(self.films, key=lambda f: (not f.get("favorite", False), f["name"].lower()))

    def film_meta(self, name: str) -> dict[str, Any]:
        for f in self.films:
            if f["name"] == name:
                return f
        return {"name": name, "iso": 400, "balance": "Pan", "edge": name.upper(),
                "dx": "DX 0000", "barcode": generate_barcode(name), "favorite": False}


def fit_rect(box: QRectF, aspect: float) -> QRectF:
    """Largest rect of `aspect` (w/h) centred inside `box`."""
    if box.height() <= 0 or box.width() <= 0:
        return QRectF(box)
    if box.width() / box.height() > aspect:
        h = box.height()
        w = h * aspect
    else:
        w = box.width()
        h = w / aspect
    return QRectF(box.center().x() - w / 2, box.center().y() - h / 2, w, h)


# Like grease on a real contact sheet, marks may cover the whole frame (the film around the photo and
# the edge numbers) and run a little onto the neighbouring frames: this share of the frame's size.
MARK_OVERLAP = 0.05
Limits = tuple[float, float, float, float]  # left, top, right, bottom in photo units (0-1 = the photo)
FREE: Limits = (-2.0, -2.0, 3.0, 3.0)


def mark_reach(cell: QRectF) -> QRectF:
    """Where a frame's marks may be seen: its whole cell plus a little of the frames around it."""
    m = MARK_OVERLAP * min(cell.width(), cell.height())
    return cell.adjusted(-m, -m, m, m)


def reach_limits(img: QRectF, cell: QRectF) -> Limits:
    """mark_reach() in the photo's own 0-1 units, so a mark can be kept inside it."""
    r = mark_reach(cell)
    w, h = max(1e-6, img.width()), max(1e-6, img.height())
    return ((r.left() - img.x()) / w, (r.top() - img.y()) / h, (r.right() - img.x()) / w, (r.bottom() - img.y()) / h)


def norm_in_rect(rect: QRectF, pos: QPointF, limits: Optional[Limits] = None) -> list[float]:
    lx, ly, hx, hy = limits or (0.0, 0.0, 1.0, 1.0)
    x = (pos.x() - rect.x()) / max(1e-6, rect.width())
    y = (pos.y() - rect.y()) / max(1e-6, rect.height())
    return [min(hx, max(lx, x)), min(hy, max(ly, y))]


def clamp_mark(mark: Mark, limits: Limits) -> None:
    lx, ly, hx, hy = limits
    mark.pts = [[min(hx, max(lx, x)), min(hy, max(ly, y))] for x, y in mark.pts]


# ── Textured wax grease pencil shader ───────────────────────────────────────

def _resample(pts: list[QPointF], step: float) -> list[QPointF]:
    """Walk a polyline and emit points every `step` pixels."""
    if not pts:
        return []
    out = [QPointF(pts[0])]
    carry = 0.0
    for a, b in zip(pts, pts[1:]):
        seg = math.hypot(b.x() - a.x(), b.y() - a.y())
        if seg < 1e-6:
            continue
        d = step - carry
        while d <= seg:
            t = d / seg
            out.append(QPointF(a.x() + (b.x() - a.x()) * t, a.y() + (b.y() - a.y()) * t))
            d += step
        carry = seg - (d - step)
    out.append(QPointF(pts[-1]))
    return out


# Per pen: (width multiplier, edge wobble, overall opacity, streak chance, streak width range, streak alpha range)
PEN_LOOK: dict[str, tuple[float, float, float, float, tuple[float, float], tuple[float, float]]] = {
    "wax": (1.00, 0.07, 0.93, 0.55, (0.05, 0.11), (0.30, 0.75)),     # grease pencil: waxy drag streaks
    "china": (1.30, 0.10, 0.97, 0.38, (0.07, 0.16), (0.25, 0.60)),   # china marker: bolder, coarser grain
    "marker": (1.10, 0.02, 0.82, 0.30, (0.04, 0.07), (0.06, 0.14)),  # felt tip: smooth, translucent ink
    "standard": (0.75, 0.0, 1.00, 0.0, (0.0, 0.0), (0.0, 0.0)),      # clean line
}
_STROKE_CACHE: "OrderedDict[tuple, QImage]" = OrderedDict()


def _wobbled(pts: list[QPointF], amp: float, wavelength: float, seed: int) -> list[QPointF]:
    """Offset a dense polyline sideways by smooth low-frequency noise (a hand-held pen, not jitter)."""
    if amp <= 0 or len(pts) < 2:
        return pts
    rng = random.Random(seed)
    waves = [(rng.uniform(0, math.tau), rng.uniform(0.7, 1.3) * wavelength * k) for k in (1.0, 0.47, 0.23)]
    out: list[QPointF] = []
    s = 0.0
    for i, p in enumerate(pts):
        if i:
            s += math.hypot(p.x() - pts[i - 1].x(), p.y() - pts[i - 1].y())
        a, b = pts[max(0, i - 1)], pts[min(len(pts) - 1, i + 1)]
        tx, ty = b.x() - a.x(), b.y() - a.y()
        ln = math.hypot(tx, ty) or 1.0
        off = amp * sum(math.sin(s / lam + ph) * w for (ph, lam), w in zip(waves, (0.6, 0.3, 0.1)))
        out.append(QPointF(p.x() - ty / ln * off, p.y() + tx / ln * off))
    return out


def _pressure_stroke(lp: QPainter, pen: QPen, dense: list[QPointF], w: float, seed: int) -> None:
    """A stroke laid down by hand: it starts and lifts off thinner, and the pressure drifts along the way."""
    rng = random.Random(seed)
    ph1, ph2 = rng.uniform(0, math.tau), rng.uniform(0, math.tau)
    total = sum(math.hypot(b.x() - a.x(), b.y() - a.y()) for a, b in zip(dense, dense[1:]))
    taper = min(w * 2.2, total / 3)
    lift = rng.uniform(0.45, 0.65)  # how thin the pencil lifts off
    s = 0.0
    for a, b in zip(dense, dense[1:]):
        seg = math.hypot(b.x() - a.x(), b.y() - a.y())
        mid = s + seg / 2
        f = 1.0 + 0.12 * math.sin(mid / (w * 7) + ph1) + 0.06 * math.sin(mid / (w * 2.3) + ph2)
        if taper > 0:
            f *= min(1.0, 0.5 + 0.5 * mid / taper)                       # landing
            f *= min(1.0, lift + (1 - lift) * (total - mid) / taper)      # lifting off
        pen.setWidthF(max(0.6, w * f))
        lp.setPen(pen)
        lp.drawLine(a, b)
        s += seg


def _paint_pen_layer(lp: QPainter, polys: list[list[QPointF]], width: float, color: QColor,
                     style: str, seed: int) -> None:
    """Draw one mark's strokes at full strength, then wipe paper-grain streaks out of them."""
    w_mul, wobble, _opacity, streak_p, streak_w, streak_a = PEN_LOOK[style]
    w = max(0.8, width * w_mul)
    lp.setRenderHint(QPainter.Antialiasing, True)
    dense_polys = []
    for k, poly in enumerate(polys):
        dense = _resample(poly, max(0.6, w * 0.25)) if len(poly) > 1 else poly
        dense = _wobbled(dense, w * wobble, max(10.0, w * 9.0), seed + k * 31)
        dense_polys.append(dense)
        pen = QPen(QColor(color.red(), color.green(), color.blue()), w)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        lp.setPen(pen)
        lp.setBrush(Qt.NoBrush)
        if len(dense) == 1:
            lp.drawPoint(dense[0])
        elif wobble <= 0:
            path = QPainterPath(dense[0])
            for q in dense[1:]:
                path.lineTo(q)
            lp.drawPath(path)
        else:
            _pressure_stroke(lp, pen, dense, w, seed + k * 17)
    if streak_p <= 0:
        return
    # Grain: short streaks running along the stroke, where the wax skipped over the paper's tooth.
    lp.setCompositionMode(QPainter.CompositionMode_DestinationOut)
    rng = random.Random(seed * 7919 + 13)
    streak_pen = QPen()
    streak_pen.setCapStyle(Qt.RoundCap)
    for dense in dense_polys:
        for i in range(0, len(dense) - 1, 2):  # points are 1/4 pen width apart: a chance every half width
            if rng.random() >= streak_p:
                continue
            a, b = dense[i], dense[min(len(dense) - 1, i + 1)]
            tx, ty = b.x() - a.x(), b.y() - a.y()
            ln = math.hypot(tx, ty) or 1.0
            tx, ty = tx / ln, ty / ln
            u = rng.uniform(-0.5, 0.5) * w * (1.08 if rng.random() < 0.35 else 0.85)  # edges break up more
            half = w * rng.uniform(0.4, 1.4)
            cx, cy = a.x() - ty * u, a.y() + tx * u
            c = QColor(0, 0, 0)
            c.setAlphaF(rng.uniform(*streak_a))
            streak_pen.setColor(c)
            streak_pen.setWidthF(max(0.4, w * rng.uniform(*streak_w)))
            lp.setPen(streak_pen)
            lp.drawLine(QPointF(cx - tx * half, cy - ty * half), QPointF(cx + tx * half, cy + ty * half))
    lp.setCompositionMode(QPainter.CompositionMode_SourceOver)


def render_pen_strokes(painter: QPainter, polys: list[list[QPointF]], width: float, color: QColor,
                       seed: int, style: str = DEFAULT_PEN, origin: Optional[QPointF] = None) -> None:
    """
    Draw a mark's strokes with the chosen pen. The strokes are drawn into their own layer so
    overlaps inside one mark don't darken (real wax lays down one even coat), and the result is
    cached because painting happens on every mouse move.
    `origin` (the image rect's corner) keeps the cache valid while the sheet scrolls.
    """
    polys = [p for p in polys if p]
    if not polys:
        return
    style = style if style in PEN_LOOK else DEFAULT_PEN
    opacity = PEN_LOOK[style][2]
    if style == "standard":
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        _paint_pen_layer(painter, polys, width, color, style, seed)
        painter.restore()
        return
    org = origin if origin is not None else QPointF(0, 0)
    rel = [[QPointF(q.x() - org.x(), q.y() - org.y()) for q in poly] for poly in polys]
    pad = width * 2.2 + 2
    xs = [q.x() for poly in rel for q in poly]
    ys = [q.y() for poly in rel for q in poly]
    box = QRectF(QPointF(min(xs) - pad, min(ys) - pad), QPointF(max(xs) + pad, max(ys) + pad))
    dev = painter.device()
    dpr = dev.devicePixelRatioF() if dev is not None else 1.0
    area = box.width() * box.height() * dpr * dpr
    key = (style, color.rgba(), round(width, 2), seed, round(dpr, 2),
           tuple((round(q.x(), 1), round(q.y(), 1)) for poly in rel for q in poly))
    img = _STROKE_CACHE.get(key)
    if img is None:
        img = QImage(max(1, math.ceil(box.width() * dpr)), max(1, math.ceil(box.height() * dpr)),
                     QImage.Format_ARGB32_Premultiplied)
        img.setDevicePixelRatio(dpr)
        img.fill(Qt.transparent)
        lp = QPainter(img)
        lp.translate(-box.x(), -box.y())
        _paint_pen_layer(lp, rel, width, color, style, seed)
        lp.end()
        if area < 3.0e6:  # don't hoard huge layers from a zoomed loupe
            _STROKE_CACHE[key] = img
            while len(_STROKE_CACHE) > 400:
                _STROKE_CACHE.popitem(last=False)
    else:
        _STROKE_CACHE.move_to_end(key)
    painter.save()
    painter.setOpacity(painter.opacity() * opacity)
    painter.drawImage(QPointF(org.x() + box.x(), org.y() + box.y()), img)
    painter.restore()


def _hand_line(a: QPointF, b: QPointF, rng: random.Random, wander: float,
               over: tuple[float, float] = (0.0, 0.0)) -> list[QPointF]:
    """
    A straight line as a hand draws it: ends a little off target, a slight bow, and `over`
    (share of the length) running past the start and end.
    `wander` is how far, in pixels, the hand strays.
    """
    dx, dy = b.x() - a.x(), b.y() - a.y()
    ln = math.hypot(dx, dy) or 1.0
    ux, uy = dx / ln, dy / ln
    nx, ny = -uy, ux
    s0, s1 = -over[0] * ln, ln * (1 + over[1])
    j0, j1 = rng.uniform(-1, 1) * wander, rng.uniform(-1, 1) * wander
    bow = rng.uniform(-1, 1) * min(wander * 1.5, ln * 0.03)
    pts = []
    for i in range(13):
        u = i / 12
        d = s0 + (s1 - s0) * u
        off = j0 + (j1 - j0) * u + bow * 4 * u * (1 - u)
        pts.append(QPointF(a.x() + ux * d + nx * off, a.y() + uy * d + ny * off))
    return pts


def mark_polylines(mark: Mark, rect: QRectF) -> list[list[QPointF]]:
    """
    Expand a mark into stroke polylines in pixel space of `rect`. Shapes come out a little
    uneven, the way a hand draws them; the mark's seed keeps each one the same every time.
    """
    def P(pt: list[float]) -> QPointF:
        return QPointF(rect.x() + pt[0] * rect.width(), rect.y() + pt[1] * rect.height())

    rng = random.Random(mark.seed * 7 + 3)

    k = mark.kind
    if not mark.pts:
        return []
    if k == T_LINE:
        return [[P(p) for p in mark.pts]] if len(mark.pts) >= 2 else []
    if k == T_ARROW:
        if len(mark.pts) < 2:
            return []
        a, b = P(mark.pts[0]), P(mark.pts[1])
        length = math.hypot(b.x() - a.x(), b.y() - a.y())
        if length < 1.0:
            return []
        ang = math.atan2(b.y() - a.y(), b.x() - a.x())
        head = (min(length * 0.35, rect.width() * 0.07) + 2.0) * 1.6 * max(0.05, mark.size) ** 0.35
        pen = rect.width() * MARK_WIDTH * stroke_scale(mark.size, T_ARROW)
        head = max(head, min(length * 0.6, pen * 3.2))  # the head stays clear of a thick shaft
        wander = min(length * 0.02, head * 0.15)
        h1 = QPointF(b.x() - head * math.cos(ang - 0.5 + rng.uniform(-.1, .1)),
                     b.y() - head * math.sin(ang - 0.5 + rng.uniform(-.1, .1)))
        h2 = QPointF(b.x() - head * rng.uniform(.85, 1.1) * math.cos(ang + 0.5),
                     b.y() - head * rng.uniform(.85, 1.1) * math.sin(ang + 0.5))
        tip = QPointF(b.x() + rng.uniform(-1, 1) * wander, b.y() + rng.uniform(-1, 1) * wander)
        return [_hand_line(a, b, rng, wander), [h1, tip, h2]]
    if k == T_RING:
        if len(mark.pts) < 2:
            return []
        a, b = P(mark.pts[0]), P(mark.pts[1])
        cx, cy = (a.x() + b.x()) / 2, (a.y() + b.y()) / 2
        rx, ry = abs(b.x() - a.x()) / 2, abs(b.y() - a.y()) / 2
        if rx < 1.0 and ry < 1.0:
            return []
        # A loose oval: slightly tilted, lumpy, and carried on past where it started so the
        # two ends overlap side by side instead of meeting.
        steps = 96
        start = rng.uniform(0, math.tau)
        sweep = math.tau * rng.uniform(1.10, 1.22)
        tilt = rng.uniform(-0.07, 0.07)
        drift = rng.uniform(0.03, 0.06) * rng.choice((-1, 1))
        lumps = [(rng.uniform(0, math.tau), rng.uniform(0.015, 0.035), k) for k in (2, 3)]
        ct, st = math.cos(tilt), math.sin(tilt)
        poly: list[QPointF] = []
        for s in range(int(steps * sweep / math.tau) + 1):
            t = start + math.tau * s / steps
            g = 1 + drift * (t - start) / math.tau + sum(a * math.sin(k * t + ph) for ph, a, k in lumps)
            c, sn = math.cos(t), math.sin(t)
            x = rx * g * math.copysign(abs(c) ** 0.8, c)  # a touch squarer than an ellipse
            y = ry * g * math.copysign(abs(sn) ** 0.8, sn)
            poly.append(QPointF(cx + x * ct - y * st, cy + x * st + y * ct))
        return [poly]
    if k == T_CROP and len(mark.pts) >= 2:
        box = QRectF(P(mark.pts[0]), P(mark.pts[1])).normalized()
        small = max(1.0, min(box.width(), box.height()))
        wander = small * 0.012

        def side(a: QPointF, b: QPointF) -> list[QPointF]:  # each side its own stroke, past the corners
            ln = max(1.0, math.hypot(b.x() - a.x(), b.y() - a.y()))
            over = max(4.0, 0.12 * small) / ln
            return _hand_line(a, b, rng, wander, (over * rng.uniform(0.3, 1.4), over * rng.uniform(0.3, 1.4)))
        tl, tr, br, bl = box.topLeft(), box.topRight(), box.bottomRight(), box.bottomLeft()
        return [side(tl, tr), side(tr, br), side(br, bl), side(bl, tl)]
    c = P(mark.pts[0])
    r = 0.075 * min(rect.width(), rect.height()) * glyph_scale(mark.size)
    def J(x: float, y: float, amount: float = 0.07) -> QPointF:  # a point the hand lands near
        return QPointF(x + rng.uniform(-1, 1) * r * amount, y + rng.uniform(-1, 1) * r * amount)

    if k == T_STAR:
        rr = r * 1.15
        spin = rng.uniform(-0.08, 0.08)
        pts = [J(c.x() + rr * math.cos(-math.pi / 2 + spin + 4 * math.pi / 5 * i),
                 c.y() + rr * math.sin(-math.pi / 2 + spin + 4 * math.pi / 5 * i)) for i in range(5)]
        end = QPointF(pts[0].x() + (pts[1].x() - pts[0].x()) * 0.12, pts[0].y() + (pts[1].y() - pts[0].y()) * 0.12)
        return [pts + [J(pts[0].x(), pts[0].y(), 0.05), end]]  # closes past the first point
    if k == T_REJECT:
        w = r * 0.04
        a, b2, d, e = QPointF(c.x() - r, c.y() - r), QPointF(c.x() + r, c.y() - r), \
            QPointF(c.x() + r, c.y() + r), QPointF(c.x() - r, c.y() + r)
        box = [_hand_line(p0, p1, rng, w, (0.04, 0.08)) for p0, p1 in ((a, b2), (b2, d), (d, e), (e, a))]
        return box + [_hand_line(a, d, rng, w, (0.06, 0.1)), _hand_line(b2, e, rng, w, (0.06, 0.1))]
    if k == T_PUSH:
        return [_hand_line(QPointF(c.x() - r, c.y()), QPointF(c.x() + r, c.y()), rng, r * 0.05),
                _hand_line(QPointF(c.x(), c.y() - r), QPointF(c.x(), c.y() + r), rng, r * 0.05)]
    if k == T_PULL:
        return [_hand_line(QPointF(c.x() - r, c.y()), QPointF(c.x() + r, c.y()), rng, r * 0.05)]
    if k == T_CROP:
        g, e = r * 0.45, r * 1.15
        return [[QPointF(c.x() - g, c.y() - e), QPointF(c.x() - g, c.y() + e)],
                [QPointF(c.x() + g, c.y() - e), QPointF(c.x() + g, c.y() + e)],
                [QPointF(c.x() - e, c.y() - g), QPointF(c.x() + e, c.y() - g)],
                [QPointF(c.x() - e, c.y() + g), QPointF(c.x() + e, c.y() + g)]]
    return []


POINT_KINDS = {T_STAR, T_REJECT, T_PUSH, T_PULL}
HANDLE_CURSORS = {
    "n": Qt.SizeVerCursor, "s": Qt.SizeVerCursor, "e": Qt.SizeHorCursor, "w": Qt.SizeHorCursor,
    "nw": Qt.SizeFDiagCursor, "se": Qt.SizeFDiagCursor, "ne": Qt.SizeBDiagCursor, "sw": Qt.SizeBDiagCursor,
    "a": Qt.SizeAllCursor, "b": Qt.SizeAllCursor,
}


def is_box_mark(m: Mark) -> bool:
    return m.kind in (T_CROP, T_RING) and len(m.pts) >= 2


def is_point_mark(m: Mark) -> bool:
    return m.kind in POINT_KINDS or (m.kind == T_CROP and len(m.pts) == 1)


def point_unit(m: Mark, rect: QRectF) -> float:
    """Glyph radius in pixels at size 1.0 for point marks."""
    return 0.075 * min(rect.width(), rect.height()) * (1.15 if m.kind in (T_STAR, T_CROP) else 1.0)


def _px(rect: QRectF, pt: list[float]) -> QPointF:
    return QPointF(rect.x() + pt[0] * rect.width(), rect.y() + pt[1] * rect.height())


def _norm(rect: QRectF, x: float, y: float) -> list[float]:
    return norm_in_rect(rect, QPointF(x, y), FREE)  # the canvas keeps marks within reach


def mark_bounds_px(mark: Mark, rect: QRectF) -> QRectF:
    if is_box_mark(mark) or (mark.kind == T_ARROW and len(mark.pts) >= 2):
        return QRectF(_px(rect, mark.pts[0]), _px(rect, mark.pts[1])).normalized()
    if mark.kind == T_LINE and mark.pts:
        xs = [_px(rect, p).x() for p in mark.pts]
        ys = [_px(rect, p).y() for p in mark.pts]
        return QRectF(QPointF(min(xs), min(ys)), QPointF(max(xs), max(ys)))
    c = _px(rect, mark.pts[0])
    r = point_unit(mark, rect) * glyph_scale(mark.size)
    return QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r)


def handle_points(mark: Mark, rect: QRectF) -> dict[str, QPointF]:
    if mark.kind == T_ARROW and len(mark.pts) >= 2:
        return {"a": _px(rect, mark.pts[0]), "b": _px(rect, mark.pts[1])}
    b = mark_bounds_px(mark, rect)
    if is_point_mark(mark):
        return {"nw": b.topLeft(), "ne": b.topRight(), "se": b.bottomRight(), "sw": b.bottomLeft()}
    cx, cy = b.center().x(), b.center().y()
    return {"nw": b.topLeft(), "n": QPointF(cx, b.top()), "ne": b.topRight(), "e": QPointF(b.right(), cy),
            "se": b.bottomRight(), "s": QPointF(cx, b.bottom()), "sw": b.bottomLeft(), "w": QPointF(b.left(), cy)}


def hit_handle(mark: Mark, rect: QRectF, pos: QPointF, radius: float = 9.0) -> Optional[str]:
    best, best_d = None, radius
    for name, pt in handle_points(mark, rect).items():
        d = math.hypot(pos.x() - pt.x(), pos.y() - pt.y())
        if d <= best_d:
            best, best_d = name, d
    return best


def _seg_dist(p: QPointF, a: QPointF, b: QPointF) -> float:
    dx, dy = b.x() - a.x(), b.y() - a.y()
    l2 = dx * dx + dy * dy
    if l2 < 1e-9:
        return math.hypot(p.x() - a.x(), p.y() - a.y())
    t = max(0.0, min(1.0, ((p.x() - a.x()) * dx + (p.y() - a.y()) * dy) / l2))
    return math.hypot(p.x() - (a.x() + t * dx), p.y() - (a.y() + t * dy))


def mark_hit(mark: Mark, rect: QRectF, pos: QPointF, tol: float = 9.0) -> bool:
    """True if `pos` touches the mark (point glyph area, or on / near any of its strokes)."""
    if is_point_mark(mark):
        return mark_bounds_px(mark, rect).adjusted(-4, -4, 4, 4).contains(pos)
    pen = rect.width() * MARK_WIDTH * stroke_scale(mark.size, mark.kind) * PEN_LOOK.get(mark.style, PEN_LOOK[DEFAULT_PEN])[0]
    tol = max(tol, pen / 2 + 4)  # a thick stroke can be grabbed anywhere on it
    for poly in mark_polylines(mark, rect):
        for a, b in zip(poly, poly[1:]):
            if _seg_dist(pos, a, b) <= tol:
                return True
    return False


def fit_point_mark(mark: Mark, rect: QRectF, anchor: QPointF, pos: QPointF, min_drag: float = 4.0) -> bool:
    """Size and place a point mark in the square spanned from `anchor` (a fixed corner) towards `pos`."""
    dx, dy = pos.x() - anchor.x(), pos.y() - anchor.y()
    side = max(abs(dx), abs(dy))
    if side <= min_drag:
        return False
    unit = max(1.0, point_unit(mark, rect))
    mark.size = max(0.25, min(20.0, size_for_glyph(side / 2 / unit)))  # up to the whole frame
    r = unit * glyph_scale(mark.size)
    mark.pts = [_norm(rect, anchor.x() + math.copysign(r, dx or 1.0), anchor.y() + math.copysign(r, dy or 1.0))]
    return True


LINE_STRING_PX = 12.0  # stabiliser string length in screen pixels


def _rdp(pts: list[QPointF], eps: float) -> list[QPointF]:
    """Ramer-Douglas-Peucker: drop points that sit within `eps` of the line through their neighbours."""
    if len(pts) < 3:
        return pts
    a, b = pts[0], pts[-1]
    idx, far = 0, -1.0
    for i in range(1, len(pts) - 1):
        d = _seg_dist(pts[i], a, b)
        if d > far:
            idx, far = i, d
    if far <= eps:
        return [a, b]
    return _rdp(pts[: idx + 1], eps)[:-1] + _rdp(pts[idx:], eps)


def smooth_line(npts: list[list[float]], rect: QRectF) -> list[list[float]]:
    """Finished freehand line: thin out the wobble, then round the corners into a calm curve."""
    if len(npts) < 3:
        return npts
    pts = _rdp([_px(rect, q) for q in npts], 2.0)
    for _ in range(3):  # Chaikin corner cutting, ends kept
        if len(pts) < 3:
            break
        out = [pts[0]]
        for a, b in zip(pts, pts[1:]):
            out.append(QPointF(0.75 * a.x() + 0.25 * b.x(), 0.75 * a.y() + 0.25 * b.y()))
            out.append(QPointF(0.25 * a.x() + 0.75 * b.x(), 0.25 * a.y() + 0.75 * b.y()))
        out.append(pts[-1])
        pts = out
    res = [_norm(rect, q.x(), q.y()) for q in pts]
    return res if len(res) >= 3 else res + [list(res[-1])] * (3 - len(res))


def move_mark(mark: Mark, pts0: list[list[float]], dx: float, dy: float, limits: Limits = FREE) -> None:
    xs, ys = [p[0] for p in pts0], [p[1] for p in pts0]
    lx, ly, hx, hy = limits
    dx = max(lx - min(xs), min(hx - max(xs), dx))
    dy = max(ly - min(ys), min(hy - max(ys), dy))
    mark.pts = [[p[0] + dx, p[1] + dy] for p in pts0]


def resize_mark(mark: Mark, rect: QRectF, handle: str, pos: QPointF, orig: dict[str, Any]) -> None:
    pts0 = [list(p) for p in orig["pts"]]
    if mark.kind == T_ARROW:
        mark.pts = pts0
        mark.pts[0 if handle == "a" else 1] = _norm(rect, pos.x(), pos.y())
        return
    if is_point_mark(mark):  # corner handle: the opposite corner stays put
        b0: QRectF = orig["bounds"]
        anchor = {"nw": b0.bottomRight(), "ne": b0.bottomLeft(), "se": b0.topLeft(), "sw": b0.topRight()}[handle]
        mark.pts = pts0
        fit_point_mark(mark, rect, anchor, pos, min_drag=1.0)
        return
    b: QRectF = orig["bounds"]
    left, top, right, bottom = b.left(), b.top(), b.right(), b.bottom()
    if "w" in handle:
        left = pos.x()
    if "e" in handle:
        right = pos.x()
    if "n" in handle:
        top = pos.y()
    if "s" in handle:
        bottom = pos.y()
    nb = QRectF(QPointF(left, top), QPointF(right, bottom)).normalized()
    nb.setWidth(max(6.0, nb.width()))
    nb.setHeight(max(6.0, nb.height()))
    if is_box_mark(mark):
        mark.pts = [_norm(rect, nb.left(), nb.top()), _norm(rect, nb.right(), nb.bottom())]
    else:  # freehand line: scale every point from the old bounds into the new ones
        bw, bh = max(1e-6, b.width()), max(1e-6, b.height())
        out = []
        for pt in pts0:
            o = _px(rect, pt)
            out.append(_norm(rect, nb.left() + (o.x() - b.left()) / bw * nb.width(),
                             nb.top() + (o.y() - b.top()) / bh * nb.height()))
        mark.pts = out


# How marks grow with the brush size (100% = factor below; the exponent sets how fast it grows).
# Lines and arrows are thin strokes, so they get the weight; symbols and boxes stay modest so
# they don't cover the photo.
BRUSH_MAX = 2.5                                     # brush slider tops out at 250%
BRUSH_DETENTS = [25, 50, 75, 100, 150, 200, 250]   # brush slider stops (percent)
# Loupe magnification, as a share of the window: the view grows from 60% to 95% (fit), then the
# photo inside it is magnified up to 200% (0.95 x 2).
LOUPE_HOVER, LOUPE_FIT, LOUPE_MAX = 0.60, 0.95, 1.90
ZOOM_DETENTS = [0.60, 0.75, 0.95, 0.95 * 1.5, 1.90]  # wheel pauses here for one notch


def snap_detent(old: float, new: float, detents: list[float]) -> float:
    """Stop on the first detent crossed between old and new; the next step carries on past it."""
    if new > old:
        for d in sorted(detents):
            if old < d < new:
                return d
    elif new < old:
        for d in sorted(detents, reverse=True):
            if new < d < old:
                return d
    return new

GLYPH_K, GLYPH_EXP = 1.0, 0.7                       # star / X / + / - size
STROKE = {"line": (4.0, 0.8), "box": (3.0, 0.6), "glyph": (1.8, 0.4)}  # pen thickness by kind of mark
MARK_WIDTH = 0.011  # base pen width as a share of the photo width (sheet, loupe and print alike)


def glyph_scale(size: float) -> float:
    """Star / X / + / - size for a brush size (25% ≈ 0.4, 100% = 1.0, 250% ≈ 1.9)."""
    return GLYPH_K * max(0.05, size) ** GLYPH_EXP


def size_for_glyph(scale: float) -> float:
    return (max(1e-3, scale) / GLYPH_K) ** (1 / GLYPH_EXP)


def stroke_scale(size: float, kind: str = T_LINE) -> float:
    """Pen thickness for a brush size: lines and arrows grow fastest, then crop boxes and rings;
    stars, X, + and - keep a pen in proportion to the symbol so it never fills in."""
    k, e = STROKE["line" if kind in (T_LINE, T_ARROW) else "box" if kind in (T_CROP, T_RING) else "glyph"]
    return k * max(0.05, size) ** e


def draw_mark(painter: QPainter, mark: Mark, rect: QRectF, width: float) -> None:
    render_pen_strokes(painter, mark_polylines(mark, rect), width * stroke_scale(mark.size, mark.kind),
                       QColor(mark.color),
                       mark.seed, mark.style, rect.topLeft())


def draw_barcode(painter: QPainter, rect: QRectF, code: str, color: QColor) -> None:
    widths = {"|": 3.0, "!": 1.0, " ": 2.0, ".": 1.0}
    total = sum(widths.get(ch, 1.0) for ch in code) or 1.0
    unit = rect.width() / total
    x = rect.x()
    for ch in code:
        w = widths.get(ch, 1.0) * unit
        if ch in "|!":
            painter.fillRect(QRectF(x, rect.y(), max(0.6, w), rect.height()), color)
        x += w


# ── Stylesheet ──────────────────────────────────────────────────────────────

STYLE = """
* { font-family: "Inter", "Cantarell", "DejaVu Sans", sans-serif; }
QMainWindow, QDialog, QWidget { background: #0A0A0A; color: #FFFFFF; }
QMenuBar, QToolBar, QStatusBar { background: #141414; color: #FFFFFF; border: none; }
QMenuBar::item:selected, QMenu::item:selected { background: #FFA726; color: #000000; }
QMenu { background: #141414; border: 1px solid #2a2a2a; }
QToolBar { spacing: 4px; padding: 4px; border-bottom: 1px solid #222; }
QToolButton { background: #1b1b1b; color: #FFFFFF; border: 1px solid #2a2a2a; padding: 5px 9px; border-radius: 3px; }
QToolButton:hover { border-color: #FFA726; }
QToolButton:checked { background: #FFA726; color: #000000; font-weight: bold; }
QToolButton:disabled { background: #121212; color: #4a4a4a; border-color: #1e1e1e; }
QToolButton:checked:disabled { background: #2a2216; color: #7a6440; font-weight: normal; }
QTabWidget::pane { border: none; }
QTabBar::tab { background: #141414; color: #bbbbbb; padding: 7px 16px; border: 1px solid #222; border-bottom: none; }
QTabBar::tab:selected { color: #000000; background: #FFA726; font-weight: bold; }
QPushButton { background: #1b1b1b; color: #FFFFFF; border: 1px solid #333; padding: 6px 14px; border-radius: 3px; }
QPushButton:hover { border-color: #FFA726; color: #FFA726; }
QPushButton#syncButton { background: #FFA726; color: #000000; font-weight: bold; padding: 6px 18px; border: none; }
QPushButton#syncButton:hover { background: #FFFFFF; color: #000000; }
QToolButton#importButton { border: 1px solid #FFA726; font-weight: bold; padding: 5px 12px; }
QPushButton#welcomeImport { background: #FFA726; color: #000000; font-weight: bold; font-size: 15pt;
    padding: 14px 34px; border: none; border-radius: 6px; }
QPushButton#welcomeImport:hover { background: #FFFFFF; }
QPushButton#recentRoll { text-align: left; padding: 8px 14px; }
QComboBox, QLineEdit, QSpinBox, QListWidget { background: #141414; color: #FFFFFF; border: 1px solid #333;
    padding: 4px 6px; selection-background-color: #FFA726; selection-color: #000000; }
QComboBox QAbstractItemView { background: #141414; color: #FFFFFF; selection-background-color: #FFA726; selection-color: #000; }
QListWidget::item { padding: 5px; }
QLabel#amber { color: #FFA726; font-weight: bold; letter-spacing: 1px; }
QScrollBar:vertical { background: #0A0A0A; width: 12px; }
QScrollBar::handle:vertical { background: #333; min-height: 30px; border-radius: 5px; }
QScrollBar::handle:vertical:hover { background: #FFA726; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
QToolTip { background: #141414; color: #FFA726; border: 1px solid #FFA726; }
QToolBar QLabel { background: transparent; color: #dddddd; padding: 0 4px; }
QSlider::groove:horizontal { height: 5px; background: #333; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #FFA726; border-radius: 2px; }
QSlider::handle:horizontal { background: #FFA726; width: 18px; height: 18px; margin: -7px 0; border-radius: 9px; }
QRadioButton::indicator { width: 12px; height: 12px; border-radius: 8px; border: 2px solid #777; background: #141414; }
QRadioButton::indicator:checked { background: #FFA726; border: 2px solid #FFA726; }
QCheckBox::indicator { width: 12px; height: 12px; border-radius: 2px; border: 2px solid #777; background: #141414; }
QCheckBox::indicator:checked { background: #FFA726; border: 2px solid #FFA726; image: url("@ARROW_DIR@/check.png"); }
QRadioButton::indicator:hover, QCheckBox::indicator:hover { border-color: #FFA726; }
QSpinBox { padding-right: 18px; }
QSpinBox::up-button, QSpinBox::down-button { subcontrol-origin: border; width: 16px; background: #222222; border-left: 1px solid #333; }
QSpinBox::up-button { subcontrol-position: top right; }
QSpinBox::down-button { subcontrol-position: bottom right; }
QSpinBox::up-button:hover, QSpinBox::down-button:hover { background: #3a3a3a; }
QSpinBox::up-arrow { image: url("@ARROW_DIR@/up.png"); width: 8px; height: 8px; }
QSpinBox::down-arrow { image: url("@ARROW_DIR@/down.png"); width: 8px; height: 8px; }
"""

CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "proofmark"


def _spin_arrow_dir() -> str:
    """Light arrow images for spin boxes (the dark stylesheet hides Qt's own arrows)."""
    out = CACHE_DIR / "ui"
    try:
        out.mkdir(parents=True, exist_ok=True)
        check = out / "check.png"
        if not check.exists():  # dark tick drawn on the accent-filled checkbox
            img = QImage(12, 12, QImage.Format_ARGB32)
            img.fill(Qt.transparent)
            p = QPainter(img)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QPen(QColor("#000000"), 2.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPolyline([QPointF(2.5, 6.5), QPointF(5.0, 9.0), QPointF(9.5, 3.5)])
            p.end()
            img.save(str(check), "PNG")
        for name, tip_y, base_y in (("up", 2.0, 8.0), ("down", 8.0, 2.0)):
            target = out / f"{name}.png"
            if target.exists():
                continue
            img = QImage(10, 10, QImage.Format_ARGB32)
            img.fill(Qt.transparent)
            p = QPainter(img)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#DDDDDD"))
            p.drawPolygon([QPointF(5, tip_y), QPointF(9, base_y), QPointF(1, base_y)])
            p.end()
            img.save(str(target), "PNG")
    except OSError:
        pass
    return out.as_posix()

_STYLE_FONT_RULE = '* { font-family: "Inter", "Cantarell", "DejaVu Sans", sans-serif; }'


def build_style(family: str, size: int, accent: str) -> str:
    """STYLE with the user's font and accent colour applied."""
    fam = f'"{family}", ' if family else ""
    css = STYLE.replace(_STYLE_FONT_RULE, '* { font-family: ' + fam +
                        '"Inter", "Cantarell", "DejaVu Sans", sans-serif; font-size: ' + str(size) + 'pt; }')
    return css.replace("#FFA726", accent).replace("@ARROW_DIR@", _spin_arrow_dir())

# ════════════════════════════════════════════════════════════════════════════
# 2. DIALOGS & CUSTOM WIDGETS
# ════════════════════════════════════════════════════════════════════════════


class AddFilmDialog(QDialog):
    """Create or edit a film stock with a balance tag."""

    def __init__(self, parent: Optional[QWidget] = None, film: Optional[dict[str, Any]] = None) -> None:
        super().__init__(parent)
        self.film = film
        self.setWindowTitle("Edit Film Stock" if film else "Add Film Stock")
        self.name_edit = QLineEdit()
        self.iso_spin = QSpinBox()
        self.iso_spin.setRange(6, 6400)
        self.iso_spin.setValue(400)
        self.balance_combo = QComboBox()
        for code, label in BALANCE_TAGS.items():
            self.balance_combo.addItem(f"({code}) {label}", code)
        self.balance_combo.setCurrentIndex(2)
        self.edge_edit = QLineEdit()
        self.edge_edit.setPlaceholderText("Edge print, e.g. ACME PAN 400 (optional)")
        self.dx_edit = QLineEdit()
        self.dx_edit.setPlaceholderText("DX code, e.g. DX 5063 TX (optional)")
        if film:
            self.name_edit.setText(film["name"])
            self.iso_spin.setValue(int(film.get("iso", 400)))
            idx = self.balance_combo.findData(film.get("balance", "Pan"))
            if idx >= 0:
                self.balance_combo.setCurrentIndex(idx)
            self.edge_edit.setText(film.get("edge", ""))
            self.dx_edit.setText(film.get("dx", ""))
        form = QFormLayout()
        form.addRow("Name", self.name_edit)
        form.addRow("Box ISO", self.iso_spin)
        form.addRow("Balance", self.balance_combo)
        form.addRow("Edge text", self.edge_edit)
        form.addRow("DX code", self.dx_edit)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(buttons)
        self.resize(420, 240)

    def _accept(self) -> None:
        if self.name_edit.text().strip():
            self.accept()

    def result_film(self) -> dict[str, Any]:
        name = self.name_edit.text().strip()
        base: dict[str, Any] = dict(self.film) if self.film else {"barcode": generate_barcode(name), "favorite": False}
        base.update({"name": name, "iso": self.iso_spin.value(),
                     "balance": self.balance_combo.currentData(),
                     "edge": self.edge_edit.text().strip() or name.upper(),
                     "dx": self.dx_edit.text().strip() or "DX 0000"})
        return base


class AddLensDialog(QDialog):
    """Lens entry with manufacturer/series auto-complete."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add Lens")
        self.maker = QComboBox()
        self.maker.setEditable(True)
        self.maker.addItems(LENS_MAKERS)
        self.maker.setCurrentIndex(-1)
        self.series = QComboBox()
        self.series.setEditable(True)
        self.focal = QLineEdit()
        self.focal.setPlaceholderText("e.g. 50mm")
        self.aperture = QLineEdit()
        self.aperture.setPlaceholderText("e.g. f/1.7")
        for combo in (self.maker, self.series):
            comp = combo.completer()
            comp.setCaseSensitivity(Qt.CaseInsensitive)
            comp.setFilterMode(Qt.MatchContains)
            comp.setCompletionMode(QCompleter.PopupCompletion)
        self.maker.currentTextChanged.connect(self._refresh_series)
        self._refresh_series("")
        self.preview = QLabel("")
        self.preview.setObjectName("amber")
        for w in (self.maker.lineEdit(), self.series.lineEdit(), self.focal, self.aperture):
            w.textChanged.connect(self._update_preview)
        form = QFormLayout()
        form.addRow("Manufacturer", self.maker)
        form.addRow("Optical series", self.series)
        form.addRow("Focal length", self.focal)
        form.addRow("Max aperture", self.aperture)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(self.preview)
        lay.addWidget(buttons)
        self.resize(460, 260)

    def _refresh_series(self, maker: str) -> None:
        options = LENS_SERIES.get(maker.strip())
        if options is None:
            options = sorted({s for lst in LENS_SERIES.values() for s in lst})
        current = self.series.currentText()
        self.series.blockSignals(True)
        self.series.clear()
        self.series.addItems(options)
        self.series.setEditText(current)
        self.series.blockSignals(False)

    def lens_string(self) -> str:
        parts = [self.maker.currentText().strip(), self.series.currentText().strip(),
                 self.focal.text().strip(), self.aperture.text().strip()]
        return " ".join(p for p in parts if p)

    def _update_preview(self) -> None:
        self.preview.setText(self.lens_string())

    def _accept(self) -> None:
        if self.lens_string():
            self.accept()


class EditGearDialog(QDialog):
    """Edit a camera / lens name and mount."""

    def __init__(self, noun: str, name: str, mount: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Edit {noun}")
        self.name_edit = QLineEdit(name)
        self.mount = QComboBox()
        self.mount.setEditable(True)
        self.mount.addItems(MOUNT_CHOICES)
        self.mount.setEditText(mount)
        form = QFormLayout()
        form.addRow("Name", self.name_edit)
        form.addRow("Mount", self.mount)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(buttons)
        self.resize(460, 150)

    def _accept(self) -> None:
        if self.name_edit.text().strip():
            self.accept()

    def values(self) -> tuple[str, str]:
        return self.name_edit.text().strip(), self.mount.currentText().strip()


class StringListTab(QWidget):
    """Cameras / lenses list: favorites pin to top; right-click menu; mount per item."""

    def __init__(self, cfg: ConfigStore, items: list[str], adder: Callable[[QWidget], Optional[str]],
                 on_change: Callable[[], None], noun: str, kind: str) -> None:
        super().__init__()
        self.cfg = cfg
        self.items = items
        self.adder = adder
        self.on_change = on_change
        self.noun = noun
        self.kind = kind
        self.list = QListWidget()
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._menu)
        self.list.itemDoubleClicked.connect(lambda _i: self._edit())
        hint = QLabel("Right-click an item for Favorite / Edit / Duplicate / Delete. Favorites (★) pin to the top.")
        hint.setStyleSheet("color:#888;")
        row = QHBoxLayout()
        for label, slot in ((f"Add {noun}", self._add), ("Toggle Favorite", self._toggle_fav),
                            ("Edit…", self._edit), ("Duplicate", self._duplicate), ("Delete", self._delete)):
            b = QPushButton(label)
            b.clicked.connect(lambda _c=False, f=slot: f())
            row.addWidget(b)
        row.addStretch(1)
        lay = QVBoxLayout(self)
        lay.addWidget(hint)
        lay.addWidget(self.list)
        lay.addLayout(row)
        self.refresh()

    def refresh(self) -> None:
        self.list.clear()
        for s in self.cfg.sorted_gear(self.items):
            mount = self.cfg.mounts.get(s, "")
            fav = self.cfg.is_fav(s)
            item = QListWidgetItem(("★ " if fav else "") + s + (f"   —   {mount}" if mount else ""))
            item.setData(Qt.UserRole, s)
            if fav:
                item.setForeground(C_AMBER)
            self.list.addItem(item)

    def _current(self) -> Optional[str]:
        item = self.list.currentItem()
        name = item.data(Qt.UserRole) if item else None
        return name if name in self.items else None

    def _menu(self, pos) -> None:
        item = self.list.itemAt(pos)
        if not item:
            return
        self.list.setCurrentItem(item)
        name = self._current()
        if not name:
            return
        menu = QMenu(self)
        a_fav = menu.addAction("Remove from Favorites" if self.cfg.is_fav(name) else "Add to Favorites")
        a_edit = menu.addAction("Edit…")
        a_dup = menu.addAction("Duplicate")
        menu.addSeparator()
        a_del = menu.addAction("Delete")
        chosen = menu.exec(self.list.mapToGlobal(pos))
        if chosen == a_fav:
            self._toggle_fav()
        elif chosen == a_edit:
            self._edit()
        elif chosen == a_dup:
            self._duplicate()
        elif chosen == a_del:
            self._delete()

    def _add(self) -> None:
        text = self.adder(self)
        if text and text not in self.items:
            self.items.append(text)
            mount, ok = QInputDialog.getItem(self, "Mount", f"Mount for “{text}”:", MOUNT_CHOICES, 0, True)
            if ok and mount.strip():
                self.cfg.mounts[text] = mount.strip()
            self.on_change()
            self.refresh()

    def _toggle_fav(self) -> None:
        name = self._current()
        if name:
            self.cfg.toggle_favorite(self.kind, name)
            self.on_change()
            self.refresh()

    def _edit(self) -> None:
        old = self._current()
        if not old:
            return
        dlg = EditGearDialog(self.noun, old, self.cfg.mounts.get(old, ""), self)
        if dlg.exec() != QDialog.Accepted:
            return
        new, mount = dlg.values()
        if new != old:
            if new in self.items:
                QMessageBox.warning(self, "Duplicate", f"A {self.noun.lower()} with that name already exists.")
                return
            self.items[self.items.index(old)] = new
            self.cfg.note_rename(self.kind, old, new)
        if mount:
            self.cfg.mounts[new] = mount
        else:
            self.cfg.mounts.pop(new, None)
        self.on_change()
        self.refresh()

    def _duplicate(self) -> None:
        name = self._current()
        if not name:
            return
        new, n = f"{name} (copy)", 2
        while new in self.items:
            new, n = f"{name} (copy {n})", n + 1
        self.items.append(new)
        if name in self.cfg.mounts:
            self.cfg.mounts[new] = self.cfg.mounts[name]
        self.on_change()
        self.refresh()

    def _delete(self) -> None:
        name = self._current()
        if name and QMessageBox.question(self, "Delete", f"Delete “{name}”?") == QMessageBox.Yes:
            self.items.remove(name)
            self.cfg.forget_gear(name)
            self.on_change()
            self.refresh()


class EquipmentManagerDialog(QDialog):
    """Films / Camera Bodies / Lenses inventory."""

    changed = Signal()
    TAB_INDEX = {"film": 0, "camera": 1, "lens": 2}

    def __init__(self, cfg: ConfigStore, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowTitle("Equipment Inventory")
        self.resize(720, 560)
        self.tabs = QTabWidget()

        films = QWidget()
        self.film_list = QListWidget()
        self.film_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.film_list.customContextMenuRequested.connect(self._film_menu)
        self.film_list.itemDoubleClicked.connect(lambda _i: self._edit_film())
        row = QHBoxLayout()
        for label, slot in (("Add Film Stock", self._add_film), ("Toggle Favorite", self._toggle_favorite),
                            ("Edit…", self._edit_film), ("Duplicate", self._duplicate_film),
                            ("Delete", self._delete_film)):
            b = QPushButton(label)
            b.clicked.connect(lambda _c=False, f=slot: f())
            row.addWidget(b)
        row.addStretch(1)
        hint = QLabel("Right-click a stock for Favorite / Edit / Duplicate / Delete. Favorites (★) pin to the top.")
        hint.setStyleSheet("color:#888;")
        fl = QVBoxLayout(films)
        fl.addWidget(hint)
        fl.addWidget(self.film_list)
        fl.addLayout(row)

        self.tabs.addTab(films, "Film Emulsions")
        self.tabs.addTab(StringListTab(cfg, cfg.cameras, lambda p: self._ask_text(p, "Camera body"),
                                       self._notify, "Camera", "camera"), "Camera Bodies")
        self.tabs.addTab(StringListTab(cfg, cfg.lenses, self._ask_lens, self._notify, "Lens", "lens"), "Lenses")
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        lay = QVBoxLayout(self)
        lay.addWidget(self.tabs)
        lay.addWidget(close, 0, Qt.AlignRight)
        self.refresh_films()

    def select_tab(self, kind: str) -> None:
        self.tabs.setCurrentIndex(self.TAB_INDEX.get(kind, 0))

    def _notify(self) -> None:
        self.cfg.save()
        self.changed.emit()

    @staticmethod
    def _ask_text(parent: QWidget, label: str) -> Optional[str]:
        text, ok = QInputDialog.getText(parent, f"Add {label}", f"{label} name:")
        return text.strip() if ok and text.strip() else None

    @staticmethod
    def _ask_lens(parent: QWidget) -> Optional[str]:
        dlg = AddLensDialog(parent)
        return dlg.lens_string() if dlg.exec() == QDialog.Accepted else None

    def refresh_films(self) -> None:
        self.film_list.clear()
        for f in self.cfg.sorted_films():
            star = "★ " if f.get("favorite") else ""
            item = QListWidgetItem(f"{star}{f['name']}   ·   ISO {f['iso']}   ({f['balance']})")
            item.setData(Qt.UserRole, f["name"])
            if f.get("favorite"):
                item.setForeground(C_AMBER)
            self.film_list.addItem(item)

    def _selected_film(self) -> Optional[dict[str, Any]]:
        item = self.film_list.currentItem()
        if not item:
            return None
        name = item.data(Qt.UserRole)
        return next((f for f in self.cfg.films if f["name"] == name), None)

    def _film_menu(self, pos) -> None:
        item = self.film_list.itemAt(pos)
        if not item:
            return
        self.film_list.setCurrentItem(item)
        film = self._selected_film()
        if not film:
            return
        menu = QMenu(self)
        a_fav = menu.addAction("Remove from Favorites" if film.get("favorite") else "Add to Favorites")
        a_edit = menu.addAction("Edit…")
        a_dup = menu.addAction("Duplicate")
        menu.addSeparator()
        a_del = menu.addAction("Delete")
        chosen = menu.exec(self.film_list.mapToGlobal(pos))
        if chosen == a_fav:
            self._toggle_favorite()
        elif chosen == a_edit:
            self._edit_film()
        elif chosen == a_dup:
            self._duplicate_film()
        elif chosen == a_del:
            self._delete_film()

    def _add_film(self) -> None:
        dlg = AddFilmDialog(self)
        if dlg.exec() == QDialog.Accepted:
            film = dlg.result_film()
            if any(f["name"] == film["name"] for f in self.cfg.films):
                QMessageBox.warning(self, "Duplicate", "A film with that name already exists.")
                return
            self.cfg.films.append(film)
            self._notify()
            self.refresh_films()

    def _toggle_favorite(self) -> None:
        film = self._selected_film()
        if film:
            self.cfg.toggle_favorite("film", film["name"])
            self._notify()
            self.refresh_films()

    def _edit_film(self) -> None:
        film = self._selected_film()
        if not film:
            return
        old = film["name"]
        dlg = AddFilmDialog(self, film)
        if dlg.exec() != QDialog.Accepted:
            return
        new = dlg.result_film()
        if new["name"] != old and any(f["name"] == new["name"] for f in self.cfg.films):
            QMessageBox.warning(self, "Duplicate", "A film with that name already exists.")
            return
        film.update(new)
        if new["name"] != old:
            self.cfg.note_rename("film", old, new["name"])
        self._notify()
        self.refresh_films()

    def _duplicate_film(self) -> None:
        film = self._selected_film()
        if not film:
            return
        names = {f["name"] for f in self.cfg.films}
        new_name, n = f"{film['name']} (copy)", 2
        while new_name in names:
            new_name, n = f"{film['name']} (copy {n})", n + 1
        clone = dict(film)
        clone.update({"name": new_name, "favorite": False})
        self.cfg.films.append(clone)
        self._notify()
        self.refresh_films()

    def _delete_film(self) -> None:
        film = self._selected_film()
        if film and QMessageBox.question(self, "Delete", f"Delete “{film['name']}”?") == QMessageBox.Yes:
            self.cfg.films.remove(film)
            self._notify()
            self.refresh_films()


class UserProfileDialog(QDialog):
    """Photographer identity and default startup equipment."""

    def __init__(self, cfg: ConfigStore, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowTitle("User Profile & Defaults")
        p = cfg.profile
        self.artist = QLineEdit(p.get("artist", ""))
        self.copyright = QLineEdit(p.get("copyright", ""))
        self.copyright.setPlaceholderText("© 2026 Your Name. All rights reserved.")
        self.film = QComboBox()
        self.camera = QComboBox()
        self.lens = QComboBox()
        self.film.addItem("(none)", "")
        for f in cfg.sorted_films():
            self.film.addItem(("★ " if f.get("favorite") else "") + f["name"], f["name"])
        self.camera.addItem("(none)", "")
        for c in cfg.sorted_gear(cfg.cameras):
            self.camera.addItem(("★ " if cfg.is_fav(c) else "") + c, c)
        self.lens.addItem("(none)", "")
        for l in cfg.sorted_gear(cfg.lenses):
            self.lens.addItem(("★ " if cfg.is_fav(l) else "") + l, l)
        for combo, key in ((self.film, "film"), (self.camera, "camera"), (self.lens, "lens")):
            idx = combo.findData(p.get(key, ""))
            combo.setCurrentIndex(max(0, idx))
        form = QFormLayout()
        form.addRow("Photographer / Artist", self.artist)
        form.addRow("Copyright notice", self.copyright)
        form.addRow("Default film", self.film)
        form.addRow("Default camera", self.camera)
        form.addRow("Default lens", self.lens)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(buttons)
        self.resize(480, 300)

    def _save(self) -> None:
        self.cfg.profile.update({
            "artist": self.artist.text().strip(), "copyright": self.copyright.text().strip(),
            "film": self.film.currentData() or "", "camera": self.camera.currentData() or "",
            "lens": self.lens.currentData() or ""})
        self.cfg.save()
        self.accept()


class AboutDialog(QDialog):
    """Help ▸ About ProofMark / About the Developer."""

    def __init__(self, cfg: ConfigStore, start_tab: int = 0, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("About ProofMark")
        self.resize(620, 520)
        tabs = QTabWidget()
        tabs.addTab(self._page(self._app_html(), with_icon=True), "About ProofMark")
        tabs.addTab(self._page(self._dev_html(cfg), with_icon=False), "About the Developer")
        tabs.addTab(self._history_widget(), "Version History")
        tabs.setCurrentIndex(start_tab)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        lay = QVBoxLayout(self)
        lay.addWidget(tabs)
        lay.addWidget(close, 0, Qt.AlignRight)

    @staticmethod
    def _page(html: str, with_icon: bool) -> QWidget:
        w = QWidget()
        row = QHBoxLayout(w)
        row.setContentsMargins(14, 14, 14, 14)
        if with_icon:
            icon = QLabel()
            icon.setPixmap(build_icon_pixmap(128).scaled(112, 112, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            icon.setAlignment(Qt.AlignTop)
            row.addWidget(icon)
        text = QLabel(html)
        text.setTextFormat(Qt.RichText)
        text.setWordWrap(True)
        text.setOpenExternalLinks(True)
        text.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        row.addWidget(text, 1)
        return w

    @staticmethod
    def _app_html() -> str:
        return (
            f'<h2 style="color:{ACCENT_HEX};">{APP_NAME} <span style="color:#888;font-size:12pt;">v{APP_VERSION} · build {BUILD_NUMBER}</span></h2>'
            "<p><b>Darkroom contact-sheet proofing for film photographers.</b></p>"
            f"<p style='color:#888;'>{escape(version_string(True))}<br>Install type: {install_kind()}</p>"
            "<p>ProofMark lays out a roll of scans as a contact sheet with simulated emulsion rebate "
            "(frame numbers, edge print and barcodes) and lets you mark it up the way you would in the "
            "darkroom: with a wax grease pencil.</p>"
            "<ul>"
            "<li>Star picks, boxed rejects, exposure push / pull, crop framing, lines, arrows and rings — "
            "click to place, click-drag to size, in four wax colours</li>"
            "<li>Hover loupe with magnification, and 2-up compare</li>"
            "<li>Equipment inventory: films, camera bodies and lenses with favorites and mounts</li>"
            "<li>Non-destructive: marks live in <code>.pmdata</code> / <code>.xmp</code> sidecars, and artist, copyright and gear go into RapidRAW's <code>.rrdata</code>. Your original files are never modified</li>"
            "<li>Automatic session recovery</li></ul>"
            "<p style='color:#888;'>Built with Python, Qt 6 (PySide6), Pillow and rawpy.<br>"
            f"Settings: <code>{CONFIG_DIR}</code></p>")

    @staticmethod
    def _history_widget() -> QWidget:
        html = [f"<h2 style='color:{ACCENT_HEX};'>Version History</h2>",
                f"<p style='color:#888;'>You are running <b>{APP_VERSION}</b> (build {BUILD_NUMBER}, {BUILD_DATE}).</p>"]
        for ver, date, notes in CHANGELOG:
            html.append(f"<h3>v{ver} <span style='color:#888;font-size:10pt;'>{date}</span></h3><ul>")
            html.extend(f"<li>{escape(n)}</li>" for n in notes)
            html.append("</ul>")
        view = QTextBrowser()
        view.setHtml("".join(html))
        view.setOpenExternalLinks(True)
        return view

    @staticmethod
    def _dev_html(cfg: ConfigStore) -> str:
        name = DEV_INFO["name"] or cfg.profile.get("artist", "") or "Your name here"
        parts = [f'<h2 style="color:{ACCENT_HEX};">{escape(name)}</h2>']
        if DEV_INFO["role"]:
            where = f" · {escape(DEV_INFO['location'])}" if DEV_INFO.get("location") else ""
            parts.append(f"<p><b>{escape(DEV_INFO['role'])}</b>{where}</p>")
        parts.append(f"<p>{escape(DEV_INFO['bio'])}</p>" if DEV_INFO["bio"] else
                     "<p>ProofMark was designed and built for real darkroom workflows — scanning, proofing and "
                     "sorting film the analog way, with the speed of software.</p>")
        if DEV_INFO["website"]:
            url = escape(DEV_INFO["website"])
            parts.append(f'<p>Contact and issues: <a style="color:{ACCENT_HEX};" href="{url}">{url}</a></p>')
        if DEV_INFO["email"]:
            mail = escape(DEV_INFO["email"])
            parts.append(f'<p>Contact: <a style="color:{ACCENT_HEX};" href="mailto:{mail}">{mail}</a></p>')
        if not any(DEV_INFO.values()):
            parts.append("<p style='color:#888;'>Tip: edit the <code>DEV_INFO</code> block near the top of "
                         "proofmark.py to add your website, e-mail and bio here.</p>")
        parts.append(f"<p style='color:#888;'>Copyright notice from your profile: "
                     f"{escape(cfg.profile.get('copyright', '') or '—')}</p>")
        return "".join(parts)


class SettingsDialog(QDialog):
    """Application settings: appearance, contact sheet, files & sync, printing, updates."""

    def __init__(self, cfg: ConfigStore, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowTitle("Settings")
        self.resize(600, 560)
        s = cfg.setting
        self._start_scale = int(s("ui_scale"))
        self._accent = str(s("accent"))
        tabs = QTabWidget()

        # ── Appearance ──
        ap = QWidget()
        fa = QFormLayout(ap)
        self.sys_font = QCheckBox("Use the system default font")
        self.sys_font.setChecked(not s("font_family"))
        self.font_combo = QFontComboBox()
        self.font_combo.setCurrentFont(QFont(str(s("font_family")) or QApplication.font().family()))
        # Picking a font switches off "system default" by itself (the list is never greyed out).
        self.font_combo.currentFontChanged.connect(lambda _f: self.sys_font.setChecked(False))
        self.font_size = self._spin(8, 22, int(s("font_size")), " pt")
        self.font_preview = QLabel("Roll 36  ·  Kodak Tri-X 400  ·  ★★★★  0123456789")
        self.font_preview.setStyleSheet("color:#CCCCCC; padding: 6px; border: 1px solid #2a2a2a;")
        for sig in (self.font_combo.currentFontChanged, self.sys_font.toggled, self.font_size.valueChanged):
            sig.connect(lambda *_a: self._preview_font())
        self._preview_font()
        self.scale = self._spin(75, 200, self._start_scale, " %")
        self.scale.setToolTip("Scales the whole interface. Takes effect the next time ProofMark starts.")
        self.accent_btn = QPushButton()
        self.accent_btn.clicked.connect(self._pick_accent)
        self._paint_accent()
        self.menu_mode = QComboBox()
        self.menu_mode.addItem("Top bar (standard)", "top")
        self.menu_mode.addItem("Compact — ☰ Menu button in the toolbar", "compact")
        self.menu_mode.setCurrentIndex(max(0, self.menu_mode.findData(s("menu_mode"))))
        self.tb_area = QComboBox()
        self.tb_area.addItem("Top", "top")
        self.tb_area.addItem("Bottom", "bottom")
        self.tb_area.setCurrentIndex(max(0, self.tb_area.findData(s("toolbar_area"))))
        self.rebate = self._spin(70, 160, int(s("rebate_scale")), " %")
        fa.addRow(self.sys_font)
        fa.addRow("Font", self.font_combo)
        fa.addRow("Font size", self.font_size)
        fa.addRow("Preview", self.font_preview)
        fa.addRow("Interface scale", self.scale)
        fa.addRow("Accent colour", self.accent_btn)
        fa.addRow("Menu bar", self.menu_mode)
        self.tb_style = QComboBox()
        self.tb_style.addItem("Icons (hover for their names)", "icons")
        self.tb_style.addItem("Icons and names", "both")
        self.tb_style.addItem("Names only", "text")
        self.tb_style.setCurrentIndex(max(0, self.tb_style.findData(s("toolbar_style"))))
        fa.addRow("Toolbars", self.tb_area)
        fa.addRow("Toolbar buttons", self.tb_style)
        fa.addRow("Film-edge text size", self.rebate)
        self.tray_icon = QCheckBox("Show a ProofMark icon in the system tray (Show / Sync Data / Quit)")
        self.tray_icon.setChecked(bool(s("tray_icon")))
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.tray_icon.setEnabled(False)
            self.tray_icon.setToolTip("Your desktop has no system tray. On GNOME, enable the AppIndicator extension.")
        fa.addRow(self.tray_icon)
        reset = QPushButton("Reset appearance to defaults")
        reset.clicked.connect(self._reset_appearance)
        fa.addRow(reset)
        tabs.addTab(ap, "Appearance")

        # ── Contact sheet ──
        cs = QWidget()
        fc = QFormLayout(cs)
        self.cols = self._spin(2, 14, int(s("default_columns")), "")
        self.hover_loupe = QCheckBox("Loupe mode magnifies on hover (off: click to enlarge only)")
        self.hover_loupe.setChecked(bool(s("hover_loupe")))
        self.num_style = QComboBox()
        for key, label in NUMBER_STYLES:
            self.num_style.addItem(label, key)
        self.num_style.setCurrentIndex(max(0, self.num_style.findData(s("number_style"))))
        self.num_start = self._spin(0, 99, int(s("number_start")), "")
        self.num_start.setToolTip("Many rolls start at 0 or 00; 35 mm usually counts 1-36")
        self.start_color = QComboBox()
        for cname, chex in BRUSH_COLORS:
            swatch = QPixmap(16, 16)
            swatch.fill(QColor(chex))
            self.start_color.addItem(QIcon(swatch), cname, chex)
        self.start_color.setCurrentIndex(max(0, self.start_color.findData(str(s("brush_color")).upper())))
        self.start_color.setToolTip("The wax colour the pencil has when ProofMark opens")
        fc.addRow("Columns in Full screen view", self.cols)
        fc.addRow("Pencil starts in", self.start_color)
        fc.addRow("Frame numbers", self.num_style)
        fc.addRow("First frame number", self.num_start)
        fc.addRow(self.hover_loupe)
        tabs.addTab(cs, "Contact Sheet")

        # ── Files & sync ──
        fs = QWidget()
        ff = QFormLayout(fs)
        self.autosave = self._spin(2, 60, int(s("autosave_secs")), " s")
        self.sync_radios: dict[str, QRadioButton] = {}
        mode_box = QVBoxLayout()
        for key, label, hint in (("auto", "Auto-sync", "while you mark, after a short pause"),
                                 ("close", "Sync on close", "when a roll or ProofMark is closed"),
                                 ("manual", "Manual only", "only when you press Sync Data")):
            rb = QRadioButton(f"{label}  —  {hint}")
            rb.setChecked(s("sync_mode") == key)
            self.sync_radios[key] = rb
            mode_box.addWidget(rb)
        self.sync_delay = self._spin(1, 120, int(s("sync_delay")), " s after the last change")
        self.sync_radios["auto"].toggled.connect(self.sync_delay.setEnabled)
        self.sync_delay.setEnabled(s("sync_mode") == "auto")
        self.rapidraw_exif = QCheckBox("RapidRAW (.rrdata): Star rating, mark tags (user:star, user:rejected…), and\n"
                                       "artist / copyright / film · camera · lens, applied when RapidRAW exports")
        self.rapidraw_exif.setChecked(bool(s("rapidraw_exif")))
        self.xmp_sync = QCheckBox("Other apps' .xmp (Lightroom, darktable, digiKam, Capture One): rating,\n"
                                  "with Reject as -1 (their \"rejected\")")
        self.xmp_sync.setChecked(bool(s("xmp_sync")))
        ratings = s("star_ratings") or {}
        star_row = QHBoxLayout()
        self.star_spins: dict[str, QSpinBox] = {}
        for cname, chex in BRUSH_COLORS:
            sp = self._spin(1, 5, int(ratings.get(chex, DEFAULT_STAR_RATINGS[chex])), " ★")
            sp.setToolTip(f"Rating a {cname} Star gives a frame (the 1-5 keys override it)")
            self.star_spins[chex] = sp
            star_row.addWidget(QLabel(cname))
            star_row.addWidget(sp)
        star_row.addStretch(1)
        sync_now = QPushButton("⟳  Sync Data now")
        sync_now.setToolTip("Sync every frame of every open roll right now")
        sync_now.clicked.connect(self._sync_now)
        note = QLabel("Ratings, tags and fields you change in those apps are never overwritten.\n"
                      "Your original image files are never modified.")
        note.setStyleSheet("color:#999;")
        ff.addRow("Sync", mode_box)
        ff.addRow("Auto-sync delay", self.sync_delay)
        ff.addRow(sync_now)
        ff.addRow("Session autosave every", self.autosave)
        ff.addRow(self.rapidraw_exif)
        ff.addRow(self.xmp_sync)
        ff.addRow("Star colour → rating", star_row)
        ff.addRow(note)
        tabs.addTab(fs, "Files && Sync")

        # ── Printing ──
        pr = QWidget()
        fp = QFormLayout(pr)
        self.print_direct = QCheckBox("One-click: print straight to the default printer (skip the print dialog)")
        self.print_direct.setChecked(bool(s("print_direct")))
        self.sheet_style = QComboBox()
        self.sheet_style.addItem("Darkroom — black film base (like the screen)", False)
        self.sheet_style.addItem("Gallery — white, dark text (saves ink)", True)
        self.sheet_style.setCurrentIndex(1 if s("print_ink_saver") else 0)
        self.sideways = QCheckBox("Lay vertical frames on their side, as on a strip of 35 mm film")
        self.sideways.setChecked(bool(s("sideways_verticals")))
        self.print_header = QCheckBox("Print a header (roll, film, camera, lens, date) and page footer")
        self.print_header.setChecked(bool(s("print_header")))
        self.print_marks = QCheckBox("Print grease marks, ratings and notes on the sheet (off = clean sheet)")
        self.print_marks.setChecked(bool(s("print_marks")))
        # where exports go
        self.export_ask = QRadioButton("Ask where to save, starting in the folder I used last")
        self.export_fixed = QRadioButton("Save straight into my contact sheets folder:")
        (self.export_fixed if s("export_mode") == "folder" else self.export_ask).setChecked(True)
        self.export_folder = QLineEdit(str(s("export_folder")))
        browse = QPushButton("Choose…")
        browse.clicked.connect(self._choose_export_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.export_folder, 1)
        folder_row.addWidget(browse)
        self.export_format = QComboBox()
        for key, label in EXPORT_FORMATS:
            self.export_format.addItem(label, key)
        self.export_format.setCurrentIndex(max(0, self.export_format.findData(s("export_format"))))
        self.export_size = QComboBox()
        for px, label in EXPORT_SIZES:
            self.export_size.addItem(label, px)
        self.export_size.setCurrentIndex(max(0, self.export_size.findData(int(s("export_size")))))
        self.export_fullres = QCheckBox("Use the full-resolution scans (slower; sharper for the largest sizes)")
        self.export_fullres.setChecked(bool(s("export_fullres")))
        fp.addRow("Sheet style", self.sheet_style)
        fp.addRow(self.sideways)
        fp.addRow(self.print_header)
        fp.addRow(self.print_marks)
        fp.addRow(self.print_direct)
        fp.addRow(QLabel(""))
        fp.addRow(QLabel("<b>Export (PDF and image)</b>"))
        fp.addRow(self.export_ask)
        fp.addRow(self.export_fixed)
        fp.addRow("", folder_row)
        fp.addRow("Image format", self.export_format)
        fp.addRow("Image size (long edge)", self.export_size)
        fp.addRow(self.export_fullres)
        tabs.addTab(pr, "Printing && Export")

        # ── Updates ──
        up = QWidget()
        fu = QFormLayout(up)
        self.auto_update = QCheckBox("Check for updates once a day")
        self.auto_update.setChecked(bool(s("auto_update_check")))
        self.repo = QLineEdit(str(s("update_repo")))
        self.repo.setPlaceholderText(UPDATE_REPO or "owner/repo  (GitHub repository that publishes releases)")
        fu.addRow(QLabel(f"Installed: {version_string(True)}    ·    install type: {install_kind()}"))
        fu.addRow(self.auto_update)
        fu.addRow("Update source", self.repo)
        tabs.addTab(up, "Updates")

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addWidget(tabs)
        lay.addWidget(buttons)

    @staticmethod
    def _spin(lo: int, hi: int, value: int, suffix: str) -> QSpinBox:
        sp = QSpinBox()
        sp.setRange(lo, hi)
        sp.setValue(value)
        sp.setSuffix(suffix)
        return sp

    def _paint_accent(self) -> None:
        c = QColor(self._accent)
        fg = "#000000" if c.lightness() > 128 else "#FFFFFF"
        self.accent_btn.setText(self._accent.upper())
        self.accent_btn.setStyleSheet(f"background:{self._accent}; color:{fg}; font-weight:bold;")

    def _pick_accent(self) -> None:
        c = QColorDialog.getColor(QColor(self._accent), self, "Accent colour")
        if c.isValid():
            self._accent = c.name().upper()
            self._paint_accent()

    def _preview_font(self) -> None:
        family = QApplication.font().family() if self.sys_font.isChecked() else self.font_combo.currentFont().family()
        self.font_preview.setStyleSheet(f'color:#CCCCCC; padding: 6px; border: 1px solid #2a2a2a; '
                                        f'font-family: "{family}"; font-size: {self.font_size.value()}pt;')

    def _choose_export_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Contact sheets folder", self.export_folder.text())
        if folder:
            self.export_folder.setText(folder)
            self.export_fixed.setChecked(True)

    def _sync_now(self) -> None:
        win = self.parent()
        if win is not None and hasattr(win, "sync_all"):
            win.sync_all()

    def _reset_appearance(self) -> None:
        d = DEFAULT_SETTINGS
        self.sys_font.setChecked(True)
        self.font_size.setValue(d["font_size"])
        self.scale.setValue(d["ui_scale"])
        self._accent = d["accent"]
        self._paint_accent()
        self.menu_mode.setCurrentIndex(self.menu_mode.findData(d["menu_mode"]))
        self.tb_area.setCurrentIndex(self.tb_area.findData(d["toolbar_area"]))
        self.rebate.setValue(d["rebate_scale"])

    def restart_needed(self) -> bool:
        return self.scale.value() != self._start_scale

    def _save(self) -> None:
        values = {
            "font_family": "" if self.sys_font.isChecked() else self.font_combo.currentFont().family(),
            "font_size": self.font_size.value(), "ui_scale": self.scale.value(), "accent": self._accent,
            "menu_mode": self.menu_mode.currentData(), "toolbar_area": self.tb_area.currentData(),
            "toolbar_style": self.tb_style.currentData(),
            "rebate_scale": self.rebate.value(), "default_columns": self.cols.value(),
            "tray_icon": self.tray_icon.isChecked(),
            "hover_loupe": self.hover_loupe.isChecked(), "autosave_secs": self.autosave.value(),
            "sync_mode": next(k for k, rb in self.sync_radios.items() if rb.isChecked()),
            "sync_delay": self.sync_delay.value(),
            "rapidraw_exif": self.rapidraw_exif.isChecked(), "xmp_sync": self.xmp_sync.isChecked(),
            "star_ratings": {h: sp.value() for h, sp in self.star_spins.items()},
            "brush_color": self.start_color.currentData(),
            "print_marks": self.print_marks.isChecked(),
            "print_direct": self.print_direct.isChecked(), "print_ink_saver": bool(self.sheet_style.currentData()),
            "sideways_verticals": self.sideways.isChecked(),
            "number_style": self.num_style.currentData(), "number_start": self.num_start.value(),
            "export_mode": "folder" if self.export_fixed.isChecked() else "ask",
            "export_folder": self.export_folder.text().strip() or DEFAULT_SETTINGS["export_folder"],
            "export_format": self.export_format.currentData(), "export_size": self.export_size.currentData(),
            "export_fullres": self.export_fullres.isChecked(),
            "print_header": self.print_header.isChecked(), "auto_update_check": self.auto_update.isChecked(),
            "update_repo": self.repo.text().strip()}
        for key, value in values.items():
            self.cfg.set_setting(key, value)
        self.cfg.save()
        self.accept()


class WelcomePage(QWidget):
    """Shown while no roll is open: a big Import button, recent rolls, and a drop hint."""

    def __init__(self, win: "MainWindow") -> None:
        super().__init__()
        self.win = win
        lay = QVBoxLayout(self)
        lay.addStretch(2)
        title = QLabel("ProofMark")
        title.setObjectName("amber")
        title.setAlignment(Qt.AlignCenter)
        title.setStyleSheet("font-size: 30pt; letter-spacing: 2px;")
        sub = QLabel("Darkroom contact-sheet proofing")
        sub.setAlignment(Qt.AlignCenter)
        sub.setStyleSheet("color:#999; font-size: 12pt;")
        self.import_btn = QPushButton("  Import Rolls…")
        self.import_btn.setObjectName("welcomeImport")
        ic = tool_icon("adw:folder-open")
        if ic is not None:
            self.import_btn.setIcon(ic.pixmap(QSize(24, 24), QIcon.Normal, QIcon.On))
            self.import_btn.setIconSize(QSize(24, 24))
        self.import_btn.clicked.connect(win.import_roll)
        self.job_btn = QPushButton("  New Job…")
        self.job_btn.setObjectName("welcomeImport")
        self.job_btn.setToolTip("Several rolls of one shoot on one sheet: their starred frames together (Ctrl+J)")
        ic = tool_icon("tool:job")
        if ic is not None:
            self.job_btn.setIcon(ic.pixmap(QSize(24, 24), QIcon.Normal, QIcon.On))
            self.job_btn.setIconSize(QSize(24, 24))
        self.job_btn.clicked.connect(win.new_job)
        for b in (self.import_btn, self.job_btn):
            b.setMinimumWidth(320)
        hint = QLabel("Pick one or more roll folders (Ctrl / Shift for several), or drop folders anywhere on this window")
        hint.setAlignment(Qt.AlignCenter)
        hint.setStyleSheet("color:#888;")
        row = QHBoxLayout()
        row.addStretch(1)
        buttons = QVBoxLayout()
        buttons.setSpacing(12)
        buttons.addWidget(self.import_btn)
        buttons.addWidget(self.job_btn)

        row.addLayout(buttons)
        row.addStretch(1)
        self.recent_title = QLabel("Recent rolls and jobs")
        self.recent_title.setAlignment(Qt.AlignCenter)
        self.recent_title.setStyleSheet("color:#bbb; font-weight: bold; margin-top: 18px;")
        self.recent_box = QVBoxLayout()
        recent_row = QHBoxLayout()
        recent_row.addStretch(1)
        recent_row.addLayout(self.recent_box)
        recent_row.addStretch(1)
        for w in (title, sub):
            lay.addWidget(w)
        lay.addSpacing(26)
        lay.addLayout(row)
        lay.addSpacing(8)
        lay.addWidget(hint)
        lay.addWidget(self.recent_title)
        lay.addLayout(recent_row)
        lay.addStretch(3)

    def show_session(self, names: list[str], crashed: bool) -> None:
        """Reopen Last Session appears only when there is one; after a crash it says so."""
        self.win.reopen_action.setEnabled(bool(names))
        self.win.reopen_action.setToolTip("Reopens:\n" + "\n".join(names) if names else "")

    def refresh(self) -> None:
        while self.recent_box.count():
            item = self.recent_box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        folders = [f for f in self.win.cfg.data.get("recent_folders", []) if Path(f).is_dir()][:6]
        self.recent_title.setVisible(bool(folders))
        for f in folders:
            p = Path(f)
            name = ("Job: " + p.name) if is_job_folder(p) else p.name
            b = QPushButton(f"{name}      ·  in {p.parent.name or p.parent}")
            b.setToolTip(f)  # the full path only on hover
            b.setObjectName("recentRoll")
            b.setMinimumWidth(520)
            b.clicked.connect(lambda _c=False, path=f: self.win.open_roll(Path(path)))
            self.recent_box.addWidget(b)


class RollInfoDialog(QDialog):
    """Title, shot date, lab, keywords and notes for a roll."""

    def __init__(self, roll: Roll, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.roll = roll
        self.setWindowTitle(f"Roll Info — {roll.folder.name}")
        self.resize(560, 420)
        self.title = QLineEdit(roll.title)
        self.title.setPlaceholderText(roll.folder.name)
        self.date = QLineEdit(roll.shot_date)
        self.date.setPlaceholderText("YYYY-MM-DD (read from the folder name when it has one)")
        self.date.setInputMask("")
        self.lab = QLineEdit(roll.lab)
        self.lab.setPlaceholderText("Lab or development, e.g. Rodinal 1+50, 11 min, 20 °C")
        self.keywords = QLineEdit(", ".join(roll.keywords))
        self.keywords.setPlaceholderText("Comma separated, e.g. portrait, Emmy, Nashville")
        self.note = QPlainTextEdit(roll.note)
        self.note.setPlaceholderText("Notes for the whole roll: paper, printing ideas…")
        self.positive = QCheckBox("These scans are negatives: show them as positives")
        self.positive.setChecked(roll.positive)
        self.positive.setToolTip("On screen and on printed or exported sheets only. Your files are never changed.")
        self.push = QComboBox()
        for n in (0, 1, 2, 3, -1, -2):
            self.push.addItem("Normal" if n == 0 else f"{'Pushed' if n > 0 else 'Pulled'} {n:+d}", n)
        self.push.setCurrentIndex(max(0, self.push.findData(roll.push)))
        self.push.setToolTip("Shown in the film comment, e.g. \"ISO 400+, pushed +1\"")
        form = QFormLayout()
        form.addRow("Title", self.title)
        form.addRow("Shot date", self.date)
        form.addRow("Lab / developer", self.lab)
        form.addRow("Development", self.push)
        form.addRow("Keywords", self.keywords)
        form.addRow("Notes", self.note)
        form.addRow("", self.positive)
        hint = QLabel("Printed in the sheet header. Keywords become RapidRAW tags and .xmp keywords;\n"
                      "the lab joins the film / camera / lens comment.")
        hint.setStyleSheet("color:#999;")
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(hint)
        lay.addWidget(buttons)

    def _save(self) -> None:
        date = self.date.text().strip()
        if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            QMessageBox.warning(self, "Shot date", "Please write the date as YYYY-MM-DD, or leave it empty.")
            return
        r = self.roll
        r.title, r.shot_date, r.lab = self.title.text().strip(), date, self.lab.text().strip()
        r.keywords = [k.strip() for k in self.keywords.text().split(",") if k.strip()]
        r.note = self.note.toPlainText().strip()
        r.push = int(self.push.currentData() or 0)
        self.accept()

    @property
    def wants_positive(self) -> bool:
        return self.positive.isChecked()


class ExportSelectsDialog(QDialog):
    """Copy the selected frames (and their sidecars) to a folder and write a selects list for a lab order."""

    def __init__(self, roll: Roll, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.roll = roll
        self.report = ""
        self.setWindowTitle("Export Selects")
        self.resize(560, 300)
        self.min_rating = QSpinBox()
        self.min_rating.setRange(1, 5)
        self.min_rating.setSuffix(" ★ or better")
        self.min_rating.valueChanged.connect(self._update_count)
        self.dest = QLineEdit(str(roll.folder / "Selects"))
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        dest_row = QHBoxLayout()
        dest_row.addWidget(self.dest, 1)
        dest_row.addWidget(browse)
        self.copy_images = QCheckBox("Copy the image files")
        self.copy_images.setChecked(True)
        self.copy_sidecars = QCheckBox("Copy their sidecars too (.pmdata, .rrdata, .xmp) so ratings and marks travel along")
        self.copy_sidecars.setChecked(True)
        self.write_list = QCheckBox("Write selects.csv (frame, file, rating, marks, note) — handy for a lab print order")
        self.write_list.setChecked(True)
        self.count = QLabel("")
        self.count.setObjectName("amber")
        form = QFormLayout()
        form.addRow("Frames rated", self.min_rating)
        form.addRow("Export to", dest_row)
        form.addRow(self.copy_images)
        form.addRow(self.copy_sidecars)
        form.addRow(self.write_list)
        form.addRow(self.count)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Export")
        buttons.accepted.connect(self._export)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addStretch(1)
        lay.addWidget(buttons)
        self._update_count()

    def _selected(self) -> list[tuple[int, Frame]]:
        return [(i, fr) for i, fr in enumerate(self.roll.frames) if fr.rating >= self.min_rating.value()]

    def _update_count(self) -> None:
        n = len(self._selected())
        self.count.setText(f"{n} frame(s) selected  (rejects are never exported)")

    def _browse(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Export selects to", self.dest.text() or str(self.roll.folder))
        if folder:
            self.dest.setText(folder)

    def _export(self) -> None:
        import csv
        frames = self._selected()
        if not frames:
            QMessageBox.information(self, "Export Selects", "No frames are rated that high yet.")
            return
        dest = Path(self.dest.text().strip()).expanduser()
        rolls = {self.roll.source_of(fr).folder.resolve() for _i, fr in frames} | {self.roll.folder.resolve()}
        if dest.resolve() in rolls:
            QMessageBox.warning(self, "Export Selects", "Choose a different folder from the roll itself.")
            return
        copied = skipped = 0
        try:
            dest.mkdir(parents=True, exist_ok=True)
            for _i, fr in frames:
                files = [fr.path] if self.copy_images.isChecked() else []
                if self.copy_sidecars.isChecked():
                    files += [pm_sidecar_path(fr.path), rr_sidecar_path(fr.path), fr.path.with_suffix(".xmp"),
                              fr.path.with_name(fr.path.name + ".xmp")]
                for src in files:
                    if not src.exists():
                        continue
                    target = dest / src.name
                    if target.exists():  # never overwrite
                        skipped += 1
                        continue
                    shutil.copy2(src, target)
                    copied += 1
            if self.write_list.isChecked():
                with open(dest / "selects.csv", "w", newline="", encoding="utf-8") as fh:
                    w = csv.writer(fh)
                    w.writerow(["frame", "file", "rating", "marks", "note", "roll", "film", "camera", "lens"])
                    for i, fr in frames:
                        src = self.roll.source_of(fr)
                        w.writerow([self.roll.label(i), fr.name, fr.rating, " ".join(sorted({m.kind for m in fr.marks})),
                                    fr.note, src.folder.name, src.film, src.camera, src.lens])
        except OSError as exc:
            QMessageBox.warning(self, "Export Selects", f"Export stopped:\n{exc}")
            return
        self.report = (f"Exported {len(frames)} frame(s) to\n{dest}\n\n{copied} file(s) copied"
                       + (f", {skipped} already there (left untouched)" if skipped else "")
                       + ("\nselects.csv written" if self.write_list.isChecked() else ""))
        self.accept()


class UpdateDialog(QDialog):
    """Shows release notes for a newer version. Returns 2 from exec() when 'Update Now' is chosen."""

    def __init__(self, info: dict[str, Any], kind: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Update available")
        self.resize(580, 480)
        head = QLabel(f"<h3 style='color:{ACCENT_HEX};'>ProofMark v{escape(str(info['latest']))} is available</h3>"
                      f"<p>You have v{APP_VERSION} (build {BUILD_NUMBER}).</p>")
        notes = QTextBrowser()
        notes.setOpenExternalLinks(True)
        notes.setMarkdown(info.get("notes") or "_No release notes provided._")
        lay = QVBoxLayout(self)
        lay.addWidget(head)
        lay.addWidget(notes, 1)
        hints = {
            "flatpak": f"Installed as a Flatpak. Update from GNOME Software, or run:  flatpak update {APP_ID}",
            "system": "Installed from a package. Update from GNOME Software, or run:  sudo dnf upgrade proofmark",
            "script": "Update Now downloads the new proofmark.py, verifies its checksum and keeps a .bak copy of this version.",
            "git": "Update Now runs  git pull --ff-only  in the application folder."}
        hint = QLabel(hints.get(kind, ""))
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#999;")
        lay.addWidget(hint)
        row = QHBoxLayout()
        row.addStretch(1)
        if kind in ("git", "script"):
            upd = QPushButton("Update Now")
            upd.clicked.connect(lambda: self.done(2))
            row.addWidget(upd)
        page = QPushButton("Release Page")
        page.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(str(info.get("page", "")))))
        later = QPushButton("Later")
        later.clicked.connect(self.reject)
        row.addWidget(page)
        row.addWidget(later)
        lay.addLayout(row)


# ── Toolbar icons: GNOME (Adwaita) symbolic icons, plus drawn ones for the grease-pencil tools ──

ADWAITA_SYMBOLIC = [Path(d) / "icons" / "Adwaita" / "symbolic"
                    for d in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":") + ["/usr/share"]]


def _adwaita_svg(name: str) -> Optional[Path]:
    for base in ADWAITA_SYMBOLIC:
        for sub in ("actions", "status", "devices", "categories", "ui", "places", "apps"):
            f = base / sub / f"{name}-symbolic.svg"
            if f.exists():
                return f
    return None


def _draw_glyph(kind: str, p: QPainter, s: float) -> None:
    """Icons for ProofMark's own tools, drawn like the marks they make (s = icon size)."""
    m = s * 0.16
    if kind == "star":
        pts = [QPointF(s / 2 + s * 0.42 * math.cos(-math.pi / 2 + 4 * math.pi / 5 * i),
                       s / 2 + 0.04 * s + s * 0.42 * math.sin(-math.pi / 2 + 4 * math.pi / 5 * i)) for i in range(6)]
        p.drawPolyline(pts)
    elif kind == "reject":
        r = QRectF(m, m, s - 2 * m, s - 2 * m)
        p.drawRect(r)
        p.drawLine(r.topLeft(), r.bottomRight())
        p.drawLine(r.topRight(), r.bottomLeft())
    elif kind in ("push", "pull"):
        p.drawLine(QPointF(m, s / 2), QPointF(s - m, s / 2))
        if kind == "push":
            p.drawLine(QPointF(s / 2, m), QPointF(s / 2, s - m))
    elif kind == "crop":
        a, b = s * 0.3, s * 0.7
        for x in (a, b):
            p.drawLine(QPointF(x, m * 0.5), QPointF(x, s - m * 0.5))
        for y in (a, b):
            p.drawLine(QPointF(m * 0.5, y), QPointF(s - m * 0.5, y))
    elif kind == "line":
        path = QPainterPath(QPointF(m, s * 0.65))
        path.cubicTo(QPointF(s * 0.35, s * 0.2), QPointF(s * 0.55, s * 0.9), QPointF(s - m, s * 0.35))
        p.drawPath(path)
    elif kind == "arrow":
        a, b = QPointF(m, s - m), QPointF(s - m, m)
        p.drawLine(a, b)
        p.drawPolyline([QPointF(s - m - s * 0.32, m), b, QPointF(s - m, m + s * 0.32)])
    elif kind == "ring":
        p.drawRoundedRect(QRectF(m, m * 1.4, s - 2 * m, s - 2.8 * m), s * 0.22, s * 0.22)
    elif kind == "move":
        c, e = s / 2, s * 0.13
        p.drawLine(QPointF(m * 0.6, c), QPointF(s - m * 0.6, c))
        p.drawLine(QPointF(c, m * 0.6), QPointF(c, s - m * 0.6))
        for x, y, dx, dy in ((m * 0.6, c, 1, 0), (s - m * 0.6, c, -1, 0), (c, m * 0.6, 0, 1), (c, s - m * 0.6, 0, -1)):
            p.drawPolyline([QPointF(x + dx * e + dy * e, y + dy * e + dx * e), QPointF(x, y),
                            QPointF(x + dx * e - dy * e, y + dy * e - dx * e)])
    elif kind == "brush":  # brush size: a small and a large dot
        p.setBrush(p.pen().color())
        p.drawEllipse(QPointF(s * 0.28, s * 0.62), s * 0.1, s * 0.1)
        p.drawEllipse(QPointF(s * 0.66, s * 0.5), s * 0.22, s * 0.22)
    elif kind in ("rotate-left", "rotate-right"):  # a film negative with a turning arrow around it
        fw, fh = s * 0.40, s * 0.30
        frame = QRectF(s / 2 - fw / 2, s / 2 - fh / 2, fw, fh)
        p.drawRect(frame)
        hole = max(1.0, s * 0.04)
        for k in range(3):  # sprocket holes along the top and bottom edge
            x = frame.left() + fw * (0.2 + 0.3 * k)
            for y in (frame.top() + hole * 1.6, frame.bottom() - hole * 1.6):
                p.drawPoint(QPointF(x, y))
        r = s * 0.40
        box = QRectF(s / 2 - r, s / 2 - r, 2 * r, 2 * r)
        cw = kind == "rotate-right"
        start, span = (120, -250) if cw else (60, 250)  # degrees, Qt counts anticlockwise from 3 o'clock
        p.drawArc(box, int(start * 16), int(span * 16))
        end = math.radians(start + span)
        tip = QPointF(s / 2 + r * math.cos(end), s / 2 - r * math.sin(end))
        # arrowhead pointing along the direction of travel
        d = -1 if cw else 1
        tx, ty = -math.sin(end) * d, -math.cos(end) * d
        a = s * 0.16
        for ang in (0.5, -0.5):
            ca, sa = math.cos(ang), math.sin(ang)
            p.drawLine(tip, QPointF(tip.x() - a * (tx * ca - ty * sa), tip.y() - a * (tx * sa + ty * ca)))
    elif kind == "group":  # two look-alike frames pulled together, one apart
        w, h = s * 0.30, s * 0.24
        p.drawRect(QRectF(m * 0.6, s * 0.22, w, h))
        p.drawRect(QRectF(m * 0.6 + w * 0.35, s * 0.22 + h * 0.45, w, h))
        p.drawRect(QRectF(s - m * 0.6 - w, s * 0.58, w, h))
        p.drawLine(QPointF(s * 0.55, s * 0.32), QPointF(s * 0.78, s * 0.32))
    elif kind == "next-round":  # a star with an arrow onward
        cx, cy, r = s * 0.36, s * 0.52, s * 0.28
        pts = [QPointF(cx + r * math.cos(-math.pi / 2 + 4 * math.pi / 5 * i),
                       cy + r * math.sin(-math.pi / 2 + 4 * math.pi / 5 * i)) for i in range(6)]
        p.drawPolyline(pts)
        a, b = QPointF(s * 0.66, s * 0.52), QPointF(s - m * 0.5, s * 0.52)
        p.drawLine(a, b)
        p.drawPolyline([QPointF(b.x() - s * 0.13, s * 0.39), b, QPointF(b.x() - s * 0.13, s * 0.65)])
    elif kind == "develop":  # editing sliders
        for k, x in enumerate((0.35, 0.65, 0.45)):
            y = s * (0.25 + 0.25 * k)
            p.drawLine(QPointF(m * 0.6, y), QPointF(s - m * 0.6, y))
            p.setBrush(p.pen().color())
            p.drawEllipse(QPointF(s * x, y), s * 0.08, s * 0.08)
            p.setBrush(Qt.NoBrush)
    elif kind == "job":  # three film frames from different rolls, stacked
        w, h = s * 0.5, s * 0.34
        for k in range(3):
            p.drawRect(QRectF(m * 0.5 + k * s * 0.14, m * 0.6 + k * s * 0.18, w, h))
    elif kind == "filter":  # a funnel
        p.drawPolygon([QPointF(m, m * 1.2), QPointF(s - m, m * 1.2), QPointF(s * 0.58, s * 0.55),
                       QPointF(s * 0.58, s - m), QPointF(s * 0.42, s - m * 1.6), QPointF(s * 0.42, s * 0.55)])


_ICON_CACHE: dict[str, QIcon] = {}


def tool_icon(name: str) -> Optional[QIcon]:
    """
    "adw:<gnome icon>" or "tool:<glyph>": light on the dark bar, black on the orange checked button,
    dim when disabled. None when the GNOME icon isn't installed (the button keeps its text).
    """
    if name in _ICON_CACHE:
        return _ICON_CACHE[name]
    svg: Optional[QSvgRenderer] = None
    if name.startswith("adw:"):
        f = _adwaita_svg(name[4:])
        if f is None:
            return None
        svg = QSvgRenderer(str(f))
    icon = QIcon()
    shades = ((QIcon.Normal, QIcon.Off, "#DDDDDD"), (QIcon.Active, QIcon.Off, "#FFFFFF"),
              (QIcon.Normal, QIcon.On, "#000000"), (QIcon.Active, QIcon.On, "#000000"),
              (QIcon.Disabled, QIcon.Off, "#4A4A4A"), (QIcon.Disabled, QIcon.On, "#7A6440"))
    for size in (16, 20, 24, 32, 48):
        for mode, state, colour in shades:
            img = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
            img.fill(Qt.transparent)
            p = QPainter(img)
            p.setRenderHint(QPainter.Antialiasing)
            if svg is not None:
                svg.render(p, QRectF(0, 0, size, size))
                p.setCompositionMode(QPainter.CompositionMode_SourceIn)  # recolour the black symbolic icon
                p.fillRect(img.rect(), QColor(colour))
            else:
                pen = QPen(QColor(colour), max(1.4, size / 11), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
                p.setPen(pen)
                p.setBrush(Qt.NoBrush)
                _draw_glyph(name[5:], p, float(size))
            p.end()
            icon.addPixmap(QPixmap.fromImage(img), mode, state)
    _ICON_CACHE[name] = icon
    return icon


TOOL_ICONS = {T_INSPECT: "adw:system-search", T_STAR: "tool:star", T_REJECT: "tool:reject", T_PUSH: "tool:push",
              T_PULL: "tool:pull", T_CROP: "tool:crop", T_LINE: "tool:line", T_ARROW: "tool:arrow",
              T_RING: "tool:ring", T_ADJUST: "tool:move"}


class MenuCombo(QToolButton):
    """
    A dropdown that takes one icon's width on the toolbar (the full choice is in its menu and tooltip).
    It answers like the QComboBox it replaces. It lights up when set to anything but its first choice.
    """

    currentIndexChanged = Signal(int)

    def __init__(self, icon: str, caption: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.caption = caption
        self._items: list[tuple[str, Any]] = []
        self._index = -1
        ic = tool_icon(icon)
        if ic is not None:
            self.setIcon(ic)
        else:
            self.setText(caption)
        self.setPopupMode(QToolButton.InstantPopup)
        self.setCheckable(True)
        self._menu = QMenu(self)
        self._group = QActionGroup(self)
        self._group.setExclusive(True)
        self.setMenu(self._menu)
        self._tip = ""

    def addItem(self, label: str, data: Any = None) -> None:  # noqa: N802
        act = self._menu.addAction(label)
        act.setCheckable(True)
        self._group.addAction(act)
        n = len(self._items)
        act.triggered.connect(lambda _c=False, i=n: self.setCurrentIndex(i))
        self._items.append((label, data))
        if self._index < 0:
            self.setCurrentIndex(0)

    def count(self) -> int:
        return len(self._items)

    def currentIndex(self) -> int:  # noqa: N802
        return self._index

    def currentData(self) -> Any:  # noqa: N802
        return self._items[self._index][1] if 0 <= self._index < len(self._items) else None

    def currentText(self) -> str:  # noqa: N802
        return self._items[self._index][0] if 0 <= self._index < len(self._items) else ""

    def findData(self, data: Any) -> int:  # noqa: N802
        return next((i for i, (_l, d) in enumerate(self._items) if d == data), -1)

    def setCurrentIndex(self, i: int) -> None:  # noqa: N802
        if not 0 <= i < len(self._items):
            return
        changed = i != self._index
        self._index = i
        self._menu.actions()[i].setChecked(True)
        self.setChecked(i != 0)
        self._update_tip()
        if changed and not self.signalsBlocked():
            self.currentIndexChanged.emit(i)

    def setToolTip(self, tip: str) -> None:  # noqa: N802
        self._tip = tip
        self._update_tip()

    def _update_tip(self) -> None:
        super().setToolTip(f"{self.caption}: {self.currentText()}" + (f"\n{self._tip}" if self._tip else ""))

    def mousePressEvent(self, e) -> None:  # noqa: N802
        self.setChecked(self._index != 0)  # a click opens the menu; it must not flip the lit state
        super().mousePressEvent(e)
        self.setChecked(self._index != 0)


class IconLabel(QLabel):
    """A toolbar caption that shows an icon (with its words in the tooltip) or the words themselves."""

    def __init__(self, text: str, icon: str, tip: str) -> None:
        super().__init__(text)
        self.words, self.icon_name = text, icon
        self.setToolTip(tip)

    def set_icon_mode(self, on: bool) -> None:
        ic = tool_icon(self.icon_name) if on else None
        if ic is not None:
            self.setPixmap(ic.pixmap(QSize(18, 18)))
            self.setContentsMargins(6, 0, 2, 0)
        else:
            self.setText(self.words)
            self.setContentsMargins(0, 0, 0, 0)


class JumpSlider(QSlider):
    """
    A slider that jumps straight to where you click (instead of stepping towards it), then drags.
    It has detents: a click within 8 of a stop lands on it, and dragging pauses within 4 of one.
    """

    detents: list[int] = []

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.sliderMoved.connect(lambda v: self._snap(v, 4))

    def _snap(self, value: int, tolerance: int) -> int:
        near = min(self.detents, key=lambda d: abs(d - value)) if self.detents else value
        if abs(near - value) <= tolerance and near != value:
            self.setValue(near)
            return near
        return value

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.LeftButton:
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            handle = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
            if not handle.contains(e.position().toPoint()):
                groove = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
                x = int(e.position().x()) - groove.x() - handle.width() // 2
                span = max(1, groove.width() - handle.width())
                v = QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), x, span, opt.upsideDown)
                self.setValue(self._snap(v, 8))
        super().mousePressEvent(e)  # now on the handle, so a drag carries on from here


class FavCombo(QComboBox):
    """Combo whose closed box and open list items both support a right-click menu."""

    itemContextRequested = Signal(str, QPoint)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._closed_menu)
        self.view().viewport().installEventFilter(self)

    def _closed_menu(self, pos: QPoint) -> None:
        data = self.currentData()
        if data:
            self.itemContextRequested.emit(str(data), self.mapToGlobal(pos))

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if (obj is self.view().viewport() and ev.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease)
                and ev.button() == Qt.RightButton):
            if ev.type() == QEvent.MouseButtonPress:
                idx = self.view().indexAt(ev.position().toPoint())
                if idx.isValid():
                    data = self.itemData(idx.row())
                    gpos = ev.globalPosition().toPoint()
                    self.hidePopup()
                    QTimer.singleShot(0, lambda: self.itemContextRequested.emit(str(data), gpos))
            return True
        return super().eventFilter(obj, ev)


# ════════════════════════════════════════════════════════════════════════════
# 3. BACKGROUND WORKERS
# ════════════════════════════════════════════════════════════════════════════

def _pil_to_qimage(img: Image.Image) -> QImage:
    img = img.convert("RGB")
    w, h = img.size
    return QImage(img.tobytes(), w, h, w * 3, QImage.Format_RGB888).copy()


def open_any_image(path: Path) -> Image.Image:
    """Decode a standard image or RAW file into an upright RGB PIL image."""
    if path.suffix.lower() in RAW_EXTS:
        if rawpy is None:
            raise RuntimeError("rawpy is not installed")
        with rawpy.imread(str(path)) as raw:
            img: Optional[Image.Image] = None
            try:
                thumb = raw.extract_thumb()
                if thumb.format == rawpy.ThumbFormat.JPEG:
                    img = Image.open(io.BytesIO(thumb.data))
                    img.load()
                elif thumb.format == rawpy.ThumbFormat.BITMAP:
                    img = Image.fromarray(thumb.data)
            except Exception:  # no / unsupported embedded preview
                img = None
            if img is None or max(img.size) < 1200:
                rgb = raw.postprocess(use_camera_wb=True, half_size=True, output_bps=8)
                img = Image.fromarray(rgb)
    else:
        img = Image.open(path)
        if path.suffix.lower() in (".jpg", ".jpeg"):
            img.draft("RGB", (PREVIEW_W * 2, PREVIEW_H * 2))
        img.load()
    img = ImageOps.exif_transpose(img)
    return img.convert("RGB")


_cache_pruned = False
PREVIEW_CACHE_LIMIT = 1500 * 1024 * 1024  # bytes; oldest previews are dropped past this


def preview_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "proofmark" / "previews"


def preview_cache_path(path: Path) -> Optional[Path]:
    """
    Where the decoded preview of `path` is kept, or None when caching wouldn't help (a small JPEG
    decodes as fast as its cached copy). The key changes when the file does, so edits are seen.
    """
    try:
        st = path.stat()
    except OSError:
        return None
    if path.suffix.lower() in (".jpg", ".jpeg") and st.st_size < 3 * 1024 * 1024:
        return None
    key = hashlib.sha1(f"{path.resolve()}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()
    return preview_cache_dir() / key[:2] / f"{key}.jpg"


def prune_preview_cache(limit: int = PREVIEW_CACHE_LIMIT) -> None:
    try:
        files = [(f.stat().st_mtime, f.stat().st_size, f) for f in preview_cache_dir().glob("*/*.jpg")]
    except OSError:
        return
    total = sum(s for _m, s, _f in files)
    for _m, size, f in sorted(files):
        if total <= limit:
            break
        try:
            f.unlink()
            total -= size
        except OSError:
            pass


def load_preview(path: Path) -> Image.Image:
    """The frame at preview size, from the cache when it has it."""
    cached = preview_cache_path(path)
    if cached is not None and cached.exists():
        try:
            with Image.open(cached) as im:
                im.load()
                os.utime(cached)  # recently used: kept longest
                return im.convert("RGB")
        except (OSError, ValueError):
            pass
    preview = open_any_image(path)
    preview.thumbnail((PREVIEW_W, PREVIEW_H), Image.LANCZOS)
    if cached is not None:
        try:
            cached.parent.mkdir(parents=True, exist_ok=True)
            tmp = cached.with_suffix(".tmp")
            preview.save(tmp, "JPEG", quality=92)
            os.replace(tmp, cached)
        except OSError:
            pass
    return preview


def logs_errors(run: Callable[[Any], None]) -> Callable[[Any], None]:
    """For QThread.run: PySide never passes an error there to sys.excepthook, and the thread then
    never finishes (closing ProofMark would wait for it forever). Log it and let the thread end."""
    def wrapper(self: Any) -> None:
        try:
            run(self)
        except Exception:
            sys.excepthook(*sys.exc_info())
    return wrapper


# ── your RapidRAW edits on the sheet ────────────────────────────────────────
# RapidRAW keeps a 1280 px preview of every photo it has shown, with your edits applied, in its cache.
# Its file name is a BLAKE3 hash of the photo's path, the photo's modification time, the edit settings
# and RapidRAW's render settings (RapidRAW src-tauri/src/library/thumbnails.rs). If RapidRAW ever names
# them differently nothing breaks: ProofMark falls back to an exported JPEG, then to the scan itself.
try:
    import blake3 as _blake3  # pip install --user blake3
except ImportError:
    _blake3 = None

_XDG_CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
_XDG_DATA = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
RR_THUMBS = _XDG_CACHE / "io.github.CyberTimon.RapidRAW" / "thumbnails"
RR_SETTINGS = _XDG_DATA / "io.github.CyberTimon.RapidRAW" / "settings.json"
RR_ALPHA_EXTS = {".png", ".webp", ".tif", ".tiff", ".gif", ".bmp", ".tga", ".ico", ".dds", ".qoi", ".exr", ".avif"}
EDIT_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp"}


def _rust_f32(v: float) -> str:
    """How Rust prints an f32 with {:?}: the shortest decimal that reads back as the same f32."""
    import struct
    x = struct.unpack("f", struct.pack("f", float(v)))[0]
    for digits in range(1, 10):
        text = f"{x:.{digits}g}"
        if struct.unpack("f", struct.pack("f", float(text)))[0] == x:
            return text if ("." in text or "e" in text) else text + ".0"
    return repr(x)


def rr_render_key(settings: dict[str, Any], is_raw: bool = False) -> str:
    def tonemapper(raw: bool) -> str:
        if not settings.get("tonemapperOverrideEnabled"):
            return "None"
        name = settings.get("defaultRawTonemapper" if raw else "defaultNonRawTonemapper") or ("agx" if raw else "basic")
        return f"Some({1 if name == 'agx' else 0})"
    exposure = (f"Some({_rust_f32(settings.get('baselineExposure', 0.7))})"
                if settings.get("enableBaselineExposure", True) else "None")
    keep = "true" if settings.get("compensateHighlightPreservation", True) else "false"
    always = settings.get("alwaysDecodeRawThumbnails", False)
    return (f"RenderOptions {{ tonemapper_override: {tonemapper(is_raw)}, non_raw_tonemapper_override: {tonemapper(False)}, "
            f"baseline: BaselineOptions {{ baseline_exposure: {exposure}, compensate_highlight_preservation: {keep} }} }}"
            + ("None" if always is None else f"Some({'true' if always else 'false'})"))


def _serde_json(v: Any) -> str:
    """serde_json::to_vec of a Value: compact, object keys sorted."""
    if isinstance(v, dict):
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + _serde_json(v[k]) for k in sorted(v)) + "}"
    if isinstance(v, list):
        return "[" + ",".join(_serde_json(x) for x in v) + "]"
    if isinstance(v, float):
        text = repr(v)
        if "e" in text:
            mant, exp = text.split("e")
            text = f"{mant}e{int(exp)}"
        return text
    return json.dumps(v, ensure_ascii=False)


def rapidraw_edits(image: Path) -> Optional[Any]:
    """The edit settings RapidRAW saved for this photo, or None when it has none."""
    try:
        data = json.loads(rr_sidecar_path(image).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    adj = data.get("adjustments") if isinstance(data, dict) else None
    if isinstance(adj, dict):
        adj = {k: v for k, v in adj.items() if k != "rating"}
        if not adj or set(adj) == {"baselineExposure"}:
            return None
    return adj or None


def rapidraw_cached_preview(image: Path, settings: Optional[dict[str, Any]] = None) -> Optional[Path]:
    """RapidRAW's own edited preview of this photo, if it has one for the current edits."""
    if _blake3 is None:
        return None
    adj = rapidraw_edits(image)
    if adj is None:
        return None
    if settings is None:
        try:
            settings = json.loads(RR_SETTINGS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            settings = {}
    try:
        h = _blake3.blake3()
        h.update(str(image).encode("utf-8"))
        h.update(int(image.stat().st_mtime).to_bytes(8, "little"))
        h.update(_serde_json(adj).encode("utf-8"))
        h.update(rr_render_key(settings or {}, image.suffix.lower() in RAW_EXTS).encode("utf-8"))
        if image.suffix.lower() in RR_ALPHA_EXTS:
            h.update(b"checkerboard")
    except OSError:
        return None
    found = RR_THUMBS / f"{h.hexdigest()}_medium.jpg"
    return found if found.is_file() else None


def exported_edits_index(folder: str) -> dict[str, Path]:
    """Exported photos in `folder` (and below) by file name without extension, newest kept."""
    index: dict[str, tuple[float, Path]] = {}
    root = Path(folder).expanduser() if folder else None
    if root is None or not root.is_dir():
        return {}
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            f = Path(dirpath) / name
            if f.suffix.lower() not in EDIT_EXTS:
                continue
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            stem = f.stem.lower()
            if stem not in index or mtime > index[stem][0]:
                index[stem] = (mtime, f)
    return {k: v[1] for k, v in index.items()}


def find_edit(image: Path, exports: dict[str, Path], settings: Optional[dict[str, Any]] = None) -> tuple[str, Optional[Path]]:
    """Where your edit of this photo can be seen: RapidRAW's preview, else an export, else nowhere."""
    cached = rapidraw_cached_preview(image, settings)
    if cached is not None:
        return "rapidraw", cached
    exported = exports.get(image.stem.lower())
    if exported is not None and exported.resolve() != image.resolve():
        return "export", exported
    return "", None


# ── a RapidRAW album per job ────────────────────────────────────────────────
# RapidRAW keeps every album in one file, albums/albums.json: a list of {"type": "album", "id", "name",
# "icon", "images": [paths]} and {"type": "group", "id", "name", "icon", "children": [...]}
# (RapidRAW src-tauri/src/library/albums.rs). An album only points at the photos: edits and stars made
# there go to each photo's own sidecar. ProofMark touches nothing but its own "ProofMark" group.
RR_ALBUMS = _XDG_DATA / "io.github.CyberTimon.RapidRAW" / "albums" / "albums.json"
RR_GROUP_ID = "proofmark-jobs"


def rr_album_id(job_folder: Path) -> str:
    return "proofmark-" + hashlib.sha1(str(job_folder.resolve()).encode("utf-8")).hexdigest()[:12]


def rapidraw_running() -> bool:
    for comm in Path("/proc").glob("[0-9]*/comm"):
        try:
            if comm.read_text().strip().lower() == "rapidraw":
                return True
        except OSError:
            continue
    return False


def sync_rapidraw_album(job_folder: Path, name: str, images: list[Path]) -> str:
    """
    Put this job's album (the photos on its sheet) in RapidRAW's ProofMark group. Returns "" when done,
    else why it was left alone. Your own albums and groups are never changed.
    """
    path = RR_ALBUMS
    tree: Any = []
    if path.exists():
        try:
            tree = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return "RapidRAW's album list couldn't be read, so it was left alone"
        if not isinstance(tree, list):
            return "RapidRAW's album list isn't in the expected form, so it was left alone"
        backup = path.with_name("albums.json.bak-before-proofmark")
        if not backup.exists():
            try:
                shutil.copy2(path, backup)
            except OSError:
                return "couldn't back up RapidRAW's album list, so it was left alone"
    group = next((x for x in tree if isinstance(x, dict) and x.get("type") == "group" and x.get("id") == RR_GROUP_ID), None)
    if group is None:
        group = {"type": "group", "id": RR_GROUP_ID, "name": "ProofMark", "icon": None, "children": []}
        tree.append(group)
    children = group.setdefault("children", [])
    album_id = rr_album_id(job_folder)
    album = next((x for x in children if isinstance(x, dict) and x.get("id") == album_id), None)
    if album is None:
        album = {"type": "album", "id": album_id, "name": name, "icon": None, "images": []}
        children.append(album)
    album["name"] = name
    album["images"] = [str(p) for p in images]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(tree, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        return f"couldn't write RapidRAW's album list ({exc})"
    return ""


class EditPreviewThread(QThread):
    """Finds and decodes edited previews off the UI thread; only frames whose edit changed are sent."""

    editReady = Signal(int, str, str, QImage, QImage)  # index, source, path ("" = no edit any more)

    def __init__(self, items: list[tuple[int, Path, Optional[Path]]], exports_folder: str,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.items = items
        self.exports_folder = exports_folder
        self._abort = False

    def stop(self) -> None:
        self._abort = True

    @logs_errors
    def run(self) -> None:
        exports = exported_edits_index(self.exports_folder)
        try:
            settings = json.loads(RR_SETTINGS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            settings = {}
        for idx, path, current in self.items:
            if self._abort:
                return
            source, found = find_edit(path, exports, settings)
            if found == current:
                continue
            if found is None:
                self.editReady.emit(idx, "", "", QImage(), QImage())
                continue
            try:
                img = Image.open(found)
                img.draft("RGB", (PREVIEW_W, PREVIEW_H))
                img = ImageOps.exif_transpose(img).convert("RGB")
                img.thumbnail((PREVIEW_W, PREVIEW_H), Image.LANCZOS)
                thumb = img.copy()
                thumb.thumbnail((THUMB_W, THUMB_H), Image.LANCZOS)
                self.editReady.emit(idx, source, str(found), _pil_to_qimage(thumb), _pil_to_qimage(img))
            except Exception:  # an unreadable export is just not shown
                continue


class ImageLoaderThread(QThread):
    """Decodes thumbnails (450x320) and previews (1920x1440) off the UI thread."""

    frameReady = Signal(int, QImage, QImage)
    frameFailed = Signal(int, str)
    progress = Signal(int, int)

    def __init__(self, paths: list[Path], parent: Optional[QWidget] = None, first: int = 0) -> None:
        super().__init__(parent)
        self.paths = paths
        self.first = first  # index of paths[0] in the roll
        self._abort = False

    def stop(self) -> None:
        self._abort = True

    @logs_errors
    def run(self) -> None:
        total = len(self.paths)
        global _cache_pruned
        if not _cache_pruned:
            _cache_pruned = True
            prune_preview_cache()
        for i, path in enumerate(self.paths):
            if self._abort:
                return
            try:
                preview = load_preview(path)
                thumb = preview.copy()
                thumb.thumbnail((THUMB_W, THUMB_H), Image.LANCZOS)
                self.frameReady.emit(self.first + i, _pil_to_qimage(thumb), _pil_to_qimage(preview))
            except Exception as exc:  # corrupt file must never kill the loader
                self.frameFailed.emit(self.first + i, f"{path.name}: {exc}")
            self.progress.emit(self.first + i + 1, self.first + total)


@dataclass
class SyncJob:
    path: Path
    marks: list[dict[str, Any]]
    rating: int  # -1 rejected, else 0-5 (Frame.rating)
    artist: str
    copyright: str
    camera: str
    lens: str
    iso: int
    film: str
    extras: dict[str, Any]  # keyboard rating, note, rotation, colour label
    roll: dict[str, Any] = field(default_factory=dict)  # title, shot date, lab, keywords


def sync_job_for(cfg: "ConfigStore", roll: Roll, fr: Frame) -> SyncJob:
    """A frame's sidecar data, always with the film, gear and roll info of the roll the photo is in."""
    prof = cfg.profile
    return SyncJob(fr.path, [m.to_dict() for m in fr.marks], fr.rating, prof.get("artist", ""),
                   prof.get("copyright", ""), roll.camera, roll.lens,
                   int(cfg.film_meta(roll.film).get("iso", 400)), roll.film, fr.extras(),
                   {"title": roll.display_title, "shot_date": roll.shot_date, "lab": roll.lab,
                    "keywords": list(roll.keywords), "push": roll.push})


class RapidSyncWorker(QThread):
    """Writes .pmdata / .xmp sidecars and RapidRAW .rrdata metadata off the UI thread. Never touches originals."""

    status = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._queue: "queue.Queue[Optional[SyncJob]]" = queue.Queue()
        self._running = True
        self.rapidraw_exif = True   # RapidRAW .rrdata: metadata, Star rating, tags
        self.xmp_sync = True        # other apps' existing .xmp: rating

    def submit(self, job: SyncJob) -> None:
        self._queue.put(job)

    def stop(self) -> None:
        self._running = False
        self._queue.put(None)

    @logs_errors
    def run(self) -> None:
        while self._running:
            job = self._queue.get()
            if job is None:
                break
            batch: dict[Path, SyncJob] = {job.path: job}  # coalesce duplicates
            while True:
                try:
                    nxt = self._queue.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    self._running = False
                    break
                batch[nxt.path] = nxt
            totals = {"rapidraw": 0, "xmp": 0, "warn": 0}
            for j in batch.values():
                try:
                    for k, v in self._process(j).items():
                        totals[k] += v
                except Exception:  # one bad frame must not stop syncing for the rest of the session
                    sys.excepthook(*sys.exc_info())
                    totals["warn"] += 1
            msg = f"Synced {len(batch)} frame(s)"
            if self.rapidraw_exif:
                msg += f"  ·  RapidRAW sidecars updated: {totals['rapidraw']}"
            if self.xmp_sync:
                msg += f"  ·  other apps' .xmp updated: {totals['xmp']}"
            if totals["warn"]:
                msg += f"  ·  {totals['warn']} skipped (unreadable file or sidecar)"
            self.status.emit(msg)

    def _process(self, job: SyncJob) -> dict[str, int]:
        """Write one frame's sidecars. Returns counts: rapidraw / xmp files changed, warnings."""
        counts = {"rapidraw": 0, "xmp": 0, "warn": 0}
        sidecar = pm_sidecar_path(job.path)
        old: dict[str, Any] = {}
        try:
            loaded = json.loads(sidecar.read_text(encoding="utf-8")) if sidecar.exists() else {}
            old = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            pass
        owned_rr = old.get("rapidraw") or {"exif": old.get("rapidraw_exif") or {}}  # 1.1.2 kept only exif
        owned_xmp: dict[str, Any] = dict(old.get("xmp_owned") or {})
        owned_lbl: dict[str, Any] = dict(old.get("xmp_label_owned") or {})
        kinds = {m.get("kind") for m in job.marks}
        rejected = job.rating < 0
        rating = max(0, job.rating)

        if self.rapidraw_exif:
            gear = [f"Film: {job.film} ({iso_text(job.iso, int(job.roll.get('push') or 0))})" if job.film else "",
                    f"Camera: {job.camera}" if job.camera else "", f"Lens: {job.lens}" if job.lens else "",
                    f"Lab: {job.roll['lab']}" if job.roll.get("lab") else ""]
            values = {"Artist": job.artist, "Copyright": job.copyright,
                      "UserComment": "  ·  ".join(g for g in gear if g)}
            tags = {MARK_TAGS[k] for k in kinds if k in MARK_TAGS}
            tags |= {f"user:{k.strip()}" for k in job.roll.get("keywords", []) if k.strip()}
            rr = rr_sidecar_path(job.path)
            before = rr.read_bytes() if rr.exists() else None
            try:
                result = merge_rapidraw(job.path, values, rating, tags, owned_rr, job.extras.get("label", ""))
            except OSError:
                result = None
            if result is None:
                counts["warn"] += 1
            else:
                owned_rr = result
                if rr.exists() and rr.read_bytes() != before:
                    counts["rapidraw"] += 1

        xmp_rating = -1 if rejected else rating  # -1 = rejected in Lightroom / darktable / digiKam
        own_xmp = job.path.with_suffix(".xmp")
        try:
            if self.xmp_sync:
                # photo.xmp (Lightroom, Capture One, RapidRAW) and photo.jpg.xmp (darktable, digiKam)
                for xmp in (own_xmp, job.path.with_name(job.path.name + ".xmp")):
                    if not xmp.exists() or "ns.proofmark.app" in xmp.read_text(encoding="utf-8", errors="replace"):
                        continue
                    changed, owned_xmp[xmp.name] = merge_xmp_rating(xmp, xmp_rating, owned_xmp.get(xmp.name))
                    label = (job.extras.get("label") or "").capitalize()  # Lightroom: Red, Yellow, Green...
                    changed2, owned_lbl[xmp.name] = merge_xmp_prop(xmp, "Label", label, owned_lbl.get(xmp.name))
                    counts["xmp"] += int(changed or changed2)
            # ProofMark's own .xmp when no other app has one (same name RapidRAW and Lightroom use)
            if not own_xmp.exists() or "ns.proofmark.app" in own_xmp.read_text(encoding="utf-8", errors="replace"):
                own_xmp.write_text(self._xmp(job, xmp_rating), encoding="utf-8")
            atomic_write_json(sidecar, {
                "version": 1, "file": job.path.name, "rating": job.rating, "marks": job.marks,
                "film": job.film, "iso": job.iso, "camera": job.camera, "lens": job.lens,
                "artist": job.artist, "copyright": job.copyright, **job.extras,
                "rapidraw": owned_rr, "xmp_owned": {k: v for k, v in owned_xmp.items() if v is not None},
                "xmp_label_owned": {k: v for k, v in owned_lbl.items() if v}})
        except OSError:
            counts["warn"] += 1
        return counts

    @staticmethod
    def _xmp(job: SyncJob, rating: int) -> str:
        kinds = [m["kind"] for m in job.marks]
        attrs = (f' xmp:Rating="{rating}" tiff:Model={quoteattr(job.camera)}'
                 f' aux:Lens={quoteattr(job.lens)} proofmark:Film={quoteattr(job.film)}')
        if job.extras.get("label"):
            attrs += f' xmp:Label="{escape(str(job.extras["label"]).capitalize())}"'
        if job.roll.get("shot_date"):
            attrs += f' photoshop:DateCreated={quoteattr(job.roll["shot_date"])}'
        if job.roll.get("lab"):
            attrs += f' proofmark:Lab={quoteattr(job.roll["lab"])}'
        words = [k.strip() for k in job.roll.get("keywords", []) if k.strip()]
        subject = ("<dc:subject><rdf:Bag>" + "".join(f"<rdf:li>{escape(k)}</rdf:li>" for k in words)
                   + "</rdf:Bag></dc:subject>") if words else ""
        title = (f'<dc:title><rdf:Alt><rdf:li xml:lang="x-default">{escape(job.roll["title"])}</rdf:li></rdf:Alt>'
                 "</dc:title>") if job.roll.get("title") else ""
        artist = f"<dc:creator><rdf:Seq><rdf:li>{escape(job.artist)}</rdf:li></rdf:Seq></dc:creator>" if job.artist else ""
        rights = (f'<dc:rights><rdf:Alt><rdf:li xml:lang="x-default">{escape(job.copyright)}</rdf:li></rdf:Alt></dc:rights>'
                  if job.copyright else "")
        marks = "".join(f"<rdf:li>{escape(k)}</rdf:li>" for k in kinds)
        note = job.extras.get("note") or ""
        desc = (f'<dc:description><rdf:Alt><rdf:li xml:lang="x-default">{escape(note)}</rdf:li></rdf:Alt></dc:description>'
                if note else "")
        return (
            '<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
            '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
            ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
            '  <rdf:Description rdf:about=""\n'
            '   xmlns:xmp="http://ns.adobe.com/xap/1.0/"\n'
            '   xmlns:dc="http://purl.org/dc/elements/1.1/"\n'
            '   xmlns:tiff="http://ns.adobe.com/tiff/1.0/"\n'
            '   xmlns:exif="http://ns.adobe.com/exif/1.0/"\n'
            '   xmlns:aux="http://ns.adobe.com/exif/1.0/aux/"\n'
            '   xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/"\n'
            '   xmlns:proofmark="http://ns.proofmark.app/1.0/"' + attrs + '>\n'
            f'   {artist}\n   {rights}\n   {desc}\n   {title}\n   {subject}\n'
            f'   <exif:ISOSpeedRatings><rdf:Seq><rdf:li>{job.iso}</rdf:li></rdf:Seq></exif:ISOSpeedRatings>\n'
            f'   <proofmark:Marks><rdf:Bag>{marks}</rdf:Bag></proofmark:Marks>\n'
            '  </rdf:Description>\n </rdf:RDF>\n</x:xmpmeta>\n<?xpacket end="w"?>\n')


# ════════════════════════════════════════════════════════════════════════════
# 4. CONTACT SHEET CANVAS
# ════════════════════════════════════════════════════════════════════════════

class UpdateCheckWorker(QThread):
    """Asks the GitHub releases API for the latest release (runs off the UI thread)."""

    finishedCheck = Signal(dict)

    def __init__(self, repo: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.repo = repo

    @logs_errors
    def run(self) -> None:
        import urllib.request
        try:
            req = urllib.request.Request(
                f"https://api.github.com/repos/{self.repo}/releases/latest",
                headers={"Accept": "application/vnd.github+json", "User-Agent": f"ProofMark/{APP_VERSION}"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            out: dict[str, Any] = {
                "ok": True, "latest": str(data.get("tag_name", "")).lstrip("vV"), "notes": data.get("body") or "",
                "page": data.get("html_url", ""),
                "assets": {a["name"]: a["browser_download_url"] for a in data.get("assets", [])}}
        except Exception as exc:  # network / JSON problems must never crash the app
            out = {"ok": False, "error": str(exc)}
        self.finishedCheck.emit(out)


class UpdateInstallWorker(QThread):
    """git checkout: `git pull --ff-only`.  Loose script: download proofmark.py, verify, swap, keep a backup."""

    finishedInstall = Signal(bool, str)

    def __init__(self, kind: str, latest: str, assets: dict[str, str], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.kind = kind
        self.latest = latest
        self.assets = assets

    @logs_errors
    def run(self) -> None:
        try:
            if self.kind == "git":
                res = subprocess.run(["git", "-C", str(SCRIPT_DIR), "pull", "--ff-only"],
                                     capture_output=True, text=True, timeout=120, check=False)
                self.finishedInstall.emit(res.returncode == 0, (res.stdout or res.stderr).strip() or "git pull finished.")
            else:
                self.finishedInstall.emit(True, self._install_script())
        except Exception as exc:
            self.finishedInstall.emit(False, str(exc))

    def _install_script(self) -> str:
        import hashlib
        import urllib.request

        def fetch(url: str) -> bytes:
            req = urllib.request.Request(url, headers={"User-Agent": f"ProofMark/{APP_VERSION}"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()

        url, sha_url = self.assets.get("proofmark.py"), self.assets.get("proofmark.py.sha256")
        if not url or not sha_url:
            raise RuntimeError("This release has no proofmark.py + proofmark.py.sha256 assets, so it can't be installed automatically.")
        data = fetch(url)
        want = fetch(sha_url).decode("utf-8").split()[0].strip().lower()
        if hashlib.sha256(data).hexdigest() != want:
            raise RuntimeError("Checksum mismatch: the download was corrupted or altered. Update aborted.")
        src = data.decode("utf-8")
        m = re.search(r'^APP_VERSION = "([^"]+)"', src, re.M)
        if not m or parse_version(m.group(1)) != parse_version(self.latest):
            raise RuntimeError("The downloaded file's version doesn't match the release. Update aborted.")
        compile(src, "proofmark.py", "exec")  # syntax check before we replace anything
        target = Path(__file__).resolve()
        backup = target.with_name(f"{target.name}.bak-{APP_VERSION}")
        shutil.copy2(target, backup)
        tmp = target.with_name(target.name + ".new")
        tmp.write_bytes(data)
        os.replace(tmp, target)
        return f"Updated to v{self.latest}. The previous version was saved as {backup.name}."


# ── Clean (unmarked) contact sheet rendering: shared by the screen and the printer ──

def frame_slot_rect(cell: QRectF, rebate_h: float) -> QRectF:
    m = max(3.0, cell.width() * 0.022)
    return QRectF(cell.x() + m, cell.y() + m, cell.width() - 2 * m, cell.height() - rebate_h - m)


def paint_rebate_strip(p: QPainter, cell: QRectF, rebate_h: float, number: str, meta: dict[str, Any],
                       ink_saver: bool = False) -> None:
    """Simulated emulsion rebate: frame number, edge print + DX code, barcode."""
    strip = QRectF(cell.x(), cell.bottom() - rebate_h, cell.width(), rebate_h)
    main = QColor("#111111") if ink_saver else C_AMBER
    dim = QColor(0, 0, 0, 150) if ink_saver else C_AMBER_DIM
    p.fillRect(strip, QColor("#F2F2F2") if ink_saver else QColor("#020202"))
    font = QFont("DejaVu Sans Mono")
    font.setPixelSize(max(6, int(rebate_h * 0.52 * REBATE_SCALE)))
    font.setBold(True)
    p.setFont(font)
    pad = max(rebate_h * 0.17, cell.width() * 0.02)
    num_w = QFontMetrics(font, p.device()).horizontalAdvance(number)
    p.setPen(main)
    p.drawText(QRectF(strip.x() + pad, strip.y(), num_w + 4, strip.height()), Qt.AlignVCenter | Qt.AlignLeft, number)
    bar_w = min(strip.width() * 0.22, rebate_h * 3.5)
    bar = QRectF(strip.right() - pad - bar_w, strip.y() + strip.height() * 0.22, bar_w, strip.height() * 0.56)
    draw_barcode(p, bar, meta.get("barcode", ""), dim)
    edge_x = strip.x() + pad * 2 + num_w
    edge_w = max(0.0, bar.x() - pad - edge_x)
    font.setBold(False)
    p.setFont(font)
    text = QFontMetrics(font, p.device()).elidedText(
        f"▶ {meta.get('edge', '')}  {meta.get('dx', '')}  ▶", Qt.ElideRight, int(edge_w))
    p.setPen(dim)
    p.drawText(QRectF(edge_x, strip.y(), edge_w, strip.height()), Qt.AlignVCenter | Qt.AlignLeft, text)


FILTERS = [("all", "All frames"), ("rated", "Stars & ratings"), ("3up", "3 ★ and up"),
           ("norejects", "Hide rejects"), ("rejects", "Rejects only"), ("work", "Crop / push / pull"),
           ("labelled", "Colour labelled"), ("hidden", "Hidden frames")]
FILTER_NAMES = dict(FILTERS)


def frame_passes(fr: Frame, key: str) -> bool:
    r = fr.rating
    if key == "rated":
        return r > 0
    if key == "3up":
        return r >= 3
    if key == "norejects":
        return r >= 0
    if key == "rejects":
        return r < 0
    if key == "work":
        return any(m.kind in (T_CROP, T_PUSH, T_PULL) for m in fr.marks)
    if key == "labelled":
        return bool(fr.label)
    return True


def paint_frame_badges(p: QPainter, slot: QRectF, img: QRectF, fr: Frame) -> None:
    """Rating stars (top right) and the darkroom note (bottom of the photo) on a frame."""
    p.save()
    p.setClipRect(slot)
    small = min(18, max(7, int(slot.height() * 0.075)))  # same modest size on a thumbnail or in the loupe
    if fr.label:  # colour label: a tab in the top-left corner
        tab = QRectF(img.left() + 3, img.top() + 3, small * 1.25, small * 1.25)
        p.setPen(QPen(QColor(0, 0, 0, 200), 1.0))
        p.setBrush(QColor(LABEL_COLORS.get(fr.label, "#888888")))
        p.drawRoundedRect(tab, small * 0.25, small * 0.25)
    if fr.rating > 0:
        font = QFont("DejaVu Sans")
        font.setPixelSize(small)
        font.setBold(True)
        p.setFont(font)
        text = "★" * fr.rating
        w = QFontMetrics(font, p.device()).horizontalAdvance(text) + small * 0.6
        badge = QRectF(img.right() - w - 3, img.top() + 3, w, small * 1.35)
        p.fillRect(badge, QColor(0, 0, 0, 170))
        p.setPen(C_AMBER if fr.user_rating is None else QColor("#FFFFFF"))  # white = set with the keys
        p.drawText(badge, Qt.AlignCenter, text)
    if fr.note:
        font = QFont("DejaVu Sans")
        font.setPixelSize(max(7, int(small * 0.9)))
        p.setFont(font)
        strip = QRectF(img.left(), img.bottom() - small * 1.5, img.width(), small * 1.5)
        p.fillRect(strip, QColor(0, 0, 0, 165))
        p.setPen(QColor("#F0F0F0"))
        line = fr.note.replace("\n", "  ·  ")
        p.drawText(strip.adjusted(4, 0, -4, 0), Qt.AlignVCenter | Qt.AlignLeft,
                   QFontMetrics(font, p.device()).elidedText("✎ " + line, Qt.ElideRight, int(strip.width() - 8)))
    p.restore()


def paint_frame_clean(p: QPainter, cell: QRectF, rebate_h: float, number: str, meta: dict[str, Any],
                      pm: Optional[QPixmap], ink_saver: bool = False, marked: Optional[Frame] = None,
                      sideways: bool = False) -> None:
    """
    One frame as on screen, without selection or hover. With `marked`, its grease marks, rating and
    note too. `sideways` lays a vertical frame on its side, as it sits on a strip of 35 mm film.
    """
    p.save()
    p.setClipRect(cell)
    p.fillRect(cell, QColor("#FFFFFF") if ink_saver else C_FILM)
    slot = frame_slot_rect(cell, rebate_h)
    p.fillRect(slot, QColor("#E6E6E6") if ink_saver else QColor("#0D0D0D"))
    if pm is not None and pm.height() > 0:
        aspect = pm.width() / pm.height()
        turn = sideways and aspect < 1.0
        if turn:  # draw in a turned coordinate system: the photo (and its marks) lie on their side
            outer = fit_rect(slot, 1.0 / aspect)
            p.save()
            p.translate(outer.center())
            p.rotate(-90)
            img = QRectF(-outer.height() / 2, -outer.width() / 2, outer.height(), outer.width())
        else:
            img = fit_rect(slot, aspect)
        p.drawPixmap(img, pm, QRectF(pm.rect()))
        if turn:
            p.restore()
            img = outer
        if marked is not None:
            paint_frame_badges(p, slot, img, marked)
    paint_rebate_strip(p, cell, rebate_h, number, meta, ink_saver)
    p.setPen(QPen(QColor("#000000") if ink_saver else QColor("#1C1C1C"), max(1.0, cell.width() * 0.004)))
    p.setBrush(Qt.NoBrush)
    p.drawRect(cell)
    p.restore()


def paint_frame_marks(p: QPainter, cell: QRectF, rebate_h: float, pm: Optional[QPixmap], fr: Frame,
                      sideways: bool = False) -> None:
    """A printed frame's grease marks, placed exactly as paint_frame_clean placed the photo."""
    if pm is None or pm.height() <= 0 or not fr.marks:
        return
    slot = frame_slot_rect(cell, rebate_h)
    aspect = pm.width() / pm.height()
    p.save()
    p.setClipRect(mark_reach(cell), Qt.IntersectClip)
    marks = fr.marks
    if sideways and aspect < 1.0:
        outer = fit_rect(slot, 1.0 / aspect)
        turn = QTransform().translate(outer.center().x(), outer.center().y()).rotate(-90)
        p.setTransform(turn, True)
        img = QRectF(-outer.height() / 2, -outer.width() / 2, outer.height(), outer.width())
        # The film beside an upright photo isn't beside it once it lies on its side, so marks drawn
        # out there are kept within this frame instead of turning out past it.
        limits = reach_limits(img, turn.inverted()[0].mapRect(cell))
        marks = []
        for mk in fr.marks:
            kept = Mark(mk.kind, [list(q) for q in mk.pts], mk.seed, mk.size, mk.color, mk.style)
            clamp_mark(kept, limits)
            marks.append(kept)
    else:
        img = fit_rect(slot, aspect)
    width = max(1.5, img.width() * MARK_WIDTH)
    for mk in marks:
        draw_mark(p, mk, img, width)
    p.restore()


VIEW_MODES = [("full", "Full screen"), ("4x6", "4×6 print"), ("5x7", "5×7 print"), ("8x10", "8×10 contact sheet")]
PAPER_INCHES = {"4x6": (4.0, 6.0), "5x7": (5.0, 7.0), "8x10": (8.0, 10.0)}  # short side, long side
SHEET_MARGIN_IN = 0.25
CELL_RATIO = THUMB_H / THUMB_W + 0.085  # cell height / cell width, rebate strip included


@dataclass
class SheetLayout:
    """Where the frames go inside a page's printable area (pixels, relative to that area)."""
    cols: int
    cell_w: float
    cell_h: float
    rebate_h: float
    x0: float
    y0: float
    head_h: float
    foot_h: float
    per_page: int
    pages: int


def sheet_layout(w: float, h: float, n: int, header: bool, cols: Optional[int] = None) -> SheetLayout:
    """
    Lay out `n` frames in a w x h printable area. With `cols` the column count is fixed and the roll
    runs over as many pages as it needs; without it, every frame goes on one page as large as possible
    (a contact sheet), so the screen preview and the printout are always the same.
    """
    head_h = h * 0.045 if header else 0.0
    foot_h = h * 0.03
    avail = max(1.0, h - head_h - foot_h)
    if cols is None:
        best_w, best_c = 0.0, 1
        for c in range(1, max(1, n) + 1):
            cw = min(w / c, avail / (math.ceil(max(1, n) / c) * CELL_RATIO))
            if cw > best_w + 1e-9:
                best_w, best_c = cw, c
        cols, cell_w = best_c, best_w
    else:
        cols = max(1, cols)
        cell_w = min(w / cols, avail / CELL_RATIO)
    cell_h = cell_w * CELL_RATIO
    per_page = max(1, int(avail / cell_h + 1e-6)) * cols
    return SheetLayout(cols, cell_w, cell_h, cell_w * 0.085, (w - cell_w * cols) / 2, head_h, head_h, foot_h,
                       per_page, max(1, math.ceil(n / per_page)))


def paper_inches(view: str, n: int, header: bool) -> tuple[float, float]:
    """(width, height) of the paper for a print view, turned whichever way shows the frames larger."""
    short, long_ = PAPER_INCHES[view]
    m = 2 * SHEET_MARGIN_IN
    portrait = sheet_layout(short - m, long_ - m, n, header).cell_w
    landscape = sheet_layout(long_ - m, short - m, n, header).cell_w
    return (long_, short) if landscape > portrait else (short, long_)


def paint_sheet_text(p: QPainter, rect: QRectF, lay: SheetLayout, roll: Roll, page: int, color: QColor,
                     count: Optional[int] = None) -> None:
    """Header (roll, film, camera, lens, date) and footer (version, frame count, page) of a sheet."""
    import datetime
    font = QFont("DejaVu Sans")
    font.setPixelSize(max(6, int(rect.height() * 0.014)))
    p.setFont(font)
    p.setPen(color)
    parts = [roll.display_title, roll.film, roll.camera, roll.lens, roll.lab, roll.note.replace("\n", "  ")]
    title = "   ·   ".join(x for x in parts if x)
    top = QRectF(rect.x(), rect.y(), rect.width(), lay.head_h)
    p.drawText(QRectF(top.x(), top.y(), top.width() * 0.78, top.height()), Qt.AlignVCenter | Qt.AlignLeft,
               QFontMetrics(font, p.device()).elidedText(title, Qt.ElideRight, int(top.width() * 0.78)))
    when = f"Shot {roll.shot_date}" if roll.shot_date else datetime.date.today().isoformat()
    p.drawText(top, Qt.AlignVCenter | Qt.AlignRight, when)
    foot = QRectF(rect.x(), rect.bottom() - lay.foot_h, rect.width(), lay.foot_h)
    total = len(roll.frames) if count is None else count
    p.drawText(foot, Qt.AlignVCenter | Qt.AlignLeft, f"ProofMark v{APP_VERSION}  ·  {total} frames"
               + (f" of {len(roll.frames)}" if total != len(roll.frames) else ""))
    p.drawText(foot, Qt.AlignVCenter | Qt.AlignRight, f"Page {page + 1} of {lay.pages}")


@dataclass
class SheetJob:
    """Everything that decides how a contact sheet prints or exports."""
    roll: Roll
    columns: Optional[int]          # Full-screen column count (paginated); None = one sheet, every frame
    meta: dict[str, Any]
    pixmap_for: Callable[[Frame], Optional[QPixmap]]
    ink_saver: bool = False         # Gallery white instead of Darkroom black
    header: bool = True
    indices: Optional[list[int]] = None  # the Show filter, in sheet order
    marks: bool = False             # grease marks, ratings and notes on the sheet
    sideways: bool = False          # vertical frames lie sideways, as on 35 mm film
    meta_for: Optional[Callable[[int], dict[str, Any]]] = None  # film edge per frame (a job mixes films)


def paint_sheet_page(p: QPainter, rect: QRectF, lay: SheetLayout, job: SheetJob, page: int) -> None:
    """One page of the sheet into `rect` (pixels): header, frames, footer."""
    shown = job.indices if job.indices is not None else list(job.roll.order)
    n = len(shown)
    if job.header:
        paint_sheet_text(p, rect, lay, job.roll, page, QColor("#000000"), n)
    first = page * lay.per_page
    rows_here = math.ceil(min(lay.per_page, n - first) / lay.cols) if n else 0
    for k in range(rows_here * lay.cols):
        r, c = divmod(k, lay.cols)
        cell = QRectF(rect.x() + lay.x0 + c * lay.cell_w, rect.y() + lay.y0 + r * lay.cell_h, lay.cell_w, lay.cell_h)
        if first + k >= n:
            p.fillRect(cell, QColor("#FFFFFF") if job.ink_saver else C_FILM)
        else:
            i = shown[first + k]
            fr = job.roll.frames[i]
            meta = job.meta_for(i) if job.meta_for is not None else job.meta
            paint_frame_clean(p, cell, lay.rebate_h, job.roll.label(i), meta, job.pixmap_for(fr),
                              job.ink_saver, fr if job.marks else None, job.sideways)
    if job.marks:  # grease goes on after every frame, so it may run onto the film around a photo
        for k in range(min(lay.per_page, n - first)):
            r, c = divmod(k, lay.cols)
            cell = QRectF(rect.x() + lay.x0 + c * lay.cell_w, rect.y() + lay.y0 + r * lay.cell_h, lay.cell_w, lay.cell_h)
            fr = job.roll.frames[shown[first + k]]
            paint_frame_marks(p, cell, lay.rebate_h, job.pixmap_for(fr), fr, job.sideways)


def render_contact_sheet(printer: Any, job: SheetJob) -> int:
    """Print the sheet on `printer` (paper or PDF). Returns the page count."""
    p = QPainter()
    if not p.begin(printer):
        return 0
    p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing)
    # The painter's origin is already the top-left of the printable area (inside the margins).
    paint = printer.pageLayout().paintRectPixels(printer.resolution())
    rect = QRectF(0, 0, paint.width(), paint.height())
    n = len(job.indices if job.indices is not None else job.roll.order)
    lay = sheet_layout(rect.width(), rect.height(), n, job.header, job.columns)
    for page in range(lay.pages):
        if page:
            printer.newPage()
        paint_sheet_page(p, rect, lay, job, page)
    p.end()
    return lay.pages


EXPORT_SIZES = [(11500, "Archival master — 11,500 px"), (8000, "Large print — 8,000 px"),
                (5750, "Medium print — 5,750 px"), (4000, "Screen / web — 4,000 px")]
EXPORT_FORMATS = [("jpg", "JPEG"), ("tif", "TIFF"), ("png", "PNG")]


def render_sheet_images(job: SheetJob, paper_in: tuple[float, float], long_px: int,
                        progress: Optional[Callable[[int, int], bool]] = None) -> list[QImage]:
    """The sheet as images: `paper_in` (w, h) inches, long edge `long_px`, same layout as the PDF."""
    pw, ph = paper_in
    scale = long_px / max(pw, ph)                     # pixels per inch
    W, H = int(round(pw * scale)), int(round(ph * scale))
    m = SHEET_MARGIN_IN * scale
    rect = QRectF(m, m, W - 2 * m, H - 2 * m)
    n = len(job.indices if job.indices is not None else job.roll.order)
    lay = sheet_layout(rect.width(), rect.height(), n, job.header, job.columns)
    pages: list[QImage] = []
    for page in range(lay.pages):
        img = QImage(W, H, QImage.Format_RGB888)
        img.fill(QColor("#FFFFFF"))
        img.setDotsPerMeterX(int(scale / 0.0254))
        img.setDotsPerMeterY(int(scale / 0.0254))
        p = QPainter(img)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing)
        paint_sheet_page(p, rect, lay, job, page)
        p.end()
        pages.append(img)
        if progress is not None and not progress(page + 1, lay.pages):
            break
    return pages


def save_sheet_image(img: QImage, path: Path, fmt: str) -> None:
    """JPEG at 95 without chroma subsampling, LZW-compressed TIFF, or PNG; resolution tag kept."""
    dpi = img.dotsPerMeterX() * 0.0254
    if fmt == "png":
        if not img.save(str(path), "PNG"):
            raise OSError(f"Couldn't write {path}")
        return
    ptr = img.constBits()
    pil = Image.frombuffer("RGB", (img.width(), img.height()), bytes(ptr), "raw", "RGB", img.bytesPerLine(), 1)
    if fmt == "tif":
        pil.save(path, "TIFF", compression="tiff_lzw", dpi=(dpi, dpi))
    else:
        pil.save(path, "JPEG", quality=95, subsampling=0, dpi=(dpi, dpi))


# ── Exposure tools for the loupe: histogram, clipping warnings, focus highlighting ──

def _qimage_to_pil(img: QImage) -> Image.Image:
    q = img.convertToFormat(QImage.Format_RGB888)
    return Image.frombuffer("RGB", (q.width(), q.height()), bytes(q.constBits()), "raw", "RGB", q.bytesPerLine(), 1)


def _pil_rgba_to_qimage(im: Image.Image) -> QImage:
    im = im.convert("RGBA")
    return QImage(im.tobytes(), im.width, im.height, im.width * 4, QImage.Format_RGBA8888).copy()


def positive_lut(img: Image.Image) -> list[int]:
    """
    Levels that turn a scanned negative into a proofing positive: invert, then stretch each channel
    between its 0.5% and 99.5% points, which also takes out a colour negative's orange mask.
    The outer 4% (film holder, rebate) is left out of the measurement.
    """
    small = img.convert("RGB")
    small.thumbnail((600, 600))
    w, h = small.size
    small = small.crop((int(w * 0.04), int(h * 0.04), max(int(w * 0.96), 1), max(int(h * 0.96), 1)))
    hist = small.histogram()
    cut = small.size[0] * small.size[1] * 0.005
    lut: list[int] = []
    for c in range(3):
        hc = hist[c * 256:(c + 1) * 256]
        lo, acc = 0, 0.0          # densest tone that counts: becomes white
        while lo < 255 and acc + hc[lo] <= cut:
            acc += hc[lo]
            lo += 1
        hi, acc = 255, 0.0        # clearest film: becomes black
        while hi > 0 and acc + hc[hi] <= cut:
            acc += hc[hi]
            hi -= 1
        if hi - lo < 8:
            lo, hi = 0, 255
        lut += [round(min(1.0, max(0.0, (hi - v) / (hi - lo))) * 255) for v in range(256)]
    return lut


def as_positive(img: Image.Image, lut: Optional[list[int]] = None) -> Image.Image:
    img = img.convert("RGB")
    return img.point(lut or positive_lut(img))


def exposure_analysis(preview: QImage) -> dict[str, Any]:
    """Histogram, a clipping overlay (red = blown highlights, blue = blocked shadows) and a focus overlay."""
    im = _qimage_to_pil(preview)
    h = im.histogram()
    hist = {"r": h[0:256], "g": h[256:512], "b": h[512:768], "l": im.convert("L").histogram()}
    r, g, b = im.split()
    hi = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v >= 252 else 0)
    lo = ImageChops.darker(ImageChops.darker(r, g), b).point(lambda v: 255 if v <= 3 else 0)
    clip = Image.new("RGBA", im.size, (0, 0, 0, 0))
    clip.paste((255, 40, 40, 210), mask=hi)
    clip.paste((40, 110, 255, 210), mask=lo)
    # focus: strong local contrast, measured on a size where film grain doesn't light everything up
    small = im.convert("L")
    small.thumbnail((1200, 1200))
    edges = small.filter(ImageFilter.FIND_EDGES).filter(ImageFilter.MaxFilter(3))
    eh = edges.histogram()
    total, acc, cut = sum(eh), 0, 255
    for v in range(255, -1, -1):  # keep roughly the sharpest 4 % of the picture
        acc += eh[v]
        if acc >= total * 0.04:
            cut = v
            break
    cut = max(cut, 40)
    mask = edges.point(lambda v: 255 if v >= cut else 0)
    peak = Image.new("RGBA", small.size, (0, 0, 0, 0))
    peak.paste((70, 255, 90, 230), mask=mask)
    return {"hist": hist, "clip": _pil_rgba_to_qimage(clip), "peak": _pil_rgba_to_qimage(peak)}


def paint_histogram(p: QPainter, box: QRectF, hist: dict[str, list[int]]) -> None:
    """RGB histogram panel in the bottom-right corner of the loupe."""
    w = min(280.0, box.width() * 0.32)
    hgt = w * 0.42
    panel = QRectF(box.right() - w - 10, box.bottom() - hgt - 10, w, hgt)
    p.save()
    p.fillRect(panel, QColor(0, 0, 0, 190))
    p.setPen(QPen(QColor(255, 255, 255, 60), 1))
    p.drawRect(panel)
    inner = panel.adjusted(4, 4, -4, -4)
    peak = max(1, max(max(hist[k][2:254]) for k in ("r", "g", "b")))
    p.setCompositionMode(QPainter.CompositionMode_Plus)  # overlapping channels add up to white
    for key, colour in (("r", QColor(220, 50, 50, 170)), ("g", QColor(50, 200, 70, 170)), ("b", QColor(60, 110, 255, 170))):
        path = QPainterPath(QPointF(inner.left(), inner.bottom()))
        for v, count in enumerate(hist[key]):
            y = inner.bottom() - inner.height() * min(1.0, math.sqrt(count / peak))
            path.lineTo(QPointF(inner.left() + inner.width() * v / 255, y))
        path.lineTo(QPointF(inner.right(), inner.bottom()))
        path.closeSubpath()
        p.fillPath(path, colour)
    p.setCompositionMode(QPainter.CompositionMode_SourceOver)
    for v, colour in ((0, QColor(60, 110, 255)), (255, QColor(255, 60, 60))):  # clipping corners
        if sum(hist[k][v] for k in ("r", "g", "b")) > 0.002 * sum(hist["l"]):
            x = inner.left() if v == 0 else inner.right() - 8
            p.fillRect(QRectF(x, inner.top(), 8, 8), colour)
    p.restore()


class LoupeOverlay(QWidget):
    """
    Draws the 60% and 95% loupe views over the whole window, toolbars included, and hands the mouse
    to the contact sheet. While enlarged it covers (and dims) everything; for the 60% view it only
    covers the view itself, so the rest of the window works as usual.
    """

    def __init__(self, canvas: "ContactSheetCanvas", win: QWidget) -> None:
        super().__init__(win)
        self.canvas = canvas
        self.mode: Optional[str] = None
        self._mask = QRegion()
        self.setObjectName("loupeOverlay")
        self.setStyleSheet("#loupeOverlay { background: transparent; }")
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setFocusPolicy(Qt.NoFocus)
        self.setMouseTracking(True)
        self.hide()

    def origin(self) -> QPoint:
        """Where the contact sheet's viewport starts, in overlay coordinates."""
        return self.canvas.viewport().mapTo(self.parentWidget(), QPoint(0, 0))

    def sync(self, mode: Optional[str], box: Optional[QRectF]) -> None:
        self.mode = mode
        if mode is None:
            if self.isVisible():
                self.hide()
            return
        win = self.parentWidget()
        if self.geometry() != win.rect():
            self.setGeometry(win.rect())
        if mode == "locked" or box is None:
            region = QRegion(self.rect())
        else:
            o = self.origin()
            region = QRegion(box.translated(o.x(), o.y()).adjusted(-3, -3, 3, 3).toAlignedRect())
        if region != self._mask:
            self._mask = region
            self.setMask(region)
        if not self.isVisible():
            self.show()
            self.raise_()
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        c = self.canvas
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing)
        p.translate(QPointF(self.origin()))
        if self.mode == "locked" and 0 <= c.locked_index < len(c.frames):
            p.fillRect(c._win_rect(), QColor(0, 0, 0, 175))
            c._paint_loupe(p, c.locked_index, True)
        elif self.mode == "hover" and 0 <= c.hover_index < len(c.frames):
            c._paint_loupe(p, c.hover_index, False)
        p.end()

    # The mouse goes to the contact sheet, in its viewport coordinates.
    def _forward(self, e, handler: Callable) -> None:
        pos = e.position() - QPointF(self.origin())
        handler(QMouseEvent(e.type(), pos, e.globalPosition(), e.button(), e.buttons(), e.modifiers()))
        self.setCursor(self.canvas.viewport().cursor())

    def mousePressEvent(self, e) -> None:  # noqa: N802
        self._forward(e, self.canvas.mousePressEvent)

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        self._forward(e, self.canvas.mouseMoveEvent)

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        self._forward(e, self.canvas.mouseReleaseEvent)

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        self._forward(e, self.canvas.mouseDoubleClickEvent)

    def wheelEvent(self, e) -> None:  # noqa: N802
        self.canvas.wheelEvent(QWheelEvent(e.position() - QPointF(self.origin()), e.globalPosition(),
                                           e.pixelDelta(), e.angleDelta(), e.buttons(), e.modifiers(),
                                           e.phase(), e.inverted()))

    def leaveEvent(self, e) -> None:  # noqa: N802
        c = self.canvas
        vp = c.viewport()
        if not c.loupe_locked and not vp.rect().contains(vp.mapFromGlobal(QCursor.pos())):
            c.hover_index = -1
            vp.update()
        super().leaveEvent(e)


SIMILAR_BITS = 16  # of 64: tuned on a real engagement shoot — 16 matched only true look-alikes, 17+ began to mix scenes


def frame_hash(fr: Frame) -> Optional[int]:
    """64-bit difference hash of a frame's thumbnail: its light-and-shade layout, not its colours or film."""
    if fr.thumb0 is None:
        return None
    im = _qimage_to_pil(fr.thumb0).convert("L")
    if fr.rotation:
        im = im.rotate(-90 * fr.rotation, expand=True)
    im = ImageOps.autocontrast(im).resize((9, 8), Image.LANCZOS)
    px = im.tobytes()  # one byte per pixel, row by row
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | int(px[row * 9 + col] > px[row * 9 + col + 1])
    return bits


def similar_groups(order: list[int], hashes: dict[int, int], limit: int = SIMILAR_BITS) -> list[list[int]]:
    """Frames whose hashes chain within `limit` bits share a group; groups keep their first frame's place."""
    parent = {i: i for i in order}

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for a_pos, a in enumerate(order):
        for b in order[a_pos + 1:]:
            if bin(hashes[a] ^ hashes[b]).count("1") <= limit:
                parent[find(b)] = find(a)
    groups: dict[int, list[int]] = {}
    for i in order:
        groups.setdefault(find(i), []).append(i)
    return sorted(groups.values(), key=lambda g: order.index(g[0]))


class ContactSheetCanvas(QAbstractScrollArea):
    """
    Edge-to-edge contact sheet with rebate bars, grease marks, loupe and 2-up compare.

    Interaction map (the same in Loupe and Mark mode, except that only Mark mode draws)
      hover            -> 60% view beside the frame
      click            -> switch 60% / 95% enlarged view; right-click / Space too
      double-click     -> Mark mode: remove that photo's newest mark (the click's zoom is taken back)
      wheel            -> scroll the sheet; Ctrl+wheel (or any wheel in the 95% view) zooms the loupe
      drag (Mark mode) -> draw a mark from the press point
      drag (Loupe mode)/right-drag -> move a magnified photo
      Delete           -> remove the selected mark, else the newest mark on the photo under the cursor
      Ctrl+Z / Ctrl+Shift+Z -> undo / redo
      C                -> 2-up compare (A locked, B follows hover); C / Esc exits
    """

    toolChanged = Signal(str)
    marksChanged = Signal(int)
    orderChanged = Signal()  # frame order / hidden frames changed (numbers change too)
    exposureToggle = Signal(str)  # H / J / F pressed: histogram, clipping, peaking
    compareChanged = Signal(bool)
    status = Signal(str)
    brushChanged = Signal(float, str)
    roundChanged = Signal()  # star round started / stopped, a frame reviewed or kept

    def __init__(self, roll: Roll, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.roll = roll
        self.frames = roll.frames
        self.tool = T_INSPECT
        self.columns = 6          # Full-screen view; print views compute their own
        self.full_columns = 6
        self.view = "full"
        self.print_header = True
        self.loupe_enabled = True
        self.brush_size = 1.0
        self.brush_color = DEFAULT_BRUSH_COLOR
        self.brush_style = DEFAULT_PEN
        self.cell_w = 100.0
        self.cell_h = 100.0
        self.x0 = 0.0
        self.y0 = 0.0
        self.rebate_h = 20.0
        self.page_rect: Optional[QRectF] = None   # paper outline on print views
        self.page_inner: Optional[QRectF] = None  # its printable area (inside the margins)
        self.sheet: Optional[SheetLayout] = None

        self.hover_index = -1
        self.hover_pos = QPointF(-1, -1)
        self.selected = -1
        self.loupe_locked = False
        self.locked_index = -1
        self.mag = LOUPE_FIT  # enlarged view: share of the window (photo zoom above LOUPE_FIT)
        self.focus = QPointF(0.5, 0.5)
        self.compare = False
        self.compare_a = -1

        self._drag: Optional[dict[str, Any]] = None
        self._edit: Optional[dict[str, Any]] = None
        self.sel: Optional[tuple[int, Mark]] = None  # selected mark (handles shown)
        self._pan_last: Optional[QPointF] = None
        self.undo_ops: list[tuple] = []   # ("add" | "remove" | "edit" | "frame" | "rotate" | "group", ...)
        self.redo_ops: list[tuple] = []
        self.filter = "all"
        self.order: list[int] = []        # frames shown, in sheet order (the filter decides)
        self._pos: dict[int, int] = {}    # frame index -> position on the sheet
        self._kbd_nav = False             # last frame choice came from the keyboard
        self._overlay: Optional["LoupeOverlay"] = None  # draws the 60% / 95% views over the whole window
        self._move_drag: Optional[dict[str, int]] = None  # Ctrl+drag of a frame to a new place
        self._before_click: Optional[tuple] = None  # view before the last click (a double-click restores it)
        self._pending_click: Optional[dict[str, Any]] = None  # Mark-mode click waiting out the double-click time
        self._click_timer = QTimer(self)
        self._click_timer.setSingleShot(True)
        self._click_timer.timeout.connect(self._pending_zoom)
        self.show_hist = self.show_clip = self.show_peak = False  # exposure tools in the loupe
        self._expo: "OrderedDict[tuple, dict[str, Any]]" = OrderedDict()
        self._press: Optional[dict[str, Any]] = None  # a press waiting to be a click (zoom) or a drag (draw)
        self._pix_cache: "OrderedDict[tuple[Path, int], QPixmap]" = OrderedDict()
        # Star rounds: review every N-star frame, keep the best by raising them to N+1, then the next round.
        self.round = 0                      # star level being reviewed; 0 = First look (every photo)
        self.rounds_on = False              # set by _restore_round: on by itself, unless you switched it off
        self.round_members: set[int] = set()  # frames in this round (fixed when it starts: nothing vanishes)
        self.reviewed: set[int] = set()     # frames you have looked at in this round
        self._dwell: dict[int, int] = {}    # ticks the mouse / loupe / compare has rested on a frame
        self._k_base: dict[int, int] = {}   # outside a round: the stars a photo had before K
        self.show_edits = True              # your RapidRAW edits instead of the plain scan, where found
        self._review_timer = QTimer(self)
        self._review_timer.setInterval(300)
        self._review_timer.timeout.connect(self._review_tick)
        self._round_save = QTimer(self)
        self._round_save.setSingleShot(True)
        self._round_save.setInterval(1500)
        self._round_save.timeout.connect(self._save_round)
        self.marksChanged.connect(self._mark_reviewed)  # rating, keeping, rejecting or marking counts as reviewed
        self._restore_round()

        self.setFrameShape(QFrame.NoFrame)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.verticalScrollBar().valueChanged.connect(lambda _v: self.viewport().update())

    # ── public API ─────────────────────────────────────────────────────────
    def set_tool(self, tool: str) -> None:
        if tool == self.tool:
            return
        self._drag = None
        self._edit = None
        if tool == T_INSPECT:
            self.sel = None
        self.tool = tool
        self.toolChanged.emit(tool)
        hint = next((h for t, _l, _k, h in TOOL_LIST if t == tool), "")
        self.status.emit(hint)
        self.viewport().update()

    def set_columns(self, cols: int) -> None:
        self.full_columns = max(1, cols)
        self._update_scrollbar()
        self.viewport().update()

    def set_view(self, view: str) -> None:
        self.view = view if view in PAPER_INCHES else "full"
        self.verticalScrollBar().setValue(0)
        self._update_scrollbar()
        self.viewport().update()

    def set_brush_size(self, size: float) -> None:
        size = max(0.25, min(BRUSH_MAX, size))
        near = min(BRUSH_DETENTS, key=lambda d: abs(d - size * 100))
        self.brush_size = near / 100 if abs(near - size * 100) <= 4 else size
        self.brushChanged.emit(self.brush_size, self.brush_color)
        self.viewport().update()

    def set_brush_color(self, color: str) -> None:
        self.brush_color = color
        self.brushChanged.emit(self.brush_size, self.brush_color)
        self.viewport().update()

    def _sel_valid(self) -> bool:
        return self.sel is not None and any(m is self.sel[1] for m in self.frames[self.sel[0]].marks)

    def _paint_selection(self, p: QPainter, idx: int, rect: QRectF) -> None:
        if self.compare or not self._sel_valid() or self.sel is None or self.sel[0] != idx:
            return
        mk = self.sel[1]
        p.save()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(C_AMBER, 1.0, Qt.DashLine))
        p.drawRect(mark_bounds_px(mk, rect))
        half = 4.0
        p.setPen(QPen(QColor("#000000"), 1.0))
        p.setBrush(C_AMBER)
        for pt in handle_points(mk, rect).values():
            p.drawRect(QRectF(pt.x() - half, pt.y() - half, half * 2, half * 2))
        p.restore()

    def _begin_edit(self, idx: int, mk: Mark, mode: str, pos: QPointF, rect: QRectF) -> None:
        self._edit = {"idx": idx, "mark": mk, "mode": mode, "start": QPointF(pos), "moved": False,
                      "pts": [list(p) for p in mk.pts], "size": mk.size, "bounds": mark_bounds_px(mk, rect)}

    def _hover_box(self) -> Optional[QRectF]:
        """The 60% hover view's box while it is showing, else None."""
        if (self.loupe_locked or self.compare or not self.loupe_enabled or self.hover_index < 0
                or self._drag is not None or self._edit is not None):
            return None
        return self.loupe_geometry(self.hover_index, False)[0]

    def _update_cursor(self, pos: QPointF) -> None:
        if (self.loupe_locked and self.zoom > 1.0 and self.tool == T_INSPECT
                and self.loupe_geometry(self.locked_index, True)[0].contains(pos)):
            self.viewport().setCursor(Qt.OpenHandCursor)  # magnified: drag to move the photo
            return
        cur = Qt.ArrowCursor
        target = None if self.compare else self._target_at(pos)
        if target and self.tool != T_INSPECT:
            idx, rect = target
            cur = Qt.CrossCursor if self.tool != T_ADJUST else Qt.ArrowCursor
            if self._sel_valid() and self.sel is not None and self.sel[0] == idx:
                h = hit_handle(self.sel[1], rect, pos)
                if h:
                    cur = HANDLE_CURSORS.get(h, Qt.SizeAllCursor)
                elif self.tool == T_ADJUST and mark_bounds_px(self.sel[1], rect).adjusted(-6, -6, 6, 6).contains(pos):
                    cur = Qt.SizeAllCursor
        self.viewport().setCursor(cur)

    def set_loupe_enabled(self, on: bool) -> None:
        self.loupe_enabled = on
        self.viewport().update()

    def on_frame_ready(self, idx: int, thumb: QImage, preview: QImage) -> None:
        if 0 <= idx < len(self.frames):
            fr = self.frames[idx]
            fr.thumb0, fr.preview0 = thumb, preview
            fr.pos0 = fr.pos_lut = None
            self._show_rotated(fr)
            self.viewport().update()

    def on_edit_ready(self, idx: int, source: str, path: str, thumb: QImage, preview: QImage) -> None:
        if 0 <= idx < len(self.frames):
            fr = self.frames[idx]
            fr.edit0 = (thumb, preview) if path else None
            fr.edit_path = Path(path) if path else None
            fr.edit_source = source
            self._show_rotated(fr)
            self.viewport().update()

    def set_show_edits(self, on: bool) -> None:
        if self.show_edits != on:
            self.show_edits = on
            for fr in self.frames:
                self._show_rotated(fr)
            self.viewport().update()

    def showing_edit(self, fr: Frame) -> bool:
        return self.show_edits and fr.edit0 is not None

    def _show_rotated(self, fr: Frame) -> None:
        """Display images for the frame's rotation (the file itself is never changed)."""
        if self.showing_edit(fr):
            thumb0, preview0 = fr.edit0  # type: ignore[misc]  # already a finished positive
            t = QTransform().rotate(90 * fr.rotation)
            fr.preview = preview0.transformed(t) if fr.rotation else preview0
            fr.thumb = QPixmap.fromImage(thumb0.transformed(t) if fr.rotation else thumb0)
            fr.aspect = max(0.05, fr.preview.width() / max(1, fr.preview.height()))
            return
        if fr.thumb0 is None or fr.preview0 is None:
            return
        thumb0, preview0 = fr.thumb0, fr.preview0
        if self.roll.frame_positive(fr):
            if fr.pos0 is None:
                prev = _qimage_to_pil(fr.preview0)
                fr.pos_lut = positive_lut(prev)
                fr.pos0 = (_pil_to_qimage(as_positive(_qimage_to_pil(fr.thumb0), fr.pos_lut)),
                           _pil_to_qimage(as_positive(prev, fr.pos_lut)))
            thumb0, preview0 = fr.pos0
        t = QTransform().rotate(90 * fr.rotation)
        thumb = thumb0.transformed(t) if fr.rotation else thumb0
        fr.preview = preview0.transformed(t) if fr.rotation else preview0
        fr.thumb = QPixmap.fromImage(thumb)
        fr.aspect = max(0.05, fr.preview.width() / max(1, fr.preview.height()))

    def set_positive(self, on: bool) -> None:
        """Show scanned negatives as positives, on screen and on printed or exported sheets only."""
        if self.roll.positive == on or isinstance(self.roll, JobRoll):  # a job shows each roll as that roll does
            return
        self.roll.positive = on
        self.roll.save_info()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for fr in self.frames:
                self._show_rotated(fr)
        finally:
            QApplication.restoreOverrideCursor()
        self.viewport().update()
        if self._overlay is not None:
            self._overlay.update()

    def _rotate(self, idx: int, steps: int) -> None:
        fr = self.frames[idx]
        for _ in range(steps % 4):  # marks turn with the photo: clockwise (x, y) -> (1 - y, x)
            for mk in fr.marks:
                mk.pts = [[1.0 - y, x] for x, y in mk.pts]
        fr.rotation = (fr.rotation + steps) % 4
        self._show_rotated(fr)

    def rotate_frame(self, steps: int) -> None:
        idx = self._target_frame()
        if idx < 0:
            return
        self._rotate(idx, steps)
        self._record(("rotate", idx, steps))
        self.selected = idx
        self.status.emit(f"Frame {self.roll.label(idx)} rotated {'clockwise' if steps > 0 else 'counter-clockwise'}"
                         "  (display only; the file is unchanged)")
        self.marksChanged.emit(idx)
        self.viewport().update()

    def toggle_compare(self, on: Optional[bool] = None) -> None:
        want = (not self.compare) if on is None else on
        if want == self.compare:
            return
        if want:
            start = self.hover_index if self.hover_index >= 0 else (
                self.locked_index if self.loupe_locked else self.selected)
            if start < 0:
                self.status.emit("Compare: hover or click a frame first to set Image [A].")
                self.compareChanged.emit(False)
                return
            self.compare_a = start
            self.loupe_locked = False
        self.compare = want
        self.compareChanged.emit(want)
        self._update_scrollbar()
        self.viewport().update()

    # ── geometry ───────────────────────────────────────────────────────────
    @property
    def grid_top(self) -> int:
        return int(self.viewport().height() * 0.6) if self.compare else 0

    def _refresh_order(self) -> None:
        hidden = self.roll.hidden
        if self.rounds_on:
            self.order = [i for i in self.roll.order if i in self.round_members and i not in hidden]
        elif self.filter == "hidden":
            self.order = [i for i in self.roll.order if i in hidden]
        else:
            self.order = [i for i in self.roll.order if i not in hidden and frame_passes(self.frames[i], self.filter)]
        self._pos = {i: k for k, i in enumerate(self.order)}

    # ── frame order: move / reverse / sort / hide (all undoable) ────────────
    _KEEP: Any = object()

    def _set_order(self, order: list[int], hidden: set[int], message: str, ungrouped: Any = _KEEP) -> None:
        if ungrouped is ContactSheetCanvas._KEEP:
            ungrouped = self.roll.ungrouped
        before = (list(self.roll.order), set(self.roll.hidden), self.roll.ungrouped)
        if before == (order, hidden, ungrouped):
            return
        self.roll.order, self.roll.hidden, self.roll.ungrouped = list(order), set(hidden), ungrouped
        self._record(("order", -1, before, (list(order), set(hidden), ungrouped)))
        self._order_changed(message)

    def _order_changed(self, message: str = "") -> None:
        self.roll.save_info()
        self._update_scrollbar()
        self.orderChanged.emit()
        if message:
            self.status.emit(message)
        self.viewport().update()

    def move_frame(self, delta: int) -> None:
        idx = self._target_frame()
        if idx < 0 or idx in self.roll.hidden:
            return
        order = list(self.roll.order)
        visible = [i for i in order if i not in self.roll.hidden]
        k = visible.index(idx)
        dest = min(len(visible) - 1, max(0, k + delta))
        if dest == k:
            return
        self.move_frame_to(idx, visible[dest])

    def move_frame_to(self, idx: int, target: int) -> None:
        """Put frame `idx` where frame `target` is (the others shift along)."""
        if idx == target:
            return
        order = list(self.roll.order)
        order.remove(idx)
        t = order.index(target)
        if self.roll.order.index(idx) < self.roll.order.index(target):
            t += 1
        order.insert(t, idx)
        self.selected = idx
        self._set_order(order, self.roll.hidden, f"{self.frames[idx].name} moved")

    def reverse_order(self) -> None:
        self._set_order(list(reversed(self.roll.order)), self.roll.hidden, "Frame order reversed")

    def sort_by_name(self) -> None:
        order = sorted(self.roll.order, key=lambda i: natural_key(self.frames[i].name))
        self._set_order(order, self.roll.hidden, "Frames sorted by file name")

    @property
    def grouped(self) -> bool:
        return self.roll.ungrouped is not None

    def toggle_group(self) -> None:
        """Group Similar on / off. Off puts the sheet back in the order it had before grouping."""
        if self.grouped:
            pos = {k: n for n, k in enumerate(self.roll.ungrouped or [])}
            order = sorted(self.roll.order, key=lambda i: (pos.get(self.roll.key(i), 10 ** 6), self.roll.order.index(i)))
            self._set_order(order, self.roll.hidden, "Back to the order before grouping", ungrouped=None)
            return
        shown = [i for i in self.roll.order if i not in self.roll.hidden]
        hashes = {i: frame_hash(self.frames[i]) for i in shown}
        if any(h is None for h in hashes.values()):
            self.status.emit("Wait until every frame has loaded, then group again.")
            self.orderChanged.emit()
            return
        groups = similar_groups(shown, hashes)  # type: ignore[arg-type]
        n = sum(1 for g in groups if len(g) > 1)
        if not n:
            self.status.emit("No look-alike frames found — the order is unchanged")
            self.orderChanged.emit()
            return
        order = [i for g in groups for i in g] + [i for i in self.roll.order if i in self.roll.hidden]
        self._set_order(order, self.roll.hidden,
                        f"{n} group(s) of similar shots put side by side — press Group again to undo",
                        ungrouped=[self.roll.key(i) for i in self.roll.order])

    group_similar = toggle_group

    # ── star rounds ────────────────────────────────────────────────────────
    def auto_level(self) -> int:
        """The round a sheet is in by itself: the lowest star level on it, or First look (0) with no stars."""
        rated = [fr.rating for fr in self.frames if fr.rating >= 1]
        return min(rated) if rated else 0

    def round_name(self, level: Optional[int] = None) -> str:
        level = self.round if level is None else level
        return "First look" if level == 0 else f"Round {level}"

    def start_round(self, level: int, save: bool = True, quiet: bool = False) -> None:
        """
        Review the frames rated `level` or better (0 = First look: every photo). Kept frames stay on the
        sheet, dimmed. A sheet is always in a round unless you switch rounds off (stop_rounds).
        """
        level = max(0, min(5, int(level)))
        self.round, self.rounds_on = level, True
        if level:
            self.round_members = {i for i, fr in enumerate(self.frames) if fr.rating >= level}
        else:
            self.round_members = set(range(len(self.frames)))
        self.reviewed = set()
        self.roll.round_state = {"level": level, "members": [self.roll.key(i) for i in sorted(self.round_members)],
                                 "reviewed": []}
        if not quiet:
            self.status.emit(f"{self.round_name()}: {len(self.round_members)} photo(s)"
                             + (f" rated {level} ★ or better" if level else "")
                             + f". K keeps a photo (raises it to {min(5, level + 1)} ★)")
        self._review_timer.start()
        self._dwell = {}
        if save:
            self.roll.save_info()
        self.verticalScrollBar().setValue(0)
        self._update_scrollbar()
        self.roundChanged.emit()
        self.viewport().update()

    def stop_rounds(self) -> None:
        """Show every frame again (e.g. to print the whole roll). Stays off for this sheet until a star is clicked."""
        self.rounds_on = False
        self.round_members, self.reviewed = set(), set()
        self.roll.round_state = {"off": True}
        self._review_timer.stop()
        self._dwell = {}
        self.roll.save_info()
        self._update_scrollbar()
        self.roundChanged.emit()
        self.viewport().update()

    def _restore_round(self) -> None:
        """The saved round, else the one the stars say (nothing is written until you review something)."""
        rd = self.roll.round_state or {}
        if rd.get("off"):
            return
        if rd.get("members") is not None and isinstance(rd.get("level"), int) and 0 <= rd["level"] <= 5:
            idx = {self.roll.key(i): i for i in range(len(self.frames))}
            self.round, self.rounds_on = rd["level"], True
            self.round_members = {idx[k] for k in rd.get("members") or [] if k in idx}
            self.reviewed = {idx[k] for k in rd.get("reviewed") or [] if k in idx} & self.round_members
            self._review_timer.start()
            return
        self.start_round(self.auto_level(), save=False, quiet=True)

    def _save_round(self) -> None:
        if self.rounds_on:
            self.roll.round_state = {"level": self.round,
                                     "members": [self.roll.key(i) for i in sorted(self.round_members)],
                                     "reviewed": [self.roll.key(i) for i in sorted(self.reviewed)]}
            self.roll.save_info()

    def _mark_reviewed(self, idx: int) -> None:
        if self.rounds_on and idx in self.round_members and idx not in self.reviewed:
            self.reviewed.add(idx)
            self._round_save.start()
            self.roundChanged.emit()
            self.viewport().update()

    def _review_tick(self) -> None:
        """A frame you rest on for about half a second (hover, loupe, compare or arrow keys) counts as reviewed."""
        if not self.rounds_on or not self.isVisible():
            return
        looked = set()
        if 0 <= self.hover_index < len(self.frames):
            looked.add(self.hover_index)
        if self.loupe_locked:
            looked.add(self.locked_index)
        if self.compare:
            looked.add(self.compare_a)
        if self._kbd_nav and self.selected >= 0:
            looked.add(self.selected)
        self._dwell = {i: self._dwell.get(i, 0) + 1 for i in looked}
        for i, n in self._dwell.items():
            if n >= 2:
                self._mark_reviewed(i)

    def round_stats(self) -> dict[str, int]:
        shown = [i for i in self.round_members if i not in self.roll.hidden]
        kept = sum(1 for i in shown if self.frames[i].rating > self.round)
        return {"photos": len(shown), "kept": kept, "to_review": sum(1 for i in shown if i not in self.reviewed),
                "rejected": sum(1 for i in shown if self.frames[i].rejected)}

    @property
    def round_complete(self) -> bool:
        st = self.round_stats() if self.rounds_on else {}
        return bool(self.rounds_on and st["photos"] and not st["to_review"])

    def keep_frame(self) -> None:
        """K: keep the photo for the next round (one star more). Again takes it back."""
        idx = self._target_frame()
        if idx < 0:
            return
        fr = self.frames[idx]
        if fr.rejected:
            self.status.emit(f"Frame {self.roll.label(idx)} is rejected — Shift+X un-rejects it first")
            return
        rating = max(0, fr.rating)
        if self.rounds_on:
            if self.round >= 5:
                self.status.emit("Round 5 is the final round: these are the client's photos")
                return
            if rating > self.round + 1:  # already further along than this round: leave it be
                self.status.emit(f"Frame {self.roll.label(idx)} is already {rating} ★ — K leaves it as it is")
                return
            base = self.round
        else:  # no round: K keeps from wherever the photo is, and K again takes that back
            base = self._k_base.get(idx, rating)
            if rating not in (base, base + 1):
                base = rating
        if base >= 5:
            self.status.emit(f"Frame {self.roll.label(idx)} is already 5 ★")
            return
        undo = rating == base + 1
        new = base if undo else base + 1
        self._k_base[idx] = base
        self._set_frame_state(idx, new, fr.note)
        self.status.emit(f"Frame {self.roll.label(idx)}: {new} ★ " + ("(K again keeps it)" if undo else "(kept — K again undoes)"))

    def toggle_hidden(self) -> None:
        idx = self._target_frame()
        if idx < 0:
            return
        hidden = set(self.roll.hidden)
        hidden.symmetric_difference_update({idx})
        word = "hidden from the sheet (Show ▸ Hidden frames to bring it back)" if idx in hidden else "back on the sheet"
        self._set_order(self.roll.order, hidden, f"{self.frames[idx].name} {word}")

    def set_filter(self, key: str) -> None:
        self.filter = key if key in FILTER_NAMES else "all"
        self._refresh_order()
        for name in ("hover_index", "selected"):
            if getattr(self, name) not in self._pos:
                setattr(self, name, -1)
        if self.loupe_locked and self.locked_index not in self._pos:
            self.loupe_locked = False
        self.verticalScrollBar().setValue(0)
        self._update_scrollbar()
        self.viewport().update()

    def _layout(self) -> None:
        vw, vh = self.viewport().width(), self.viewport().height()
        gt = self.grid_top
        self._refresh_order()
        n = len(self.order)
        if self.view in PAPER_INCHES:
            # The page exactly as it prints: same paper, margins, header and layout as render_contact_sheet.
            pw, ph = paper_inches(self.view, n, self.print_header)
            area = QRectF(16, gt + 12, vw - 32, vh - gt - 24)
            scale = max(1e-3, min(area.width() / pw, area.height() / ph))
            page = QRectF(area.center().x() - pw * scale / 2, area.center().y() - ph * scale / 2, pw * scale, ph * scale)
            m = SHEET_MARGIN_IN * scale
            inner = page.adjusted(m, m, -m, -m)
            lay = sheet_layout(inner.width(), inner.height(), n, self.print_header)
            self.page_rect, self.page_inner, self.sheet = page, inner, lay
            self.columns = lay.cols
            self.cell_w, self.cell_h, self.rebate_h = lay.cell_w, lay.cell_h, lay.rebate_h
            self.x0, self.y0 = inner.x() + lay.x0, inner.y() + lay.y0
            return
        self.page_rect = self.page_inner = self.sheet = None
        cols = self.columns = max(1, self.full_columns)
        self.cell_w = float(max(40, vw // cols))
        self.x0 = float(max(0, (vw - self.cell_w * cols) // 2))  # centred: no left-side bunching
        self.y0 = float(gt)
        self.rebate_h = max(16.0, self.cell_w * 0.085)
        self.cell_h = float(round(self.cell_w * THUMB_H / THUMB_W + self.rebate_h))  # rows flush

    def _update_scrollbar(self) -> None:
        self._layout()
        rows = math.ceil(len(self.order) / max(1, self.columns)) if self.order else 0
        avail = max(1, self.viewport().height() - self.grid_top)
        sb = self.verticalScrollBar()
        content = 0 if self.page_rect is not None else rows * self.cell_h  # a print view always fits
        sb.setRange(0, max(0, int(content - avail)))
        sb.setPageStep(avail)
        sb.setSingleStep(max(16, int(self.cell_h // 3)))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_scrollbar()

    def _cell_rect(self, i: int) -> QRectF:
        if i not in self._pos:
            return QRectF(-10000, -10000, self.cell_w, self.cell_h)  # filtered out: off screen
        row, col = divmod(self._pos[i], max(1, self.columns))
        return QRectF(self.x0 + col * self.cell_w,
                      self.y0 + row * self.cell_h - self.verticalScrollBar().value(),
                      self.cell_w, self.cell_h)

    def _slot_rect(self, cell: QRectF) -> QRectF:
        return frame_slot_rect(cell, self.rebate_h)

    def _image_rect(self, i: int) -> QRectF:
        return fit_rect(self._slot_rect(self._cell_rect(i)), self.frames[i].aspect)

    def cell_at(self, pos: QPointF) -> int:
        self._layout()
        if pos.y() < self.grid_top or pos.y() < self.y0 or pos.x() < self.x0 or not self.frames:
            return -1
        yy = pos.y() - self.y0 + self.verticalScrollBar().value()
        row = int(yy // self.cell_h)
        col = int((pos.x() - self.x0) // self.cell_w)
        if yy < 0 or col < 0 or col >= self.columns:
            return -1
        k = row * self.columns + col
        return self.order[k] if 0 <= k < len(self.order) else -1

    def _win_rect(self) -> QRectF:
        """The whole window in viewport coordinates: loupe sizes are a share of this, toolbars included."""
        win = self.window()
        if win is None or win is self:
            return QRectF(self.viewport().rect())
        o = self.viewport().mapTo(win, QPoint(0, 0))
        return QRectF(-o.x(), -o.y(), win.width(), win.height())

    @property
    def zoom(self) -> float:
        """Photo magnification inside the enlarged view (1.0 = fits the 95% window)."""
        return max(1.0, self.mag / LOUPE_FIT) if self.loupe_locked else 1.0

    def loupe_geometry(self, idx: int, locked: bool) -> tuple[QRectF, QRectF]:
        W = self._win_rect()
        frac = min(self.mag, LOUPE_FIT) if locked else LOUPE_HOVER
        bw, bh = W.width() * frac, W.height() * frac
        if locked:
            box = QRectF(W.center().x() - bw / 2, W.center().y() - bh / 2, bw, bh)
        else:
            box = self._hover_loupe_box(idx, bw, bh)
        base = fit_rect(box, self.frames[idx].aspect)
        w, h = base.width() * self.zoom, base.height() * self.zoom
        fx, fy = (self.focus.x(), self.focus.y()) if self.zoom > 1.0 else (0.5, 0.5)
        cx = box.center().x() + (0.5 - fx) * w
        cy = box.center().y() + (0.5 - fy) * h
        cx = self._clamp_axis(cx, w, box.left(), box.right())
        cy = self._clamp_axis(cy, h, box.top(), box.bottom())
        return box, QRectF(cx - w / 2, cy - h / 2, w, h)

    def _hover_loupe_box(self, idx: int, max_w: float, max_h: float) -> QRectF:
        """
        Hover loupe right next to the hovered frame, never covering it: try all four sides, keep the
        one that shows the photo largest, and when two are close prefer the one nearer the screen centre.
        """
        W = self._win_rect()  # the whole window, so the view can use the space over the toolbars too
        cell = self._cell_rect(idx)
        aspect = self.frames[idx].aspect
        gap, edge = 12.0, 8.0
        L, T, R, B = W.left() + edge, W.top() + edge, W.right() - edge, W.bottom() - edge
        mid = W.center()
        regions = {  # free space on each side of the frame
            "right": QRectF(cell.right() + gap, T, R - cell.right() - gap, B - T),
            "left": QRectF(L, T, cell.left() - gap - L, B - T),
            "below": QRectF(L, cell.bottom() + gap, R - L, B - cell.bottom() - gap),
            "above": QRectF(L, T, R - L, cell.top() - gap - T),
        }
        options: list[tuple[float, float, QRectF]] = []
        for side, region in regions.items():
            if region.width() < 40 or region.height() < 40:
                continue
            img = fit_rect(QRectF(0, 0, min(region.width(), max_w), min(region.height(), max_h)), aspect)
            w, h = img.width(), img.height()
            if side in ("right", "left"):
                x = region.left() if side == "right" else region.right() - w
                y = min(max(cell.center().y() - h / 2, region.top()), region.bottom() - h)
            else:
                y = region.top() if side == "below" else region.bottom() - h
                x = min(max(cell.center().x() - w / 2, region.left()), region.right() - w)
            box = QRectF(x, y, w, h)
            options.append((w * h, math.hypot(box.center().x() - mid.x(), box.center().y() - mid.y()), box))
        target = fit_rect(QRectF(0, 0, max_w, max_h), aspect)
        if options:
            biggest = max(o[0] for o in options)
            if biggest >= 0.2 * target.width() * target.height():
                close = [o for o in options if o[0] >= 0.8 * biggest]
                return min(close, key=lambda o: o[1])[2]
        # No room beside the frame (very large cells): use the half of the screen away from the cursor.
        on_left = cell.center().x() < mid.x()
        return QRectF(W.right() - max_w - 16 if on_left else W.left() + 16, mid.y() - max_h / 2, max_w, max_h)

    @staticmethod
    def _clamp_axis(c: float, size: float, lo: float, hi: float) -> float:
        if size <= hi - lo:
            return (lo + hi) / 2
        return max(hi - size / 2, min(lo + size / 2, c))

    def _mark_limits(self, idx: int) -> Limits:
        """How far marks on this frame may reach, in photo units (the same on the sheet and in the loupe)."""
        return reach_limits(self._image_rect(idx), self._cell_rect(idx))

    def _rect_for(self, idx: int) -> QRectF:
        if self.loupe_locked and idx == self.locked_index:
            return self.loupe_geometry(idx, True)[1]
        return self._image_rect(idx)

    def _target_at(self, pos: QPointF) -> Optional[tuple[int, QRectF]]:
        if self.loupe_locked:
            box, img = self.loupe_geometry(self.locked_index, True)
            return (self.locked_index, img) if box.contains(pos) else None
        i = self.cell_at(pos)
        return (i, self._image_rect(i)) if i >= 0 else None

    def _exposure(self, fr: Frame) -> dict[str, Any]:
        key = (fr.path, fr.rotation, fr.preview.cacheKey())  # the scan and its edit differ
        info = self._expo.get(key)
        if info is None:
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                info = exposure_analysis(fr.preview)
            finally:
                QApplication.restoreOverrideCursor()
            self._expo[key] = info
            while len(self._expo) > 12:
                self._expo.popitem(last=False)
        else:
            self._expo.move_to_end(key)
        return info

    def preview_pixmap(self, fr: Frame) -> Optional[QPixmap]:
        if fr.preview is None:
            return fr.thumb
        key = (fr.path, fr.preview.cacheKey())  # a frame shared with another tab may have been turned there
        pm = self._pix_cache.get(key)
        if pm is None:
            pm = QPixmap.fromImage(fr.preview)
            self._pix_cache[key] = pm
            while len(self._pix_cache) > 8:
                self._pix_cache.popitem(last=False)
        else:
            self._pix_cache.move_to_end(key)
        return pm

    # ── mark bookkeeping ───────────────────────────────────────────────────
    def _record(self, op: tuple) -> None:
        self.undo_ops.append(op)
        del self.undo_ops[:-1000]
        self.redo_ops.clear()

    def _insert_mark(self, idx: int, mark: Mark, pos: Optional[int] = None) -> None:
        marks = self.frames[idx].marks
        marks.insert(len(marks) if pos is None else min(pos, len(marks)), mark)

    def _delete_mark(self, idx: int, mark: Mark) -> int:
        marks = self.frames[idx].marks
        for j, m in enumerate(marks):
            if m is mark:
                del marks[j]
                if self.sel is not None and self.sel[1] is mark:
                    self.sel = None
                return j
        return -1

    def _add_mark(self, idx: int, mark: Mark) -> None:
        self._insert_mark(idx, mark)
        self._record(("add", idx, mark))
        self.marksChanged.emit(idx)
        self.viewport().update()

    def _remove_mark(self, idx: int, mark: Mark) -> None:
        pos = self._delete_mark(idx, mark)
        if pos >= 0:
            self._record(("remove", idx, mark, pos))
        self.marksChanged.emit(idx)
        self.viewport().update()

    def _apply_op(self, op: tuple, undo: bool) -> int:
        kind = op[0]
        if kind == "group":
            idx = -1
            for sub in (reversed(op[1]) if undo else op[1]):
                idx = self._apply_op(sub, undo)
            return idx
        idx = op[1]
        if kind == "add":
            if undo:
                self._delete_mark(idx, op[2])
            else:
                self._insert_mark(idx, op[2])
        elif kind == "remove":
            if undo:
                self._insert_mark(idx, op[2], op[3])
            else:
                self._delete_mark(idx, op[2])
        elif kind == "edit":
            pts, size = op[3] if undo else op[4]
            op[2].pts, op[2].size = [list(q) for q in pts], size
        elif kind == "frame":
            fr = self.frames[idx]
            fr.user_rating, fr.note = op[2] if undo else op[3]
        elif kind == "label":
            self.frames[idx].label = op[2] if undo else op[3]
        elif kind == "rotate":
            self._rotate(idx, -op[2] if undo else op[2])
        elif kind == "order":
            order, hidden, *rest = op[2] if undo else op[3]
            self.roll.order, self.roll.hidden = list(order), set(hidden)
            if rest:
                self.roll.ungrouped = rest[0]
            self._order_changed()
        return idx

    def undo(self) -> None:
        if not self.undo_ops:
            self.status.emit("Nothing to undo.")
            return
        op = self.undo_ops.pop()
        idx = self._apply_op(op, undo=True)
        self.redo_ops.append(op)
        if idx >= 0:
            self.marksChanged.emit(idx)
        self.viewport().update()

    def redo(self) -> None:
        if not self.redo_ops:
            self.status.emit("Nothing to redo.")
            return
        op = self.redo_ops.pop()
        idx = self._apply_op(op, undo=False)
        self.undo_ops.append(op)
        if idx >= 0:
            self.marksChanged.emit(idx)
        self.viewport().update()

    # ── culling: current frame, ratings, rejects, notes ─────────────────────
    def _target_frame(self) -> int:
        """Frame a key acts on: the one under the mouse, unless you were just moving with the arrow keys."""
        if self.loupe_locked and self.locked_index in self._pos:
            return self.locked_index
        if not self._kbd_nav and self.hover_index in self._pos:
            return self.hover_index
        if self.selected in self._pos:
            return self.selected
        return self.order[0] if self.order else -1

    def _set_frame_state(self, idx: int, rating: Optional[int], note: str) -> None:
        fr = self.frames[idx]
        before = (fr.user_rating, fr.note)
        if before == (rating, note):
            return
        fr.user_rating, fr.note = rating, note
        self._record(("frame", idx, before, (rating, note)))
        self.selected = idx
        self.marksChanged.emit(idx)
        self.viewport().update()

    def set_label(self, name: str) -> None:
        """Colour label on the frame (the same colour again removes it)."""
        idx = self._target_frame()
        if idx < 0:
            return
        fr = self.frames[idx]
        before, after = fr.label, ("" if fr.label == name else name)
        fr.label = after
        self._record(("label", idx, before, after))
        self.selected = idx
        self.marksChanged.emit(idx)
        self.status.emit(f"Frame {self.roll.label(idx)}: " + (f"{after} label" if after else "label removed"))
        self.viewport().update()

    def set_rating(self, value: Optional[int]) -> None:
        idx = self._target_frame()
        if idx >= 0:
            self._set_frame_state(idx, value, self.frames[idx].note)
            self.status.emit(f"Frame {self.roll.label(idx)}: " + ("rating cleared" if value is None else f"{value} ★"))

    def toggle_reject(self) -> None:
        idx = self._target_frame()
        if idx < 0:
            return
        fr = self.frames[idx]
        rejects = [m for m in fr.marks if m.kind == T_REJECT]
        if rejects:
            ops = []
            for m in rejects:
                ops.append(("remove", idx, m, self._delete_mark(idx, m)))
            self._record(("group", ops))
        else:
            mk = Mark(T_REJECT, [[0.5, 0.5]], random.getrandbits(31), max(1.5, self.brush_size * 1.5),
                      self.brush_color, self.brush_style)
            self._insert_mark(idx, mk)
            self._record(("add", idx, mk))
        self.selected = idx
        self.marksChanged.emit(idx)
        self.viewport().update()

    def edit_note(self, idx: int = -1) -> None:
        idx = idx if idx >= 0 else self._target_frame()
        if idx < 0:
            return
        fr = self.frames[idx]
        text, ok = QInputDialog.getMultiLineText(
            self, f"Note — frame {self.roll.label(idx)}", f"Darkroom note for {fr.name}\n(e.g. grade 3, +½ stop, dodge the sky):",
            fr.note)
        if ok:
            self._set_frame_state(idx, fr.user_rating, text.strip())

    def _navigate(self, key: int) -> None:
        if not self.order:
            return
        k = self._pos.get(self.selected, self._pos.get(self.hover_index, -1))
        if k < 0:
            k = 0
        else:
            step = {Qt.Key_Left: -1, Qt.Key_Right: 1, Qt.Key_Up: -self.columns, Qt.Key_Down: self.columns}.get(key, 0)
            if key == Qt.Key_Home:
                k = 0
            elif key == Qt.Key_End:
                k = len(self.order) - 1
            else:
                k = min(len(self.order) - 1, max(0, k + step))
        self.selected = self.order[k]
        self._kbd_nav = True
        self.sel = None
        if self.loupe_locked:  # keep culling in the enlarged view
            self.locked_index = self.selected
            self.focus = QPointF(0.5, 0.5)
        cell = self._cell_rect(self.selected)
        sb = self.verticalScrollBar()
        top, bottom = self.grid_top, self.viewport().height()
        if cell.top() < top:
            sb.setValue(int(sb.value() - (top - cell.top())))
        elif cell.bottom() > bottom:
            sb.setValue(int(sb.value() + (cell.bottom() - bottom)))
        fr = self.frames[self.selected]
        self.status.emit(f"Frame {self.roll.label(self.selected)}  {fr.name}" + (f"   {fr.rating} ★" if fr.rating > 0 else ""))
        self.viewport().update()

    def go_to_frame(self, idx: int) -> None:
        """Select a frame and bring it into view (in the enlarged view too), as the arrow keys do."""
        if idx not in self._pos:
            return
        self.selected = idx
        self._kbd_nav = True
        self.sel = None
        if self.loupe_locked:
            self.locked_index = idx
            self.focus = QPointF(0.5, 0.5)
        cell = self._cell_rect(idx)
        sb = self.verticalScrollBar()
        top, bottom = self.grid_top, self.viewport().height()
        if cell.top() < top:
            sb.setValue(int(sb.value() - (top - cell.top())))
        elif cell.bottom() > bottom:
            sb.setValue(int(sb.value() + (cell.bottom() - bottom)))
        self.viewport().update()

    def next_unreviewed(self) -> int:
        """Go to the next photo of the round you haven't looked at yet (after the current one, wrapping)."""
        self._refresh_order()
        if not self.order:
            return -1
        start = self._pos.get(self.selected, self._pos.get(self.hover_index, -1))
        n = len(self.order)
        for step in range(1, n + 1):
            i = self.order[(start + step) % n]
            if i not in self.reviewed:
                self.go_to_frame(i)
                return i
        return -1

    def _marks_with_drag(self, idx: int) -> list[Mark]:
        marks = list(self.frames[idx].marks)
        if self._drag and self._drag["idx"] == idx:
            marks.append(self._drag["mark"])
        return marks

    # ── painting ───────────────────────────────────────────────────────────
    def paintEvent(self, event) -> None:  # noqa: N802
        vp = self.viewport()
        p = QPainter(vp)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing)
        p.fillRect(vp.rect(), C_BASE)
        self._layout()
        vw, vh = vp.width(), vp.height()
        if not self.frames:
            p.setPen(C_AMBER)
            p.drawText(vp.rect(), Qt.AlignCenter, "No supported images in this roll folder.")
            p.end()
            return
        gt = self.grid_top
        p.save()
        p.setClipRect(QRect(0, gt, vw, vh - gt))
        scroll = self.verticalScrollBar().value()
        rows = math.ceil(len(self.order) / self.columns)
        if not self.order:
            p.setPen(C_AMBER)
            p.drawText(QRectF(0, gt, vw, vh - gt), Qt.AlignCenter,
                       f"No frames match “{FILTER_NAMES.get(self.filter, '')}”.  Change Show in the toolbar.")
        if self.page_rect is not None and self.sheet is not None:
            p.fillRect(self.page_rect, QColor("#F4F4F2"))  # the paper
            if self.print_header and self.page_inner is not None:
                paint_sheet_text(p, self.page_inner, self.sheet, self.roll, 0, QColor("#222222"), len(self.order))
        first = max(0, int((scroll - (self.y0 - gt)) // self.cell_h))
        last = int((scroll + vh - self.y0) // self.cell_h) + 1
        if self.page_rect is not None:
            last = min(last, rows - 1)  # nothing below the last row of a printed sheet
        for row in range(first, last + 1):
            for col in range(self.columns):
                k = row * self.columns + col
                if k >= len(self.order):
                    cell = QRectF(self.x0 + col * self.cell_w, self.y0 + row * self.cell_h - scroll,
                                  self.cell_w, self.cell_h)
                    p.fillRect(cell, C_FILM)
                    continue
                self._paint_cell(p, self.order[k])
        # Marks go on after every frame, like grease on a finished sheet: they may run onto the film.
        for row in range(first, last + 1):
            for col in range(self.columns):
                k = row * self.columns + col
                if k < len(self.order):
                    self._paint_cell_marks(p, self.order[k])
        p.restore()
        if self.compare:
            self._paint_compare(p, vw)
        p.end()
        # The 60% / 95% views are drawn by an overlay over the whole window (toolbars included).
        mode: Optional[str] = None
        box: Optional[QRectF] = None
        if not self.compare:
            if self.loupe_locked and 0 <= self.locked_index < len(self.frames):
                mode = "locked"
            elif (self.loupe_enabled and 0 <= self.hover_index < len(self.frames) and self._drag is None
                  and self._edit is None and self._pan_last is None):
                mode, box = "hover", self.loupe_geometry(self.hover_index, False)[0]
        self._sync_overlay(mode, box)

    def _sync_overlay(self, mode: Optional[str], box: Optional[QRectF]) -> None:
        win = self.window()
        if win is None or win is self:
            return
        if self._overlay is None or self._overlay.parentWidget() is not win:
            self._overlay = LoupeOverlay(self, win)
        self._overlay.sync(mode, box)

    def hideEvent(self, event) -> None:  # noqa: N802
        if self._overlay is not None:
            self._overlay.sync(None, None)  # another tab is showing
        super().hideEvent(event)

    def _over_overlay(self) -> bool:
        ov = self._overlay
        return (ov is not None and ov.isVisible()
                and ov.mask().contains(ov.mapFromGlobal(QCursor.pos())))

    def _paint_cell_marks(self, p: QPainter, i: int) -> None:
        img = self._image_rect(i)
        marks = self._marks_with_drag(i)
        if not marks and not (self.sel is not None and self.sel[0] == i):
            return
        p.save()
        p.setClipRect(mark_reach(self._cell_rect(i)), Qt.IntersectClip)
        width = max(1.5, img.width() * MARK_WIDTH)
        for mk in marks:
            draw_mark(p, mk, img, width)
        p.restore()
        self._paint_selection(p, i, img)

    def _paint_cell(self, p: QPainter, i: int) -> None:
        fr = self.frames[i]
        cell = self._cell_rect(i)
        slot = self._slot_rect(cell)
        img = fit_rect(slot, fr.aspect)
        p.save()
        p.setClipRect(cell)
        p.fillRect(cell, C_FILM)
        p.fillRect(slot, QColor("#0D0D0D"))
        kept = self.rounds_on and fr.rating > self.round
        if fr.thumb is not None:
            p.setOpacity(0.5 if fr.rejected else 0.55 if kept else 1.0)
            p.drawPixmap(img, fr.thumb, QRectF(fr.thumb.rect()))
            p.setOpacity(1.0)
        else:
            p.setPen(QColor("#555555"))
            p.drawText(slot, Qt.AlignCenter, "can't open" if fr.error else "loading…")
        paint_frame_badges(p, slot, img, fr)
        if self.rounds_on:
            self._paint_round_badge(p, img, kept, i in self.reviewed)
        if self.showing_edit(fr):
            self._paint_edit_badge(p, img, fr.edit_source)
        self._paint_rebate(p, i, cell)
        p.setPen(QPen(QColor("#1C1C1C"), 1))
        p.drawRect(cell.adjusted(0.5, 0.5, -0.5, -0.5))
        if self.compare and i == self.compare_a:
            p.setPen(QPen(C_AMBER, 2))
            p.drawRect(cell.adjusted(1, 1, -1, -1))
        elif self._move_drag is not None and i == self._move_drag["target"] and i != self._move_drag["idx"]:
            p.setPen(QPen(C_AMBER, 4))  # where a Ctrl+dragged frame will go
            p.drawRect(cell.adjusted(2, 2, -2, -2))
        elif i == self.selected:  # current frame (keyboard culling acts on it)
            p.setPen(QPen(C_AMBER, 2.5))
            p.drawRect(cell.adjusted(1.5, 1.5, -1.5, -1.5))
        elif i == self.hover_index and not self.loupe_locked:
            p.setPen(QPen(C_AMBER_DIM, 1.5))
            p.drawRect(cell.adjusted(1, 1, -1, -1))
        p.restore()

    def _paint_edit_badge(self, p: QPainter, img: QRectF, source: str) -> None:
        """Bottom left: EDIT (green) = RapidRAW's current edit, EXPORT (blue) = an exported copy."""
        text = "EDIT" if source == "rapidraw" else "EXPORT"
        font = QFont("DejaVu Sans")
        font.setPixelSize(max(8, int(min(img.width(), img.height()) * 0.06)))
        font.setBold(True)
        fm = QFontMetrics(font)
        box = QRectF(img.x() + 4, img.bottom() - fm.height() - 6, fm.horizontalAdvance(text) + 10, fm.height() + 2)
        p.save()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#46A758") if source == "rapidraw" else QColor("#3E63DD"))
        p.drawRoundedRect(box, 3, 3)
        p.setFont(font)
        p.setPen(QColor("#000000") if source == "rapidraw" else QColor("#FFFFFF"))
        p.drawText(box, Qt.AlignCenter, text)
        p.restore()

    def _paint_round_badge(self, p: QPainter, img: QRectF, kept: bool, reviewed: bool) -> None:
        """Top left of a photo in a round: ▲ kept for the next round, an amber dot = not looked at yet."""
        r = max(5.0, min(img.width(), img.height()) * 0.07)
        x, y = img.x() + r * 0.6, img.y() + r * 0.6
        p.save()
        p.setPen(QPen(QColor("#000000"), max(1.0, r * 0.15)))
        if kept:
            p.setBrush(QColor("#46A758"))
            p.drawPolygon([QPointF(x + r, y), QPointF(x + 2 * r, y + 1.7 * r), QPointF(x, y + 1.7 * r)])
        elif not reviewed:
            p.setBrush(C_AMBER)
            p.drawEllipse(QRectF(x, y, r * 1.1, r * 1.1))
        p.restore()

    def _paint_rebate(self, p: QPainter, i: int, cell: QRectF) -> None:
        paint_rebate_strip(p, cell, self.rebate_h, self.roll.label(i), self._film_lookup(self.roll.frame_film(i)))

    def roll_film_meta(self) -> dict[str, Any]:
        return self._film_lookup(self.roll.film)

    _film_lookup: Callable[[str], dict[str, Any]] = staticmethod(lambda name: {"edge": name.upper(), "dx": "", "barcode": ""})  # type: ignore

    def _paint_loupe(self, p: QPainter, idx: int, locked: bool) -> None:
        fr = self.frames[idx]
        box, img = self.loupe_geometry(idx, locked)
        p.save()
        p.fillRect(box, QColor("#000000"))
        p.setClipRect(box)
        pm = self.preview_pixmap(fr)
        if pm is not None:
            p.drawPixmap(img, pm, QRectF(pm.rect()))
        else:
            p.setPen(QColor("#666666"))
            p.drawText(box, Qt.AlignCenter, f"Can't open this file\n{fr.error}" if fr.error else "loading…")
        width = max(1.8, img.width() * MARK_WIDTH)
        for mk in self._marks_with_drag(idx):
            draw_mark(p, mk, img, width)
        self._paint_selection(p, idx, img)
        if (self.show_hist or self.show_clip or self.show_peak) and fr.preview is not None:
            info = self._exposure(fr)
            if self.show_clip:
                p.drawImage(img, info["clip"])
            if self.show_peak:
                p.drawImage(img, info["peak"])
            if self.show_hist:
                paint_histogram(p, box, info["hist"])
        paint_frame_badges(p, box, img.intersected(box), fr)
        p.setClipping(False)
        size = f"{round(min(self.mag, LOUPE_FIT) * 100)}%" if locked else f"{round(LOUPE_HOVER * 100)}%"
        label = f"{self.roll.label(idx)}  {fr.name}   {size}" + (f"  ·  {self.zoom * 100:.0f}%" if self.zoom > 1.0 else "")
        p.setFont(QFont("DejaVu Sans Mono", 9))
        p.fillRect(QRectF(box.x(), box.y(), QFontMetrics(p.font()).horizontalAdvance(label) + 14, 20),
                   QColor(0, 0, 0, 200))
        p.setPen(C_AMBER)
        p.drawText(QRectF(box.x() + 7, box.y(), box.width(), 20), Qt.AlignVCenter | Qt.AlignLeft, label)
        p.setPen(QPen(C_AMBER, 2))
        p.setBrush(Qt.NoBrush)
        p.drawRect(box)
        p.restore()

    def _paint_compare(self, p: QPainter, vw: int) -> None:
        h = self.grid_top
        p.fillRect(QRectF(0, 0, vw, h), QColor("#050505"))
        halves = [QRectF(6, 6, vw / 2 - 9, h - 12), QRectF(vw / 2 + 3, 6, vw / 2 - 9, h - 12)]
        b_idx = self.hover_index if 0 <= self.hover_index < len(self.frames) else -1
        for tag, idx, box in (("A", self.compare_a, halves[0]), ("B", b_idx, halves[1])):
            p.save()
            p.setClipRect(box)
            p.fillRect(box, QColor("#000000"))
            if idx >= 0:
                fr = self.frames[idx]
                pm = self.preview_pixmap(fr)
                img = fit_rect(box.adjusted(4, 22, -4, -4), fr.aspect)
                if pm is not None:
                    p.drawPixmap(img, pm, QRectF(pm.rect()))
                for mk in fr.marks:
                    draw_mark(p, mk, img, max(1.8, img.width() * MARK_WIDTH))
                label = f"[{tag}]  {self.roll.label(idx)}  {fr.name}"
                if self.roll.caption(idx):
                    label += f"  ·  {self.roll.caption(idx)}"
                if self.showing_edit(fr):
                    label += "  ·  EDITED" if fr.edit_source == "rapidraw" else "  ·  EXPORTED EDIT"
            else:
                p.setPen(QColor("#777777"))
                p.drawText(box, Qt.AlignCenter, "Hover a frame in the grid below for [B]")
                label = f"[{tag}]"
            p.setFont(QFont("DejaVu Sans Mono", 10, QFont.Bold))
            p.setPen(C_AMBER)
            p.drawText(QRectF(box.x() + 8, box.y() + 2, box.width(), 20), Qt.AlignVCenter | Qt.AlignLeft, label)
            p.restore()
            p.setPen(QPen(C_AMBER if tag == "A" else C_AMBER_DIM, 1.5))
            p.setBrush(Qt.NoBrush)
            p.drawRect(box)

    # ── input ──────────────────────────────────────────────────────────────
    def viewportEvent(self, event) -> bool:  # noqa: N802
        t = event.type()
        if t == QEvent.Enter:
            self.setFocus()
        elif t == QEvent.Leave:
            if not self.loupe_locked and not self._over_overlay():  # onto the 60% view is not "away"
                self.hover_index = -1
                self.viewport().update()
        return super().viewportEvent(event)

    def mousePressEvent(self, e) -> None:  # noqa: N802
        self.setFocus()
        pos = e.position()
        if e.button() == Qt.RightButton:
            if self.loupe_locked:
                if self._target_at(pos) is None:
                    self.loupe_locked = False
                else:
                    self._pan_last = QPointF(pos)
            else:
                i = self.cell_at(pos)
                if i >= 0 and not self.compare:
                    self._lock_loupe(i, pos)
            self.viewport().update()
            return
        if e.button() != Qt.LeftButton:
            return
        if e.modifiers() & Qt.ControlModifier and not self.loupe_locked and not self.compare:
            i = self.cell_at(pos)
            if i >= 0 and self.filter != "hidden":  # Ctrl+drag: move this frame to another place
                self._move_drag = {"idx": i, "target": i}
                self.viewport().setCursor(Qt.ClosedHandCursor)
                self.viewport().update()
            return
        if self.compare:
            i = self.cell_at(pos)
            if i >= 0:
                self.compare_a = i
                self.selected = i
                self.viewport().update()
            return
        target = self._target_at(pos)
        if target is None:
            if self.loupe_locked:
                self.loupe_locked = False
                self.viewport().update()
            return
        idx, rect = target
        self.selected = idx
        # 1) handles of the selected mark win in every tool except Inspect
        if self.tool != T_INSPECT and self._sel_valid() and self.sel is not None and self.sel[0] == idx:
            sel_mark = self.sel[1]
            handle = hit_handle(sel_mark, rect, pos)
            if handle:
                self._begin_edit(idx, sel_mark, handle, pos, rect)
                self.viewport().update()
                return
            if self.tool == T_ADJUST and mark_bounds_px(sel_mark, rect).adjusted(-6, -6, 6, 6).contains(pos):
                self._begin_edit(idx, sel_mark, "move", pos, rect)
                self.viewport().update()
                return
            if self.tool != T_ADJUST and mark_hit(sel_mark, rect, pos):
                # Pressing on the mark just drawn picks it up: drag moves it; a plain click still zooms.
                self._begin_edit(idx, sel_mark, "move", pos, rect)
                self._edit["click"] = {"idx": idx, "pos": QPointF(pos)}
                self.viewport().update()
                return
        # 2) Adjust tool: pick the topmost mark under the cursor and start moving it
        if self.tool == T_ADJUST:
            picked = next((m for m in reversed(self.frames[idx].marks) if mark_hit(m, rect, pos)), None)
            if picked is None:
                self.sel = None
                self._press = {"idx": idx, "pos": QPointF(pos), "adjust": True}
            else:
                self.sel = (idx, picked)
                self._begin_edit(idx, picked, "move", pos, rect)
            self.viewport().update()
            return
        # Both modes: a click (press and let go without moving) switches 60% <-> 95%.
        # In Mark mode, moving past the drag distance instead draws a mark from the press point.
        self.sel = None
        self._press = {"idx": idx, "pos": QPointF(pos)}
        self.viewport().update()

    def _pending_zoom(self) -> None:
        press, self._pending_click = self._pending_click, None
        if press is not None:
            self._toggle_zoom(press)

    def _toggle_zoom(self, press: dict[str, Any]) -> None:
        """A click: switch between the 60% view and the 95% enlarged view (same in both modes)."""
        self._before_click = (self.loupe_locked, self.locked_index, self.mag, self.focus)  # for a double-click
        if self.loupe_locked:
            self.loupe_locked = False
        elif 0 <= press["idx"] < len(self.frames):
            self._lock_loupe(press["idx"], press["pos"])
        self.viewport().update()

    def _lock_loupe(self, idx: int, pos: QPointF) -> None:
        self.mag = LOUPE_FIT  # a click enlarges straight to 95%
        self.loupe_locked = True
        self.locked_index = idx
        self.selected = idx
        n = norm_in_rect(self._image_rect(idx), pos)
        self.focus = QPointF(n[0], n[1])

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        pos = e.position()
        if self._move_drag is not None:
            t = self.cell_at(pos)
            if t >= 0:
                self._move_drag["target"] = t
            self.viewport().update()
            return
        if (pos - self.hover_pos).manhattanLength() > 2:
            self._kbd_nav = False
        self.hover_pos = QPointF(pos)
        if self._pan_last is not None and self.loupe_locked:
            _box, img = self.loupe_geometry(self.locked_index, True)
            d = pos - self._pan_last
            self.focus = QPointF(min(1.0, max(0.0, self.focus.x() - d.x() / max(1.0, img.width()))),
                                 min(1.0, max(0.0, self.focus.y() - d.y() / max(1.0, img.height()))))
            self._pan_last = QPointF(pos)
        elif self._edit is not None and not ("click" in self._edit and not self._edit["moved"] and (
                pos - self._edit["start"]).manhattanLength() < QApplication.startDragDistance()):
            ed = self._edit  # (a mark picked up with a click only moves once it's really dragged)
            mk: Mark = ed["mark"]
            rect = self._rect_for(ed["idx"])
            if ed["mode"] == "move":
                move_mark(mk, ed["pts"], (pos.x() - ed["start"].x()) / max(1e-6, rect.width()),
                          (pos.y() - ed["start"].y()) / max(1e-6, rect.height()), self._mark_limits(ed["idx"]))
            else:
                resize_mark(mk, rect, ed["mode"], pos, ed)
                clamp_mark(mk, self._mark_limits(ed["idx"]))
            ed["moved"] = True
        elif self._press is not None:
            start = self._press["pos"]
            if (pos - start).manhattanLength() >= QApplication.startDragDistance():
                idx = self._press["idx"]
                draws = not self._press.get("adjust") and (self.tool in POINT_TOOLS or self.tool in DRAG_TOOLS)
                self._press = None
                if not draws:  # Loupe mode (or Adjust on empty space): a drag is not a click
                    if self.loupe_locked and self.zoom > 1.0:
                        self._pan_last = QPointF(start)  # grab the magnified photo and move it
                        self.viewport().setCursor(Qt.ClosedHandCursor)
                        self.mouseMoveEvent(e)
                    return
                rect = self._rect_for(idx)
                is_point = self.tool in POINT_TOOLS
                n0 = norm_in_rect(rect, start, self._mark_limits(idx))
                pts = [n0] if (is_point or self.tool == T_LINE) else [n0, list(n0)]
                self._drag = {"idx": idx, "point": is_point, "start": QPointF(start),
                              "mark": Mark(self.tool, pts, random.getrandbits(31), self.brush_size,
                                           self.brush_color, self.brush_style)}
                self.mouseMoveEvent(e)  # draw up to the cursor now
                return
        elif self._drag is not None:
            rect = self._rect_for(self._drag["idx"])
            n = norm_in_rect(rect, pos, self._mark_limits(self._drag["idx"]))
            mark: Mark = self._drag["mark"]
            if self._drag["point"]:
                # Like the ring: the press point is one corner, the cursor the opposite one.
                start = self._drag["start"]
                if not fit_point_mark(mark, rect, start, pos):
                    mark.pts = [norm_in_rect(rect, start, self._mark_limits(self._drag["idx"]))]
                    mark.size = self.brush_size
            elif mark.kind == T_LINE:
                # Stabiliser ("lazy brush"): the pen trails the cursor on a short string, so hand shake
                # inside the string's length never reaches the paper.
                pen = self._drag.setdefault("pen", QPointF(self._drag["start"]))
                dx, dy = pos.x() - pen.x(), pos.y() - pen.y()
                dist = math.hypot(dx, dy)
                string = LINE_STRING_PX
                if dist > string:
                    pen = QPointF(pen.x() + dx * (dist - string) / dist, pen.y() + dy * (dist - string) / dist)
                    self._drag["pen"] = pen
                    last = _px(rect, mark.pts[-1])
                    if math.hypot(pen.x() - last.x(), pen.y() - last.y()) > 1.5:
                        mark.pts.append(norm_in_rect(rect, pen, self._mark_limits(self._drag["idx"])))
            else:
                mark.pts[1] = n
        elif not self.loupe_locked:
            i = self.cell_at(pos)
            self.hover_index = i
            if i >= 0:
                n = norm_in_rect(self._image_rect(i), pos)
                self.focus = QPointF(n[0], n[1])
        if self._drag is None and self._edit is None and self._pan_last is None:
            self._update_cursor(pos)
        self.viewport().update()

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802
        if self._move_drag is not None and e.button() == Qt.LeftButton:
            move, self._move_drag = self._move_drag, None
            self.move_frame_to(move["idx"], move["target"])
            self._update_cursor(e.position())
            self.viewport().update()
            return
        if e.button() == Qt.LeftButton and self._press is not None:
            press, self._press = self._press, None
            if self.tool in POINT_TOOLS or self.tool in DRAG_TOOLS:
                # Mark mode: a double-click removes a mark, so wait out the double-click time before
                # zooming; otherwise the photo would flash to 95% and back on every double-click.
                self._pending_click = press
                self._click_timer.start(QApplication.doubleClickInterval())
            else:
                self._toggle_zoom(press)  # Loupe mode: nothing else a click could mean
        if e.button() in (Qt.RightButton, Qt.LeftButton) and self._pan_last is not None:
            self._pan_last = None
            self._update_cursor(e.position())
        if e.button() == Qt.LeftButton and self._edit is not None:
            ed = self._edit
            self._edit = None
            if ed["moved"]:
                mk = ed["mark"]
                self._record(("edit", ed["idx"], mk, (ed["pts"], ed["size"]), ([list(q) for q in mk.pts], mk.size)))
                self.marksChanged.emit(ed["idx"])
            elif "click" in ed:  # picked up the mark but never moved it: an ordinary click
                self._pending_click = ed["click"]
                self._click_timer.start(QApplication.doubleClickInterval())
        if e.button() == Qt.LeftButton and self._drag is not None:
            mark: Mark = self._drag["mark"]
            idx: int = self._drag["idx"]
            is_point: bool = self._drag["point"]
            self._drag = None
            rect = self._rect_for(idx)
            if is_point:
                valid = True
            elif mark.kind == T_LINE:
                mark.pts = smooth_line(mark.pts, rect)
                valid = len(mark.pts) >= 3
            else:
                a, b = mark.pts[0], mark.pts[1]
                diag = math.hypot((b[0] - a[0]) * rect.width(), (b[1] - a[1]) * rect.height())
                valid = diag > 6.0  # only a real drag draws
            if valid:
                self._add_mark(idx, mark)
                self.sel = (idx, mark)  # the new mark stays picked up so it can be moved or resized
                self.status.emit("Drag the mark to move it  •  drag its handles to resize  •  Del removes  •  Esc deselects")
        self.viewport().update()

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        """
        Loupe mode: a double-click is just a click (the first click already zoomed).
        Mark mode: it removes that photo's newest mark (again for the one before), and takes back
        the zoom the first click did, so the view stays where it was.
        """
        e.accept()
        if e.button() != Qt.LeftButton or self.compare or self.tool in (T_INSPECT, T_ADJUST):
            return
        if self._click_timer.isActive():  # the first click hasn't zoomed yet: it never will
            self._click_timer.stop()
            self._pending_click = None
        elif self._before_click is not None:
            self.loupe_locked, self.locked_index, self.mag, self.focus = self._before_click
        self._before_click = None
        pos = e.position()
        target = self._target_at(pos)
        idx = target[0] if target else self.cell_at(pos)
        if 0 <= idx < len(self.frames) and self.frames[idx].marks:
            self._remove_mark(idx, self.frames[idx].marks[-1])
            self.status.emit(f"Frame {self.roll.label(idx)}: newest mark removed  "
                             f"({len(self.frames[idx].marks)} left; Ctrl+Z brings it back)")
        self.viewport().update()

    def wheelEvent(self, e) -> None:  # noqa: N802
        pos = e.position()
        # The usual convention: the wheel scrolls the contact sheet, Ctrl+wheel zooms the loupe.
        # In the 95% enlarged view there is nothing behind to scroll, so there the wheel zooms.
        # Shift+wheel always scrolls. Same in Loupe and Mark mode.
        if e.modifiers() & Qt.ShiftModifier:
            d = e.angleDelta()
            delta = d.y() or d.x()  # some systems turn Shift+wheel into a sideways scroll
            sb = self.verticalScrollBar()
            sb.setValue(sb.value() - int(delta / 120 * sb.singleStep() * 3))
            e.accept()
            return
        over_view = not self.compare and (self.loupe_locked or bool(e.modifiers() & Qt.ControlModifier))
        if over_view:
            idx = self.locked_index if self.loupe_locked else self.hover_index
            steps = e.angleDelta().y() / 120.0
            if idx >= 0 and not self.compare and steps:
                if not self.loupe_locked:
                    if steps < 0:
                        e.accept()
                        return
                    # Zooming the 60% view turns it into the enlarged view, growing from 60%.
                    self.loupe_locked = True
                    self.locked_index = self.selected = idx
                    self.mag = LOUPE_HOVER
                elif steps < 0 and self.mag <= LOUPE_HOVER + 1e-6:
                    self.loupe_locked = False  # wheeled all the way back: the 60% view again
                    self.viewport().update()
                    e.accept()
                    return
                rect = self._rect_for(idx)
                if rect.contains(pos):  # magnify towards the point under the cursor
                    n = norm_in_rect(rect, pos)
                    self.focus = QPointF(n[0], n[1])
                new = min(LOUPE_MAX, max(LOUPE_HOVER, self.mag * (1.12 ** steps)))
                self.mag = snap_detent(self.mag, new, ZOOM_DETENTS)
                self.status.emit(f"Loupe {round(min(self.mag, LOUPE_FIT) * 100)}% of the window"
                                 + (f"  ·  photo {self.zoom * 100:.0f}%" if self.zoom > 1.0 else ""))
                self.viewport().update()
            e.accept()
            return
        super().wheelEvent(e)
        if not self.loupe_locked:
            self.hover_index = self.cell_at(e.position())
            self.viewport().update()

    def keyPressEvent(self, e) -> None:  # noqa: N802
        key, text, mods = e.key(), e.text(), e.modifiers()
        if mods & Qt.ControlModifier:
            if key == Qt.Key_Z:
                self.redo() if mods & Qt.ShiftModifier else self.undo()
            elif key == Qt.Key_Y:
                self.redo()
            elif key == Qt.Key_0:
                self.mag = LOUPE_FIT
                self.viewport().update()
            elif key in (Qt.Key_BracketRight, Qt.Key_BracketLeft):
                self.rotate_frame(1 if key == Qt.Key_BracketRight else -1)
            else:
                super().keyPressEvent(e)
            return
        if mods & Qt.AltModifier and Qt.Key_1 <= key <= Qt.Key_4:
            self.set_brush_color(BRUSH_COLORS[key - Qt.Key_1][1])
            return
        if key == Qt.Key_K and not mods & (Qt.AltModifier | Qt.ShiftModifier):
            self.keep_frame()
            return
        if mods & Qt.AltModifier and key in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down):
            step = {Qt.Key_Left: -1, Qt.Key_Right: 1, Qt.Key_Up: -self.columns, Qt.Key_Down: self.columns}[key]
            self.move_frame(step)  # Alt+arrows: move the frame itself
            return
        if self._sel_valid() and self.sel is not None:
            fi, sel_mark = self.sel
            if key in (Qt.Key_Delete, Qt.Key_Backspace):
                self._remove_mark(fi, sel_mark)
                return
            arrows = {Qt.Key_Left: (-1, 0), Qt.Key_Right: (1, 0), Qt.Key_Up: (0, -1), Qt.Key_Down: (0, 1)}
            if key in arrows:
                step = 0.02 if mods & Qt.ShiftModifier else 0.004
                before = ([list(q) for q in sel_mark.pts], sel_mark.size)
                move_mark(sel_mark, [list(q) for q in sel_mark.pts], arrows[key][0] * step, arrows[key][1] * step)
                self._record(("edit", fi, sel_mark, before, ([list(q) for q in sel_mark.pts], sel_mark.size)))
                self.marksChanged.emit(fi)
                self.viewport().update()
                return
        if key in (Qt.Key_Delete, Qt.Key_Backspace):  # no mark selected: the photo's newest mark
            idx = self._target_frame()
            if idx >= 0 and self.frames[idx].marks:
                self._remove_mark(idx, self.frames[idx].marks[-1])
                self.status.emit(f"Frame {self.roll.label(idx)}: newest mark removed  "
                                 f"({len(self.frames[idx].marks)} left; Ctrl+Z brings it back)")
            return
        if key in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down, Qt.Key_Home, Qt.Key_End):
            self._navigate(key)
            return
        if key == Qt.Key_X and mods & Qt.ShiftModifier:
            self.toggle_reject()
            return
        if text in ("6", "7", "8", "9"):  # colour labels, as in Lightroom
            self.set_label({"6": "red", "7": "yellow", "8": "green", "9": "blue"}[text])
            return
        if text in ("0", "1", "2", "3", "4", "5"):
            self.set_rating(None if text == "0" else int(text))
            return
        if text.lower() in ("h", "j", "f") and not mods & Qt.ShiftModifier:
            self.exposureToggle.emit({"h": "histogram", "j": "clipping", "f": "peaking"}[text.lower()])
            return
        if text in ("n", "N"):
            self.edit_note()
            return
        if text in ("[", "]"):
            self.set_brush_size(self.brush_size * (1.15 if text == "]" else 1 / 1.15))
            return
        table = {"*": T_STAR, "p": T_STAR, "x": T_REJECT, "+": T_PUSH, "=": T_PUSH, "-": T_PULL,
                 "_": T_PULL, "#": T_CROP, "l": T_LINE, "a": T_ARROW, "r": T_RING, "v": T_INSPECT, "e": T_ADJUST}
        tool = table.get(text.lower()) if text else None
        if key == Qt.Key_Escape:
            if self.compare:
                self.toggle_compare(False)
            elif self._drag is not None:
                self._drag = None
                self.viewport().update()
            elif self.sel is not None:
                self.sel = None
                self.viewport().update()
            elif self.loupe_locked:
                self.loupe_locked = False
                self.viewport().update()
            elif self.tool != T_INSPECT:
                self.set_tool(T_INSPECT)
            elif self.window().isFullScreen():
                self.window().showNormal()
        elif text in ("c", "C"):
            self.toggle_compare()
        elif tool:
            self.set_tool(tool)
        elif key == Qt.Key_Space:
            if self.loupe_locked:
                self.loupe_locked = False
            else:
                idx = self._target_frame()
                if idx >= 0 and not self.compare:
                    self.loupe_locked = True
                    self.locked_index = self.selected = idx
                    self.focus = QPointF(0.5, 0.5)
            self.viewport().update()
        else:
            super().keyPressEvent(e)


# ════════════════════════════════════════════════════════════════════════════
# 5. ROLL PAGE, MAIN WINDOW, DESKTOP INTEGRATION
# ════════════════════════════════════════════════════════════════════════════

class RollPage(QWidget):
    """One tab: equipment header + contact sheet + background loader."""

    syncJobs = Signal(list)
    dirty = Signal()
    equipmentChanged = Signal()
    openEquipment = Signal(str)

    def __init__(self, cfg: ConfigStore, folder: Path, camera: str, film: str, lens: str,
                 marks: Optional[dict[str, list[dict[str, Any]]]], columns: int, view: str, tool: str,
                 loupe: bool, parent: Optional[QWidget] = None,
                 extras: Optional[dict[str, dict[str, Any]]] = None, shared: Optional[Roll] = None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        if shared is not None:
            # An open job already holds this roll: use the very same frames, so a star given in either tab
            # is one star. Its marks in memory are the newest, so neither the sidecars nor the session replace them.
            self.roll = shared
        else:
            self.roll = prepare_roll(cfg, folder, film, camera, lens)
            self.roll.load_sidecar_marks()
            if marks or extras:
                self.roll.apply_marks(marks or {}, extras)
        self.canvas = ContactSheetCanvas(self.roll)
        self.canvas._film_lookup = cfg.film_meta  # type: ignore[method-assign,assignment]
        self.canvas.full_columns = columns
        self.canvas.view = view if view in PAPER_INCHES else "full"
        self.canvas.print_header = bool(cfg.setting("print_header"))
        self.canvas.tool = tool
        self.canvas.loupe_enabled = loupe

        self.film_combo = FavCombo()
        self.camera_combo = FavCombo()
        self.lens_combo = FavCombo()
        for kind, combo in (("film", self.film_combo), ("camera", self.camera_combo), ("lens", self.lens_combo)):
            combo.itemContextRequested.connect(lambda name, pos, k=kind: self._combo_menu(k, name, pos))
            combo.setToolTip("Right-click for favorites / edit")
            combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)  # full names, focal length included
            combo.setMinimumContentsLength(14)
            combo.view().setMinimumWidth(380)
        self.info = QLabel("")
        head = QHBoxLayout()
        head.setContentsMargins(10, 6, 10, 6)
        self.title_label = QLabel(f"ROLL  {self.roll.display_title}")
        self.title_label.setObjectName("amber")
        head.addWidget(self.title_label)
        for label, combo in (("Film", self.film_combo), ("Camera", self.camera_combo), ("Lens", self.lens_combo)):
            head.addSpacing(10)
            head.addWidget(QLabel(label))
            head.addWidget(combo)
        head.addStretch(1)
        self.notes_button = QPushButton("✎ Roll Info")
        self.notes_button.setToolTip("Title, shot date, lab, keywords and notes for this roll.\n"
                                     "Printed in the sheet header; keywords and lab also sync to RapidRAW / .xmp")
        self.notes_button.clicked.connect(self.edit_note)
        self._mark_info_button()
        head.addWidget(self.notes_button)
        head.addSpacing(10)
        head.addWidget(self.info)
        bar = QWidget()
        bar.setStyleSheet("background:#141414;")
        bar.setLayout(head)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(bar)
        lay.addWidget(self.canvas, 1)

        self._sync_dirty: set[int] = set()
        self._sync_timer = QTimer(self)
        self._sync_timer.setSingleShot(True)
        self._sync_timer.setInterval(1200)
        self._sync_timer.timeout.connect(self.flush_sync)
        self.canvas.marksChanged.connect(self._on_marks_changed)
        self.canvas.orderChanged.connect(self.dirty.emit)
        self.extra_loaders: list[ImageLoaderThread] = []
        self.refresh_equipment()
        for combo in (self.film_combo, self.camera_combo, self.lens_combo):
            combo.activated.connect(self._equipment_changed)

        self.loader = ImageLoaderThread([f.path for f in self.roll.frames], self)
        self.loader.frameReady.connect(self.canvas.on_frame_ready)
        self.loader.frameFailed.connect(self._on_frame_failed)
        self.loader.progress.connect(self._on_progress)
        self.loader.start()
        self._update_info(0, len(self.roll.frames))
        self.canvas.show_edits = bool(cfg.setting("show_edits"))
        self.refresh_edits()

    def _on_progress(self, done: int, total: int) -> None:
        self._update_info(done, total)

    def _on_frame_failed(self, idx: int, msg: str) -> None:
        if 0 <= idx < len(self.roll.frames):
            self.roll.frames[idx].error = msg
            self.canvas.viewport().update()

    def _update_info(self, done: int, total: int) -> None:
        if done >= total:  # what is on the sheet now (the round or Show filter), out of the whole roll / job
            self.canvas._refresh_order()
            shown, total = len(self.canvas.order), len(self.roll.frames)
            text = f"{total} frames" if shown == total else f"{shown} of {total} frames"
        else:
            text = f"Developing… {done}/{total}"
        failed = [f.error for f in self.roll.frames if f.error]
        if failed:
            text += f"  ·  {len(failed)} couldn't be opened"
            self.info.setToolTip("\n".join(failed))
        self.info.setText(text)

    def _combo_menu(self, kind: str, name: str, gpos: QPoint) -> None:
        menu = QMenu(self)
        a_fav = menu.addAction("Remove from Favorites" if self.cfg.is_favorite(kind, name) else "Add to Favorites")
        a_edit = menu.addAction("Edit in Equipment Manager…")
        chosen = menu.exec(gpos)
        if chosen == a_fav:
            self.cfg.toggle_favorite(kind, name)
            self.equipmentChanged.emit()
        elif chosen == a_edit:
            self.openEquipment.emit(kind)

    def refresh_equipment(self) -> None:
        for kind, old, new in self.cfg.renames:  # follow renames made in the manager
            if getattr(self.roll, kind, None) == old:
                setattr(self.roll, kind, new)
        def fill(combo: QComboBox, items: list[tuple[str, str]], current: str) -> None:
            combo.blockSignals(True)
            combo.clear()
            for label, value in items:
                combo.addItem(label, value)
            if current and combo.findData(current) < 0:
                combo.addItem(current, current)
            combo.setCurrentIndex(max(0, combo.findData(current)))
            combo.blockSignals(False)
        fill(self.film_combo, [(("★ " if f.get("favorite") else "") + f["name"], f["name"])
                               for f in self.cfg.sorted_films()], self.roll.film)
        fill(self.camera_combo, [(("★ " if self.cfg.is_fav(c) else "") + c, c)
                                 for c in self.cfg.sorted_gear(self.cfg.cameras)], self.roll.camera)
        fill(self.lens_combo, [(("★ " if self.cfg.is_fav(l) else "") + l, l)
                               for l in self.cfg.sorted_gear(self.cfg.lenses)], self.roll.lens)
        self.roll.film = self.film_combo.currentData() or self.roll.film
        self.roll.camera = self.camera_combo.currentData() or self.roll.camera
        self.roll.lens = self.lens_combo.currentData() or self.roll.lens
        self.canvas.viewport().update()

    def _equipment_changed(self) -> None:
        self.roll.film = self.film_combo.currentData() or ""
        self.roll.camera = self.camera_combo.currentData() or ""
        self.roll.lens = self.lens_combo.currentData() or ""
        self.roll.save_info()  # remembered with the roll from now on
        self._sync_dirty.update(range(len(self.roll.frames)))
        self._schedule_sync()
        self.dirty.emit()
        self.canvas.viewport().update()
        self.canvas.setFocus()

    def _on_marks_changed(self, idx: int) -> None:
        self._sync_dirty.add(idx)
        self._schedule_sync()
        self.dirty.emit()

    def _schedule_sync(self) -> None:
        """Auto-sync: send the changed frames once you pause; other modes just remember them."""
        if self.cfg.setting("sync_mode") == "auto":
            self._sync_timer.setInterval(max(1, int(self.cfg.setting("sync_delay"))) * 1000)
            self._sync_timer.start()

    @property
    def pending(self) -> int:
        return len(self._sync_dirty)

    def refresh_edits(self) -> None:
        """Look for your RapidRAW edits (again); only frames whose edit changed are reloaded."""
        old = getattr(self, "edit_loader", None)
        if old is not None and old.isRunning():
            return
        items = [(i, fr.path, fr.edit_path) for i, fr in enumerate(self.roll.frames)]
        self.edit_loader = EditPreviewThread(items, str(self.cfg.setting("edits_folder") or ""), self)
        self.edit_loader.editReady.connect(self.canvas.on_edit_ready)
        self.edit_loader.start()

    def pull_rapidraw(self) -> int:
        """Take star ratings you changed in RapidRAW. A change here that hasn't synced yet is kept."""
        changed = 0
        for i, fr in enumerate(self.roll.frames):
            if i in self._sync_dirty:
                continue
            new = rapidraw_rating_change(fr)
            if new is None:
                continue
            fr.user_rating = new
            self._sync_dirty.add(i)  # writes it back, so ProofMark and RapidRAW agree from now on
            changed += 1
        if changed:
            self._schedule_sync()
            self.canvas.roundChanged.emit()
            self.canvas.viewport().update()
            self.canvas.status.emit(f"Took {changed} star rating(s) you changed in RapidRAW")
            self.dirty.emit()
        return changed

    def build_job(self, idx: int) -> SyncJob:
        fr = self.roll.frames[idx]
        return sync_job_for(self.cfg, self.roll.source_of(fr), fr)

    def flush_sync(self, everything: bool = False) -> None:
        """Sync the changed frames now (or every frame)."""
        self._sync_timer.stop()
        idxs = range(len(self.roll.frames)) if everything else sorted(self._sync_dirty)
        jobs = [self.build_job(i) for i in idxs]
        self._sync_dirty.clear()
        if jobs:
            self.syncJobs.emit(jobs)

    def to_session(self) -> dict[str, Any]:
        return {"folder": str(self.roll.folder), "film": self.roll.film, "camera": self.roll.camera,
                "lens": self.roll.lens, "marks": self.roll.marks_table(), "extras": self.roll.extras_table()}

    def _mark_info_button(self) -> None:
        r = self.roll
        filled = bool(r.title or r.lab or r.note or r.keywords)
        self.notes_button.setText("✎ Roll Info •" if filled else "✎ Roll Info")

    def edit_note(self) -> None:
        dlg = RollInfoDialog(self.roll, self)
        if dlg.exec() != QDialog.Accepted:
            return
        self.canvas.set_positive(dlg.wants_positive)
        win = self.window()
        if hasattr(win, "_show_roll_state"):
            win._show_roll_state()
        self.roll.save_info()
        self.title_label.setText(f"ROLL  {self.roll.display_title}")
        self._mark_info_button()
        self.canvas.viewport().update()
        # keywords, lab and title travel to the sidecars of every frame
        self._sync_dirty.update(range(len(self.roll.frames)))
        self._schedule_sync()
        self.dirty.emit()

    edit_info = edit_note

    def add_photos(self, paths: list[Path]) -> int:
        """Add photos (from any folder) to the end of this roll; returns how many were new."""
        new = self.roll.add_files(paths)
        if not new:
            return 0
        self.roll.save_info()
        loader = ImageLoaderThread([self.roll.frames[i].path for i in new], self, first=new[0])
        loader.frameReady.connect(self.canvas.on_frame_ready)
        loader.frameFailed.connect(self._on_frame_failed)
        loader.progress.connect(self._on_progress)
        self.extra_loaders.append(loader)
        loader.start()
        self.canvas._update_scrollbar()
        self.canvas.viewport().update()
        self.dirty.emit()
        return len(new)

    def refresh_count(self) -> None:
        if not self.loader.isRunning():
            self._update_info(len(self.roll.frames), len(self.roll.frames))

    def loading(self) -> bool:
        edits = getattr(self, "edit_loader", None)
        return (self.loader.isRunning() or any(x.isRunning() for x in self.extra_loaders)
                or (edits is not None and edits.isRunning()))

    def shutdown(self) -> None:
        edits = getattr(self, "edit_loader", None)
        for loader in [self.loader] + self.extra_loaders + ([edits] if edits is not None else []):
            loader.stop()
            loader.wait()  # stops after the current file; a QThread destroyed while running aborts the app


class JobInfoDialog(QDialog):
    """Name, client, shoot date and notes for a job (nothing here is written into the photos)."""

    def __init__(self, job: JobRoll, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.job = job
        self.setWindowTitle(f"Job Info — {job.display_title}")
        self.resize(560, 380)
        self.title = QLineEdit(job.title)
        self.client = QLineEdit(job.client)
        self.client.setPlaceholderText("Who the photos are for")
        self.date = QLineEdit(job.shot_date)
        self.date.setPlaceholderText("YYYY-MM-DD")
        self.rule = QComboBox()
        for key, name in JOB_RULES:
            self.rule.addItem(name, key)
        self.rule.setCurrentIndex(max(0, self.rule.findData(job.rule)))
        self.note = QPlainTextEdit(job.note)
        self.note.setPlaceholderText("Notes for the job: what the client asked for, delivery date…")
        rolls = QLabel("\n".join(str(f) for f in job.source_folders) or "(none)")
        rolls.setStyleSheet("color:#999;")
        rolls.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form = QFormLayout()
        form.addRow("Job name", self.title)
        form.addRow("Client", self.client)
        form.addRow("Shoot date", self.date)
        form.addRow("Frames", self.rule)
        form.addRow("Notes", self.note)
        form.addRow("Rolls", rolls)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(buttons)

    def _save(self) -> None:
        date = self.date.text().strip()
        if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            QMessageBox.warning(self, "Shoot date", "Please write the date as YYYY-MM-DD, or leave it empty.")
            return
        j = self.job
        j.title = self.title.text().strip() or j.folder.name
        j.client, j.shot_date = self.client.text().strip(), date
        j.note = self.note.toPlainText().strip()
        j.rule = str(self.rule.currentData() or "rated")
        self.accept()


class NewJobDialog(QDialog):
    """Pick the rolls of one shoot; the job sheet then shows their chosen frames together."""

    def __init__(self, win: "MainWindow") -> None:
        super().__init__(win)
        self.win = win
        self.setWindowTitle("New Job")
        self.resize(720, 520)
        self.folder: Optional[Path] = None
        self._counts: dict[str, tuple[int, int]] = {}
        self.name = QLineEdit()
        self.name.setPlaceholderText("e.g. Alex & Sam – engagement session")
        self.name.textChanged.connect(self._update)
        self.rolls = QListWidget()
        self.rolls.itemChanged.connect(lambda _i: self._update())
        for page in win.pages():
            if not isinstance(page, JobPage):
                self._add_roll(page.roll.folder, checked=True)
        add = QPushButton("Add Roll Folders…")
        add.clicked.connect(self._browse_rolls)
        self.rule = QComboBox()
        for key, name in JOB_RULES:
            self.rule.addItem(name, key)
        self.rule.currentIndexChanged.connect(lambda _i: self._update())
        default_home = Path.home() / "Pictures" / "ProofMark Jobs"
        self.where = QLineEdit(str(win.cfg.data.get("jobs_folder") or default_home))
        self.where.textChanged.connect(self._update)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse_where)
        where_row = QHBoxLayout()
        where_row.addWidget(self.where, 1)
        where_row.addWidget(browse)
        self.count = QLabel("")
        self.count.setObjectName("amber")
        self.count.setWordWrap(True)
        form = QFormLayout()
        form.addRow("Job name", self.name)
        roll_box = QVBoxLayout()
        roll_box.addWidget(self.rolls, 1)
        roll_box.addWidget(add, 0, Qt.AlignLeft)
        form.addRow("Rolls", roll_box)
        form.addRow("Show", self.rule)
        form.addRow("Save job in", where_row)
        hint = QLabel("The photos stay where they are: nothing is copied or moved. Stars, marks and labels you\n"
                      "give on the job sheet are saved with each photo, exactly as on its own roll.")
        hint.setStyleSheet("color:#999;")
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.ok = buttons.button(QDialogButtonBox.Ok)
        self.ok.setText("Create Job")
        buttons.accepted.connect(self._create)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form, 1)
        lay.addWidget(self.count)
        lay.addWidget(hint)
        lay.addWidget(buttons)
        self._update()

    def _add_roll(self, folder: Path, checked: bool = True) -> None:
        for k in range(self.rolls.count()):
            if Path(self.rolls.item(k).data(Qt.UserRole)).resolve() == folder.resolve():
                self.rolls.item(k).setCheckState(Qt.Checked)
                return
        if is_job_folder(folder):
            return
        item = QListWidgetItem(folder.name)
        item.setToolTip(str(folder))
        item.setData(Qt.UserRole, str(folder))
        item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
        item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
        self.rolls.addItem(item)

    def _browse_rolls(self) -> None:
        dlg = self.win.roll_folder_dialog()
        dlg.setWindowTitle("Add rolls to the job — pick one or more roll folders (Ctrl / Shift for several)")
        dlg.setLabelText(QFileDialog.Accept, "Add")
        if dlg.exec() == QDialog.Accepted:
            for f in dlg.selectedFiles():
                if Path(f).is_dir():
                    self._add_roll(Path(f))
            self._update()

    def _browse_where(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Save jobs in", self.where.text())
        if folder:
            self.where.setText(folder)

    def chosen_rolls(self) -> list[Path]:
        return [Path(self.rolls.item(k).data(Qt.UserRole)) for k in range(self.rolls.count())
                if self.rolls.item(k).checkState() == Qt.Checked]

    def _count(self, folder: Path) -> tuple[int, int]:
        """(frames the rule picks, frames on the roll), read from the open tab or the sidecars."""
        rule = str(self.rule.currentData())
        key = f"{folder.resolve()}|{rule}"
        if key not in self._counts:
            src = self.win._open_roll(folder)
            if src is None:
                src = Roll(folder, "", "", "")
                src.load_sidecar_marks()
            self._counts[key] = (sum(frame_passes(fr, rule) for fr in src.frames), len(src.frames))
        return self._counts[key]

    def target(self) -> Optional[Path]:
        name = re.sub(r'[\\/:*?"<>|]+', "-", self.name.text()).strip(" .")
        where = self.where.text().strip()
        return Path(where).expanduser() / name if name and where else None

    def _problem(self) -> str:
        rolls = self.chosen_rolls()
        target = self.target()
        if not self.name.text().strip():
            return "Name the job."
        if not rolls:
            return "Tick at least one roll."
        if target is None:
            return "Choose where to save the job."
        for r in rolls:  # the job's own file never goes inside a roll (photo folders stay as they are)
            if target.resolve() == r.resolve() or r.resolve() in target.resolve().parents:
                return f"Save the job outside the roll folders (not inside {r.name})."
        if target.exists() and any(target.iterdir()):
            return f"{target} already exists and isn't empty — pick another name."
        return ""

    def _update(self) -> None:
        rolls = self.chosen_rolls()
        try:
            counts = [self._count(r) for r in rolls]
        except OSError as exc:
            counts = []
            self.count.setText(f"Can't read a roll: {exc}")
        total = sum(c[0] for c in counts)
        problem = self._problem()
        if counts:
            per = ",  ".join(f"{r.name.split('_')[0]}: {c[0]}" for r, c in zip(rolls, counts))
            self.count.setText(f"{total} frame(s) from {len(rolls)} roll(s)   ({per})" + (f"\n{problem}" if problem else ""))
        else:
            self.count.setText(problem)
        self.ok.setEnabled(not problem)

    def _create(self) -> None:
        problem = self._problem()
        target = self.target()
        if problem or target is None:
            QMessageBox.warning(self, "New Job", problem or "Choose where to save the job.")
            return
        try:
            target.mkdir(parents=True, exist_ok=True)
            atomic_write_json(target / JOB_FILE, {
                "version": 1, "kind": "proofmark-job", "title": self.name.text().strip(),
                "rule": str(self.rule.currentData()), "rolls": [str(r) for r in self.chosen_rolls()],
                "pinned": [], "order": [], "hidden": []})
        except OSError as exc:
            QMessageBox.warning(self, "New Job", f"Couldn't create the job:\n{exc}")
            return
        self.win.cfg.data["jobs_folder"] = self.where.text().strip()
        self.win.cfg.save()
        self.folder = target
        self.accept()


class JobPage(RollPage):
    """A job tab: the chosen frames of several rolls on one sheet, each keeping its own roll's film and gear."""

    def __init__(self, cfg: ConfigStore, folder: Path, get_source: Callable[[Path], Roll],
                 columns: int, view: str, tool: str, loupe: bool,
                 marks: Optional[dict[str, list[dict[str, Any]]]] = None,
                 extras: Optional[dict[str, dict[str, Any]]] = None, parent: Optional[QWidget] = None) -> None:
        QWidget.__init__(self, parent)
        self.cfg = cfg
        fresh: set[str] = set()

        def source(f: Path) -> Roll:
            r = get_source(f)
            if getattr(r, "_job_fresh", False):
                fresh.add(str(f.resolve()))
            return r
        self.roll: JobRoll = JobRoll(folder, source)
        if marks or extras:  # unsynced work from the last session, only for rolls no open tab already holds
            self.roll.apply_marks(marks or {}, extras, only=fresh)
        self.canvas = ContactSheetCanvas(self.roll)
        self.canvas._film_lookup = cfg.film_meta  # type: ignore[method-assign,assignment]
        self.canvas.full_columns = columns
        self.canvas.view = view if view in PAPER_INCHES else "full"
        self.canvas.print_header = bool(cfg.setting("print_header"))
        self.canvas.tool = tool
        self.canvas.loupe_enabled = loupe

        head = QHBoxLayout()
        head.setContentsMargins(10, 6, 10, 6)
        self.title_label = QLabel()
        self.title_label.setObjectName("amber")
        head.addWidget(self.title_label)
        head.addSpacing(14)
        self.rolls_label = QLabel()
        self.rolls_label.setStyleSheet("color:#aaa;")
        head.addWidget(self.rolls_label)
        head.addStretch(1)
        refresh = QPushButton("↻ Refresh")
        refresh.setToolTip("Add frames you have starred on the rolls since the job opened.\n"
                           "Frames already on the job sheet stay, so nothing vanishes while you cull.")
        refresh.clicked.connect(self.refresh_frames)
        head.addWidget(refresh)
        self.album_button = QPushButton("⇢ Send to RapidRAW")
        self.album_button.setToolTip("Update this job's album in RapidRAW (group \"ProofMark\") with the photos on the\n"
                                     "sheet now, so you can edit them one after another. Nothing is copied.\n"
                                     "Also happens on Next Round, a round star, and Ctrl+R.")
        self.album_button.clicked.connect(lambda _c=False: self.send_to_rapidraw())
        head.addWidget(self.album_button)
        self.notes_button = QPushButton("✎ Job Info")
        self.notes_button.setToolTip("Job name, client, shoot date, notes and which frames to show")
        self.notes_button.clicked.connect(self.edit_note)
        head.addWidget(self.notes_button)
        head.addSpacing(10)
        self.info = QLabel("")
        head.addWidget(self.info)
        bar = QWidget()
        bar.setStyleSheet("background:#141414;")
        bar.setLayout(head)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(bar)
        lay.addWidget(self.canvas, 1)
        self._show_title()

        self._sync_dirty: set[int] = set()
        self._sync_timer = QTimer(self)
        self._sync_timer.setSingleShot(True)
        self._sync_timer.setInterval(1200)
        self._sync_timer.timeout.connect(self.flush_sync)
        self.canvas.marksChanged.connect(self._on_marks_changed)
        self.canvas.orderChanged.connect(self.dirty.emit)
        self.extra_loaders: list[ImageLoaderThread] = []
        self.loader = ImageLoaderThread([f.path for f in self.roll.frames], self)
        self.loader.frameReady.connect(self.canvas.on_frame_ready)
        self.loader.frameFailed.connect(self._on_frame_failed)
        self.loader.progress.connect(self._on_progress)
        self.loader.start()
        self._update_info(0, len(self.roll.frames))
        self.canvas.show_edits = bool(cfg.setting("show_edits"))
        self.refresh_edits()
        self.roll.save_info()  # remembers the first order the job sheet showed

    def _show_title(self) -> None:
        j = self.roll
        self.title_label.setText(f"JOB  {j.display_title}" + (f"  ·  {j.client}" if j.client else ""))
        tags = " · ".join(roll_tag(r.folder) for r in j.sources.values())
        self.rolls_label.setText(f"{len(j.sources)} roll(s): {tags}")  # short: films and folders are in the tip
        self.rolls_label.setToolTip("\n".join(f"{roll_tag(r.folder)}  {r.film}  ·  {r.folder}" for r in j.sources.values()))

    def _update_info(self, done: int, total: int) -> None:
        super()._update_info(done, total)
        if self.roll.missing:
            self.info.setText(self.info.text() + f"  ·  {len(self.roll.missing)} roll(s) not found")
            self.info.setToolTip("Not found (drive unplugged or folder moved?):\n" + "\n".join(self.roll.missing))

    def _load(self, new: list[int]) -> None:
        if not new:
            return
        loader = ImageLoaderThread([self.roll.frames[i].path for i in new], self, first=new[0])
        loader.frameReady.connect(self.canvas.on_frame_ready)
        loader.frameFailed.connect(self._on_frame_failed)
        loader.progress.connect(self._on_progress)
        self.extra_loaders.append(loader)
        loader.start()
        self.canvas._update_scrollbar()
        self.canvas.viewport().update()

    def refresh_frames(self) -> int:
        new = self.roll.gather()
        self.roll.save_info()
        self._load(new)
        self.refresh_edits()
        self._show_title()
        self._update_info(len(self.roll.frames), len(self.roll.frames))
        self.canvas.status.emit(f"{len(new)} new frame(s) added to the job" if new else "No new frames on the rolls")
        self.dirty.emit()
        return len(new)

    def send_to_rapidraw(self) -> int:
        """The job's RapidRAW album gets the photos on the sheet now (the round, or the Show filter)."""
        self.canvas._refresh_order()
        images = [self.roll.frames[i].path for i in self.canvas.order]
        problem = sync_rapidraw_album(self.roll.folder, self.roll.display_title, images)
        if problem:
            self.canvas.status.emit(f"RapidRAW album not updated: {problem}")
            return -1
        where = f"RapidRAW album ProofMark ▸ {self.roll.display_title}: {len(images)} photo(s)"
        self.canvas.status.emit(where + ("  — reopen RapidRAW (or click another album and back) to see the change"
                                         if rapidraw_running() else ""))
        return len(images)

    def refresh_equipment(self) -> None:
        for src in self.roll.sources.values():  # follow renames made in the manager
            for kind, old, new in self.cfg.renames:
                if getattr(src, kind, None) == old:
                    setattr(src, kind, new)
        self._show_title()
        self.canvas.viewport().update()

    def to_session(self) -> dict[str, Any]:
        return {"job": str(self.roll.folder), "marks": self.roll.marks_table(), "extras": self.roll.extras_table()}

    def _mark_info_button(self) -> None:
        pass

    def edit_note(self) -> None:
        old_rule = self.roll.rule
        dlg = JobInfoDialog(self.roll, self)
        if dlg.exec() != QDialog.Accepted:
            return
        self.roll.save_info()
        self._show_title()
        win = self.window()
        if hasattr(win, "_show_roll_state"):
            win._show_roll_state()
        if hasattr(win, "tabs"):
            win.tabs.setTabText(win.tabs.indexOf(self), "Job: " + self.roll.display_title)
        if self.roll.rule != old_rule:
            self.refresh_frames()
        self.canvas.viewport().update()
        self.dirty.emit()

    edit_info = edit_note

    def add_photos(self, paths: list[Path]) -> int:
        new = self.roll.add_files(paths)
        self.roll.save_info()
        self._load(new)
        self._show_title()
        self.dirty.emit()
        return len(new)


KEYS_TEXT = (
    "TOOLS\n"
    "P or *  Star           X  Boxed reject      + / -  Exposure push / pull\n"
    "#  Crop box            R  Squircle ring     L  Line      A  Arrow\n"
    "E  Adjust (select / move / resize marks)\n"
    "MODES  V or Esc  Loupe mode (look only, tools off)     Any tool key or ✎ Mark  Mark mode\n"
    "In Mark mode, Space or right-click enlarges the frame so you can mark it up close\n\n"
    "PLACING MARKS\n"
    "Click places at the brush size.  Click-drag draws every mark from the corner you press\n"
    "towards the cursor, like a box.  The mark you just drew stays selected: drag it to move it,\n"
    "drag its handles to resize.  Marks may run a little onto the film around the photo.\n"
    "Adjust tool: click any mark, drag to move, drag handles to resize.\n"
    "Arrow keys nudge a selected mark (Shift = bigger steps), Esc deselects.\n\n"
    "BRUSH\n[ / ]  Smaller / larger     Alt+1-4  Toxic green / Silver / Yellow / Red\n"
    "Pen menu: wax pencil, china marker, felt marker or standard line\n\n"
    "CULLING  (acts on the frame under the mouse, or the highlighted one after arrow keys)\n"
    "Arrow keys / Home / End  Move between frames     1-5  Rate     0  Clear rating\n"
    "Shift+X  Reject / un-reject     N  Frame note     Ctrl+] / Ctrl+[  Rotate     Space  Enlarge\n"
    "Star colours rate too: green 5, red 5, yellow 4, silver 3 (Settings ▸ Files & Sync)\n"
    "STAR ROUNDS  (toolbar 1★…5★)  Review the N-star photos; K keeps one (one star more, K again undoes);\n"
    "kept photos dim with a green ▲, an amber dot = not looked at yet; Next Round lights up when all are seen\n"
    "Ctrl+R  Edit the photo in RapidRAW (stars you change there come back when you return)\n"
    "6 / 7 / 8 / 9  Colour label red / yellow / green / blue (again removes it; purple in Frame ▸ Colour Label)\n\n"
    "FRAME ORDER\n"
    "Ctrl+drag a frame  Move it     Alt+arrows  Move the frame     Ctrl+Shift+H  Hide / show on the sheet\n"
    "Frame menu: reverse, sort by name, add photos (or drop files on the window)     Ctrl+I  Roll Info\n\n"
    "EXPOSURE (in the 60% / 95% loupe)\n"
    "H  Histogram     J  Clipping warnings     F  Focus highlighting\n"
    "Ctrl+Shift+N  Show scanned negatives as positives (on screen and on sheets; files never change)\n\n"
    "VIEWING  (the same in Loupe and Mark mode)\n"
    "Hover  60% view beside the frame     Click  60% / 95%     Esc  Back\n"
    "Mark mode: double-click a photo  Remove its newest mark (again for the one before)\n"
    "Wheel  Scroll the sheet     Ctrl+Wheel  Grow the view to 95%, then magnify the photo to 200%\n"
    "In the 95% view the wheel zooms (stops at 75 / 95 / 150 / 200%)     Ctrl+0  Back to 95%\n"
    "Drag (Loupe) / right-drag  Move a magnified photo\n"
    "View  Full screen, or the sheet as it prints on 4×6, 5×7 or 8×10     Show  filter frames\n"
    "C  2-up compare (hover for [B]); C or Esc exits\n\n"
    "UNDO\nCtrl+Z / ↶ Undo     Ctrl+Shift+Z / ↷ Redo\n"
    "Delete  Remove the selected mark, or the newest mark on the photo under the cursor\n\n"
    "JOBS  (one shoot over several rolls)\n"
    "Ctrl+J  New Job: tick the rolls; their starred frames share one sheet (photos stay where they are)\n"
    "Film strip shows roll·frame (063·14A) and each roll's own film; Compare (C) works across rolls\n"
    "Frame ▸ Group Similar Shots  look-alikes side by side     Ctrl+Shift+R  Refresh Job (newly starred frames)\n\n"
    "FILE\nCtrl+O Import   Ctrl+P Print   Ctrl+Shift+E PDF   Ctrl+Alt+E Image   Ctrl+Shift+S Export selects\n"
    "Ctrl+S Sync Data   Import: pick several roll folders with Ctrl / Shift, or drop folders on the window\n"
    "Ctrl+, Settings   F11 Full screen")


class MainWindow(QMainWindow):
    def __init__(self, cfg: Optional[ConfigStore] = None) -> None:
        super().__init__()
        self.setWindowTitle("")  # Qt adds " — ProofMark"; the open roll's name goes in front
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QRect(0, 0, 1280, 800)
        self.setMinimumSize(720, 480)
        self.resize(int(avail.width() * 0.92), int(avail.height() * 0.92))
        self.cfg = cfg or ConfigStore()
        self.tool = T_INSPECT
        self._tb_area = Qt.TopToolBarArea
        self._upd_worker: Optional[QThread] = None
        self._upd_install: Optional[QThread] = None
        self._session_dirty = False
        self._session_ready = False
        self.last_run_crashed = False  # set by main(); makes the restore question default to No

        self.sync_worker = RapidSyncWorker(self)
        self.sync_worker.status.connect(self._sync_reported)
        self.sync_worker.start()

        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.welcome = WelcomePage(self)
        self.central = QStackedWidget()
        self.central.addWidget(self.welcome)
        self.central.addWidget(self.tabs)
        self.setCentralWidget(self.central)
        self.statusBar().showMessage("Click Import (Ctrl+O) to open one or more rolls, or drop folders on the window")
        self.brush_size = 1.0
        self.brush_color = DEFAULT_BRUSH_COLOR
        self.brush_style = DEFAULT_PEN
        self.view = "full"
        self._windows: dict[str, QDialog] = {}  # open non-blocking dialogs by kind
        self.setAcceptDrops(True)
        self._build_actions()

        self.autosave = QTimer(self)
        self.autosave.setInterval(4000)
        self.autosave.timeout.connect(self._autosave_tick)
        self.autosave.start()
        self.statusBar().addPermanentWidget(QLabel(f"v{version_string()}  "))
        self._refresh_central()  # the welcome page until a roll is open
        if not self.cfg.data.get("sideways_default_on"):  # 1.3.1: lay vertical frames sideways by default
            self.cfg.set_setting("sideways_verticals", True)
            self.cfg.data["sideways_default_on"] = True
            self.cfg.save()
        self.start_color: Optional[str] = None  # the "Pencil starts in" setting last applied
        self.tray: Optional[QSystemTrayIcon] = None
        if QSystemTrayIcon.isSystemTrayAvailable():  # GNOME needs the AppIndicator extension for this
            self.tray = QSystemTrayIcon(QIcon(build_icon_pixmap(64)), self)
            self.tray.setToolTip(APP_NAME)
            menu = QMenu(self)
            menu.addAction("Show ProofMark").triggered.connect(self._show_from_tray)
            menu.addAction("⟳ Sync Data").triggered.connect(self.sync_all)
            menu.addSeparator()
            menu.addAction("Quit ProofMark").triggered.connect(self.quit_app)
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(
                lambda reason: self._show_from_tray() if reason == QSystemTrayIcon.Trigger else None)
        self.apply_settings()

    # ── UI construction ────────────────────────────────────────────────────
    def _build_actions(self) -> None:
        mb = self.menuBar()
        m_file = mb.addMenu("&File")
        self._act(m_file, "Import Rolls…", self.import_roll, "Ctrl+O")
        self.reopen_action = self._act(m_file, "Reopen Last Session", self.restore_session)
        self.reopen_action.setEnabled(False)
        self._act(m_file, "New Job…  (several rolls on one sheet)", self.new_job, "Ctrl+J")
        self._act(m_file, "Open Job…", self.open_job_dialog)
        self.recent_menu = m_file.addMenu("Open Recent")
        self.recent_menu.aboutToShow.connect(self._fill_recent_menu)
        self._act(m_file, "Close Roll", lambda: self.close_tab(self.tabs.currentIndex()), "Ctrl+W")
        m_file.addSeparator()
        self._act(m_file, "Print Contact Sheet…", self.print_sheet, "Ctrl+P")
        self.ink_action = m_file.addAction("Save Ink When Printing (white background)")
        self.ink_action.setCheckable(True)
        self.ink_action.setToolTip("Print and export on white instead of the black film base")
        self.ink_action.toggled.connect(self._set_ink_saver)
        self._act(m_file, "Export Contact Sheet as PDF…", self.export_pdf, "Ctrl+Shift+E")
        self._act(m_file, "Export Contact Sheet as Image…", self.export_image, "Ctrl+Alt+E")
        self._act(m_file, "Open Export Folder", self.open_export_folder)
        self._act(m_file, "Export Selects…", self.export_selects, "Ctrl+Shift+S")
        m_file.addSeparator()
        self._act(m_file, "Sync Data", self.sync_all, "Ctrl+S")
        self._act(m_file, "Save Session", self.save_session)
        m_file.addSeparator()
        self._act(m_file, "Settings…", self.open_settings, "Ctrl+,")
        m_file.addSeparator()
        self._act(m_file, "Quit", self.quit_app, "Ctrl+Q")
        m_edit = mb.addMenu("&Edit")
        self._act(m_edit, "Undo", lambda: self._canvas_call("undo"), "Ctrl+Z")
        self._act(m_edit, "Redo", lambda: self._canvas_call("redo"), "Ctrl+Shift+Z")
        m_frame = mb.addMenu("F&rame")
        for n in range(1, 6):
            m_frame.addAction(f"Rate {'★' * n}\t{n}").triggered.connect(lambda _c=False, v=n: self._canvas_call("set_rating", v))
        m_frame.addAction("Clear Rating\t0").triggered.connect(lambda _c=False: self._canvas_call("set_rating", None))
        m_frame.addAction("Reject / Un-reject\tShift+X").triggered.connect(lambda _c=False: self._canvas_call("toggle_reject"))
        m_label = m_frame.addMenu("Colour Label")
        for key, (name, colour) in zip(("6", "7", "8", "9", ""), LABEL_COLORS.items()):
            pm_ = QPixmap(14, 14)
            pm_.fill(QColor(colour))
            act = m_label.addAction(QIcon(pm_), name.capitalize() + (f"\t{key}" if key else ""))
            act.triggered.connect(lambda _c=False, n=name: self._canvas_call("set_label", n))
        m_frame.addSeparator()
        m_frame.addAction("Edit Frame Note…\tN").triggered.connect(lambda _c=False: self._canvas_call("edit_note"))
        self._act(m_frame, "Roll Info…", self.edit_roll_note, "Ctrl+I")
        m_frame.addSeparator()
        m_frame.addAction("Move Frame Earlier\tAlt+←").triggered.connect(lambda _c=False: self._canvas_call("move_frame", -1))
        m_frame.addAction("Move Frame Later\tAlt+→").triggered.connect(lambda _c=False: self._canvas_call("move_frame", 1))
        m_frame.addAction("(or Ctrl+drag a frame to a new place)").setEnabled(False)
        m_frame.addAction("Reverse Frame Order").triggered.connect(lambda _c=False: self._canvas_call("reverse_order"))
        m_frame.addAction("Sort Frames by File Name").triggered.connect(lambda _c=False: self._canvas_call("sort_by_name"))
        m_frame.addAction("Group Similar Shots / Undo Grouping").triggered.connect(lambda _c=False: self._canvas_call("toggle_group"))
        m_frame.addSeparator()
        m_frame.addAction("Keep for Next Round (one star more)\tK").triggered.connect(lambda _c=False: self._canvas_call("keep_frame"))
        self._act(m_frame, "Next Round", self.next_round)
        self._act(m_frame, "Edit in RapidRAW", self.edit_in_rapidraw, "Ctrl+R")
        self._act(m_frame, "Refresh Job (add newly starred frames)", self.refresh_job, "Ctrl+Shift+R")
        self._act(m_frame, "Hide / Show Frame on the Sheet", lambda: self._canvas_call("toggle_hidden"), "Ctrl+Shift+H")
        self._act(m_frame, "Add Photos to This Roll…", self.add_photos, "Ctrl+Shift+O")
        m_frame.addSeparator()
        self._act(m_frame, "Rotate Clockwise", lambda: self._canvas_call("rotate_frame", 1), "Ctrl+]")
        self._act(m_frame, "Rotate Counter-clockwise", lambda: self._canvas_call("rotate_frame", -1), "Ctrl+[")
        m_frame.addSeparator()
        m_frame.addAction("Next / Previous Frame\tArrow keys").setEnabled(False)
        m_view = mb.addMenu("&View")
        self._act(m_view, "Full Screen (F11) / Exit Full Screen", self.toggle_fullscreen, "F11")
        m_view.addSeparator()
        self.expo_actions: dict[str, QAction] = {}
        for key, label, hint in (("histogram", "Histogram in the Loupe", "H"),
                                 ("clipping", "Clipping Warnings (red highlights, blue shadows)", "J"),
                                 ("peaking", "Focus Highlighting", "F")):
            act = m_view.addAction(f"{label}\t{hint}")
            act.setCheckable(True)
            act.setChecked(bool(self.cfg.setting(key)))
            act.toggled.connect(lambda on, k=key: self.set_exposure_tool(k, on))
            self.expo_actions[key] = act
        m_view.addSeparator()
        self.edits_action = m_view.addAction("Show My RapidRAW Edits")
        self.edits_action.setCheckable(True)
        self.edits_action.setChecked(bool(self.cfg.setting("show_edits")))
        self.edits_action.setToolTip("Show your RapidRAW edit instead of the plain scan, where one is found:\n"
                                     "RapidRAW's own preview (EDIT), else an exported copy (EXPORT)")
        self.edits_action.toggled.connect(self._set_show_edits)
        m_view.addAction("Exported Edits Folder…").triggered.connect(lambda _c=False: self._choose_edits_folder())
        if _blake3 is None:
            m_view.addAction("(RapidRAW previews need: pip install --user blake3)").setEnabled(False)
        self.positive_action = m_view.addAction("Show Negatives as Positives")
        self.positive_action.setShortcut("Ctrl+Shift+N")
        self.positive_action.setCheckable(True)
        self.positive_action.setToolTip("For scanned negatives: shows this roll as positives on screen and on\n"
                                        "printed or exported sheets. Your files are never changed.")
        self.positive_action.toggled.connect(self._set_positive)
        m_eq = mb.addMenu("&Equipment")
        self._act(m_eq, "Equipment Inventory…", self.open_equipment, "Ctrl+E")
        self._act(m_eq, "User Profile && Defaults…", self.open_profile, "Ctrl+Shift+P")
        m_help = mb.addMenu("&Help")
        self._act(m_help, "About ProofMark", lambda: self.show_about(0))
        self._act(m_help, "About the Developer", lambda: self.show_about(1))
        self._act(m_help, "Version History", lambda: self.show_about(2))
        self._act(m_help, "Check for Updates…", lambda: self.check_for_updates(False))
        m_help.addSeparator()
        self._act(m_help, "Keyboard Reference", self.show_keys)

        tb = self.addToolBar("Tools")
        self.tool_bar = tb
        tb.setMovable(False)
        tb.setIconSize(QSize(20, 20))
        # Two modes: Loupe (look, nothing gets marked) and Mark (the marking tools below).
        modes = QActionGroup(self)
        modes.setExclusive(True)
        group = QActionGroup(self)
        group.setExclusive(True)
        self.tool_actions: dict[str, QAction] = {}
        for tool, label, key, tip in TOOL_LIST:
            act = QAction(label.split(" ", 1)[-1], self)  # plain name; the icon carries the picture
            ic = tool_icon(TOOL_ICONS.get(tool, ""))
            if ic is not None:
                act.setIcon(ic)
            act.setCheckable(True)
            act.setToolTip(tip if tool == T_INSPECT else tip + "\n(switches to Mark mode)")
            act.triggered.connect(lambda _c=False, t=tool: self.set_tool(t))
            (modes if tool == T_INSPECT else group).addAction(act)
            tb.addAction(act)
            self.tool_actions[tool] = act
            if tool == T_INSPECT:
                self.mark_mode_action = QAction("Mark", self)
                _ic = tool_icon("adw:document-edit")
                if _ic is not None:
                    self.mark_mode_action.setIcon(_ic)
                self.mark_mode_action.setCheckable(True)
                self.mark_mode_action.setToolTip("Mark mode: grease-pencil tools on. Hover still magnifies;\n"
                                                 "Space or right-click enlarges a frame to mark it up close\n"
                                                 "(any tool key, e.g. P or X, also switches here)")
                self.mark_mode_action.triggered.connect(lambda _c=False: self.set_tool(self.mark_tool))
                modes.addAction(self.mark_mode_action)
                tb.addAction(self.mark_mode_action)
                tb.addSeparator()
        self.mark_tool = T_STAR
        self._update_mode_ui()
        tb.addSeparator()
        self.compare_action = QAction("Compare", self)
        _ic = tool_icon("adw:view-dual")
        if _ic is not None:
            self.compare_action.setIcon(_ic)
        self.compare_action.setCheckable(True)
        self.compare_action.setToolTip("2-up compare  (C)  — hover to change [B]; C / Esc exits")
        self.compare_action.triggered.connect(self._compare_clicked)
        tb.addAction(self.compare_action)
        self.group_action = QAction("Group Similar", self)
        _ic = tool_icon("tool:group")
        if _ic is not None:
            self.group_action.setIcon(_ic)
        self.group_action.setCheckable(True)
        self.group_action.setToolTip("Group Similar: look-alike shots side by side (same pose, any roll).\n"
                                     "Press again to put the sheet back in its old order. Stars are never changed.")
        self.group_action.triggered.connect(lambda _c=False: self._canvas_call("toggle_group"))
        tb.addAction(self.group_action)
        for text, steps, tip in (("Rotate left", -1, "Rotate the frame counter-clockwise  (Ctrl+[)"),
                                 ("Rotate right", 1, "Rotate the frame clockwise  (Ctrl+])")):
            act = QAction(text, self)
            ic = tool_icon("tool:rotate-left" if steps < 0 else "tool:rotate-right")
            if ic is not None:
                act.setIcon(ic)
            act.setToolTip(tip + "\nActs on the enlarged frame, or the last one you clicked. Display only.")
            act.triggered.connect(lambda _c=False, n=steps: self._canvas_call("rotate_frame", n))
            tb.addAction(act)
        self.rapidraw_action = QAction("Edit in RapidRAW", self)
        _ic = tool_icon("tool:develop")
        if _ic is not None:
            self.rapidraw_action.setIcon(_ic)
        self.rapidraw_action.setToolTip("Edit in RapidRAW  (Ctrl+R): the frame under the mouse, or the last one clicked.\n"
                                        "Stars you change in RapidRAW come back here when you return.")
        self.rapidraw_action.triggered.connect(lambda _c=False: self.edit_in_rapidraw())
        tb.addAction(self.rapidraw_action)
        self.print_action = QAction("Print Sheet", self)
        _ic = tool_icon("adw:printer")
        if _ic is not None:
            self.print_action.setIcon(_ic)

        self.print_action.setToolTip("Print the contact sheet as shown: View size and Show filter  (Ctrl+P)\n"
                                     "Settings ▸ Printing: clean sheet or with your marks, ratings and notes")
        self.print_action.triggered.connect(lambda _c=False: self.print_sheet())
        tb.addAction(self.print_action)
        tb.addSeparator()
        self.icon_labels: list[IconLabel] = []
        self.view_combo = MenuCombo("adw:document-print-preview", "View")
        for key, label in VIEW_MODES:
            self.view_combo.addItem(label, key)
        self.view_combo.setToolTip("Full screen fills the window (columns are set in Settings).\n"
                                   "Print sizes show the contact sheet exactly as it prints on that paper.")
        self.view_combo.currentIndexChanged.connect(lambda _i: self.set_view(self.view_combo.currentData()))
        tb.addWidget(self.view_combo)
        self.filter_combo = MenuCombo("tool:filter", "Show")
        for key, label in FILTERS:
            self.filter_combo.addItem(label, key)
        self.filter_combo.setToolTip("Show only some frames (printing follows this too)")
        self.filter_combo.currentIndexChanged.connect(lambda _i: self.set_filter(self.filter_combo.currentData()))
        tb.addWidget(self.filter_combo)

        # Second toolbar row: brush size slider + wax colours
        self.addToolBarBreak()
        bb = self.addToolBar("Brush")
        self.brush_bar = bb
        bb.setMovable(False)
        bb.setIconSize(QSize(20, 20))
        self.icon_labels.append(IconLabel("Brush size", "tool:brush", "Brush size"))
        bb.addWidget(self.icon_labels[-1])
        self.size_slider = JumpSlider(Qt.Horizontal)
        self.size_slider.setRange(25, int(BRUSH_MAX * 100))
        self.size_slider.detents = BRUSH_DETENTS
        self.size_slider.setValue(100)
        self.size_slider.setFixedWidth(120)
        self.size_slider.setToolTip("Mark / brush size  ( [ smaller   ] larger )")
        self.size_slider.valueChanged.connect(lambda v: self._apply_brush(size=v / 100.0))
        bb.addWidget(self.size_slider)
        self.size_label = QLabel("100%")
        self.size_label.setMinimumWidth(48)
        bb.addWidget(self.size_label)
        bb.addSeparator()
        self.icon_labels.append(IconLabel("Wax colour", "adw:color-select", "Wax colour"))
        bb.addWidget(self.icon_labels[-1])
        cgroup = QActionGroup(self)
        cgroup.setExclusive(True)
        self.color_actions: dict[str, QAction] = {}
        for i, (cname, chex) in enumerate(BRUSH_COLORS, start=1):
            act = QAction(QIcon(self._swatch(chex)), cname, self)
            act.setCheckable(True)
            act.setToolTip(f"{cname}  (key {i})")
            act.triggered.connect(lambda _c=False, h=chex: self._apply_brush(color=h))
            cgroup.addAction(act)
            bb.addAction(act)
            self.color_actions[chex] = act
        self.color_actions[self.brush_color].setChecked(True)
        bb.addSeparator()
        self.icon_labels.append(IconLabel("Pen", "adw:document-edit", "Pen: how new marks look"))
        bb.addWidget(self.icon_labels[-1])
        self.pen_combo = QComboBox()
        for key, label in PEN_STYLES:
            self.pen_combo.addItem(label, key)
        self.pen_combo.setToolTip("How new marks look: wax pencil, china marker, felt marker or a clean line")
        self.pen_combo.currentIndexChanged.connect(lambda _i: self._apply_brush(style=self.pen_combo.currentData()))
        bb.addWidget(self.pen_combo)
        bb.addSeparator()
        for text, name, tip in (("Undo", "undo", "Undo  (Ctrl+Z)"), ("Redo", "redo", "Redo  (Ctrl+Shift+Z)")):
            act = QAction(text, self)
            ic = tool_icon(f"adw:edit-{name}")
            if ic is not None:
                act.setIcon(ic)
            act.setToolTip(tip)
            act.triggered.connect(lambda _c=False, n=name: self._canvas_call(n))
            bb.addAction(act)
        bb.addSeparator()
        self.round_caption = QLabel("")
        self.round_caption.setToolTip("Star rounds: review the N-star photos, press K on the keepers\n"
                                      "(they go up one star), then Next Round. Click the lit star again to stop.")

        self.round_actions: dict[int, QAction] = {}
        rgroup = QActionGroup(self)
        rgroup.setExclusionPolicy(QActionGroup.ExclusionPolicy.ExclusiveOptional)
        for n in range(1, 6):
            act = QAction(f"{n}★", self)
            act.setCheckable(True)
            act.setToolTip(f"Round {n}: review the {n} ★ photos (and better); K keeps one for round {min(5, n + 1)}"
                           if n < 5 else "Round 5: the final photos for the client")
            act.triggered.connect(lambda _c=False, lv=n: self.set_round(lv))
            rgroup.addAction(act)
            bb.addAction(act)
            self.round_actions[n] = act
        self.next_round_action = QAction("Next Round ▶", self)
        _ic = tool_icon("tool:next-round")
        if _ic is not None:
            self.next_round_action.setIcon(_ic)
        self.next_round_action.setEnabled(False)
        self.next_round_action.triggered.connect(lambda _c=False: self.next_round())
        bb.addAction(self.next_round_action)
        self.next_round_button = bb.widgetForAction(self.next_round_action)
        if isinstance(self.next_round_button, QToolButton):
            self.next_round_button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.round_label = QLabel("")
        self.round_label.setStyleSheet("color:#ccc; padding: 0 8px;")
        # The round counter and sync controls live in the status bar, so both toolbars fit a small screen.
        sb = self.statusBar()
        sb.addPermanentWidget(self.round_label)
        self._last_sync = ""
        self.sync_label = QLabel("Nothing to sync")
        self.sync_label.setStyleSheet("color:#999; padding: 0 8px;")
        sb.addPermanentWidget(self.sync_label)
        self.sync_mode_combo = QComboBox()
        for key, label in SYNC_MODES:
            self.sync_mode_combo.addItem(label, key)
        self.sync_mode_combo.setToolTip("Auto-sync: while you mark (delay in Settings)\n"
                                         "Sync on close: when a roll or ProofMark closes\n"
                                         "Manual only: when you press Sync Data")
        self.sync_mode_combo.currentIndexChanged.connect(lambda _i: self.set_sync_mode(self.sync_mode_combo.currentData()))
        sb.addPermanentWidget(self.sync_mode_combo)
        self.sync_button = QPushButton("Sync Data")
        _sync_ic = tool_icon("adw:view-refresh")
        if _sync_ic is not None:
            self.sync_button.setIcon(_sync_ic.pixmap(QSize(18, 18), QIcon.Normal, QIcon.On))  # black on orange
        self.sync_button.setObjectName("syncButton")
        self.sync_button.setToolTip("Sync marks, ratings, tags and metadata to the sidecars RapidRAW and other\n"
                                    "workflow apps read, for every frame in every open roll  (Ctrl+S)")
        self.sync_button.clicked.connect(self.sync_all)
        sb.addPermanentWidget(self.sync_button)

        # Compact-menu mode: every menu collapses into one ☰ button at the start of the toolbar
        self.burger = QMenu(self)
        for act in mb.actions():
            self.burger.addAction(act)
        btn = QToolButton()
        btn.setText("☰  Menu")
        btn.setPopupMode(QToolButton.InstantPopup)
        btn.setMenu(self.burger)
        self.menu_button_action = tb.insertWidget(self.tool_actions[T_INSPECT], btn)
        imp = QToolButton()
        imp.setObjectName("importButton")
        imp.setText("Import")
        _ic = tool_icon("adw:folder-open")
        if _ic is not None:
            imp.setIcon(_ic)
        imp.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        imp.setToolTip("Import rolls: pick one or more roll folders (Ctrl / Shift for several)  (Ctrl+O)\n"
                       "You can also drop folders onto the window")
        imp.clicked.connect(self.import_roll)
        tb.insertWidget(self.tool_actions[T_INSPECT], imp)
        tb.insertSeparator(self.tool_actions[T_INSPECT])
        self.menu_button_action.setVisible(False)

    @staticmethod
    def _swatch(hex_color: str, size: int = 18) -> QPixmap:
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor("#FFFFFF"), 1.2))
        p.setBrush(QColor(hex_color))
        p.drawRoundedRect(QRectF(1.5, 1.5, size - 3, size - 3), 4, 4)
        p.end()
        return pm

    def _apply_brush(self, size: Optional[float] = None, color: Optional[str] = None,
                     style: Optional[str] = None) -> None:
        if size is not None:
            self.brush_size = max(0.25, min(BRUSH_MAX, size))
        if color is not None and color in self.color_actions:
            self.brush_color = color
        if style is not None and style in PEN_NAMES:
            self.brush_style = style
        self.pen_combo.blockSignals(True)
        self.pen_combo.setCurrentIndex(max(0, self.pen_combo.findData(self.brush_style)))
        self.pen_combo.blockSignals(False)
        self.size_slider.blockSignals(True)
        self.size_slider.setValue(int(round(self.brush_size * 100)))
        self.size_slider.blockSignals(False)
        self.size_label.setText(f"{int(round(self.brush_size * 100))}%")
        self.color_actions[self.brush_color].setChecked(True)
        for page in self.pages():
            page.canvas.brush_size = self.brush_size
            page.canvas.brush_color = self.brush_color
            page.canvas.brush_style = self.brush_style
            page.canvas.viewport().update()
        self.mark_dirty()

    def _canvas_brush_changed(self, size: float, color: str) -> None:
        self._apply_brush(size=size, color=color)

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showMaximized()
            self.statusBar().showMessage("Left full screen.", 3000)
        else:
            self.showFullScreen()
            self.statusBar().showMessage("Full screen — press F11 or Esc to exit.", 5000)

    @staticmethod
    def _act(menu: QMenu, text: str, slot: Callable[[], None], shortcut: str = "") -> QAction:
        act = menu.addAction(text)
        if shortcut:
            act.setShortcut(shortcut)
            menu.window().addAction(act)  # keep shortcuts alive when the menu bar is hidden (compact mode)
        act.triggered.connect(lambda _c=False: slot())
        return act

    # ── helpers ────────────────────────────────────────────────────────────
    def pages(self) -> list[RollPage]:
        return [self.tabs.widget(i) for i in range(self.tabs.count())]  # type: ignore[misc]

    def current_page(self) -> Optional[RollPage]:
        w = self.tabs.currentWidget()
        return w if isinstance(w, RollPage) else None

    def _set_show_edits(self, on: bool) -> None:
        self.cfg.set_setting("show_edits", on)
        self.cfg.save()
        for page in self.pages():
            page.canvas.set_show_edits(on)
        self.statusBar().showMessage("Showing your RapidRAW edits where found" if on else "Showing the plain scans", 4000)

    def _choose_edits_folder(self) -> None:
        start = str(self.cfg.setting("edits_folder") or Path.home())
        folder = QFileDialog.getExistingDirectory(self, "Folder where you export edited photos from RapidRAW", start)
        if folder:
            self.cfg.set_setting("edits_folder", folder)
            self.cfg.save()
            for page in self.pages():
                page.refresh_edits()
            self.statusBar().showMessage(f"Exported edits are looked for in {folder}", 5000)

    def edit_in_rapidraw(self) -> None:
        """Open the frame under the mouse (or the selected one) in RapidRAW for edits."""
        page = self.current_page()
        if page is None:
            self.statusBar().showMessage("Import a roll first.", 4000)
            return
        idx = page.canvas._target_frame()
        if idx < 0:
            return
        page.flush_sync()  # RapidRAW should see the newest stars and labels
        if isinstance(page, JobPage):
            page.send_to_rapidraw()  # so the rest of the round is in its album, ready for the next edit
        exe = shutil.which("RapidRAW") or shutil.which("rapidraw")
        if exe is None:
            QMessageBox.information(self, "Edit in RapidRAW", "RapidRAW isn't installed (no RapidRAW command found).")
            return
        path = page.roll.frames[idx].path
        try:
            subprocess.Popen([exe, str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as exc:
            QMessageBox.warning(self, "Edit in RapidRAW", f"Couldn't start RapidRAW:\n{exc}")
            return
        self.statusBar().showMessage(f"Opening {path.name} in RapidRAW — stars you change there come back here", 8000)

    def changeEvent(self, e) -> None:  # noqa: N802
        super().changeEvent(e)
        if e.type() == QEvent.ActivationChange and self.isActiveWindow():
            page = self.current_page()
            if page is not None:  # back from RapidRAW: pick up the stars and edits you changed there
                page.pull_rapidraw()
                page.refresh_edits()

    # ── star rounds ────────────────────────────────────────────────────────
    def set_round(self, level: int) -> None:
        """Toolbar star: start that round; clicking the lit star again stops rounds."""
        page = self.current_page()
        if page is None:
            self.statusBar().showMessage("Import a roll first.", 4000)
            self._update_round_ui()
            return
        c = page.canvas
        if c.rounds_on and c.round == level:
            c.stop_rounds()  # the lit star again: every frame, e.g. to print the whole roll
            self.statusBar().showMessage("Rounds off: every frame is on the sheet. Click a star to go back to a round.", 6000)
        else:
            c.start_round(level)
        if isinstance(page, JobPage):
            page.send_to_rapidraw()
        page.canvas.setFocus()
        self.mark_dirty()

    def next_round(self) -> None:
        """
        Only when you click it. With no round running it starts the first one (the lowest star level on
        the sheet); in a round it moves on only once every photo of the round has been looked at.
        """
        page = self.current_page()
        if page is None:
            return
        c = page.canvas
        if not c.rounds_on:
            c.start_round(c.auto_level())
            c.setFocus()
            self._update_round_ui()
            return
        if c.round >= 5:
            self.statusBar().showMessage("Round 5 is the final round: these are the client's photos", 6000)
            return
        c.start_round(c.round + 1)  # your call: it moves on whenever you click, never by itself
        if isinstance(page, JobPage):
            page.send_to_rapidraw()
        c.setFocus()
        self._update_round_ui()

    def _update_round_ui(self) -> None:
        if not hasattr(self, "round_actions"):
            return
        page = self.current_page()
        c = page.canvas if page is not None else None
        on = c is not None and c.rounds_on
        level = c.round if on else -1
        for n, act in self.round_actions.items():
            act.setChecked(n == level)
        self.filter_combo.setEnabled(not on)
        self.filter_combo.setToolTip("Show only some frames (printing follows this too)" if not on else
                                     "The round decides what's on the sheet. Click the lit star to see every frame.")
        self.round_label.setStyleSheet("color:#ccc; padding: 0 8px;")
        if c is None:
            self.round_label.setText("")
            self.next_round_action.setEnabled(False)
            self.next_round_action.setToolTip("Open a roll or job first")
        elif not on:
            self.round_label.setText("Rounds off: every frame shown — click a star to go back")
            self.next_round_action.setEnabled(True)
            self.next_round_action.setToolTip(f"Back to {c.round_name(c.auto_level())}")
        else:
            st = c.round_stats()
            pct = f" ({100 * st['kept'] // st['photos']}%)" if st["photos"] else ""
            text = f"{st['photos']} photos · {st['kept']} {'starred' if level == 0 else 'kept'}{pct}"
            ready = c.round_complete and level < 5
            text += (f" · {st['to_review']} not looked at yet" if st["to_review"] else
                     " · all looked at — click Next Round ▶" if ready else " · all looked at")
            self.round_label.setText(f"{c.round_name()}: " + text)
            if ready:
                self.round_label.setStyleSheet(f"color:#000; background:{C_AMBER.name()}; padding: 0 8px; font-weight:bold;")
            self.next_round_action.setEnabled(level < 5)
            self.next_round_action.setToolTip(
                "Round 5 is the final round" if level >= 5 else
                f"Next Round: review the {level + 1} ★ photos (moves on when you click, never by itself)")
        btn = getattr(self, "next_round_button", None)
        if btn is not None:
            ready_now = bool(c is not None and c.rounds_on and c.round_complete and c.round < 5)
            btn.setStyleSheet(f"QToolButton {{ background:{C_AMBER.name()}; color:#000; font-weight:bold; }}"
                              if ready_now else "")
        if hasattr(self, "group_action"):
            self.group_action.setChecked(bool(c is not None and c.grouped))

    def _wire_page(self, page: RollPage) -> None:
        page.canvas.roundChanged.connect(self._update_round_ui)
        page.canvas.roundChanged.connect(page.refresh_count)
        page.canvas.orderChanged.connect(page.refresh_count)
        page.canvas.marksChanged.connect(lambda _i: self._update_round_ui())
        page.canvas.orderChanged.connect(self._update_round_ui)
        page.canvas.toolChanged.connect(self._canvas_tool_changed)
        page.canvas.brushChanged.connect(self._canvas_brush_changed)
        page.equipmentChanged.connect(self._refresh_all_equipment)
        page.openEquipment.connect(self.open_equipment)
        page.canvas.compareChanged.connect(self._canvas_compare_changed)
        page.canvas.status.connect(lambda m: self.statusBar().showMessage(m, 5000))
        page.canvas.exposureToggle.connect(lambda k: self.expo_actions[k].toggle())
        self._apply_exposure(page.canvas)
        page.syncJobs.connect(self._forward_jobs)
        page.dirty.connect(self.mark_dirty)
        page.dirty.connect(self._update_sync_label)

    def _forward_jobs(self, jobs: list) -> None:
        for j in jobs:
            self.sync_worker.submit(j)

    def mark_dirty(self) -> None:
        self._session_dirty = True

    # ── tool / view state ──────────────────────────────────────────────────
    def set_tool(self, tool: str) -> None:
        if tool not in self.tool_actions:
            tool = T_INSPECT
        self.tool = tool
        if tool != T_INSPECT:
            self.mark_tool = tool
        self._update_mode_ui()
        for page in self.pages():
            page.canvas.set_tool(tool)
            page.canvas.set_loupe_enabled(self._hover_loupe_on())

    def _canvas_tool_changed(self, tool: str) -> None:
        self.tool = tool
        if tool != T_INSPECT:
            self.mark_tool = tool
        self._update_mode_ui()
        for page in self.pages():
            if page.canvas.tool != tool:
                page.canvas.tool = tool
            page.canvas.set_loupe_enabled(self._hover_loupe_on())

    def _hover_loupe_on(self) -> bool:
        return bool(self.cfg.setting("hover_loupe"))  # both modes; Mark mode only adds the tools

    def _update_mode_ui(self) -> None:
        """Loupe mode greys the marking tools out; Mark mode turns them on."""
        loupe = self.tool == T_INSPECT
        self.tool_actions[T_INSPECT].setChecked(loupe)
        self.mark_mode_action.setChecked(not loupe)
        for t, act in self.tool_actions.items():
            if t != T_INSPECT:
                act.setEnabled(not loupe)
        self.tool_actions[self.mark_tool].setChecked(True)

    def _compare_clicked(self, checked: bool) -> None:
        page = self.current_page()
        if page:
            page.canvas.toggle_compare(checked)
            page.canvas.setFocus()
        else:
            self.compare_action.setChecked(False)

    def _canvas_compare_changed(self, on: bool) -> None:
        self.compare_action.blockSignals(True)
        self.compare_action.setChecked(on)
        self.compare_action.blockSignals(False)

    def _canvas_call(self, name: str, *args: Any) -> None:
        page = self.current_page()
        if page is None:
            self.statusBar().showMessage("Import a roll first.", 4000)
            return
        getattr(page.canvas, name)(*args)
        page.canvas.setFocus()

    def set_filter(self, key: str) -> None:
        for page in self.pages():
            page.canvas.set_filter(key)
            page.refresh_count()
        self.mark_dirty()

    def _set_ink_saver(self, on: bool) -> None:
        if bool(self.cfg.setting("print_ink_saver")) != on:
            self.cfg.set_setting("print_ink_saver", on)
            self.cfg.save()
            self.statusBar().showMessage("Printing on white (saves ink)" if on else
                                         "Printing with the black film base", 4000)

    def set_exposure_tool(self, key: str, on: bool) -> None:
        self.cfg.set_setting(key, on)
        self.cfg.save()
        for page in self.pages():
            self._apply_exposure(page.canvas)
        names = {"histogram": "Histogram", "clipping": "Clipping warnings", "peaking": "Focus highlighting"}
        self.statusBar().showMessage(f"{names[key]} {'on' if on else 'off'} (shows in the 60% / 95% loupe)", 4000)

    def _apply_exposure(self, canvas: "ContactSheetCanvas") -> None:
        canvas.show_hist = bool(self.cfg.setting("histogram"))
        canvas.show_clip = bool(self.cfg.setting("clipping"))
        canvas.show_peak = bool(self.cfg.setting("peaking"))
        canvas.viewport().update()

    def add_photos(self, paths: Optional[list[Path]] = None) -> None:
        page = self.current_page()
        if page is None:
            self.statusBar().showMessage("Import a roll first.", 4000)
            return
        if paths is None:
            files, _ = QFileDialog.getOpenFileNames(
                self, "Add Photos to This Roll", str(page.roll.folder),
                "Images (" + " ".join(f"*{e}" for e in sorted(ALL_EXTS)) + ")")
            paths = [Path(f) for f in files]
        n = page.add_photos(paths)
        self.statusBar().showMessage(f"Added {n} photo(s) to {page.roll.display_title}" if n else
                                     "Those photos are already in this roll.", 5000)

    # drag and drop: folders open as rolls, image files join the current roll
    def dragEnterEvent(self, e) -> None:  # noqa: N802
        if e.mimeData().hasUrls() and any(u.isLocalFile() for u in e.mimeData().urls()):
            e.acceptProposedAction()

    def dropEvent(self, e) -> None:  # noqa: N802
        paths = [Path(u.toLocalFile()) for u in e.mimeData().urls() if u.isLocalFile()]
        folders = [x for x in paths if x.is_dir()]
        files = [x for x in paths if x.is_file() and x.suffix.lower() in ALL_EXTS]
        for folder in folders:
            self.open_roll(folder)
        if files:
            if self.current_page() is not None and not folders:
                self.add_photos(files)
            else:
                self.open_roll(files[0].parent)
        e.acceptProposedAction()

    def edit_roll_note(self) -> None:
        page = self.current_page()
        if page is not None:
            page.edit_note()

    def _sync_reported(self, message: str) -> None:
        import datetime
        self.statusBar().showMessage(message, 8000)
        self._last_sync = datetime.datetime.now().strftime("%H:%M")
        self._update_sync_label()
        self.sync_label.setToolTip(message)

    def _fill_recent_menu(self) -> None:
        self.recent_menu.clear()
        self.recent_menu.setToolTipsVisible(True)
        folders = [f for f in self.cfg.data.get("recent_folders", []) if Path(f).is_dir()]
        if not folders:
            self.recent_menu.addAction("(no recent rolls)").setEnabled(False)
        for f in folders:
            act = self.recent_menu.addAction(f"{Path(f).name}    —    {Path(f).parent.name or Path(f).parent}")
            act.setToolTip(f)  # the full path only on hover
            act.triggered.connect(lambda _c=False, path=f: self.open_roll(Path(path)))
        if folders:
            self.recent_menu.addSeparator()
            self.recent_menu.addAction("Clear Recent").triggered.connect(self._clear_recent)

    def _clear_recent(self) -> None:
        self.cfg.data["recent_folders"] = []
        self.cfg.save()

    def export_selects(self) -> None:
        page = self.current_page()
        if page is None:
            self.statusBar().showMessage("Import a roll first.", 4000)
            return
        def done(dlg: QDialog, result: int) -> None:
            if result == QDialog.Accepted:
                QMessageBox.information(self, "Export Selects", dlg.report)  # type: ignore[attr-defined]
        self._open_window("selects", lambda: ExportSelectsDialog(page.roll, self), done)

    def set_view(self, view: str) -> None:
        self.view = view if view in PAPER_INCHES else "full"
        self.view_combo.blockSignals(True)
        self.view_combo.setCurrentIndex(max(0, self.view_combo.findData(self.view)))
        self.view_combo.blockSignals(False)
        for page in self.pages():
            page.canvas.set_view(self.view)
        self.mark_dirty()

    def _set_positive(self, on: bool) -> None:
        page = self.current_page()
        if page is not None:
            page.canvas.set_positive(on)
            self.statusBar().showMessage("Negatives shown as positives" if on else "Showing the scans as they are", 4000)

    def _show_roll_state(self) -> None:
        page = self.current_page()
        self.setWindowTitle(page.roll.display_title if page is not None else "")
        self.positive_action.blockSignals(True)
        self.positive_action.setChecked(bool(page and page.roll.positive))
        self.positive_action.setEnabled(page is not None and not isinstance(page, JobPage))
        self.positive_action.blockSignals(False)

    def _tab_changed(self, _i: int) -> None:
        page = self.current_page()
        if page is not None:
            page.pull_rapidraw()
        self._show_roll_state()
        self._update_round_ui()
        if page:
            self._canvas_compare_changed(page.canvas.compare)
            page.canvas.setFocus()
        self.mark_dirty()

    # ── roll management ────────────────────────────────────────────────────
    def _refresh_central(self) -> None:
        """The welcome page while no roll is open, the roll tabs otherwise."""
        if hasattr(self, "positive_action"):
            self._show_roll_state()
        if self.tabs.count():
            self.central.setCurrentWidget(self.tabs)
        else:
            self.welcome.refresh()
            self.central.setCurrentWidget(self.welcome)

    def roll_folder_dialog(self) -> QFileDialog:
        """Folder picker that takes several roll folders at once (Ctrl / Shift)."""
        start = self.cfg.data.get("last_import_parent") or str(Path.home() / "Pictures")
        if not Path(start).is_dir():
            start = str(Path.home())
        dlg = QFileDialog(self, "Import Rolls — pick one or more roll folders (Ctrl / Shift for several)", start)
        dlg.setFileMode(QFileDialog.Directory)
        dlg.setOption(QFileDialog.ShowDirsOnly, True)
        dlg.setOption(QFileDialog.DontUseNativeDialog, True)  # the desktop's own picker allows only one folder
        for view in dlg.findChildren(QAbstractItemView):
            view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        dlg.setLabelText(QFileDialog.Accept, "Import")
        return dlg

    def import_roll(self) -> None:
        dlg = self.roll_folder_dialog()
        if dlg.exec() != QDialog.Accepted:
            return
        self.import_folders([Path(f) for f in dlg.selectedFiles()])

    def import_folders(self, folders: list[Path]) -> None:
        folders = [f for f in dict.fromkeys(folders) if f.is_dir()]
        if not folders:
            return
        # Next time, start in the folder that holds these rolls (not inside one of them).
        self.cfg.data["last_import_parent"] = str(folders[0].parent)
        self.cfg.save()
        open_now = {str(p.roll.folder.resolve()) for p in self.pages()}
        for folder in folders:
            if str(folder.resolve()) in open_now:
                continue
            self.open_roll(folder)
        if len(folders) > 1:
            self.statusBar().showMessage(f"Imported {len(folders)} rolls", 5000)

    def _open_roll(self, folder: Path) -> Optional[Roll]:
        """The Roll already in memory for this folder: its own tab's, or one an open job reads from."""
        key = str(folder.resolve())
        for page in self.pages():
            if isinstance(page, JobPage):
                if key in page.roll.sources:
                    return page.roll.sources[key]
            elif str(page.roll.folder.resolve()) == key:
                return page.roll
        return None

    def _job_source(self, folder: Path) -> Roll:
        """A roll for a job: the open one (same frames, same stars), else read fresh from its sidecars."""
        roll = self._open_roll(folder)
        if roll is None:
            roll = prepare_roll(self.cfg, folder)
            roll.load_sidecar_marks()
            roll._job_fresh = True  # type: ignore[attr-defined]
        return roll

    def _tab_for(self, folder: Path) -> Optional[RollPage]:
        key = str(folder.resolve())
        for page in self.pages():
            if str(page.roll.folder.resolve()) == key:
                return page
        return None

    def new_job(self) -> None:
        dlg = NewJobDialog(self)
        if dlg.exec() == QDialog.Accepted and dlg.folder is not None:
            self.open_job(dlg.folder)

    def open_job_dialog(self) -> None:
        start = self.cfg.data.get("jobs_folder") or str(Path.home())
        folder = QFileDialog.getExistingDirectory(self, "Open Job — pick the job's folder", start)
        if not folder:
            return
        if not is_job_folder(Path(folder)):
            QMessageBox.information(self, "Open Job", "That folder isn't a ProofMark job.\n"
                                    "Use File ▸ New Job… to make one from your rolls.")
            return
        self.open_job(Path(folder))

    def open_job(self, folder: Path, marks: Optional[dict[str, list[dict[str, Any]]]] = None,
                 extras: Optional[dict[str, dict[str, Any]]] = None) -> Optional["JobPage"]:
        existing = self._tab_for(folder)
        if existing is not None:
            self.tabs.setCurrentWidget(existing)
            return existing if isinstance(existing, JobPage) else None
        try:
            page = JobPage(self.cfg, folder, self._job_source, int(self.cfg.setting("default_columns")),
                           self.view, self.tool, self._hover_loupe_on(), marks, extras)
        except OSError as exc:
            QMessageBox.warning(self, "Cannot open job", f"{folder}\n\n{exc}")
            return None
        self._wire_page(page)
        self._session_superseded()
        page.canvas.brush_size = self.brush_size
        page.canvas.brush_color = self.brush_color
        page.canvas.brush_style = self.brush_style
        page.canvas.set_filter(self.filter_combo.currentData())
        recent = [str(folder)] + [f for f in self.cfg.data.get("recent_folders", []) if f != str(folder)]
        self.cfg.data["recent_folders"] = recent[:10]
        self.cfg.save()
        idx = self.tabs.addTab(page, "Job: " + page.roll.display_title)
        self.tabs.setCurrentIndex(idx)
        self._refresh_central()
        self.mark_dirty()
        n = len(page.roll.frames)
        msg = f"Opened job {page.roll.display_title} — {n} frames from {len(page.roll.sources)} rolls"
        if page.roll.missing:
            msg += f"  ·  {len(page.roll.missing)} roll(s) not found (drive unplugged?)"
        self.statusBar().showMessage(msg, 8000)
        return page

    def refresh_job(self) -> None:
        page = self.current_page()
        if isinstance(page, JobPage):
            page.refresh_frames()
        else:
            self.statusBar().showMessage("Refresh Job works on a job tab (File ▸ New Job…).", 4000)

    def open_roll(self, folder: Path, film: str = "", camera: str = "", lens: str = "",
                  marks: Optional[dict[str, list[dict[str, Any]]]] = None,
                  extras: Optional[dict[str, dict[str, Any]]] = None) -> Optional[RollPage]:
        if is_job_folder(folder):
            return self.open_job(folder, marks, extras)
        existing = self._tab_for(folder)
        if existing is not None:  # one tab per roll, so two copies of a frame can never disagree
            self.tabs.setCurrentWidget(existing)
            return existing
        prof = self.cfg.profile
        try:
            page = RollPage(self.cfg, folder, camera or prof.get("camera", ""), film,
                            lens or prof.get("lens", ""), marks, int(self.cfg.setting("default_columns")), self.view,
                            self.tool, self._hover_loupe_on(), extras=extras, shared=self._open_roll(folder))
        except OSError as exc:
            QMessageBox.warning(self, "Cannot open roll", f"{folder}\n\n{exc}")
            return None
        self._wire_page(page)
        self._session_superseded()
        page.canvas.brush_size = self.brush_size
        page.canvas.brush_color = self.brush_color
        page.canvas.brush_style = self.brush_style
        page.canvas.set_filter(self.filter_combo.currentData())
        if page.roll.note:
            page.notes_button.setText("✎ Roll Notes •")
        recent = [str(folder)] + [f for f in self.cfg.data.get("recent_folders", []) if f != str(folder)]
        self.cfg.data["recent_folders"] = recent[:10]
        self.cfg.save()
        idx = self.tabs.addTab(page, folder.name)
        self.tabs.setCurrentIndex(idx)
        self._refresh_central()
        self.mark_dirty()
        self.statusBar().showMessage(f"Opened {folder} — {len(page.roll.frames)} frames", 5000)
        return page

    def close_tab(self, index: int) -> None:
        if index < 0:
            return
        page = self.tabs.widget(index)
        if isinstance(page, RollPage):
            if not self._sync_before_closing([page]):
                return
            page.shutdown()
        self.tabs.removeTab(index)
        if page:
            page.deleteLater()
        self._refresh_central()
        self.mark_dirty()

    def _sync_before_closing(self, pages: list) -> bool:
        """Sync on closing a roll / the app, as the sync mode says. False = the user cancelled."""
        mode = self.cfg.setting("sync_mode")
        pending = sum(p.pending for p in pages)
        if mode == "manual" and pending:
            ans = QMessageBox.question(
                self, "Unsynced changes",
                f"{pending} frame(s) have changes that aren't synced to the sidecars yet.\n\nSync them now?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel, QMessageBox.Yes)
            if ans == QMessageBox.Cancel:
                return False
            if ans == QMessageBox.No:
                return True
        if mode != "manual" or pending:
            for p in pages:
                p.flush_sync()
        return True

    def set_sync_mode(self, mode: str) -> None:
        if mode not in SYNC_MODE_NAMES:
            return
        self.cfg.set_setting("sync_mode", mode)
        self.cfg.save()
        self.sync_mode_combo.blockSignals(True)
        self.sync_mode_combo.setCurrentIndex(max(0, self.sync_mode_combo.findData(mode)))
        self.sync_mode_combo.blockSignals(False)
        if mode == "auto":
            for page in self.pages():
                if page.pending:
                    page._schedule_sync()
        self._update_sync_label()

    def _update_sync_label(self) -> None:
        pending = sum(p.pending for p in self.pages())
        if pending:
            self.sync_label.setText(f"{pending} frame(s) not synced")
        elif self._last_sync:
            self.sync_label.setText("Synced " + self._last_sync)
        else:
            self.sync_label.setText("Nothing to sync")

    def sync_all(self) -> None:
        if not self.pages():
            self.statusBar().showMessage("Import a roll first.", 4000)
            return
        for page in self.pages():
            page.flush_sync(everything=True)  # runs in every sync mode
        self.statusBar().showMessage("Syncing all frames to RapidRAW and .xmp sidecars…", 4000)

    # ── dialogs ────────────────────────────────────────────────────────────
    def _refresh_all_equipment(self) -> None:
        for p in self.pages():
            p.refresh_equipment()
        self.cfg.renames.clear()
        self.mark_dirty()

    def _show_from_tray(self) -> None:
        self.showNormal() if self.isMinimized() else self.show()
        self.raise_()
        self.activateWindow()

    def quit_app(self) -> None:
        """Quit even while a dialog or message box is open (they close first)."""
        modal = QApplication.activeModalWidget()
        if modal is not None and modal is not self:
            modal.close()
        for dlg in list(self._windows.values()):
            dlg.close()
        QTimer.singleShot(0, self.close)

    def _open_window(self, key: str, factory: Callable[[], QDialog],
                     on_done: Optional[Callable[[QDialog, int], None]] = None) -> QDialog:
        """
        Show a dialog as an ordinary window, one of each kind. Unlike a blocking (modal) dialog it
        doesn't lock the main window, so quitting from the dock or tray still works while it is open.
        """
        dlg = self._windows.get(key)
        if dlg is not None and dlg.isVisible():
            dlg.raise_()
            dlg.activateWindow()
            return dlg
        dlg = factory()
        dlg.setModal(False)

        def done(result: int, d: QDialog = dlg) -> None:
            if on_done is not None:
                on_done(d, result)
            self._windows.pop(key, None)
            d.deleteLater()
        dlg.finished.connect(done)
        self._windows[key] = dlg
        dlg.show()
        return dlg

    def open_equipment(self, kind: str = "") -> None:
        def make() -> QDialog:
            dlg = EquipmentManagerDialog(self.cfg, self)
            dlg.changed.connect(self._refresh_all_equipment)
            return dlg
        dlg = self._open_window("equipment", make, lambda _d, _r: self._refresh_all_equipment())
        if kind:
            dlg.select_tab(kind)  # type: ignore[attr-defined]

    def open_profile(self) -> None:
        self._open_window("profile", lambda: UserProfileDialog(self.cfg, self))

    def show_keys(self) -> None:
        def make() -> QDialog:
            box = QMessageBox(QMessageBox.Information, "Keyboard Reference", KEYS_TEXT, QMessageBox.Close, self)
            return box
        self._open_window("keys", make)

    # ── session persistence ────────────────────────────────────────────────
    def save_session(self) -> None:
        if getattr(self, "_pending_session", None) and not self.pages():
            return  # the last session is still waiting behind the start page's button: keep it
        state = {"version": 1, "current_tab": self.tabs.currentIndex(), "tool": self.tool,
                 "view": self.view, "filter": self.filter_combo.currentData(), "brush_size": self.brush_size,
                 "brush_color": self.brush_color, "brush_style": self.brush_style, "rolls": [p.to_session() for p in self.pages()]}
        try:
            atomic_write_json(SESSION_FILE, state)
            self._session_dirty = False
        except OSError:
            pass

    def _autosave_tick(self) -> None:
        if self._session_dirty and self._session_ready:
            self.save_session()

    def offer_session_restore(self) -> None:
        """
        The last session waits behind a Reopen Last Session button on the start page (no pop-up).
        Nothing reopens by itself, so after a crash you are never walked back into what crashed it.
        """
        try:
            state = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
            rolls = state.get("rolls", []) if isinstance(state, dict) else []
        except (OSError, ValueError):
            rolls, state = [], {}
        names = []
        for r in rolls:
            target = Path(r.get("job") or r.get("folder") or "")
            if target.is_dir():
                names.append(("Job: " if r.get("job") else "") + target.name)
        self._pending_session = state if names else None
        self.welcome.show_session(names, self.last_run_crashed)
        self._session_ready = True
        self._session_dirty = False
        self._after_start()

    def _session_superseded(self) -> None:
        """You opened something else instead: from now on this is the session ProofMark remembers."""
        if not getattr(self, "_restoring", False) and getattr(self, "_pending_session", None):
            self._pending_session = None
            self.welcome.show_session([], False)

    def restore_session(self) -> None:
        """Reopen the rolls and jobs that were open last time (the start page's Reopen Last Session)."""
        state = getattr(self, "_pending_session", None)
        if not state:
            return
        self._pending_session = None
        self.welcome.show_session([], False)
        rolls = state.get("rolls", [])
        self._restoring = True
        try:
            self.set_view(str(state.get("view", "full")))
            self.filter_combo.setCurrentIndex(max(0, self.filter_combo.findData(state.get("filter", "all"))))
            self._apply_brush(float(state.get("brush_size", 1.0)), style=str(state.get("brush_style", DEFAULT_PEN)))
            if state.get("tool") in self.tool_actions and state.get("tool") != T_INSPECT:
                self.mark_tool = state["tool"]  # remembered for the Mark button; ProofMark opens in Loupe mode
            self.set_tool(T_INSPECT)
            for r in rolls:
                if r.get("job"):
                    if is_job_folder(Path(r["job"])):
                        self.open_job(Path(r["job"]), r.get("marks"), r.get("extras"))
                    continue
                folder = Path(r.get("folder", ""))
                if folder.is_dir():
                    self.open_roll(folder, r.get("film", ""), r.get("camera", ""), r.get("lens", ""),
                                   r.get("marks"), r.get("extras"))
            cur = int(state.get("current_tab", 0))
            if 0 <= cur < self.tabs.count():
                self.tabs.setCurrentIndex(cur)
        finally:
            self._restoring = False
        self._session_dirty = False

    def _after_start(self) -> None:
        prev = self.cfg.data.get("last_seen_version")
        if prev and prev != APP_VERSION:
            self.statusBar().showMessage(f"Updated to v{APP_VERSION} (build {BUILD_NUMBER}) — see Help ▸ Version History", 12000)
        if prev != APP_VERSION:
            self.cfg.data["last_seen_version"] = APP_VERSION
            self.cfg.save()

    def closeEvent(self, event) -> None:  # noqa: N802
        if not self._sync_before_closing(self.pages()):
            event.ignore()
            return
        if self._session_ready:
            self.save_session()
        for w in QApplication.topLevelWidgets():  # pop-up windows (Help, Settings…) close with the app
            if w is not self and w.isVisible() and not isinstance(w, QMenu):
                w.close()
        self.sync_worker.stop()
        self.sync_worker.wait()  # finish writing pending sidecars before quitting
        for page in self.pages():
            page.shutdown()
        for worker in (self._upd_worker, self._upd_install):
            if worker is not None and worker.isRunning():
                worker.wait()  # bounded by the workers' own network / git timeouts
        event.accept()

    def show_about(self, tab: int = 0) -> None:
        dlg = self._open_window("about", lambda: AboutDialog(self.cfg, tab, self))
        tabs = dlg.findChild(QTabWidget)
        if tabs is not None:
            tabs.setCurrentIndex(tab)

    # ── settings ───────────────────────────────────────────────────────────
    def open_settings(self) -> None:
        def done(dlg: QDialog, result: int) -> None:
            if result == QDialog.Accepted:
                self.apply_settings()
                if dlg.restart_needed():  # type: ignore[attr-defined]
                    QMessageBox.information(self, "Restart needed",
                                            "The interface scale will apply the next time ProofMark starts.")
        self._open_window("settings", lambda: SettingsDialog(self.cfg, self), done)

    def apply_settings(self) -> None:
        c = self.cfg
        app = QApplication.instance()
        set_accent(str(c.setting("accent")))
        set_rebate_scale(int(c.setting("rebate_scale")))
        family, size = str(c.setting("font_family")), int(c.setting("font_size"))
        font = QFont(app.font())
        if family:
            font.setFamily(family)
        font.setPointSize(size)
        app.setFont(font)
        app.setStyleSheet(build_style(family, size, ACCENT_HEX))
        self._apply_layout_prefs()
        self.autosave.setInterval(max(2, int(c.setting("autosave_secs"))) * 1000)
        self.sync_worker.rapidraw_exif = bool(c.setting("rapidraw_exif"))
        self.sync_worker.xmp_sync = bool(c.setting("xmp_sync"))
        self.set_sync_mode(str(c.setting("sync_mode")))
        NUMBERING.update(style=str(c.setting("number_style")), start=int(c.setting("number_start")))
        self.ink_action.blockSignals(True)
        self.ink_action.setChecked(bool(c.setting("print_ink_saver")))
        self.ink_action.blockSignals(False)
        start = str(c.setting("brush_color")).upper()
        if start != self.start_color:  # at launch, and when the setting is changed
            self.start_color = start
            self._apply_brush(color=start)
        STAR_RATINGS.clear()
        STAR_RATINGS.update(DEFAULT_STAR_RATINGS)
        STAR_RATINGS.update({str(k).upper(): int(v) for k, v in (c.setting("star_ratings") or {}).items()})
        for page in self.pages():
            page.canvas.print_header = bool(c.setting("print_header"))
            page.canvas.set_columns(int(c.setting("default_columns")))
            page.canvas.set_loupe_enabled(self._hover_loupe_on())
        if self.tray is not None:
            self.tray.setVisible(bool(c.setting("tray_icon")))

    def _apply_layout_prefs(self) -> None:
        area = Qt.BottomToolBarArea if self.cfg.setting("toolbar_area") == "bottom" else Qt.TopToolBarArea
        if area != self._tb_area:
            self.removeToolBarBreak(self.brush_bar)
            self.removeToolBar(self.tool_bar)
            self.removeToolBar(self.brush_bar)
            self.addToolBar(area, self.tool_bar)
            self.addToolBarBreak(area)
            self.addToolBar(area, self.brush_bar)
            self.tool_bar.show()
            self.brush_bar.show()
            self._tb_area = area
        style = {"icons": Qt.ToolButtonIconOnly, "both": Qt.ToolButtonTextBesideIcon,
                 "text": Qt.ToolButtonTextOnly}.get(str(self.cfg.setting("toolbar_style")), Qt.ToolButtonIconOnly)
        for bar in (self.tool_bar, self.brush_bar):
            bar.setToolButtonStyle(style)
        for lbl in self.icon_labels:
            lbl.set_icon_mode(style != Qt.ToolButtonTextOnly)
        if isinstance(getattr(self, "next_round_button", None), QToolButton):
            self.next_round_button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)  # always says what it does
        compact = self.cfg.setting("menu_mode") == "compact"
        self.menuBar().setVisible(not compact)
        self.menu_button_action.setVisible(compact)

    # ── printing ───────────────────────────────────────────────────────────
    def _make_printer(self, page: RollPage, pdf_path: str = "") -> Any:
        printer = QPrinter(QPrinter.HighResolution)
        if pdf_path:
            printer.setOutputFormat(QPrinter.PdfFormat)
            printer.setOutputFileName(pdf_path)
        view = page.canvas.view
        if view in PAPER_INCHES:  # same paper, orientation and margins as the screen preview
            pw, ph = paper_inches(view, len(page.canvas.order), bool(self.cfg.setting("print_header")))
            printer.setPageSize(QPageSize(QSizeF(min(pw, ph), max(pw, ph)), QPageSize.Inch,
                                          f"{PAPER_INCHES[view][0]:g}x{PAPER_INCHES[view][1]:g} in"))
            printer.setPageOrientation(QPageLayout.Landscape if pw > ph else QPageLayout.Portrait)
            printer.setPageMargins(QMarginsF(*[SHEET_MARGIN_IN * 25.4] * 4), QPageLayout.Millimeter)
        else:
            printer.setPageMargins(QMarginsF(10, 10, 10, 10), QPageLayout.Millimeter)
        printer.setDocName(f"{APP_NAME} – {page.roll.folder.name}")
        return printer

    def _sheet_job(self, page: RollPage, pixmap_for: Optional[Callable[[Frame], Optional[QPixmap]]] = None) -> SheetJob:
        c = self.cfg
        return SheetJob(page.roll, None if page.canvas.view in PAPER_INCHES else page.canvas.columns,
                        c.film_meta(page.roll.film), pixmap_for or page.canvas.preview_pixmap,
                        bool(c.setting("print_ink_saver")), bool(c.setting("print_header")),
                        list(page.canvas.order), bool(c.setting("print_marks")), bool(c.setting("sideways_verticals")),
                        lambda i: c.film_meta(page.roll.frame_film(i)))

    def _print_roll(self, page: RollPage, printer: Any) -> None:
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            pages = render_contact_sheet(printer, self._sheet_job(page))
        finally:
            QApplication.restoreOverrideCursor()
        self.statusBar().showMessage(f"Contact sheet sent: {pages} page(s)." if pages else
                                     "Printing failed — check the printer or output path.", 6000)

    def _printable_page(self) -> Optional[RollPage]:
        page = self.current_page()
        if QPrinter is None:
            QMessageBox.warning(self, "Print", "Qt print support isn't available in this installation.")
            return None
        if page is None:
            self.statusBar().showMessage("Import a roll first.", 4000)
            return None
        page.canvas._refresh_order()
        if not page.canvas.order:
            self.statusBar().showMessage("No frames match the Show filter.", 4000)
            return None
        if page.loading() and QMessageBox.question(
                self, "Print", "Some frames are still loading. Print anyway?") != QMessageBox.Yes:
            return None
        return page

    def print_sheet(self) -> None:
        page = self._printable_page()
        if page is None:
            return
        printer = self._make_printer(page)
        if not self.cfg.setting("print_direct"):
            dlg = QPrintDialog(printer, self)
            dlg.setWindowTitle("Print Contact Sheet")
            if not dlg.exec():
                return
        self._print_roll(page, printer)

    # ── exporting: where files go ────────────────────────────────────────────
    def _export_folder(self, page: RollPage) -> Path:
        if self.cfg.setting("export_mode") == "folder":
            return Path(str(self.cfg.setting("export_folder"))).expanduser()
        last = self.cfg.data.get("last_export_folder")
        return Path(last) if last and Path(last).is_dir() else page.roll.folder

    def _export_path(self, page: RollPage, filename: str, title: str, file_filter: str) -> Optional[Path]:
        """Settings ▸ Printing & Export: straight into the contact sheets folder, or ask (last folder first)."""
        folder = self._export_folder(page)
        if self.cfg.setting("export_mode") == "folder":
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                QMessageBox.warning(self, title, f"Can't use the contact sheets folder:\n{folder}\n\n{exc}")
                return None
            target, n = folder / filename, 2
            while target.exists():  # never overwrite an earlier export
                target = folder / f"{Path(filename).stem} ({n}){Path(filename).suffix}"
                n += 1
            return target
        path, _ = QFileDialog.getSaveFileName(self, title, str(folder / filename), file_filter)
        if not path:
            return None
        self.cfg.data["last_export_folder"] = str(Path(path).parent)
        self.cfg.save()
        return Path(path)

    def _sheet_filename(self, page: RollPage, ext: str) -> str:
        safe = re.sub(r'[\\/:*?"<>|]+', "_", page.roll.display_title).strip() or "roll"
        return f"{safe}_contact_sheet.{ext}"

    def _exported(self, paths: list[Path], what: str) -> None:
        self.cfg.data["last_export_dir_used"] = str(paths[0].parent)
        self.cfg.save()
        box = QMessageBox(QMessageBox.Information, what,
                          f"Saved {len(paths)} file(s) to\n{paths[0].parent}\n\n" + "\n".join(p.name for p in paths[:6]),
                          QMessageBox.Close, self)
        open_btn = box.addButton("Open Folder", QMessageBox.ActionRole)
        box.exec()
        if box.clickedButton() is open_btn:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(paths[0].parent)))

    def open_export_folder(self) -> None:
        last = self.cfg.data.get("last_export_dir_used")
        folder = Path(last) if last else Path(str(self.cfg.setting("export_folder"))).expanduser()
        if self.cfg.setting("export_mode") == "folder":
            folder = Path(str(self.cfg.setting("export_folder"))).expanduser()
        if folder.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        else:
            self.statusBar().showMessage(f"Nothing exported yet ({folder} doesn't exist).", 5000)

    def export_pdf(self) -> None:
        page = self._printable_page()
        if page is None:
            return
        path = self._export_path(page, self._sheet_filename(page, "pdf"), "Export Contact Sheet as PDF", "PDF (*.pdf)")
        if path is None:
            return
        if path.suffix.lower() != ".pdf":
            path = path.with_suffix(".pdf")
        self._print_roll(page, self._make_printer(page, str(path)))
        if path.exists():
            self._exported([path], "Export PDF")

    def export_image(self) -> None:
        """The sheet as JPEG / TIFF / PNG at the size chosen in Settings, laid out exactly like the PDF."""
        page = self._printable_page()
        if page is None:
            return
        c = self.cfg
        fmt = str(c.setting("export_format"))
        long_px = int(c.setting("export_size"))
        filt = {"jpg": "JPEG (*.jpg)", "tif": "TIFF (*.tif)", "png": "PNG (*.png)"}[fmt]
        path = self._export_path(page, self._sheet_filename(page, fmt), "Export Contact Sheet as Image", filt)
        if path is None:
            return
        view = page.canvas.view
        n = len(page.canvas.order)
        paper = paper_inches(view, n, bool(c.setting("print_header"))) if view in PAPER_INCHES else (10.0, 8.0)
        cache: dict[Path, Optional[QPixmap]] = {}

        def full_res(fr: Frame) -> Optional[QPixmap]:  # decode the original scan, sized for its cell
            if fr.path not in cache:
                try:
                    if page.canvas.showing_edit(fr) and fr.edit_path is not None:
                        img = ImageOps.exif_transpose(Image.open(fr.edit_path)).convert("RGB")
                    else:
                        img = open_any_image(fr.path)
                    if page.roll.frame_positive(fr) and not page.canvas.showing_edit(fr):
                        img = as_positive(img, fr.pos_lut)
                    if fr.rotation:
                        img = img.rotate(-90 * fr.rotation, expand=True)
                    img.thumbnail((long_px, long_px), Image.LANCZOS)
                    cache[fr.path] = QPixmap.fromImage(_pil_to_qimage(img))
                except Exception:
                    cache[fr.path] = page.canvas.preview_pixmap(fr)
            return cache[fr.path]

        prog = QProgressDialog("Rendering the contact sheet…", "Cancel", 0, 0, self)
        prog.setWindowTitle("Export Contact Sheet as Image")
        prog.setMinimumDuration(0)
        prog.show()
        QApplication.processEvents()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        saved: list[Path] = []
        try:
            job = self._sheet_job(page, full_res if c.setting("export_fullres") else None)
            images = render_sheet_images(job, paper, long_px,
                                         lambda done, total: (QApplication.processEvents(), not prog.wasCanceled())[1])
            for k, img in enumerate(images, start=1):
                target = path if len(images) == 1 else path.with_name(f"{path.stem}_p{k}{path.suffix}")
                save_sheet_image(img, target, fmt)
                saved.append(target)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Export Contact Sheet as Image", f"The export stopped:\n{exc}")
        finally:
            QApplication.restoreOverrideCursor()
            prog.close()
        if saved:
            self._exported(saved, "Export Image")

    # ── updates ────────────────────────────────────────────────────────────
    def _update_repo(self) -> str:
        return (str(self.cfg.setting("update_repo")).strip() or UPDATE_REPO).strip()

    def _auto_update_check(self) -> None:
        import time
        if self.cfg.setting("auto_update_check") and time.time() - float(self.cfg.data.get("last_update_check", 0)) > 86400:
            self.check_for_updates(silent=True)

    def check_for_updates(self, silent: bool = False) -> None:
        repo = self._update_repo()
        if not repo:
            if not silent:
                QMessageBox.information(
                    self, "Check for Updates",
                    "No update source is configured yet.\n\nOpen Settings ▸ Updates and enter the GitHub "
                    "repository that publishes ProofMark releases (owner/repo).")
            return
        if self._upd_worker is not None and self._upd_worker.isRunning():
            return
        if not silent:
            self.statusBar().showMessage("Checking for updates…", 4000)
        worker = UpdateCheckWorker(repo, self)
        worker.finishedCheck.connect(lambda info: self._update_checked(info, silent))
        self._upd_worker = worker
        worker.start()

    def _update_checked(self, info: dict, silent: bool) -> None:
        import time
        if info.get("ok"):
            self.cfg.data["last_update_check"] = time.time()
            self.cfg.save()
        else:
            if not silent:
                QMessageBox.warning(self, "Check for Updates",
                                    f"Couldn't reach the update server.\n\n{info.get('error', '')}")
            return
        if parse_version(str(info["latest"])) <= parse_version(APP_VERSION):
            if not silent:
                QMessageBox.information(self, "Check for Updates", f"You're up to date — ProofMark {version_string()}.")
            return
        kind = install_kind()
        if UpdateDialog(info, kind, self).exec() == 2:
            self.statusBar().showMessage("Installing update…")
            worker = UpdateInstallWorker(kind, str(info["latest"]), info.get("assets", {}), self)
            worker.finishedInstall.connect(self._update_installed)
            self._upd_install = worker
            worker.start()

    def _update_installed(self, ok: bool, message: str) -> None:
        if not ok:
            QMessageBox.warning(self, "Update failed", message)
            return
        if QMessageBox.question(self, "Update installed", f"{message}\n\nRestart ProofMark now?") == QMessageBox.Yes:
            script = Path(__file__).resolve()
            QProcess.startDetached("/bin/sh", ["-c", f'sleep 1; exec "{sys.executable}" "{script}"'])
            self.close()


# ── Fedora integration ──────────────────────────────────────────────────────

def build_icon_pixmap(size: int = 512) -> QPixmap:
    """The app icon: a black-and-white negative, one frame ringed in red wax."""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
    s = float(size)
    base = QPainterPath()
    base.addRoundedRect(QRectF(s * 0.06, s * 0.09, s * 0.88, s * 0.85), s * 0.17, s * 0.17)
    p.fillPath(base, QColor("#0c0c0c"))
    face = QPainterPath()
    face.addRoundedRect(QRectF(s * 0.06, s * 0.06, s * 0.88, s * 0.84), s * 0.17, s * 0.17)
    g = QLinearGradient(0, s * 0.06, 0, s * 0.9)
    g.setColorAt(0, QColor("#3a3a3a"))
    g.setColorAt(1, QColor("#1c1c1c"))
    p.fillPath(face, g)
    p.setClipPath(face)
    # the strip: clear film base with sprocket holes
    strip = QRectF(s * 0.12, s * 0.26, s * 0.76, s * 0.46)
    p.fillRect(strip, QColor("#b9b9b4"))
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#2a2a2a"))
    step = strip.width() / 6
    for y in (strip.top() + s * 0.03, strip.bottom() - s * 0.07):
        for i in range(6):
            p.drawRoundedRect(QRectF(strip.left() + i * step + step * 0.22, y, step * 0.56, s * 0.04), s * 0.01, s * 0.01)
    # the frame as it looks on the negative: dense sky, dark sun, clear ground
    r = QRectF(s * 0.2, s * 0.34, s * 0.6, s * 0.3)
    p.save()
    p.setClipRect(r, Qt.IntersectClip)
    sky = QLinearGradient(0, r.top(), 0, r.bottom())
    sky.setColorAt(0, QColor("#3a3a3a"))
    sky.setColorAt(1, QColor("#555555"))
    p.fillRect(r, sky)
    p.setBrush(QColor("#111111"))
    d = r.width() * 0.16
    p.drawEllipse(QPointF(r.left() + r.width() * 0.72, r.top() + r.height() * 0.3), d / 2, d / 2)
    hill = QPainterPath(QPointF(r.left(), r.bottom()))
    hill.lineTo(r.left(), r.top() + r.height() * 0.62)
    hill.cubicTo(r.left() + r.width() * 0.3, r.top() + r.height() * 0.42,
                 r.left() + r.width() * 0.6, r.top() + r.height() * 0.78, r.right(), r.top() + r.height() * 0.58)
    hill.lineTo(r.right(), r.bottom())
    hill.closeSubpath()
    p.fillPath(hill, QColor("#d6d6d6"))
    p.restore()
    # the wax ring, drawn a little past a full turn like a quick hand
    ring = []
    for i in range(91):
        a = -0.35 + 2 * math.pi * 1.15 * i / 90
        wob = 1 + 0.04 * math.sin(3 * a + 7) + 0.03 * i / 90
        ring.append(QPointF(s * 0.5 + s * 0.36 * wob * math.cos(a), s * 0.49 + s * 0.27 * wob * math.sin(a)))
    render_pen_strokes(p, [ring], s * 0.05, QColor("#E8352B"), 7, "wax")
    p.end()
    return pm


def _desktop_dir() -> Path:
    """Locate the user's Desktop folder (honours XDG user dirs / localisation)."""
    try:
        out = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, timeout=5, check=False)
        p = Path(out.stdout.strip())
        if out.returncode == 0 and out.stdout.strip() and p != Path.home():
            return p
    except (OSError, subprocess.SubprocessError):
        pass
    return Path.home() / "Desktop"


ICON_REV = 2  # bump when build_icon_pixmap changes, so installed copies are redrawn


def install_desktop_integration(force: bool = False, desktop_shortcut: bool = False,
                                refresh_icon: bool = False) -> bool:
    """
    Write proofmark.desktop (app menu) and proofmark.png, and optionally place a clickable
    launcher on the Desktop, marked executable + trusted so GNOME/KDE run it on double-click.
    """
    if install_kind() in ("flatpak", "system"):
        return True  # the package already ships the .desktop file and icon
    try:
        icon_dir = Path.home() / ".local" / "share" / "pixmaps"
        app_dir = Path.home() / ".local" / "share" / "applications"
        icon_dir.mkdir(parents=True, exist_ok=True)
        app_dir.mkdir(parents=True, exist_ok=True)
        icon_path = icon_dir / "proofmark.png"
        script = Path(sys.argv[0]).resolve()
        entry = (
            "[Desktop Entry]\nVersion=1.0\nType=Application\nName=ProofMark\nGenericName=Contact Sheet Proofing\n"
            "Comment=Darkroom contact sheet marking with wax grease pencil\n"
            f'Exec="{sys.executable}" "{script}"\nPath={script.parent}\nIcon={icon_path}\nTerminal=false\n'
            "Categories=Graphics;Photography;\nStartupWMClass=proofmark\nStartupNotify=true\n")
        if force or refresh_icon or not icon_path.exists():
            build_icon_pixmap(512).save(str(icon_path), "PNG")
        targets = [app_dir / "proofmark.desktop"]
        if desktop_shortcut:
            desk = _desktop_dir()
            desk.mkdir(parents=True, exist_ok=True)
            targets.append(desk / "ProofMark.desktop")
        for target in targets:
            if force or not target.exists() or target.read_text(encoding="utf-8") != entry:
                target.write_text(entry, encoding="utf-8")
            target.chmod(0o755)
            if target.parent != app_dir and shutil.which("gio"):
                # GNOME requires the "trusted" flag before a Desktop launcher will run
                subprocess.run(["gio", "set", str(target), "metadata::trusted", "true"],
                               capture_output=True, timeout=10, check=False)
        if shutil.which("update-desktop-database"):
            subprocess.run(["update-desktop-database", str(app_dir)], capture_output=True, timeout=15, check=False)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


# ── crash log ─────────────────────────────────────────────────────────────
CRASH_LOG_MAX = 200_000  # bytes; older entries are dropped at start-up


def write_crash_log(text: str) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with CRASH_LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"\n=== {_now()} · {APP_NAME} {APP_VERSION} · Python {sys.version.split()[0]} ===\n{text}")
    except OSError:
        pass


def trim_crash_log() -> None:
    """Keep only the newest part of crash.log so it never grows large."""
    try:
        data = CRASH_LOG.read_bytes()
        if len(data) > CRASH_LOG_MAX:
            CRASH_LOG.write_bytes(data[-CRASH_LOG_MAX:])
    except OSError:
        pass


class CrashNotice(QObject):
    """Records unexpected errors and tells the person once per run. Safe to call from any thread."""
    raised = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.shown = False
        self.raised.connect(self._show, Qt.QueuedConnection)

    def excepthook(self, kind, exc, tb) -> None:
        text = "".join(traceback.format_exception(kind, exc, tb))
        print(text, file=sys.stderr, end="")
        write_crash_log(text)
        self.raised.emit(text)

    def _show(self, text: str) -> None:
        if self.shown or QApplication.instance() is None:
            return
        self.shown = True
        box = QMessageBox(QMessageBox.Warning, "Something went wrong",
                          "ProofMark ran into a problem. It will keep running, but if anything looks "
                          "wrong, close it and open it again.\n\n"
                          f"The details were saved to:\n{CRASH_LOG}\n\n"
                          "If it keeps happening, please attach that file to a new issue on GitHub.",
                          QMessageBox.Ok, QApplication.activeWindow())
        box.setDetailedText(text)
        box.open()


def qt_message(kind, context, message: str) -> None:
    """Qt's own warnings still go to the terminal; serious ones are also kept in crash.log."""
    print(message, file=sys.stderr)
    if kind in (QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
        write_crash_log(f"Qt: {message}\n")


def start_crash_logging() -> CrashNotice:
    """Python errors and hard crashes (inside Qt, rawpy…) are written to crash.log."""
    trim_crash_log()
    notice = CrashNotice()
    sys.excepthook = notice.excepthook
    qInstallMessageHandler(qt_message)
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        fault_file = CRASH_LOG.open("a", encoding="utf-8")
        notice.fault_file = fault_file  # kept open: faulthandler writes to it when the app dies
        faulthandler.enable(file=fault_file, all_threads=True)
    except OSError:
        pass
    return notice


def mark_running() -> bool:
    """Leave a flag while ProofMark is open. Returns True if the last run never removed it (a crash)."""
    crashed = RUNNING_FLAG.exists()
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        RUNNING_FLAG.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError:
        pass
    return crashed


def mark_closed() -> None:
    try:
        RUNNING_FLAG.unlink()
    except OSError:
        pass


def main() -> int:
    if "--version" in sys.argv:
        print(f"{APP_NAME} {version_string(True)}")
        return 0
    cfg = ConfigStore()
    scale = int(cfg.setting("ui_scale"))
    if scale != 100 and "QT_SCALE_FACTOR" not in os.environ:
        os.environ["QT_SCALE_FACTOR"] = f"{scale / 100:.2f}"
    exporting = "--export-icon" in sys.argv
    if exporting:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    kind = install_kind()
    # Identity must be set before QApplication exists: Qt registers the app ID with the
    # desktop portal during start-up, and changing it afterwards fails on Wayland.
    QApplication.setApplicationName("proofmark")
    QApplication.setApplicationVersion(APP_VERSION)
    QApplication.setDesktopFileName(APP_ID if kind in ("flatpak", "system") else "proofmark")
    app = QApplication(sys.argv)
    notice = start_crash_logging()  # noqa: F841  (must live as long as the app)
    # A little quicker than the desktop's double-click time: a Mark-mode click waits this long
    # before zooming (in case a second click makes it a double-click), and Qt uses the same value.
    app.setDoubleClickInterval(max(200, int(QApplication.doubleClickInterval() * 0.8)))
    if exporting:
        i = sys.argv.index("--export-icon")
        out = Path(sys.argv[i + 1]) if i + 1 < len(sys.argv) else Path("proofmark-512.png")
        build_icon_pixmap(512).save(str(out), "PNG")
        print(f"Wrote {out}")
        return 0
    app.setApplicationDisplayName(APP_NAME)
    set_accent(str(cfg.setting("accent")))
    app.setStyleSheet(build_style(str(cfg.setting("font_family")), int(cfg.setting("font_size")), ACCENT_HEX))
    first_time = not cfg.data.get("desktop_shortcut_made", False)
    new_icon = cfg.data.get("icon_rev") != ICON_REV
    if install_desktop_integration(desktop_shortcut=first_time, refresh_icon=new_icon) and (first_time or new_icon):
        cfg.data["desktop_shortcut_made"] = True  # only auto-create once
        cfg.data["icon_rev"] = ICON_REV
        cfg.save()
    app.setWindowIcon(QIcon(build_icon_pixmap(256)))
    win = MainWindow(cfg)
    win.last_run_crashed = mark_running()
    win.showMaximized()  # fills the screen but keeps the title bar (move / resize / close); F11 = true full screen
    QTimer.singleShot(0, win.offer_session_restore)
    QTimer.singleShot(5000, win._auto_update_check)
    # Ctrl+C in the terminal: close the window normally (saves the session and sidecars).
    # Python only sees the signal when it runs some code, so a timer wakes it periodically.
    # Logging out sends SIGTERM: close the same way, so it isn't mistaken for a crash next time.
    signal.signal(signal.SIGINT, lambda *_a: win.close())
    signal.signal(signal.SIGTERM, lambda *_a: (mark_closed(), win.close()))
    wake = QTimer()
    wake.timeout.connect(lambda: None)
    wake.start(250)
    result = app.exec()
    mark_closed()
    return result


if __name__ == "__main__":
    sys.exit(main())
