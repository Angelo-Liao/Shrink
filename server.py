#!/usr/bin/env python3
"""Shrink — 零相依本機離線影片瀏覽器引擎 v0.2.0 (Python 3 標準函式庫)"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import json
import mimetypes
import os
import posixpath
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import unicodedata
import urllib.parse
import webbrowser
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

APP_VERSION = "0.8.1"
HAS_SIPS = sys.platform == "darwin" and shutil.which("sips") is not None
THUMB_MAX_DIM = 560
THUMB_SKIP_BYTES = 120_000  # Files <= 120 KB are already tiny; serve directly
CBZ_EXTS = {".cbz"}
SUBTITLE_EXTS = {".ass", ".ssa", ".srt", ".vtt"}
FONT_EXTS = {".ttf", ".otf", ".woff", ".woff2", ".ttc"}

MP4_CONTAINER_EXTS = {".mp4", ".mov", ".m4v"}
QT_EPOCH_OFFSET = 2082844800  # Seconds between 1904-01-01 and 1970-01-01
ISO_DATE_RE = re.compile(
    rb"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:([+-]\d{2}):?(\d{2})|Z)?"
)
NATURAL_SPLIT_RE = re.compile(r"(\d+)")


def _natural_sort_key(text: str) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in NATURAL_SPLIT_RE.split(text)]


def _decode_subtitle_bytes(raw: bytes) -> str:
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    for enc in ("utf-8", "cp950", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _ass_color_to_css(raw_color: str, fallback: str = "#FFFFFF") -> str:
    s = raw_color.strip().upper()
    if s.startswith("&H"):
        s = s[2:]
    elif s.startswith("H"):
        s = s[1:]
    s = s.rstrip("&")
    if not s:
        return fallback
    try:
        val = int(s, 16)
    except ValueError:
        return fallback
    # ASS format is &HAABBGGRR (AA=00 opaque, FF=transparent)
    r = val & 0xFF
    g = (val >> 8) & 0xFF
    b = (val >> 16) & 0xFF
    a_byte = (val >> 24) & 0xFF if len(s) > 6 else 0
    alpha = round(1.0 - (a_byte / 255.0), 3)
    if alpha >= 0.99:
        return f"rgb({r},{g},{b})"
    return f"rgba({r},{g},{b},{alpha})"


def _parse_ass_time(ts: str) -> float:
    parts = ts.strip().split(":")
    if len(parts) != 3:
        return 0.0
    try:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except ValueError:
        return 0.0


def _parse_srt_time(ts: str) -> float:
    ts = ts.strip().replace(",", ".")
    parts = ts.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
    except ValueError:
        pass
    return 0.0


ASS_TAG_RE = re.compile(r"\{([^}]*)\}")
ASS_ALIGN_RE = re.compile(r"\\an(\d)")
ASS_FN_RE = re.compile(r"\\fn([^\\}]+)")


def parse_subtitle_file(path: Path) -> dict[str, Any]:
    """Parse .ass/.ssa/.srt/.vtt into lightweight structured cues + ASS styles."""
    text = _decode_subtitle_bytes(path.read_bytes())
    ext = path.suffix.lower()
    styles: dict[str, dict[str, Any]] = {}
    cues: list[dict[str, Any]] = []

    if ext in (".ass", ".ssa"):
        section = ""
        style_fields: list[str] = []
        event_fields: list[str] = []

        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(";"):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip().lower()
                continue
            if section in ("v4+ styles", "v4 styles"):
                if line.lower().startswith("format:"):
                    style_fields = [f.strip().lower() for f in line.split(":", 1)[1].split(",")]
                elif line.lower().startswith("style:") and style_fields:
                    vals = [v.strip() for v in line.split(":", 1)[1].split(",", len(style_fields) - 1)]
                    if len(vals) == len(style_fields):
                        row = dict(zip(style_fields, vals))
                        name = row.get("name", "Default")
                        try:
                            align = int(row.get("alignment", "2"))
                        except ValueError:
                            align = 2
                        styles[name] = {
                            "font": row.get("fontname", ""),
                            "color": _ass_color_to_css(row.get("primarycolour", "&H00FFFFFF"), "#FFFFFF"),
                            "outline": _ass_color_to_css(row.get("outlinecolour", "&H00000000"), "#000000"),
                            "bold": row.get("bold", "0") not in ("0", "false", "False", ""),
                            "italic": row.get("italic", "0") not in ("0", "false", "False", ""),
                            "align": align,
                        }
            elif section == "events":
                if line.lower().startswith("format:"):
                    event_fields = [f.strip().lower() for f in line.split(":", 1)[1].split(",")]
                elif line.lower().startswith("dialogue:") and event_fields:
                    vals = line.split(":", 1)[1].split(",", len(event_fields) - 1)
                    if len(vals) != len(event_fields):
                        continue
                    row = dict(zip(event_fields, vals))
                    start = _parse_ass_time(row.get("start", "0:00:00.00"))
                    end = _parse_ass_time(row.get("end", "0:00:00.00"))
                    if end <= start:
                        continue
                    style_name = row.get("style", "Default").strip()
                    if "furigana" in style_name.lower():
                        continue
                    raw_text = row.get("text", "")

                    # Skip ASS vector drawing commands (\p1 ... \p0)
                    if re.search(r"\\p[1-9]", raw_text):
                        continue

                    has_abs_pos = ("\\pos(" in raw_text) or ("\\move(" in raw_text)
                    align_override = None
                    font_override = None
                    for m in ASS_TAG_RE.finditer(raw_text):
                        tag_body = m.group(1)
                        am = ASS_ALIGN_RE.search(tag_body)
                        if am:
                            align_override = int(am.group(1))
                        fm = ASS_FN_RE.search(tag_body)
                        if fm:
                            font_override = fm.group(1).strip()

                    clean = ASS_TAG_RE.sub("", raw_text)
                    clean = clean.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ").strip()
                    if not clean:
                        continue
                    # Skip per-character karaoke/sign explosions with absolute \pos/\move
                    if has_abs_pos and len(clean) <= 2:
                        continue
                    cue: dict[str, Any] = {
                        "s": round(start, 3),
                        "e": round(end, 3),
                        "t": clean,
                        "st": style_name,
                    }
                    if align_override is not None:
                        cue["a"] = align_override
                    if font_override:
                        cue["fn"] = font_override
                    cues.append(cue)
    else:
        # SRT / WebVTT
        blocks = re.split(r"\r?\n\s*\r?\n", text)
        for blk in blocks:
            lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
            if not lines:
                continue
            time_idx = -1
            for i, ln in enumerate(lines):
                if "-->" in ln:
                    time_idx = i
                    break
            if time_idx < 0:
                continue
            t_parts = lines[time_idx].split("-->")
            if len(t_parts) < 2:
                continue
            start = _parse_srt_time(t_parts[0])
            end = _parse_srt_time(t_parts[1].split()[0])
            if end <= start:
                continue
            body = "\n".join(lines[time_idx + 1:])
            body = re.sub(r"<[^>]+>", "", body).strip()
            if body:
                cues.append({"s": round(start, 3), "e": round(end, 3), "t": body, "st": "Default"})

    cues.sort(key=lambda c: (c["s"], c["e"]))
    return {"ok": True, "format": ext.lstrip("."), "styles": styles, "cues": cues}


def _read_jpeg_exif_orientation(app1: bytes) -> int:
    """Parse EXIF orientation tag (1..8) from a JPEG APP1 segment."""
    if len(app1) < 14 or not app1.startswith(b"Exif\x00\x00"):
        return 1
    tiff = app1[6:]
    if len(tiff) < 8:
        return 1
    endian = "<" if tiff[:2] == b"II" else (">" if tiff[:2] == b"MM" else None)
    if endian is None:
        return 1
    ifd_off = struct.unpack(endian + "I", tiff[4:8])[0]
    if ifd_off + 2 > len(tiff):
        return 1
    num_entries = struct.unpack(endian + "H", tiff[ifd_off:ifd_off + 2])[0]
    pos = ifd_off + 2
    for _ in range(min(num_entries, 64)):
        if pos + 12 > len(tiff):
            break
        tag = struct.unpack(endian + "H", tiff[pos:pos + 2])[0]
        if tag == 0x0112:  # Orientation
            return struct.unpack(endian + "H", tiff[pos + 8:pos + 10])[0]
        pos += 12
    return 1


def read_image_dimensions(path: Path) -> tuple[int | None, int | None]:
    """Fast header-only image dimension reader (< 0.1 ms) for JPEG/PNG/GIF/WebP."""
    try:
        with path.open("rb") as fp:
            head = fp.read(65536)
        if len(head) < 24:
            return None, None

        # PNG
        if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
            w, h = struct.unpack(">II", head[16:24])
            return (w, h) if (w > 0 and h > 0) else (None, None)

        # GIF
        if head[:6] in (b"GIF87a", b"GIF89a"):
            w, h = struct.unpack("<HH", head[6:10])
            return (w, h) if (w > 0 and h > 0) else (None, None)

        # WebP
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            chunk = head[12:16]
            if chunk == b"VP8X" and len(head) >= 30:
                w = 1 + int.from_bytes(head[24:27], "little")
                h = 1 + int.from_bytes(head[27:30], "little")
                return w, h
            if chunk == b"VP8 " and len(head) >= 30:
                w = struct.unpack("<H", head[26:28])[0] & 0x3FFF
                h = struct.unpack("<H", head[28:30])[0] & 0x3FFF
                return (w, h) if (w > 0 and h > 0) else (None, None)
            if chunk == b"VP8L" and len(head) >= 25:
                bits = struct.unpack("<I", head[21:25])[0]
                w = (bits & 0x3FFF) + 1
                h = ((bits >> 14) & 0x3FFF) + 1
                return w, h

        # JPEG (with EXIF Orientation support)
        if head[:2] == b"\xff\xd8":
            orientation = 1
            pos = 2
            limit = len(head)
            while pos + 4 <= limit:
                if head[pos] != 0xFF:
                    pos += 1
                    continue
                while pos < limit and head[pos] == 0xFF:
                    pos += 1
                if pos >= limit:
                    break
                marker = head[pos]
                pos += 1
                if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                    continue
                if pos + 2 > limit:
                    break
                seg_len = struct.unpack(">H", head[pos:pos + 2])[0]
                if seg_len < 2 or pos + seg_len > limit:
                    break
                if marker == 0xE1:  # APP1 (only update if EXIF, ignore XMP)
                    app1_data = head[pos + 2:pos + seg_len]
                    if app1_data.startswith(b"Exif\x00\x00"):
                        orientation = _read_jpeg_exif_orientation(app1_data)
                elif marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    if pos + 7 <= limit:
                        h, w = struct.unpack(">HH", head[pos + 3:pos + 7])
                        if w > 0 and h > 0:
                            if orientation in (5, 6, 7, 8):
                                return h, w
                            return w, h
                    break
                pos += seg_len
        return None, None
    except OSError:
        return None, None

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".ogv"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"}
COVER_PRIORITY_STEMS = ("cover", "thumb", "thumbnail", "poster", "folder", "preview")
IGNORED_DIRS = {
    ".git", ".svn", ".hg", ".shrink_covers", ".Trash", ".Trashes",
    ".Spotlight-V100", ".fseventsd", "$RECYCLE.BIN",
    "System Volume Information", "__pycache__", "node_modules",
}

DEFAULT_TAG_GROUPS = {
    "人物": ["同學", "父母", "家人"],
    "主題": ["旅遊", "對自己講的話"],
}

EXTRA_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".ogv": "video/ogg",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttc": "font/collection",
    ".ass": "text/plain; charset=utf-8",
    ".ssa": "text/plain; charset=utf-8",
    ".srt": "text/plain; charset=utf-8",
    ".vtt": "text/vtt; charset=utf-8",
}
for _ext, _mime in EXTRA_MIME_TYPES.items():
    mimetypes.add_type(_mime, _ext)


def _clean_user_path(raw_path: str) -> str:
    s = raw_path.strip()
    if len(s) >= 2 and ((s[0] == s[-1] == '"') or (s[0] == s[-1] == "'")):
        s = s[1:-1].strip()
    return s


def _workspace_name(path: Path) -> str:
    return path.name if path.name else str(path)


def _iter_mp4_boxes(fp: Any, start: int, end: int):
    """Iterate MP4/QuickTime box headers in [start, end) without reading payload bytes."""
    pos = start
    while pos + 8 <= end:
        fp.seek(pos)
        header = fp.read(8)
        if len(header) < 8:
            break
        size, box_type = struct.unpack(">I4s", header)
        header_len = 8
        if size == 1:
            ext = fp.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            header_len = 16
        elif size == 0:
            size = end - pos
        if size < header_len or pos + size > end:
            break
        yield box_type, pos + header_len, pos + size
        pos += size


def _parse_qt_meta_creation_date(meta_bytes: bytes) -> str | None:
    """Extract com.apple.quicktime.creationdate from a QuickTime meta box if present."""
    if b"com.apple.quicktime.creationdate" not in meta_bytes:
        return None
    # Locate keys & ilst sub-boxes inside meta (skip optional 4-byte version/flags)
    keys: list[bytes] = []
    ilst_data: bytes | None = None

    def scan_children(buf: bytes, offset: int) -> None:
        nonlocal ilst_data
        pos = offset
        limit = len(buf)
        while pos + 8 <= limit:
            size, btype = struct.unpack(">I4s", buf[pos:pos + 8])
            if size < 8 or pos + size > limit:
                break
            payload = buf[pos + 8:pos + size]
            if btype == b"keys" and len(payload) >= 8:
                count = struct.unpack(">I", payload[4:8])[0]
                kpos = 8
                for _ in range(min(count, 256)):
                    if kpos + 8 > len(payload):
                        break
                    ksize, _ns = struct.unpack(">I4s", payload[kpos:kpos + 8])
                    if ksize < 8 or kpos + ksize > len(payload):
                        break
                    keys.append(payload[kpos + 8:kpos + ksize])
                    kpos += ksize
            elif btype == b"ilst":
                ilst_data = payload
            pos += size

    # QuickTime meta may or may not have 4-byte fullbox version/flags before children
    scan_children(meta_bytes, 0)
    if not keys and len(meta_bytes) > 4:
        scan_children(meta_bytes, 4)

    if not keys or ilst_data is None:
        return None

    target_idx: int | None = None
    for idx, k in enumerate(keys, start=1):
        if k == b"com.apple.quicktime.creationdate":
            target_idx = idx
            break
    if target_idx is None:
        return None

    pos = 0
    while pos + 8 <= len(ilst_data):
        size, idx_bytes = struct.unpack(">I4s", ilst_data[pos:pos + 8])
        if size < 8 or pos + size > len(ilst_data):
            break
        item_idx = struct.unpack(">I", idx_bytes)[0]
        if item_idx == target_idx:
            item_payload = ilst_data[pos + 8:pos + size]
            m = ISO_DATE_RE.search(item_payload)
            if m:
                d_str = m.group(1).decode("ascii")
                t_str = m.group(2).decode("ascii")
                return f"{d_str} {t_str}"
            break
        pos += size
    return None


def _extract_mp4_recorded_at(path: Path) -> str | None:
    """Fast-seek MP4/MOV/M4V headers to read embedded shooting timestamp (YYYY-MM-DD HH:MM:SS)."""
    try:
        file_size = path.stat().st_size
        if file_size < 16:
            return None
        mvhd_ts: str | None = None
        qt_ts: str | None = None

        with path.open("rb") as fp:
            for btype, bstart, bend in _iter_mp4_boxes(fp, 0, file_size):
                if btype != b"moov":
                    continue
                for ctype, cstart, cend in _iter_mp4_boxes(fp, bstart, bend):
                    if ctype == b"mvhd" and cend - cstart >= 8:
                        fp.seek(cstart)
                        head = fp.read(min(32, cend - cstart))
                        version = head[0]
                        creation_sec = 0
                        if version == 0 and len(head) >= 8:
                            creation_sec = struct.unpack(">I", head[4:8])[0]
                        elif version == 1 and len(head) >= 12:
                            creation_sec = struct.unpack(">Q", head[4:12])[0]
                        if creation_sec > QT_EPOCH_OFFSET:
                            unix_ts = creation_sec - QT_EPOCH_OFFSET
                            # Sanity range: 1990-01-01 to 2100-01-01
                            if 631152000 <= unix_ts <= 4102444800:
                                dt = datetime.datetime.fromtimestamp(unix_ts)
                                mvhd_ts = dt.strftime("%Y-%m-%d %H:%M:%S")
                    elif ctype == b"meta" and (cend - cstart) <= 2_000_000:
                        fp.seek(cstart)
                        qt_ts = _parse_qt_meta_creation_date(fp.read(cend - cstart))
                break

        return qt_ts or mvhd_ts
    except OSError:
        return None


def extract_recorded_info(path: Path, stat: os.stat_result) -> tuple[str, str]:
    """Return (recorded_at 'YYYY-MM-DD HH:MM:SS', source 'metadata'|'file')."""
    if path.suffix.lower() in MP4_CONTAINER_EXTS:
        embedded = _extract_mp4_recorded_at(path)
        if embedded:
            return embedded, "metadata"

    # Fallback: prefer earlier of birthtime (macOS/Windows) and mtime
    ts = stat.st_mtime
    birth = getattr(stat, "st_birthtime", None)
    if isinstance(birth, (int, float)) and birth > 631152000:
        ts = min(ts, birth)
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"), "file"


def pick_native_folder() -> dict[str, Any]:
    """開啟系統原生資料夾選擇視窗，回傳 {ok, path} 或 {ok: False, cancelled/error}。"""
    if sys.platform == "darwin":
        script = 'POSIX path of (choose folder with prompt "選擇 Shrink 影片資料夾")'
        try:
            proc = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=300,
            )
        except FileNotFoundError:
            return {"ok": False, "error": "找不到 osascript，請直接貼上資料夾路徑"}
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "選擇資料夾逾時，請再試一次"}

        if proc.returncode != 0:
            stderr = (proc.stderr or "").strip()
            if "-128" in stderr or "User canceled" in stderr:
                return {"ok": False, "cancelled": True}
            return {"ok": False, "error": stderr or "無法開啟 macOS 資料夾選擇視窗"}

        chosen = proc.stdout.strip()
        if chosen.endswith("/") and len(chosen) > 1:
            chosen = chosen.rstrip("/")
        if not chosen:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": chosen}

    if sys.platform == "win32":
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$dlg.Description = '選擇 Shrink 影片資料夾'; "
            "$dlg.ShowNewFolderButton = $false; "
            "if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { "
            "  Write-Output $dlg.SelectedPath "
            "}"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=300,
            )
        except FileNotFoundError:
            return {"ok": False, "error": "找不到 PowerShell，請直接貼上資料夾路徑"}
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "選擇資料夾逾時，請再試一次"}

        if proc.returncode != 0:
            return {"ok": False, "error": (proc.stderr or "").strip() or "無法開啟 Windows 資料夾選擇視窗"}

        chosen = proc.stdout.strip()
        if not chosen:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": chosen}

    # Linux / 其他平台 fallback
    for cmd in (
        ["zenity", "--file-selection", "--directory", "--title=選擇 Shrink 影片資料夾"],
        ["kdialog", "--getexistingdirectory", str(Path.home())],
    ):
        if shutil.which(cmd[0]):
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
                if proc.returncode == 0 and proc.stdout.strip():
                    return {"ok": True, "path": proc.stdout.strip()}
                return {"ok": False, "cancelled": True}
            except subprocess.TimeoutExpired:
                return {"ok": False, "error": "選擇資料夾逾時"}

    return {"ok": False, "error": "目前作業系統不支援原生資料夾選擇視窗，請直接貼上路徑"}


class LibraryStore:
    """集中管理 shrink_config.json、metadata.json (v2) 與多工作區掃描。"""

    def __init__(self, app_dir: Path, initial_dir: Path | None = None) -> None:
        self.app_dir = app_dir.resolve()
        self.config_path = self.app_dir / "shrink_config.json"
        self.metadata_path = self.app_dir / "metadata.json"
        self.thumb_cache_dir = self.app_dir / ".thumb_cache"
        self._lock = threading.Lock()
        self.active_workspace: Path | None = None
        self._recorded_cache: dict[tuple[str, float, int], tuple[str, str]] = {}
        self._dim_cache: dict[tuple[str, float, int], tuple[int | None, int | None]] = {}
        self._cbz_cache: dict[tuple[str, int, int], list[str]] = {}
        self._sub_cache: dict[tuple[str, int, int], dict[str, Any]] = {}
        self._thumb_sem = threading.Semaphore(6)
        self._thumb_inflight: dict[str, threading.Lock] = {}
        self._thumb_inflight_guard = threading.Lock()

        if initial_dir is not None:
            self.select_workspace(str(initial_dir))
        else:
            self._restore_last_workspace()

    # ── Atomic JSON Helpers ──

    def _write_json_atomic(self, target: Path, data: dict[str, Any]) -> None:
        tmp_path = target.with_suffix(".json.tmp")
        content = json.dumps(data, ensure_ascii=False, indent=2)
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, target)

    # ── shrink_config.json ──

    def _default_config(self) -> dict[str, Any]:
        return {
            "last_workspace": None,
            "workspaces": [],
        }

    def _load_config_unlocked(self) -> dict[str, Any]:
        if not self.config_path.exists():
            return self._default_config()
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return self._default_config()
            last_ws = raw.get("last_workspace")
            if last_ws is not None and not isinstance(last_ws, str):
                last_ws = None
            ws_list = raw.get("workspaces", [])
            if not isinstance(ws_list, list):
                ws_list = []
            cleaned_list: list[dict[str, Any]] = []
            seen_paths: set[str] = set()
            for item in ws_list:
                if isinstance(item, str) and item.strip():
                    p = item.strip()
                    if p not in seen_paths:
                        seen_paths.add(p)
                        cleaned_list.append({"name": _workspace_name(Path(p)), "path": p})
                elif isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                    p = item["path"].strip()
                    if p not in seen_paths:
                        seen_paths.add(p)
                        cleaned_list.append({
                            "name": str(item.get("name") or _workspace_name(Path(p))),
                            "path": p,
                            **({"last_opened": item["last_opened"]} if item.get("last_opened") else {}),
                        })
            return {"last_workspace": last_ws, "workspaces": cleaned_list}
        except (OSError, json.JSONDecodeError):
            return self._default_config()

    def _save_config_unlocked(self, cfg: dict[str, Any]) -> None:
        self._write_json_atomic(self.config_path, cfg)

    def _restore_last_workspace(self) -> None:
        with self._lock:
            cfg = self._load_config_unlocked()
            last_ws = cfg.get("last_workspace")
            if isinstance(last_ws, str) and last_ws.strip():
                candidate = Path(last_ws).expanduser()
                if candidate.exists() and candidate.is_dir():
                    self.active_workspace = candidate.resolve()

    def get_active_root(self) -> Path | None:
        with self._lock:
            ws = self.active_workspace
        if ws is None:
            return None
        if not ws.exists() or not ws.is_dir():
            return None
        return ws

    def select_workspace(self, raw_path: str) -> dict[str, Any]:
        cleaned = _clean_user_path(raw_path)
        if not cleaned:
            raise ValueError("請輸入或選擇資料夾路徑")

        target = Path(cleaned).expanduser()
        if not target.exists():
            raise FileNotFoundError(f"找不到資料夾：{target}")
        if not target.is_dir():
            raise ValueError(f"指定路徑不是資料夾：{target}")

        resolved = target.resolve()
        ws_str = str(resolved)
        ws_entry = {
            "name": _workspace_name(resolved),
            "path": ws_str,
            "last_opened": datetime.datetime.now().isoformat(timespec="seconds"),
        }

        with self._lock:
            cfg = self._load_config_unlocked()
            others = [w for w in cfg["workspaces"] if w.get("path") != ws_str]
            cfg["workspaces"] = [ws_entry, *others][:30]
            cfg["last_workspace"] = ws_str
            self._save_config_unlocked(cfg)
            self.active_workspace = resolved

        payload = self.scan_library()
        payload["ok"] = True
        return payload

    def remove_workspace(self, raw_path: str) -> dict[str, Any]:
        target_str = _clean_user_path(raw_path)
        if not target_str:
            raise ValueError("缺少工作區路徑")

        with self._lock:
            cfg = self._load_config_unlocked()
            cfg["workspaces"] = [w for w in cfg["workspaces"] if w.get("path") != target_str]
            if cfg.get("last_workspace") == target_str:
                cfg["last_workspace"] = cfg["workspaces"][0]["path"] if cfg["workspaces"] else None
            self._save_config_unlocked(cfg)
            remaining = list(cfg["workspaces"])

        return {"ok": True, "workspaces": remaining}

    # ── metadata.json (v2) ──

    def _default_metadata(self) -> dict[str, Any]:
        return {
            "version": 2,
            "tag_groups": {k: list(v) for k, v in DEFAULT_TAG_GROUPS.items()},
            "workspace_tag_groups": {},
            "workspace_settings": {},
            "workspaces": {},
        }

    def load_metadata(self) -> dict[str, Any]:
        with self._lock:
            return self._load_metadata_unlocked()

    def _load_metadata_unlocked(self) -> dict[str, Any]:
        if not self.metadata_path.exists():
            return self._default_metadata()
        try:
            raw = json.loads(self.metadata_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return self._default_metadata()
            tag_groups = raw.get("tag_groups")
            if not isinstance(tag_groups, dict):
                tag_groups = {k: list(v) for k, v in DEFAULT_TAG_GROUPS.items()}
            ws_tag_groups = raw.get("workspace_tag_groups")
            if not isinstance(ws_tag_groups, dict):
                ws_tag_groups = {}
            ws_settings = raw.get("workspace_settings")
            if not isinstance(ws_settings, dict):
                ws_settings = {}
            workspaces = raw.get("workspaces")
            if not isinstance(workspaces, dict):
                workspaces = {}
            return {
                "version": 2,
                "tag_groups": tag_groups,
                "workspace_tag_groups": ws_tag_groups,
                "workspace_settings": ws_settings,
                "workspaces": workspaces,
            }
        except (OSError, json.JSONDecodeError):
            return self._default_metadata()

    def _get_workspace_settings(self, meta: dict[str, Any], ws_key: str) -> dict[str, Any]:
        ws_map = meta.get("workspace_settings", {})
        raw = ws_map.get(ws_key) if isinstance(ws_map, dict) else None
        if not isinstance(raw, dict):
            raw = {}
        return {
            "enable_images": bool(raw.get("enable_images", False)),
            "group_image_folders": bool(raw.get("group_image_folders", False)),
            "enable_cbz": bool(raw.get("enable_cbz", False)),
        }

    def update_workspace_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        video_root = self._require_active_root()
        ws_key = str(video_root)
        with self._lock:
            meta = self._load_metadata_unlocked()
            curr = self._get_workspace_settings(meta, ws_key)
            if "enable_images" in payload:
                curr["enable_images"] = bool(payload["enable_images"])
            if "group_image_folders" in payload:
                curr["group_image_folders"] = bool(payload["group_image_folders"])
            if "enable_cbz" in payload:
                curr["enable_cbz"] = bool(payload["enable_cbz"])
            meta.setdefault("workspace_settings", {})[ws_key] = curr
            self._save_metadata_unlocked(meta)
        result = self.scan_library()
        result["ok"] = True
        return result

    def _get_workspace_tag_groups(self, meta: dict[str, Any], ws_key: str) -> dict[str, list[str]]:
        ws_map = meta.get("workspace_tag_groups", {})
        if isinstance(ws_map, dict) and isinstance(ws_map.get(ws_key), dict):
            return ws_map[ws_key]
        base = meta.get("tag_groups")
        if isinstance(base, dict):
            return {str(k): list(v) for k, v in base.items() if isinstance(v, list)}
        return {k: list(v) for k, v in DEFAULT_TAG_GROUPS.items()}

    def update_workspace_tag_groups(self, raw_groups: Any) -> dict[str, list[str]]:
        video_root = self._require_active_root()
        ws_key = str(video_root)
        if not isinstance(raw_groups, dict):
            raise ValueError("tag_groups 必須為物件格式")

        cleaned: dict[str, list[str]] = {}
        for group_name, tags in raw_groups.items():
            gname = str(group_name).strip()
            if not gname:
                continue
            if not isinstance(tags, list):
                tags = []
            uniq_tags: list[str] = []
            seen: set[str] = set()
            for t in tags:
                s = str(t).strip()
                if s and s not in seen:
                    uniq_tags.append(s)
                    seen.add(s)
            cleaned[gname] = uniq_tags

        with self._lock:
            meta = self._load_metadata_unlocked()
            meta.setdefault("workspace_tag_groups", {})[ws_key] = cleaned
            self._save_metadata_unlocked(meta)

        return cleaned

    def _save_metadata_unlocked(self, data: dict[str, Any]) -> None:
        self._write_json_atomic(self.metadata_path, data)

    def _require_active_root(self) -> Path:
        root = self.get_active_root()
        if root is None:
            raise ValueError("尚未選擇有效的工作區資料夾")
        return root

    # ── Library Scanner ──

    def _rel_posix(self, video_root: Path, path: Path) -> str:
        return path.relative_to(video_root).as_posix()

    def _media_url(self, ws_token: str, rel_posix: str, mtime: float | None = None) -> str:
        encoded = urllib.parse.quote(rel_posix, safe="/")
        if mtime is not None:
            return f"/media/{encoded}?w={ws_token}&v={int(mtime)}"
        return f"/media/{encoded}?w={ws_token}"

    def _thumb_url(self, ws_token: str, rel_posix: str, mtime: float | None = None) -> str:
        encoded = urllib.parse.quote(rel_posix, safe="/")
        if mtime is not None:
            return f"/thumb/{encoded}?w={ws_token}&v={int(mtime)}"
        return f"/thumb/{encoded}?w={ws_token}"

    def _subtitle_url(self, ws_token: str, rel_posix: str, mtime: float) -> str:
        encoded = urllib.parse.quote(rel_posix, safe="/")
        return f"/subtitle/{encoded}?w={ws_token}&v={int(mtime)}"

    def get_parsed_subtitle(self, raw_rel_path: str) -> tuple[dict[str, Any] | None, int]:
        target, status = self.resolve_media_path(raw_rel_path)
        if target is None:
            return None, status
        if target.suffix.lower() not in SUBTITLE_EXTS:
            return None, HTTPStatus.NOT_FOUND
        try:
            st = target.stat()
        except OSError:
            return None, HTTPStatus.NOT_FOUND
        key = (str(target), st.st_mtime_ns, st.st_size)
        cached = self._sub_cache.get(key)
        if cached is not None:
            return cached, HTTPStatus.OK
        parsed = parse_subtitle_file(target)
        self._sub_cache[key] = parsed
        return parsed, HTTPStatus.OK

    def _cbz_page_url(self, ws_token: str, rel_cbz: str, inner_name: str, mtime: float) -> str:
        enc_cbz = urllib.parse.quote(rel_cbz, safe="/")
        enc_p = urllib.parse.quote(inner_name, safe="")
        return f"/cbz/{enc_cbz}?w={ws_token}&v={int(mtime)}&p={enc_p}"

    def _cbz_thumb_url(self, ws_token: str, rel_cbz: str, inner_name: str, mtime: float) -> str:
        enc_cbz = urllib.parse.quote(rel_cbz, safe="/")
        enc_p = urllib.parse.quote(inner_name, safe="")
        return f"/cbz-thumb/{enc_cbz}?w={ws_token}&v={int(mtime)}&p={enc_p}"

    def _list_cbz_pages_cached(self, cbz_path: Path, stat: os.stat_result) -> list[str]:
        key = (str(cbz_path), stat.st_mtime_ns, stat.st_size)
        cached = self._cbz_cache.get(key)
        if cached is not None:
            return cached
        pages: list[str] = []
        try:
            with zipfile.ZipFile(cbz_path, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    name = info.filename
                    if name.startswith("__MACOSX/"):
                        continue
                    base = posixpath.basename(name)
                    if not base or base.startswith(".") or base.startswith("._"):
                        continue
                    ext = posixpath.splitext(base)[1].lower()
                    if ext in IMAGE_EXTS:
                        pages.append(name)
        except (OSError, zipfile.BadZipFile):
            pages = []
        pages.sort(key=_natural_sort_key)
        self._cbz_cache[key] = pages
        return pages

    def read_cbz_page(self, raw_rel_cbz: str, inner_name: str) -> tuple[bytes | None, str, int]:
        """Read a single image entry from a .cbz archive without extracting to disk."""
        target, status_code = self.resolve_media_path(raw_rel_cbz)
        if target is None or target.suffix.lower() not in CBZ_EXTS:
            return None, "application/octet-stream", status_code if target is None else HTTPStatus.NOT_FOUND
        if not inner_name:
            return None, "application/octet-stream", HTTPStatus.BAD_REQUEST
        try:
            with zipfile.ZipFile(target, "r") as zf:
                data = zf.read(inner_name)
        except (KeyError, OSError, zipfile.BadZipFile):
            return None, "application/octet-stream", HTTPStatus.NOT_FOUND
        ext = posixpath.splitext(inner_name)[1].lower()
        mime = EXTRA_MIME_TYPES.get(ext) or mimetypes.guess_type(inner_name)[0] or "image/jpeg"
        return data, mime, HTTPStatus.OK

    def get_or_create_cbz_thumbnail(self, raw_rel_cbz: str, inner_name: str) -> tuple[bytes | None, str, int]:
        """Return a fast SSD-cached ~25KB JPEG thumbnail for a page inside a .cbz archive."""
        target, status_code = self.resolve_media_path(raw_rel_cbz)
        if target is None or target.suffix.lower() not in CBZ_EXTS:
            return None, "image/jpeg", status_code if target is None else HTTPStatus.NOT_FOUND
        try:
            stat = target.stat()
        except OSError:
            return None, "image/jpeg", HTTPStatus.NOT_FOUND

        cache_key = hashlib.sha1(
            f"cbz|{target}|{stat.st_mtime_ns}|{stat.st_size}|{inner_name}|{THUMB_MAX_DIM}".encode("utf-8")
        ).hexdigest()[:24]
        cached_path = self.thumb_cache_dir / f"{cache_key}.jpg"
        if cached_path.exists():
            try:
                return cached_path.read_bytes(), "image/jpeg", HTTPStatus.OK
            except OSError:
                pass

        raw_bytes, mime, code = self.read_cbz_page(raw_rel_cbz, inner_name)
        if raw_bytes is None:
            return None, mime, code

        ext = posixpath.splitext(inner_name)[1].lower()
        if not HAS_SIPS or ext == ".gif" or len(raw_bytes) <= THUMB_SKIP_BYTES:
            return raw_bytes, mime, HTTPStatus.OK

        with self._thumb_inflight_guard:
            key_lock = self._thumb_inflight.get(cache_key)
            if key_lock is None:
                key_lock = threading.Lock()
                self._thumb_inflight[cache_key] = key_lock

        with key_lock:
            if cached_path.exists():
                try:
                    return cached_path.read_bytes(), "image/jpeg", HTTPStatus.OK
                except OSError:
                    pass
            self.thumb_cache_dir.mkdir(parents=True, exist_ok=True)
            tid = threading.get_ident()
            src_tmp = self.thumb_cache_dir / f"{cache_key}.{tid}.src{ext or '.jpg'}"
            out_tmp = self.thumb_cache_dir / f"{cache_key}.{tid}.out.jpg"
            try:
                src_tmp.write_bytes(raw_bytes)
                with self._thumb_sem:
                    proc = subprocess.run(
                        [
                            "/usr/bin/sips",
                            "-Z", str(THUMB_MAX_DIM),
                            "-s", "format", "jpeg",
                            "-s", "formatOptions", "76",
                            str(src_tmp),
                            "--out", str(out_tmp),
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=15,
                    )
                if proc.returncode == 0 and out_tmp.exists() and out_tmp.stat().st_size > 0:
                    os.replace(out_tmp, cached_path)
                    return cached_path.read_bytes(), "image/jpeg", HTTPStatus.OK
            except (OSError, subprocess.TimeoutExpired):
                pass
            finally:
                for p in (src_tmp, out_tmp):
                    if p.exists():
                        try:
                            p.unlink()
                        except OSError:
                            pass
        return raw_bytes, mime, HTTPStatus.OK

    def _get_image_dims_cached(self, path: Path, stat: os.stat_result) -> tuple[int | None, int | None]:
        key = (str(path), stat.st_mtime, stat.st_size)
        cached = self._dim_cache.get(key)
        if cached is not None:
            return cached
        dims = read_image_dimensions(path)
        self._dim_cache[key] = dims
        return dims

    def get_or_create_thumbnail(self, raw_rel_path: str) -> tuple[Path | None, int]:
        """Return a fast ~25KB cached JPEG thumbnail path (or original if tiny/unsupported)."""
        target, status_code = self.resolve_media_path(raw_rel_path)
        if target is None:
            return None, status_code

        try:
            stat = target.stat()
        except OSError:
            return None, HTTPStatus.NOT_FOUND

        suffix = target.suffix.lower()
        if not HAS_SIPS or suffix == ".gif" or stat.st_size <= THUMB_SKIP_BYTES:
            return target, HTTPStatus.OK

        cache_key = hashlib.sha1(
            f"{target}|{stat.st_mtime_ns}|{stat.st_size}|{THUMB_MAX_DIM}".encode("utf-8")
        ).hexdigest()[:24]
        cached_path = self.thumb_cache_dir / f"{cache_key}.jpg"
        if cached_path.exists():
            return cached_path, HTTPStatus.OK

        with self._thumb_inflight_guard:
            key_lock = self._thumb_inflight.get(cache_key)
            if key_lock is None:
                key_lock = threading.Lock()
                self._thumb_inflight[cache_key] = key_lock

        with key_lock:
            if cached_path.exists():
                return cached_path, HTTPStatus.OK
            self.thumb_cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.thumb_cache_dir / f"{cache_key}.{threading.get_ident()}.tmp.jpg"
            with self._thumb_sem:
                try:
                    proc = subprocess.run(
                        [
                            "/usr/bin/sips",
                            "-Z", str(THUMB_MAX_DIM),
                            "-s", "format", "jpeg",
                            "-s", "formatOptions", "76",
                            str(target),
                            "--out", str(tmp_path),
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=15,
                    )
                    if proc.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
                        os.replace(tmp_path, cached_path)
                        return cached_path, HTTPStatus.OK
                except (OSError, subprocess.TimeoutExpired):
                    pass
                finally:
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
            return target, HTTPStatus.OK

    def _pick_folder_cover(self, images: list[Path], video_stem: str) -> Path | None:
        if not images:
            return None
        lower_stem = video_stem.lower()
        for img in images:
            if img.stem.lower() == lower_stem:
                return img
        for priority in COVER_PRIORITY_STEMS:
            for img in images:
                if img.stem.lower().startswith(priority):
                    return img
        return sorted(images, key=lambda p: p.name.lower())[0]

    def _build_fallback_meta_index(
        self, meta: dict[str, Any], current_ws_key: str
    ) -> dict[tuple[str, str], list[tuple[int, dict[str, Any]]]]:
        """Index user-edited metadata by (kind, lowercase_basename) so moving folders preserves titles/tags."""
        index: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = {}
        all_ws = meta.get("workspaces", {})
        if not isinstance(all_ws, dict):
            return index

        for ws_k, bucket in all_ws.items():
            if not isinstance(bucket, dict):
                continue
            for stored_id, entry in bucket.items():
                if not isinstance(entry, dict) or not isinstance(stored_id, str):
                    continue
                has_user_edit = bool(
                    (isinstance(entry.get("title"), str) and entry["title"].strip())
                    or (isinstance(entry.get("description"), str) and entry["description"].strip())
                    or (isinstance(entry.get("tags"), list) and len(entry["tags"]) > 0)
                    or (isinstance(entry.get("custom_date"), str) and entry["custom_date"].strip())
                )
                if not has_user_edit:
                    continue

                if stored_id.startswith("cbz:"):
                    kind, raw_rel = "cbz", stored_id[4:]
                elif stored_id.startswith("comic:"):
                    kind, raw_rel = "comic", stored_id[6:]
                elif stored_id.startswith("photo:"):
                    kind, raw_rel = "photo", stored_id[6:]
                else:
                    kind, raw_rel = "video", stored_id

                base = posixpath.basename(raw_rel).lower()
                if not base:
                    continue
                score = (10 if has_user_edit else 0) + (2 if ws_k == current_ws_key else 0)
                index.setdefault((kind, base), []).append((score, entry))

        for lst in index.values():
            lst.sort(key=lambda x: x[0], reverse=True)
        return index

    def _resolve_entry_meta(
        self,
        videos_meta: dict[str, Any],
        fallback_index: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]],
        item_id: str,
        kind: str,
        basename: str,
        size_bytes: int | None = None,
    ) -> dict[str, Any]:
        exact = videos_meta.get(item_id)
        if not isinstance(exact, dict):
            exact = {}
        has_exact_edit = bool(
            (isinstance(exact.get("title"), str) and exact["title"].strip())
            or (isinstance(exact.get("description"), str) and exact["description"].strip())
            or (isinstance(exact.get("tags"), list) and len(exact["tags"]) > 0)
            or (isinstance(exact.get("custom_date"), str) and exact["custom_date"].strip())
        )
        if has_exact_edit:
            return exact

        cands = fallback_index.get((kind, basename.lower()))
        if not cands:
            return exact

        chosen = cands[0][1]
        if size_bytes is not None and len(cands) > 1:
            for _sc, cand in cands:
                if cand.get("_size") == size_bytes:
                    chosen = cand
                    break

        merged = dict(chosen)
        merged.pop("cover", None)  # Never reuse an old relative cover path blindly
        for k, v in exact.items():
            if v not in (None, "", []):
                merged[k] = v
        return merged

    def scan_library(self) -> dict[str, Any]:
        with self._lock:
            cfg = self._load_config_unlocked()
            meta = self._load_metadata_unlocked()
            active_ws = self.active_workspace

        workspaces_list = cfg.get("workspaces", [])
        tag_groups = meta.get("tag_groups", DEFAULT_TAG_GROUPS)

        if active_ws is None or not active_ws.exists() or not active_ws.is_dir():
            return {
                "ok": True,
                "needs_workspace": True,
                "workspace": None,
                "workspaces": workspaces_list,
                "settings": {"enable_images": False, "group_image_folders": False, "enable_cbz": False},
                "tag_groups": tag_groups,
                "videos": [],
            }

        video_root = active_ws
        ws_key = str(video_root)
        ws_token = hashlib.sha1(ws_key.encode("utf-8")).hexdigest()[:8]
        ws_tag_groups = self._get_workspace_tag_groups(meta, ws_key)
        ws_settings = self._get_workspace_settings(meta, ws_key)
        enable_images = bool(ws_settings.get("enable_images", False))
        group_image_folders = bool(ws_settings.get("group_image_folders", False))
        enable_cbz = bool(ws_settings.get("enable_cbz", False))
        videos_meta = meta.get("workspaces", {}).get(ws_key, {})
        if not isinstance(videos_meta, dict):
            videos_meta = {}
        fallback_index = self._build_fallback_meta_index(meta, ws_key)

        items: list[dict[str, Any]] = []

        for current_root, dirnames, filenames in os.walk(video_root):
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d not in IGNORED_DIRS
            )
            folder = Path(current_root)
            is_root = folder == video_root

            visible_files = [
                folder / f
                for f in filenames
                if not f.startswith(".") and not f.startswith("._")
            ]
            video_files = sorted(
                [p for p in visible_files if p.suffix.lower() in VIDEO_EXTS],
                key=lambda p: _natural_sort_key(p.name),
            )
            image_files = sorted(
                [p for p in visible_files if p.suffix.lower() in IMAGE_EXTS],
                key=lambda p: _natural_sort_key(p.name),
            )
            cbz_files = sorted(
                [p for p in visible_files if p.suffix.lower() in CBZ_EXTS],
                key=lambda p: _natural_sort_key(p.name),
            )
            subtitle_files = sorted(
                [p for p in visible_files if p.suffix.lower() in SUBTITLE_EXTS],
                key=lambda p: p.name.lower(),
            )
            if not video_files and (not enable_images or not image_files) and (not enable_cbz or not cbz_files):
                continue

            # Discover font files in same folder or Fonts/ subfolder (only if folder has videos & subtitles)
            folder_fonts: list[dict[str, str]] = []
            if video_files and subtitle_files:
                font_candidates: list[Path] = [
                    p for p in visible_files if p.suffix.lower() in FONT_EXTS
                ]
                for sub_name in ("Fonts", "fonts", "Font", "font"):
                    fdir = folder / sub_name
                    if fdir.exists() and fdir.is_dir():
                        try:
                            for fp in sorted(fdir.iterdir(), key=lambda x: x.name.lower()):
                                if fp.is_file() and not fp.name.startswith(".") and not fp.name.startswith("._") and fp.suffix.lower() in FONT_EXTS:
                                    font_candidates.append(fp)
                        except OSError:
                            pass
                for fp in font_candidates:
                    try:
                        fst = fp.stat()
                        frel = self._rel_posix(video_root, fp)
                        folder_fonts.append({
                            "name": fp.stem,
                            "filename": fp.name,
                            "url": self._media_url(ws_token, frel, fst.st_mtime),
                        })
                    except OSError:
                        continue

            used_cover_paths: set[Path] = set()

            for vf in video_files:
                try:
                    stat = vf.stat()
                except OSError:
                    continue

                rel_id = self._rel_posix(video_root, vf)
                file_date = datetime.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d")
                cache_key = (str(vf), stat.st_mtime, stat.st_size)
                cached_rec = self._recorded_cache.get(cache_key)
                if cached_rec is None:
                    cached_rec = extract_recorded_info(vf, stat)
                    self._recorded_cache[cache_key] = cached_rec
                recorded_at, recorded_source = cached_rec
                recorded_date = recorded_at[:10]

                entry_meta = self._resolve_entry_meta(
                    videos_meta, fallback_index, rel_id, "video", vf.name, stat.st_size
                )

                cover_path: Path | None = None
                saved_cover = entry_meta.get("cover")
                if isinstance(saved_cover, str) and saved_cover:
                    candidate = (video_root / saved_cover).resolve()
                    if candidate.exists() and candidate.is_file():
                        try:
                            candidate.relative_to(video_root)
                            cover_path = candidate
                        except ValueError:
                            cover_path = None

                if cover_path is None:
                    if is_root:
                        for img in image_files:
                            if img.stem.lower() == vf.stem.lower():
                                cover_path = img
                                break
                    else:
                        if len(video_files) == 1:
                            cover_path = self._pick_folder_cover(image_files, vf.stem)
                        else:
                            same_name = [
                                img for img in image_files if img.stem.lower() == vf.stem.lower()
                            ]
                            if same_name:
                                cover_path = same_name[0]
                            elif len(image_files) == 1:
                                cover_path = image_files[0]

                if cover_path is not None:
                    used_cover_paths.add(cover_path.resolve())

                default_title = (
                    folder.name if (not is_root and len(video_files) == 1) else vf.stem
                )
                title = (
                    entry_meta.get("title")
                    if isinstance(entry_meta.get("title"), str) and entry_meta.get("title").strip()
                    else default_title
                )
                custom_date = entry_meta.get("custom_date")
                display_date = (
                    custom_date
                    if isinstance(custom_date, str) and custom_date.strip()
                    else file_date
                )
                tags = entry_meta.get("tags", [])
                if not isinstance(tags, list):
                    tags = []
                tags = [str(t).strip() for t in tags if str(t).strip()]

                duration = entry_meta.get("duration")
                if not isinstance(duration, (int, float)) or duration <= 0:
                    duration = None

                width = entry_meta.get("width")
                height = entry_meta.get("height")
                if not isinstance(width, int) or width <= 0:
                    width = None
                if not isinstance(height, int) or height <= 0:
                    height = None

                cover_url = None
                thumb_url = None
                if cover_path is not None:
                    try:
                        cover_mtime = cover_path.stat().st_mtime
                        cover_rel = self._rel_posix(video_root, cover_path)
                        cover_url = self._media_url(ws_token, cover_rel, cover_mtime)
                        thumb_url = self._thumb_url(ws_token, cover_rel, cover_mtime)
                    except OSError:
                        cover_url = None
                        thumb_url = None

                matched_subs: list[dict[str, str]] = []
                if subtitle_files:
                    v_stem_l = vf.stem.lower()
                    v_prefix_l = v_stem_l + "."
                    for sf in subtitle_files:
                        s_stem_l = sf.stem.lower()
                        if s_stem_l == v_stem_l or s_stem_l.startswith(v_prefix_l):
                            try:
                                sst = sf.stat()
                                srel = self._rel_posix(video_root, sf)
                                suffix_lbl = sf.stem[len(vf.stem) + 1:] if len(sf.stem) > len(vf.stem) else ""
                                matched_subs.append({
                                    "label": suffix_lbl or sf.suffix.lstrip(".").upper(),
                                    "filename": sf.name,
                                    "format": sf.suffix.lstrip(".").lower(),
                                    "url": self._subtitle_url(ws_token, srel, sst.st_mtime),
                                })
                            except OSError:
                                continue

                items.append(
                    {
                        "id": rel_id,
                        "media_type": "video",
                        "title": title,
                        "default_title": default_title,
                        "filename": vf.name,
                        "folder": "" if is_root else self._rel_posix(video_root, folder),
                        "video_url": self._media_url(ws_token, rel_id),
                        "cover_url": cover_url,
                        "thumb_url": thumb_url,
                        "has_cover": cover_url is not None,
                        "subtitles": matched_subs,
                        "fonts": folder_fonts if matched_subs else [],
                        "date": display_date,
                        "file_date": file_date,
                        "recorded_at": recorded_at,
                        "recorded_date": recorded_date,
                        "recorded_source": recorded_source,
                        "size_bytes": stat.st_size,
                        "duration": duration,
                        "width": width,
                        "height": height,
                        "tags": tags,
                        "description": str(entry_meta.get("description", "")),
                    }
                )

            if enable_images and image_files:
                remaining_images = [
                    img for img in image_files if img.resolve() not in used_cover_paths
                ]
                if not is_root and group_image_folders and remaining_images:
                    rel_folder = self._rel_posix(video_root, folder)
                    comic_id = f"comic:{rel_folder}"
                    entry_meta = self._resolve_entry_meta(
                        videos_meta, fallback_index, comic_id, "comic", folder.name
                    )

                    pages: list[dict[str, str]] = []
                    total_bytes = 0
                    latest_mtime = 0.0
                    for img in remaining_images:
                        try:
                            st = img.stat()
                        except OSError:
                            continue
                        total_bytes += st.st_size
                        if st.st_mtime > latest_mtime:
                            latest_mtime = st.st_mtime
                        rel_img = self._rel_posix(video_root, img)
                        pages.append({
                            "name": img.name,
                            "rel": rel_img,
                            "url": self._media_url(ws_token, rel_img, st.st_mtime),
                        })

                    if pages:
                        file_date = datetime.datetime.fromtimestamp(latest_mtime).strftime("%Y-%m-%d")
                        recorded_at = datetime.datetime.fromtimestamp(latest_mtime).strftime("%Y-%m-%d %H:%M:%S")
                        cover_img_path = remaining_images[0]
                        saved_cover = entry_meta.get("cover")
                        if isinstance(saved_cover, str) and saved_cover:
                            cand = (video_root / saved_cover).resolve()
                            if cand.exists() and cand.is_file():
                                try:
                                    cand.relative_to(video_root)
                                    cover_img_path = cand
                                except ValueError:
                                    pass
                        else:
                            for img in remaining_images:
                                if img.stem.lower() in ("cover", "thumb", "folder"):
                                    cover_img_path = img
                                    break

                        try:
                            cov_st = cover_img_path.stat()
                            cov_rel = self._rel_posix(video_root, cover_img_path)
                            cover_url = self._media_url(ws_token, cov_rel, cov_st.st_mtime)
                            thumb_url = self._thumb_url(ws_token, cov_rel, cov_st.st_mtime)
                            cov_w, cov_h = self._get_image_dims_cached(cover_img_path, cov_st)
                        except OSError:
                            cover_url = pages[0]["url"]
                            thumb_url = pages[0]["url"]
                            cov_w, cov_h = None, None

                        default_title = folder.name
                        title = (
                            entry_meta.get("title")
                            if isinstance(entry_meta.get("title"), str) and entry_meta.get("title").strip()
                            else default_title
                        )
                        custom_date = entry_meta.get("custom_date")
                        display_date = (
                            custom_date
                            if isinstance(custom_date, str) and custom_date.strip()
                            else file_date
                        )
                        tags = entry_meta.get("tags", [])
                        if not isinstance(tags, list):
                            tags = []
                        tags = [str(t).strip() for t in tags if str(t).strip()]

                        items.append(
                            {
                                "id": comic_id,
                                "media_type": "comic",
                                "title": title,
                                "default_title": default_title,
                                "filename": folder.name,
                                "folder": rel_folder,
                                "video_url": None,
                                "cover_url": cover_url,
                                "thumb_url": thumb_url,
                                "has_cover": True,
                                "page_count": len(pages),
                                "pages": pages,
                                "date": display_date,
                                "file_date": file_date,
                                "recorded_at": recorded_at,
                                "recorded_date": file_date,
                                "recorded_source": "file",
                                "size_bytes": total_bytes,
                                "duration": None,
                                "width": cov_w,
                                "height": cov_h,
                                "tags": tags,
                                "description": str(entry_meta.get("description", "")),
                            }
                        )
                elif remaining_images:
                    rel_folder_str = "" if is_root else self._rel_posix(video_root, folder)
                    for img in remaining_images:
                        try:
                            st = img.stat()
                        except OSError:
                            continue
                        rel_img = self._rel_posix(video_root, img)
                        photo_id = f"photo:{rel_img}"
                        entry_meta = self._resolve_entry_meta(
                            videos_meta, fallback_index, photo_id, "photo", img.name, st.st_size
                        )
                        file_date = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d")
                        recorded_at = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                        img_url = self._media_url(ws_token, rel_img, st.st_mtime)
                        thumb_url = self._thumb_url(ws_token, rel_img, st.st_mtime)
                        img_w, img_h = self._get_image_dims_cached(img, st)
                        default_title = img.stem
                        title = (
                            entry_meta.get("title")
                            if isinstance(entry_meta.get("title"), str) and entry_meta.get("title").strip()
                            else default_title
                        )
                        custom_date = entry_meta.get("custom_date")
                        display_date = (
                            custom_date
                            if isinstance(custom_date, str) and custom_date.strip()
                            else file_date
                        )
                        tags = entry_meta.get("tags", [])
                        if not isinstance(tags, list):
                            tags = []
                        tags = [str(t).strip() for t in tags if str(t).strip()]

                        items.append(
                            {
                                "id": photo_id,
                                "media_type": "photo",
                                "title": title,
                                "default_title": default_title,
                                "filename": img.name,
                                "folder": rel_folder_str,
                                "video_url": None,
                                "cover_url": img_url,
                                "thumb_url": thumb_url,
                                "image_url": img_url,
                                "has_cover": True,
                                "page_count": 1,
                                "date": display_date,
                                "file_date": file_date,
                                "recorded_at": recorded_at,
                                "recorded_date": file_date,
                                "recorded_source": "file",
                                "size_bytes": st.st_size,
                                "duration": None,
                                "width": img_w,
                                "height": img_h,
                                "tags": tags,
                                "description": str(entry_meta.get("description", "")),
                            }
                        )

            if enable_cbz and cbz_files:
                for cbz_path in cbz_files:
                    try:
                        st = cbz_path.stat()
                    except OSError:
                        continue
                    inner_pages = self._list_cbz_pages_cached(cbz_path, st)
                    if not inner_pages:
                        continue
                    rel_cbz = self._rel_posix(video_root, cbz_path)
                    cbz_id = f"cbz:{rel_cbz}"
                    entry_meta = self._resolve_entry_meta(
                        videos_meta, fallback_index, cbz_id, "cbz", cbz_path.name, st.st_size
                    )

                    pages = [
                        {
                            "name": posixpath.basename(inner),
                            "rel": inner,
                            "url": self._cbz_page_url(ws_token, rel_cbz, inner, st.st_mtime),
                        }
                        for inner in inner_pages
                    ]

                    cover_inner = inner_pages[0]
                    saved_cover = entry_meta.get("cover")
                    if isinstance(saved_cover, str) and saved_cover in inner_pages:
                        cover_inner = saved_cover
                    else:
                        for inner in inner_pages:
                            stem = posixpath.splitext(posixpath.basename(inner))[0].lower()
                            if stem in ("cover", "thumb", "folder"):
                                cover_inner = inner
                                break

                    file_date = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d")
                    recorded_at = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                    default_title = cbz_path.stem
                    title = (
                        entry_meta.get("title")
                        if isinstance(entry_meta.get("title"), str) and entry_meta.get("title").strip()
                        else default_title
                    )
                    custom_date = entry_meta.get("custom_date")
                    display_date = (
                        custom_date
                        if isinstance(custom_date, str) and custom_date.strip()
                        else file_date
                    )
                    tags = entry_meta.get("tags", [])
                    if not isinstance(tags, list):
                        tags = []
                    tags = [str(t).strip() for t in tags if str(t).strip()]

                    items.append(
                        {
                            "id": cbz_id,
                            "media_type": "comic",
                            "is_cbz": True,
                            "title": title,
                            "default_title": default_title,
                            "filename": cbz_path.name,
                            "folder": "" if is_root else self._rel_posix(video_root, folder),
                            "video_url": None,
                            "cover_url": self._cbz_page_url(ws_token, rel_cbz, cover_inner, st.st_mtime),
                            "thumb_url": self._cbz_thumb_url(ws_token, rel_cbz, cover_inner, st.st_mtime),
                            "has_cover": True,
                            "page_count": len(pages),
                            "pages": pages,
                            "date": display_date,
                            "file_date": file_date,
                            "recorded_at": recorded_at,
                            "recorded_date": file_date,
                            "recorded_source": "file",
                            "size_bytes": st.st_size,
                            "duration": None,
                            "width": None,
                            "height": None,
                            "tags": tags,
                            "description": str(entry_meta.get("description", "")),
                        }
                    )

        items.sort(key=lambda x: (x["date"], x["title"].lower()), reverse=True)
        return {
            "ok": True,
            "needs_workspace": False,
            "workspace": {
                "name": _workspace_name(video_root),
                "path": ws_key,
            },
            "workspaces": workspaces_list,
            "settings": ws_settings,
            "tag_groups": ws_tag_groups,
            "videos": items,
        }

    # ── Video Metadata Mutations ──

    def update_video(self, payload: dict[str, Any]) -> dict[str, Any]:
        video_root = self._require_active_root()
        ws_key = str(video_root)
        video_id = str(payload.get("id", "")).strip()
        if not video_id:
            raise ValueError("缺少影片 id")

        with self._lock:
            meta = self._load_metadata_unlocked()
            ws_bucket = meta["workspaces"].setdefault(ws_key, {})
            entry = ws_bucket.setdefault(video_id, {})

            if "title" in payload:
                entry["title"] = str(payload["title"]).strip()
            if "description" in payload:
                entry["description"] = str(payload["description"])
            if "custom_date" in payload:
                entry["custom_date"] = str(payload["custom_date"]).strip()
            if "tags" in payload and isinstance(payload["tags"], list):
                clean_tags: list[str] = []
                seen: set[str] = set()
                for t in payload["tags"]:
                    s = str(t).strip()
                    if s and s not in seen:
                        clean_tags.append(s)
                        seen.add(s)
                entry["tags"] = clean_tags

            # Store file size hint to disambiguate identical filenames if moved later
            raw_rel = video_id
            for pref in ("cbz:", "photo:", "comic:"):
                if raw_rel.startswith(pref):
                    raw_rel = raw_rel[len(pref):]
                    break
            try:
                p = (video_root / raw_rel).resolve()
                if p.exists() and p.is_file():
                    entry["_size"] = p.stat().st_size
            except OSError:
                pass

            self._save_metadata_unlocked(meta)
            return entry

    def cache_duration(
        self,
        video_id: str,
        duration: float = 0.0,
        width: int | None = None,
        height: int | None = None,
    ) -> None:
        if not video_id:
            return
        has_dur = isinstance(duration, (int, float)) and duration > 0
        has_res = (
            isinstance(width, int) and width > 0
            and isinstance(height, int) and height > 0
        )
        if not has_dur and not has_res:
            return
        video_root = self.get_active_root()
        if video_root is None:
            return
        ws_key = str(video_root)

        with self._lock:
            meta = self._load_metadata_unlocked()
            ws_bucket = meta["workspaces"].setdefault(ws_key, {})
            entry = ws_bucket.setdefault(video_id, {})
            if has_dur:
                entry["duration"] = round(float(duration), 2)
            if has_res:
                entry["width"] = int(width)
                entry["height"] = int(height)
            self._save_metadata_unlocked(meta)

    def save_cover(self, video_id: str, image_data: str) -> str:
        video_root = self._require_active_root()
        ws_key = str(video_root)
        ws_token = hashlib.sha1(ws_key.encode("utf-8")).hexdigest()[:8]

        normalized_id = posixpath.normpath("/" + video_id).lstrip("/")
        video_path = (video_root / normalized_id).resolve()
        try:
            video_path.relative_to(video_root)
        except ValueError as exc:
            raise ValueError("無效的影片路徑") from exc
        if not video_path.exists() or not video_path.is_file():
            raise FileNotFoundError("找不到指定的影片檔案")

        if "," in image_data:
            _, b64_part = image_data.split(",", 1)
        else:
            b64_part = image_data
        raw_bytes = base64.b64decode(b64_part)

        parent = video_path.parent
        if parent == video_root:
            covers_dir = video_root / ".shrink_covers"
            covers_dir.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha1(video_id.encode("utf-8")).hexdigest()[:12]
            target = covers_dir / f"{digest}.jpg"
        else:
            sibling_videos = [
                p for p in parent.iterdir()
                if p.is_file()
                and not p.name.startswith(".")
                and not p.name.startswith("._")
                and p.suffix.lower() in VIDEO_EXTS
            ]
            target = parent / (
                "cover.jpg" if len(sibling_videos) <= 1 else f"{video_path.stem}_cover.jpg"
            )

        tmp_target = target.with_suffix(".jpg.tmp")
        tmp_target.write_bytes(raw_bytes)
        os.replace(tmp_target, target)

        rel_cover = self._rel_posix(video_root, target)
        with self._lock:
            meta = self._load_metadata_unlocked()
            ws_bucket = meta["workspaces"].setdefault(ws_key, {})
            entry = ws_bucket.setdefault(video_id, {})
            entry["cover"] = rel_cover
            self._save_metadata_unlocked(meta)

        return self._media_url(ws_token, rel_cover, target.stat().st_mtime)

    def set_comic_cover(self, comic_id: str, cover_rel: str) -> str:
        video_root = self._require_active_root()
        ws_key = str(video_root)
        ws_token = hashlib.sha1(ws_key.encode("utf-8")).hexdigest()[:8]
        if not comic_id or not cover_rel:
            raise ValueError("缺少漫畫 id 或封面路徑")

        if comic_id.startswith("cbz:"):
            rel_cbz = comic_id[len("cbz:"):]
            target, status = self.resolve_media_path(rel_cbz)
            if target is None or status != HTTPStatus.OK:
                raise FileNotFoundError("找不到指定的 CBZ 檔案")
            st = target.stat()
            inner_pages = self._list_cbz_pages_cached(target, st)
            if cover_rel not in inner_pages:
                raise FileNotFoundError("CBZ 內找不到指定的封面頁面")
            with self._lock:
                meta = self._load_metadata_unlocked()
                ws_bucket = meta["workspaces"].setdefault(ws_key, {})
                entry = ws_bucket.setdefault(comic_id, {})
                entry["cover"] = cover_rel
                self._save_metadata_unlocked(meta)
            return self._cbz_thumb_url(ws_token, rel_cbz, cover_rel, st.st_mtime)

        normalized = posixpath.normpath("/" + cover_rel).lstrip("/")
        target = (video_root / normalized).resolve()
        try:
            target.relative_to(video_root)
        except ValueError as exc:
            raise ValueError("無效的封面路徑") from exc
        if not target.exists() or not target.is_file():
            raise FileNotFoundError("找不到指定的封面圖片")

        with self._lock:
            meta = self._load_metadata_unlocked()
            ws_bucket = meta["workspaces"].setdefault(ws_key, {})
            entry = ws_bucket.setdefault(comic_id, {})
            entry["cover"] = normalized
            self._save_metadata_unlocked(meta)

        return self._thumb_url(ws_token, normalized, target.stat().st_mtime)

    def resolve_media_path(self, raw_rel_path: str) -> tuple[Path | None, int]:
        """解析 /media/<rel_path>，回傳 (Path, HTTPStatus)。含路徑穿越防護與 NFC/NFD 容錯。"""
        video_root = self.get_active_root()
        if video_root is None:
            return None, HTTPStatus.NOT_FOUND

        rel_path = urllib.parse.unquote(raw_rel_path)
        normalized = posixpath.normpath("/" + rel_path).lstrip("/")

        candidates = [normalized]
        nfc = unicodedata.normalize("NFC", normalized)
        nfd = unicodedata.normalize("NFD", normalized)
        if nfc not in candidates:
            candidates.append(nfc)
        if nfd not in candidates:
            candidates.append(nfd)

        for cand in candidates:
            target = (video_root / cand).resolve()
            try:
                target.relative_to(video_root)
            except ValueError:
                return None, HTTPStatus.FORBIDDEN
            if target.exists() and target.is_file():
                return target, HTTPStatus.OK

        return None, HTTPStatus.NOT_FOUND


class ShrinkRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    store: LibraryStore
    index_path: Path

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        if not raw.strip():
            return {}
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("JSON 內容必須為物件")
        return parsed

    def do_HEAD(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path.startswith("/media/"):
            self._serve_media(parsed.path[len("/media/"):], head_only=True)
            return
        if parsed.path.startswith("/thumb/"):
            self._serve_thumb(parsed.path[len("/thumb/"):], head_only=True)
            return
        if parsed.path.startswith("/cbz-thumb/"):
            self._serve_cbz(parsed.path[len("/cbz-thumb/"):], parsed.query, thumb=True, head_only=True)
            return
        if parsed.path.startswith("/cbz/"):
            self._serve_cbz(parsed.path[len("/cbz/"):], parsed.query, thumb=False, head_only=True)
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            try:
                html_bytes = self.index_path.read_bytes()
            except OSError:
                self.send_error(HTTPStatus.NOT_FOUND, "index.html not found")
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html_bytes)
            return

        if path == "/api/library":
            self._send_json(self.store.scan_library())
            return

        if path.startswith("/subtitle/"):
            data, status = self.store.get_parsed_subtitle(path[len("/subtitle/"):])
            if data is None:
                self.send_error(status)
                return
            self._send_json(data)
            return

        if path.startswith("/cbz-thumb/"):
            self._serve_cbz(path[len("/cbz-thumb/"):], parsed.query, thumb=True, head_only=False)
            return

        if path.startswith("/cbz/"):
            self._serve_cbz(path[len("/cbz/"):], parsed.query, thumb=False, head_only=False)
            return

        if path.startswith("/thumb/"):
            self._serve_thumb(path[len("/thumb/"):], head_only=False)
            return

        if path.startswith("/media/"):
            self._serve_media(path[len("/media/"):], head_only=False)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        try:
            if path == "/api/workspace/pick":
                result = pick_native_folder()
                self._send_json(result)
                return

            body = self._read_json_body()

            if path == "/api/workspace/select":
                result = self.store.select_workspace(str(body.get("path", "")))
                self._send_json(result)
                return

            if path == "/api/workspace/remove":
                result = self.store.remove_workspace(str(body.get("path", "")))
                self._send_json(result)
                return

            if path == "/api/workspace/tag-groups":
                updated_groups = self.store.update_workspace_tag_groups(body.get("tag_groups"))
                self._send_json({"ok": True, "tag_groups": updated_groups})
                return

            if path == "/api/workspace/settings":
                result = self.store.update_workspace_settings(body)
                self._send_json(result)
                return

            if path == "/api/comic/cover":
                cover_url = self.store.set_comic_cover(
                    str(body.get("id", "")),
                    str(body.get("cover_rel", "")),
                )
                self._send_json({"ok": True, "cover_url": cover_url})
                return

            if path == "/api/video/update":
                updated = self.store.update_video(body)
                self._send_json({"ok": True, "entry": updated})
                return

            if path == "/api/video/duration":
                raw_w = body.get("width")
                raw_h = body.get("height")
                self.store.cache_duration(
                    str(body.get("id", "")),
                    float(body.get("duration", 0) or 0),
                    int(raw_w) if raw_w else None,
                    int(raw_h) if raw_h else None,
                )
                self._send_json({"ok": True})
                return

            if path == "/api/video/cover":
                cover_url = self.store.save_cover(
                    str(body.get("id", "")),
                    str(body.get("image_data", "")),
                )
                self._send_json({"ok": True, "cover_url": cover_url})
                return

            self._send_json({"ok": False, "error": f"找不到端點：{path}"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def _serve_cbz(self, raw_rel_cbz: str, query: str, thumb: bool = False, head_only: bool = False) -> None:
        qs = urllib.parse.parse_qs(query)
        inner_list = qs.get("p")
        if not inner_list or not inner_list[0]:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        inner_name = inner_list[0]
        if thumb:
            data, mime_type, status_code = self.store.get_or_create_cbz_thumbnail(raw_rel_cbz, inner_name)
        else:
            data, mime_type, status_code = self.store.read_cbz_page(raw_rel_cbz, inner_name)
        if data is None:
            self.send_error(status_code)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    def _serve_thumb(self, raw_rel_path: str, head_only: bool = False) -> None:
        target, status_code = self.store.get_or_create_thumbnail(raw_rel_path)
        if target is None:
            self.send_error(status_code)
            return
        try:
            data = target.read_bytes()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        mime_type, _ = mimetypes.guess_type(str(target))
        if not mime_type:
            mime_type = EXTRA_MIME_TYPES.get(target.suffix.lower(), "image/jpeg")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    def _serve_media(self, raw_rel_path: str, head_only: bool = False) -> None:
        target, status_code = self.store.resolve_media_path(raw_rel_path)
        if target is None:
            self.send_error(status_code)
            return

        file_size = target.stat().st_size
        mime_type, _ = mimetypes.guess_type(str(target))
        if not mime_type:
            mime_type = EXTRA_MIME_TYPES.get(target.suffix.lower(), "application/octet-stream")

        range_header = self.headers.get("Range")
        start = 0
        end = file_size - 1
        status = HTTPStatus.OK

        if range_header and range_header.startswith("bytes="):
            range_spec = range_header[len("bytes="):].split(",")[0].strip()
            if "-" in range_spec:
                start_str, end_str = range_spec.split("-", 1)
                try:
                    if start_str == "":
                        start = max(0, file_size - int(end_str))
                    else:
                        start = int(start_str)
                        if end_str:
                            end = min(file_size - 1, int(end_str))
                    if start > end or start >= file_size:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.end_headers()
                        return
                    status = HTTPStatus.PARTIAL_CONTENT
                except ValueError:
                    start = 0
                    end = file_size - 1

        content_length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", mime_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(content_length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        if mime_type.startswith("image/"):
            self.send_header("Cache-Control", "public, max-age=3600")
        else:
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        if head_only:
            return

        chunk_size = 262144
        try:
            with target.open("rb") as fp:
                fp.seek(start)
                remaining = content_length
                while remaining > 0:
                    chunk = fp.read(min(chunk_size, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return


def find_free_port(preferred_port: int) -> int:
    for port in range(preferred_port, preferred_port + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Shrink — 私人離線影片瀏覽器")
    parser.add_argument(
        "--dir",
        default=None,
        help="啟動時直接開啟的影片母資料夾（未指定則自動還原上次工作區或由介面選擇）",
    )
    parser.add_argument("--port", type=int, default=8765, help="本機連接埠（預設 8765）")
    parser.add_argument("--no-browser", action="store_true", help="啟動後不自動打開瀏覽器")
    args = parser.parse_args()

    app_dir = Path(__file__).resolve().parent
    initial_dir: Path | None = None
    if args.dir:
        candidate = Path(args.dir).expanduser().resolve()
        if not candidate.exists() or not candidate.is_dir():
            print(f"錯誤：找不到資料夾 {candidate}", file=sys.stderr)
            sys.exit(1)
        initial_dir = candidate

    store = LibraryStore(app_dir=app_dir, initial_dir=initial_dir)
    ShrinkRequestHandler.store = store
    ShrinkRequestHandler.index_path = app_dir / "index.html"

    port = find_free_port(args.port)
    server = ThreadingHTTPServer(("127.0.0.1", port), ShrinkRequestHandler)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"

    active_ws = store.get_active_root()
    print("=" * 56)
    print(f"  Shrink v{APP_VERSION} 已啟動：{url}")
    print(f"  目前工作區　：{active_ws if active_ws else '尚未指定（請於網頁介面選擇資料夾）'}")
    print(f"  資料庫目錄　：{app_dir}")
    print("  （僅限本機連線，完全離線；按 Ctrl+C 或關閉視窗結束）")
    print("=" * 56)

    if not args.no_browser:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止 Shrink。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
