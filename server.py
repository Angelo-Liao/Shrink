#!/usr/bin/env python3
"""Shrink — 零相依本機離線影片瀏覽器引擎 v0.2.0 (Python 3 標準函式庫)"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import io
import json
import mimetypes
import os
import posixpath
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import uuid
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Optional native accelerators (zero hard dependency: gracefully degrade if absent)
try:
    from PIL import Image as _PILImage, ImageOps as _PILImageOps  # type: ignore
    HAS_PIL = True
except Exception:
    _PILImage = None
    _PILImageOps = None
    HAS_PIL = False

try:
    import cv2 as _cv2  # type: ignore
    HAS_CV2 = True
except Exception:
    _cv2 = None
    HAS_CV2 = False

APP_VERSION = "0.9.0"
HAS_SIPS = sys.platform == "darwin" and shutil.which("sips") is not None
QLMANAGE_BIN = shutil.which("qlmanage") if sys.platform == "darwin" else None
FFMPEG_BIN = shutil.which("ffmpeg")
HAS_WIN_SHELL_THUMB = sys.platform == "win32"
HAS_MAC_QL_THUMB = (QLMANAGE_BIN is not None) and (HAS_PIL or HAS_SIPS)
HAS_IMAGE_THUMB_ENGINE = HAS_PIL or HAS_SIPS or HAS_WIN_SHELL_THUMB
HAS_VIDEO_THUMB_ENGINE = HAS_CV2 or (FFMPEG_BIN is not None) or HAS_WIN_SHELL_THUMB or HAS_MAC_QL_THUMB
THUMB_MAX_DIM = 560
THUMB_SKIP_BYTES = 120_000  # Files <= 120 KB are already tiny; serve directly
SYNC_PROBE_LIMIT = 120      # Bound initial blocking header probes; stream rest in background
VIDEO_RANGE_CHUNK_INITIAL = 2 * 1024 * 1024   # 2 MB cap for open-ended Range: bytes=0-
VIDEO_RANGE_CHUNK_STREAM = 8 * 1024 * 1024    # 8 MB cap for open-ended Range: bytes=N-
VIDEO_TAIL_FULL_THRESHOLD = 32 * 1024 * 1024  # Serve full tail (<=32 MB) in 1 read for moov=END MP4s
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


EXIF_DATE_RE = re.compile(r"^(\d{4})[:\-](\d{2})[:\-](\d{2})[ T](\d{2}:\d{2}:\d{2})")


def _read_exif_ascii(tiff: bytes, endian: str, count: int, val_bytes: bytes) -> str | None:
    if count <= 0 or count > 64:
        return None
    if count <= 4:
        raw = val_bytes[:count]
    else:
        off = struct.unpack(endian + "I", val_bytes)[0]
        if off + count > len(tiff):
            return None
        raw = tiff[off:off + count]
    text = raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
    m = EXIF_DATE_RE.match(text)
    if not m:
        return None
    year = int(m.group(1))
    if not (1970 <= year <= 2100):
        return None
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)} {m.group(4)}"


def _parse_jpeg_exif(app1: bytes) -> tuple[int, str | None]:
    """Parse EXIF orientation (1..8) and shooting timestamp (YYYY-MM-DD HH:MM:SS) from APP1."""
    if len(app1) < 14 or not app1.startswith(b"Exif\x00\x00"):
        return 1, None
    tiff = app1[6:]
    if len(tiff) < 8:
        return 1, None
    endian = "<" if tiff[:2] == b"II" else (">" if tiff[:2] == b"MM" else None)
    if endian is None:
        return 1, None
    ifd_off = struct.unpack(endian + "I", tiff[4:8])[0]
    if ifd_off + 2 > len(tiff):
        return 1, None

    orientation = 1
    dt_ifd0: str | None = None
    exif_ifd_off: int | None = None

    num_entries = struct.unpack(endian + "H", tiff[ifd_off:ifd_off + 2])[0]
    pos = ifd_off + 2
    for _ in range(min(num_entries, 128)):
        if pos + 12 > len(tiff):
            break
        tag, ftype, count = struct.unpack(endian + "HHI", tiff[pos:pos + 8])
        val_bytes = tiff[pos + 8:pos + 12]
        if tag == 0x0112:  # Orientation
            orientation = struct.unpack(endian + "H", val_bytes[:2])[0]
        elif tag == 0x0132 and ftype == 2:  # DateTime
            dt_ifd0 = _read_exif_ascii(tiff, endian, count, val_bytes)
        elif tag == 0x8769:  # ExifIFDPointer
            exif_ifd_off = struct.unpack(endian + "I", val_bytes)[0]
        pos += 12

    dt_orig: str | None = None
    dt_digit: str | None = None
    if exif_ifd_off is not None and exif_ifd_off + 2 <= len(tiff):
        sub_entries = struct.unpack(endian + "H", tiff[exif_ifd_off:exif_ifd_off + 2])[0]
        spos = exif_ifd_off + 2
        for _ in range(min(sub_entries, 128)):
            if spos + 12 > len(tiff):
                break
            tag, ftype, count = struct.unpack(endian + "HHI", tiff[spos:spos + 8])
            val_bytes = tiff[spos + 8:spos + 12]
            if tag == 0x9003 and ftype == 2:  # DateTimeOriginal
                dt_orig = _read_exif_ascii(tiff, endian, count, val_bytes)
            elif tag == 0x9004 and ftype == 2:  # DateTimeDigitized
                dt_digit = _read_exif_ascii(tiff, endian, count, val_bytes)
            spos += 12

    return orientation, (dt_orig or dt_digit or dt_ifd0)


JPEG_SOF_MARKERS = {
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
}


def read_image_info(path: Path) -> tuple[int | None, int | None, str | None]:
    """Fast header-seeking image reader (< 0.1 ms) returning (width, height, exif_recorded_at)."""
    try:
        with path.open("rb") as fp:
            sig = fp.read(32)
            if len(sig) < 12:
                return None, None, None

            # PNG
            if sig[:8] == b"\x89PNG\r\n\x1a\n" and len(sig) >= 24 and sig[12:16] == b"IHDR":
                w, h = struct.unpack(">II", sig[16:24])
                return (w, h, None) if (w > 0 and h > 0) else (None, None, None)

            # GIF
            if sig[:6] in (b"GIF87a", b"GIF89a"):
                w, h = struct.unpack("<HH", sig[6:10])
                return (w, h, None) if (w > 0 and h > 0) else (None, None, None)

            # WebP
            if sig[:4] == b"RIFF" and sig[8:12] == b"WEBP":
                chunk = sig[12:16]
                if chunk == b"VP8X" and len(sig) >= 30:
                    w = 1 + int.from_bytes(sig[24:27], "little")
                    h = 1 + int.from_bytes(sig[27:30], "little")
                    return w, h, None
                if chunk == b"VP8 " and len(sig) >= 30:
                    w = struct.unpack("<H", sig[26:28])[0] & 0x3FFF
                    h = struct.unpack("<H", sig[28:30])[0] & 0x3FFF
                    return (w, h, None) if (w > 0 and h > 0) else (None, None, None)
                if chunk == b"VP8L" and len(sig) >= 25:
                    bits = struct.unpack("<I", sig[21:25])[0]
                    w = (bits & 0x3FFF) + 1
                    h = ((bits >> 14) & 0x3FFF) + 1
                    return w, h, None
                return None, None, None

            # JPEG: stream/seek markers so huge EXIF/XMP/ICC headers (> 64 KB) never truncate SOF!
            if sig[:2] == b"\xff\xd8":
                fp.seek(2)
                orientation = 1
                exif_dt: str | None = None
                parsed_exif = False
                for _ in range(512):
                    b = fp.read(1)
                    if not b:
                        break
                    if b != b"\xff":
                        continue
                    while b == b"\xff":
                        b = fp.read(1)
                        if not b:
                            return None, None, exif_dt
                    marker = b[0]
                    if marker in (0xD9, 0xDA):  # EOI or SOS (scan data starts)
                        break
                    if marker in (0xD8, 0x01) or (0xD0 <= marker <= 0xD7):
                        continue
                    len_bytes = fp.read(2)
                    if len(len_bytes) < 2:
                        break
                    seg_len = struct.unpack(">H", len_bytes)[0]
                    if seg_len < 2:
                        break
                    payload_len = seg_len - 2
                    if marker == 0xE1 and not parsed_exif and payload_len <= 262144:
                        app1 = fp.read(payload_len)
                        if app1.startswith(b"Exif\x00\x00"):
                            orientation, exif_dt = _parse_jpeg_exif(app1)
                            parsed_exif = True
                    elif marker in JPEG_SOF_MARKERS:
                        sof = fp.read(min(5, payload_len))
                        if len(sof) >= 5:
                            h, w = struct.unpack(">HH", sof[1:5])
                            if w > 0 and h > 0:
                                if orientation in (5, 6, 7, 8):
                                    return h, w, exif_dt
                                return w, h, exif_dt
                        break
                    else:
                        fp.seek(payload_len, os.SEEK_CUR)
                return None, None, exif_dt
        return None, None, None
    except OSError:
        return None, None, None


def read_image_dimensions(path: Path) -> tuple[int | None, int | None]:
    w, h, _dt = read_image_info(path)
    return w, h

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


def _extract_mp4_info(
    path: Path, file_size: int | None = None
) -> tuple[str | None, float | None, int | None, int | None]:
    """Single-pass fast-seek MP4/MOV/M4V parser returning (recorded_at, duration_sec, width, height)."""
    try:
        if file_size is None:
            file_size = path.stat().st_size
        if file_size < 16:
            return None, None, None, None
        mvhd_ts: str | None = None
        qt_ts: str | None = None
        duration_sec: float | None = None
        vid_w: int | None = None
        vid_h: int | None = None

        with path.open("rb") as fp:
            for btype, bstart, bend in _iter_mp4_boxes(fp, 0, file_size):
                if btype != b"moov":
                    continue
                for ctype, cstart, cend in _iter_mp4_boxes(fp, bstart, bend):
                    if ctype == b"mvhd" and cend - cstart >= 20:
                        fp.seek(cstart)
                        head = fp.read(min(36, cend - cstart))
                        version = head[0]
                        creation_sec = 0
                        timescale = 0
                        dur_val = 0
                        if version == 0 and len(head) >= 20:
                            creation_sec = struct.unpack(">I", head[4:8])[0]
                            timescale, dur_val = struct.unpack(">II", head[12:20])
                        elif version == 1 and len(head) >= 32:
                            creation_sec = struct.unpack(">Q", head[4:12])[0]
                            timescale, dur_val = struct.unpack(">IQ", head[20:32])
                        if creation_sec > QT_EPOCH_OFFSET:
                            unix_ts = creation_sec - QT_EPOCH_OFFSET
                            # Sanity range: 1990-01-01 to 2100-01-01
                            if 631152000 <= unix_ts <= 4102444800:
                                dt = datetime.datetime.fromtimestamp(unix_ts)
                                mvhd_ts = dt.strftime("%Y-%m-%d %H:%M:%S")
                        if timescale > 0 and dur_val > 0:
                            duration_sec = round(dur_val / timescale, 2)
                    elif ctype == b"meta" and (cend - cstart) <= 2_000_000:
                        fp.seek(cstart)
                        qt_ts = _parse_qt_meta_creation_date(fp.read(cend - cstart))
                    elif ctype == b"trak" and vid_w is None:
                        for ttype, tstart, tend in _iter_mp4_boxes(fp, cstart, cend):
                            if ttype == b"tkhd" and tend - tstart >= 84:
                                fp.seek(tstart)
                                td = fp.read(min(96, tend - tstart))
                                tver = td[0]
                                off = 84 if tver == 1 else 72
                                if len(td) >= off + 12:
                                    tw = struct.unpack(">I", td[off + 4:off + 8])[0] >> 16
                                    th = struct.unpack(">I", td[off + 8:off + 12])[0] >> 16
                                    if tw > 0 and th > 0:
                                        # Respect 90/270-degree display rotation matrix (a, b)
                                        moff = off - 32
                                        if moff >= 0:
                                            a, b = struct.unpack(">ii", td[moff:moff + 8])
                                            if a == 0 and b != 0:
                                                tw, th = th, tw
                                        vid_w, vid_h = tw, th
                                break
                break

        return (qt_ts or mvhd_ts), duration_sec, vid_w, vid_h
    except OSError:
        return None, None, None, None


def _extract_mp4_recorded_at(path: Path) -> str | None:
    recorded_at, _dur, _w, _h = _extract_mp4_info(path)
    return recorded_at


def extract_video_fast_info(
    path: Path, stat: os.stat_result
) -> tuple[str, str, float | None, int | None, int | None]:
    """Return (recorded_at, recorded_source, duration, width, height) using fast header seek."""
    dur: float | None = None
    w: int | None = None
    h: int | None = None
    if path.suffix.lower() in MP4_CONTAINER_EXTS:
        embedded, dur, w, h = _extract_mp4_info(path, stat.st_size)
        if embedded:
            return embedded, "metadata", dur, w, h

    # Fallback: prefer earlier of birthtime (macOS/Windows) and mtime
    ts = stat.st_mtime
    birth = getattr(stat, "st_birthtime", None)
    if isinstance(birth, (int, float)) and birth > 631152000:
        ts = min(ts, birth)
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"), "file", dur, w, h


def extract_recorded_info(path: Path, stat: os.stat_result) -> tuple[str, str]:
    """Return (recorded_at 'YYYY-MM-DD HH:MM:SS', source 'metadata'|'file')."""
    rec_at, rec_src, _d, _w, _h = extract_video_fast_info(path, stat)
    return rec_at, rec_src


# ── Cross-Platform High-Speed Thumbnail Helpers ──

def _make_pil_thumb_bytes(src: Path | bytes, max_dim: int = THUMB_MAX_DIM, quality: int = 78) -> bytes | None:
    if not HAS_PIL or _PILImage is None or _PILImageOps is None:
        return None
    try:
        fp = io.BytesIO(src) if isinstance(src, (bytes, bytearray)) else src
        with _PILImage.open(fp) as im:
            orient = 1
            try:
                orient = im.getexif().get(274, 1)
            except Exception:
                pass
            if im.format == "JPEG":
                try:
                    # Hardware-accelerated JPEG 1/2, 1/4, 1/8 DCT scaling during decode
                    im.draft("RGB", (max_dim * 2, max_dim * 2))
                except Exception:
                    pass
            if orient and orient != 1:
                im = _PILImageOps.exif_transpose(im)
            if im.mode != "RGB":
                im = im.convert("RGB")
            im.thumbnail((max_dim, max_dim), _PILImage.Resampling.BILINEAR)
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=quality)
            return out.getvalue()
    except Exception:
        return None


def _win_shell_thumb_jpeg(path: Path, max_dim: int = THUMB_MAX_DIM, quality: int = 78) -> bytes | None:
    """Zero-dependency Windows Explorer native thumbnailer via IShellItemImageFactory."""
    if not HAS_WIN_SHELL_THUMB or not (HAS_PIL or HAS_CV2):
        return None
    try:
        import ctypes
        from ctypes import wintypes

        ole32 = ctypes.windll.ole32
        shell32 = ctypes.windll.shell32
        gdi32 = ctypes.windll.gdi32
        user32 = ctypes.windll.user32

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class _SIZE(ctypes.Structure):
            _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]

        class _BITMAP(ctypes.Structure):
            _fields_ = [
                ("bmType", wintypes.LONG),
                ("bmWidth", wintypes.LONG),
                ("bmHeight", wintypes.LONG),
                ("bmWidthBytes", wintypes.LONG),
                ("bmPlanes", wintypes.WORD),
                ("bmBitsPixel", wintypes.WORD),
                ("bmBits", ctypes.c_void_p),
            ]

        class _BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        u = uuid.UUID("{bcc18b79-ba16-442f-80c4-8a59c30c463b}")
        iid = _GUID(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))

        sh_create = shell32.SHCreateItemFromParsingName
        sh_create.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        sh_create.restype = ctypes.HRESULT

        get_img_proto = ctypes.WINFUNCTYPE(
            ctypes.HRESULT, ctypes.c_void_p, _SIZE, ctypes.c_int, ctypes.POINTER(wintypes.HBITMAP)
        )
        rel_proto = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)

        ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
        factory = ctypes.c_void_p()
        hr = sh_create(str(path), None, ctypes.byref(iid), ctypes.byref(factory))
        if hr != 0 or not factory:
            return None

        vtbl = ctypes.cast(ctypes.cast(factory, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        get_image = get_img_proto(vtbl[3])
        release = rel_proto(vtbl[2])
        hbm = wintypes.HBITMAP()
        # SIIGBF_THUMBNAILONLY (0x08) | SIIGBF_RESIZETOFIT (0x00)
        hr = get_image(factory, _SIZE(max_dim, max_dim), 0x08, ctypes.byref(hbm))
        release(factory)
        if hr != 0 or not hbm:
            return None
        try:
            bm = _BITMAP()
            gdi32.GetObjectW(hbm, ctypes.sizeof(bm), ctypes.byref(bm))
            w, h = bm.bmWidth, bm.bmHeight
            if w <= 0 or h <= 0:
                return None
            bmi = _BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.biWidth = w
            bmi.biHeight = -h
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = 0  # BI_RGB
            buf = ctypes.create_string_buffer(w * h * 4)
            hdc = user32.GetDC(None)
            gdi32.GetDIBits(hdc, hbm, 0, h, buf, ctypes.byref(bmi), 0)
            user32.ReleaseDC(None, hdc)
            if HAS_PIL and _PILImage is not None:
                im = _PILImage.frombuffer("RGBA", (w, h), buf.raw, "raw", "BGRA", 0, 1).convert("RGB")
                im.thumbnail((max_dim, max_dim), _PILImage.Resampling.BILINEAR)
                out = io.BytesIO()
                im.save(out, format="JPEG", quality=quality)
                return out.getvalue()
            if HAS_CV2 and _cv2 is not None:
                import numpy as np  # type: ignore
                arr = np.frombuffer(buf.raw, dtype=np.uint8).reshape((h, w, 4))[:, :, :3]
                scale = min(max_dim / max(w, h), 1.0)
                if scale < 1.0:
                    arr = _cv2.resize(arr, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=_cv2.INTER_AREA)
                ok, enc = _cv2.imencode(".jpg", arr, [_cv2.IMWRITE_JPEG_QUALITY, quality])
                return enc.tobytes() if ok else None
            return None
        finally:
            gdi32.DeleteObject(hbm)
    except Exception:
        return None


def _mac_ql_thumb_jpeg(path: Path, max_dim: int = THUMB_MAX_DIM, quality: int = 78) -> bytes | None:
    """Extract a video thumbnail via macOS built-in QuickLook (qlmanage) and encode as JPEG."""
    if not HAS_MAC_QL_THUMB or not QLMANAGE_BIN:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="shrink_ql_") as tmp_dir:
            proc = subprocess.run(
                [QLMANAGE_BIN, "-t", "-s", str(max_dim), "-o", tmp_dir, str(path)],
                capture_output=True,
                timeout=15,
            )
            if proc.returncode != 0:
                return None
            tmp_root = Path(tmp_dir)
            png_path = tmp_root / f"{path.name}.png"
            if not png_path.exists():
                candidates = list(tmp_root.glob("*.png"))
                if not candidates:
                    return None
                png_path = candidates[0]
            if png_path.stat().st_size <= 256:
                return None
            if HAS_PIL and _PILImage is not None:
                try:
                    with _PILImage.open(png_path) as im:
                        if im.mode != "RGB":
                            im = im.convert("RGB")
                        im.thumbnail((max_dim, max_dim))
                        buf = io.BytesIO()
                        im.save(buf, format="JPEG", quality=quality, optimize=True)
                        data = buf.getvalue()
                        if len(data) > 256:
                            return data
                except Exception:
                    pass
            if HAS_SIPS:
                jpg_path = tmp_root / "thumb.jpg"
                sips_proc = subprocess.run(
                    [
                        "/usr/bin/sips",
                        "-Z", str(max_dim),
                        "-s", "format", "jpeg",
                        "-s", "formatOptions", str(quality),
                        str(png_path),
                        "--out", str(jpg_path),
                    ],
                    capture_output=True,
                    timeout=10,
                )
                if sips_proc.returncode == 0 and jpg_path.exists() and jpg_path.stat().st_size > 256:
                    return jpg_path.read_bytes()
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None


def _make_video_thumb_bytes(path: Path, max_dim: int = THUMB_MAX_DIM, quality: int = 78) -> bytes | None:
    """Extract a crisp representative JPEG cover frame from a video file."""
    # Priority 1: OpenCV FFmpeg (fast 1-frame keyframe decode, skips black intros)
    if HAS_CV2 and _cv2 is not None:
        cap = None
        try:
            cap = _cv2.VideoCapture(str(path), _cv2.CAP_FFMPEG)
            if cap.isOpened():
                ret, frame = cap.read()
                if ret and frame is not None:
                    # Skip black intro frames quickly using subsampled mean brightness
                    if float(frame[::8, ::8].mean()) < 15.0:
                        fps = cap.get(_cv2.CAP_PROP_FPS) or 30.0
                        fc = cap.get(_cv2.CAP_PROP_FRAME_COUNT) or 0.0
                        dur = fc / fps if fps > 0 else 0.0
                        for target_ms in (min(12000.0, dur * 100.0), min(60000.0, dur * 250.0)):
                            if target_ms <= 500.0:
                                continue
                            cap.set(_cv2.CAP_PROP_POS_MSEC, target_ms)
                            ret2, frame2 = cap.read()
                            if ret2 and frame2 is not None:
                                frame = frame2
                                if float(frame[::8, ::8].mean()) >= 15.0:
                                    break
                    fh, fw = frame.shape[:2]
                    if fw > 0 and fh > 0:
                        scale = min(max_dim / max(fw, fh), 1.0)
                        if scale < 1.0:
                            frame = _cv2.resize(
                                frame,
                                (max(1, int(fw * scale)), max(1, int(fh * scale))),
                                interpolation=_cv2.INTER_AREA,
                            )
                        ok, enc = _cv2.imencode(".jpg", frame, [_cv2.IMWRITE_JPEG_QUALITY, quality])
                        if ok:
                            return enc.tobytes()
        except Exception:
            pass
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass

    # Priority 2: ffmpeg CLI if present on PATH
    if FFMPEG_BIN:
        try:
            proc = subprocess.run(
                [
                    FFMPEG_BIN,
                    "-hide_banner",
                    "-loglevel", "error",
                    "-ss", "2",
                    "-i", str(path),
                    "-frames:v", "1",
                    "-vf", f"scale='min({max_dim},iw)':'min({max_dim},ih)':force_original_aspect_ratio=decrease",
                    "-q:v", "5",
                    "-f", "image2pipe",
                    "-vcodec", "mjpeg",
                    "pipe:1",
                ],
                capture_output=True,
                timeout=12,
            )
            if proc.returncode == 0 and len(proc.stdout) > 512:
                return proc.stdout
        except (OSError, subprocess.TimeoutExpired):
            pass

    # Priority 3: OS native thumbnailer (Windows Shell / macOS QuickLook)
    if HAS_WIN_SHELL_THUMB:
        return _win_shell_thumb_jpeg(path, max_dim=max_dim, quality=quality)
    if HAS_MAC_QL_THUMB:
        return _mac_ql_thumb_jpeg(path, max_dim=max_dim, quality=quality)

    return None


def _resolve_local_cache_root(app_dir: Path) -> Path:
    """Resolve fast local SSD cache root for disposable caches (thumbs & SQLite probe DB)."""
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "Shrink"
    elif sys.platform == "darwin":
        if str(app_dir).startswith("/Volumes/"):
            return Path.home() / "Library" / "Caches" / "Shrink"
    return app_dir / ".thumb_cache"


def _resolve_fast_thumb_cache_dir(app_dir: Path) -> Path:
    """Use fast local NVMe/SSD cache dir when running on Windows or from external volumes."""
    root = _resolve_local_cache_root(app_dir)
    if root.name == ".thumb_cache":
        return root
    return root / "thumb_cache"


class ProbeCacheDB:
    """Persistent SQLite WAL cache for file header probes (MP4 duration/res/date & image dims/EXIF)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._ready = False
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS media_probes (
                        path TEXT PRIMARY KEY,
                        mtime_ns INTEGER NOT NULL,
                        size INTEGER NOT NULL,
                        kind TEXT NOT NULL,
                        width INTEGER,
                        height INTEGER,
                        duration REAL,
                        rec_at TEXT NOT NULL,
                        rec_src TEXT NOT NULL
                    )
                    """
                )
                conn.commit()
            self._ready = True
        except Exception:
            self._ready = False

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.db_path), timeout=5.0)

    def load_all(
        self,
    ) -> tuple[
        dict[tuple[str, int, int], tuple[str, str, float | None, int | None, int | None]],
        dict[tuple[str, int, int], tuple[int | None, int | None, str | None]],
    ]:
        vid_cache: dict[tuple[str, int, int], tuple[str, str, float | None, int | None, int | None]] = {}
        img_cache: dict[tuple[str, int, int], tuple[int | None, int | None, str | None]] = {}
        if not self._ready:
            return vid_cache, img_cache
        with self._lock:
            try:
                with self._connect() as conn:
                    cur = conn.execute(
                        "SELECT path, mtime_ns, size, kind, width, height, duration, rec_at, rec_src FROM media_probes"
                    )
                    for path_s, mtime_ns, size, kind, w, h, dur, rec_at, rec_src in cur:
                        key = (path_s, int(mtime_ns), int(size))
                        if kind == "video":
                            vid_cache[key] = (rec_at, rec_src, dur, w, h)
                        elif kind == "img":
                            img_cache[key] = (w, h, rec_at if rec_at else None)
            except Exception:
                pass
        return vid_cache, img_cache

    def upsert_many(self, rows: list[tuple[str, int, int, str, int | None, int | None, float | None, str, str]]) -> None:
        if not self._ready or not rows:
            return
        with self._lock:
            try:
                with self._connect() as conn:
                    conn.executemany(
                        "INSERT OR REPLACE INTO media_probes "
                        "(path, mtime_ns, size, kind, width, height, duration, rec_at, rec_src) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                    conn.commit()
            except Exception:
                pass


def _scandir_single_tree(root: Path, cancel_event: threading.Event | None = None):
    """Iterative scandir walk yielding (folder_path, dir_names, file_entries_with_stat)."""
    stack: list[Path] = [root]
    while stack:
        if cancel_event is not None and cancel_event.is_set():
            return
        folder = stack.pop()
        subdirs: list[Path] = []
        file_entries: list[tuple[Path, str, os.stat_result]] = []
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    name = entry.name
                    if name.startswith(".") or name.startswith("._"):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if name not in IGNORED_DIRS:
                                subdirs.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            file_entries.append((Path(entry.path), name, st))
                    except OSError:
                        continue
        except OSError:
            continue
        subdirs.sort(key=lambda p: p.name.lower())
        yield folder, [d.name for d in subdirs], file_entries
        for d in reversed(subdirs):
            stack.append(d)


def _scandir_walk(root: Path, cancel_event: threading.Event | None = None):
    """Fast parallel os.scandir walker yielding (folder_path, dir_names, file_entries_with_stat)."""
    top_subdirs: list[Path] = []
    top_files: list[tuple[Path, str, os.stat_result]] = []
    try:
        with os.scandir(root) as it:
            for entry in it:
                if cancel_event is not None and cancel_event.is_set():
                    return
                name = entry.name
                if name.startswith(".") or name.startswith("._"):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if name not in IGNORED_DIRS:
                            top_subdirs.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        st = entry.stat(follow_symlinks=False)
                        top_files.append((Path(entry.path), name, st))
                except OSError:
                    continue
    except OSError:
        return

    top_subdirs.sort(key=lambda p: p.name.lower())
    yield root, [d.name for d in top_subdirs], top_files

    if not top_subdirs or (cancel_event is not None and cancel_event.is_set()):
        return

    if len(top_subdirs) == 1:
        yield from _scandir_single_tree(top_subdirs[0], cancel_event)
        return

    def collect_subtree(sub_root: Path) -> list[tuple[Path, list[str], list[tuple[Path, str, os.stat_result]]]]:
        return list(_scandir_single_tree(sub_root, cancel_event))

    with ThreadPoolExecutor(max_workers=min(4, len(top_subdirs))) as ex:
        for batch in ex.map(collect_subtree, top_subdirs):
            if cancel_event is not None and cancel_event.is_set():
                return
            for item in batch:
                yield item


def _win_pick_folder_com() -> dict[str, Any]:
    """Open the modern Windows 10/11 IFileOpenDialog folder picker instantly via COM."""
    import ctypes
    from ctypes import wintypes

    ole32 = ctypes.windll.ole32
    user32 = ctypes.windll.user32

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    def _guid(s: str) -> _GUID:
        u = uuid.UUID(s)
        return _GUID(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))

    clsid_fod = _guid("{DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7}")
    iid_fod = _guid("{d57c7288-d4ad-4768-be02-9d969532d960}")

    co_create = ole32.CoCreateInstance
    co_create.argtypes = [
        ctypes.POINTER(_GUID), ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    co_create.restype = ctypes.HRESULT

    ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
    dlg = ctypes.c_void_p()
    hr = co_create(ctypes.byref(clsid_fod), None, 1, ctypes.byref(iid_fod), ctypes.byref(dlg))
    if hr != 0 or not dlg:
        raise RuntimeError(f"CoCreateInstance failed: {hr:#x}")

    vtbl = ctypes.cast(ctypes.cast(dlg, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
    rel_fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])
    show_fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, wintypes.HWND)(vtbl[3])
    set_opts_fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, wintypes.DWORD)(vtbl[9])
    get_opts_fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD))(vtbl[10])
    set_title_fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, wintypes.LPCWSTR)(vtbl[17])
    get_res_fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(vtbl[20])

    try:
        opts = wintypes.DWORD()
        get_opts_fn(dlg, ctypes.byref(opts))
        # FOS_PICKFOLDERS (0x20) | FOS_FORCEFILESYSTEM (0x40) | FOS_PATHMUSTEXIST (0x800)
        set_opts_fn(dlg, opts.value | 0x20 | 0x40 | 0x800)
        set_title_fn(dlg, "選擇 Shrink 影片／相片資料夾")

        hwnd_owner = user32.GetForegroundWindow()
        hr_show = show_fn(dlg, hwnd_owner)
        if hr_show == -2147023673:  # HRESULT 0x800704C7 (ERROR_CANCELLED)
            return {"ok": False, "cancelled": True}
        if hr_show != 0:
            return {"ok": False, "error": f"資料夾視窗開啟失敗 (0x{hr_show & 0xFFFFFFFF:08x})"}

        shell_item = ctypes.c_void_p()
        hr_res = get_res_fn(dlg, ctypes.byref(shell_item))
        if hr_res != 0 or not shell_item:
            return {"ok": False, "cancelled": True}

        si_vtbl = ctypes.cast(
            ctypes.cast(shell_item, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p)
        )
        si_rel = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(si_vtbl[2])
        get_name = ctypes.WINFUNCTYPE(
            ctypes.HRESULT, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)
        )(si_vtbl[5])

        name_ptr = ctypes.c_void_p()
        try:
            # SIGDN_FILESYSPATH = 0x80058000
            hr_name = get_name(shell_item, 0x80058000, ctypes.byref(name_ptr))
            if hr_name != 0 or not name_ptr:
                return {"ok": False, "cancelled": True}
            chosen = ctypes.wstring_at(name_ptr.value)
            return {"ok": True, "path": chosen} if chosen else {"ok": False, "cancelled": True}
        finally:
            if name_ptr:
                ole32.CoTaskMemFree(name_ptr)
            si_rel(shell_item)
    finally:
        rel_fn(dlg)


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
        try:
            return _win_pick_folder_com()
        except Exception:
            pass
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


INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def reveal_in_file_manager(target: Path) -> None:
    """在系統檔案總管中顯示並選取指定檔案或資料夾（macOS Finder / Windows 檔案總管）。"""
    if sys.platform == "darwin":
        proc = subprocess.run(
            ["open", "-R", str(target)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or "").strip() or "無法在 Finder 中顯示此項目")
        return

    if sys.platform == "win32":
        # Windows explorer.exe often returns exit code 1 even on success; only catch OS errors.
        subprocess.run(["explorer", f"/select,{str(target)}"], timeout=15)
        return

    # Linux fallback: open containing directory (or the folder itself)
    open_target = target if target.is_dir() else target.parent
    if shutil.which("xdg-open"):
        subprocess.run(["xdg-open", str(open_target)], timeout=15)
        return
    raise RuntimeError("目前作業系統不支援開啟檔案總管")


def move_to_system_trash(target: Path) -> None:
    """安全將檔案或資料夾移至系統垃圾桶／資源回收筒（絕不永久刪除）。"""
    if sys.platform == "darwin":
        script = (
            'on run argv\n'
            '  set targetPath to item 1 of argv\n'
            '  tell application "Finder" to delete (POSIX file targetPath as alias)\n'
            'end run'
        )
        try:
            proc = subprocess.run(
                ["osascript", "-e", script, str(target)],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("找不到 osascript，無法移至垃圾桶") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("移至 Finder 垃圾桶逾時，請再試一次") from exc

        if proc.returncode != 0:
            err = (proc.stderr or "").strip()
            if "-1743" in err or "Not authorized" in err:
                raise RuntimeError(
                    "macOS 尚未授權終端機控制 Finder，請至「系統設定 → 隱私權與安全性 → 自動化」開啟 Finder 權限後再試"
                )
            raise RuntimeError(err or "無法移至系統垃圾桶")
        return

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class _SHFILEOPSTRUCTW(ctypes.Structure):
            if ctypes.sizeof(ctypes.c_void_p) == 4:
                _pack_ = 1
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("wFunc", wintypes.UINT),
                ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR),
                ("fFlags", wintypes.WORD),
                ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", wintypes.LPCWSTR),
            ]

        FO_DELETE = 3
        FOF_SILENT = 0x0004
        FOF_NOCONFIRMATION = 0x0010
        FOF_ALLOWUNDO = 0x0040
        FOF_NOERRORUI = 0x0400

        sh_file_op = ctypes.windll.shell32.SHFileOperationW
        sh_file_op.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
        sh_file_op.restype = ctypes.c_int

        abs_target = os.path.abspath(str(target))
        p_from = ctypes.create_unicode_buffer(abs_target + "\0\0")
        last_err = 0

        # Retry briefly in case the HTTP streaming thread is still closing the file handle
        for attempt in range(8):
            op = _SHFILEOPSTRUCTW()
            op.hwnd = None
            op.wFunc = FO_DELETE
            op.pFrom = ctypes.cast(p_from, wintypes.LPCWSTR)
            op.pTo = None
            op.fFlags = FOF_ALLOWUNDO | FOF_SILENT | FOF_NOCONFIRMATION | FOF_NOERRORUI
            op.fAnyOperationsAborted = False
            op.hNameMappings = None
            op.lpszProgressTitle = None

            res = sh_file_op(ctypes.byref(op))
            if res == 0 and not op.fAnyOperationsAborted:
                return
            last_err = res
            if not target.exists():
                return
            if attempt < 7:
                time.sleep(0.12)

        raise RuntimeError(f"無法移至 Windows 資源回收筒（檔案可能正被其他程式佔用，錯誤碼 {last_err}）")

    if shutil.which("gio"):
        proc = subprocess.run(["gio", "trash", str(target)], capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or "").strip() or "無法移至系統垃圾桶")
        return

    raise RuntimeError("目前作業系統不支援安全移至系統垃圾桶（為保護檔案安全，不執行永久刪除）")


class LibraryStore:
    """集中管理 shrink_config.json、metadata.json (v2) 與多工作區掃描。"""

    def __init__(self, app_dir: Path, initial_dir: Path | None = None) -> None:
        self.app_dir = app_dir.resolve()
        self.config_path = self.app_dir / "shrink_config.json"
        self.metadata_path = self.app_dir / "metadata.json"
        self.legacy_thumb_cache_dir = self.app_dir / ".thumb_cache"
        cache_root = _resolve_local_cache_root(self.app_dir)
        self.thumb_cache_dir = cache_root if cache_root.name == ".thumb_cache" else (cache_root / "thumb_cache")
        self.probe_db = ProbeCacheDB(cache_root / "probe_cache.sqlite3")
        self.thumb_base_url = ""
        self._lock = threading.Lock()
        self.active_workspace: Path | None = None
        self._video_info_cache, self._img_info_cache = self.probe_db.load_all()
        self._cbz_cache: dict[tuple[str, int, int], list[str]] = {}
        self._sub_cache: dict[tuple[str, int, int], dict[str, Any]] = {}
        self._ws_snapshot_cache: dict[str, tuple[float, int, tuple[bool, bool, bool], dict[str, Any]]] = {}
        self._meta_cache: dict[str, Any] | None = None
        self._meta_cache_sig: tuple[int, int] | None = None
        self._meta_dirty = False
        self._meta_flush_timer: threading.Timer | None = None
        self._cfg_cache: dict[str, Any] | None = None
        self._cfg_dirty = False
        self._cfg_flush_timer: threading.Timer | None = None
        self._thumb_sem = threading.Semaphore(4)
        self._video_thumb_sem = threading.Semaphore(2)
        self._thumb_inflight: dict[str, threading.Lock] = {}
        self._thumb_inflight_guard = threading.Lock()
        self._media_priority_until = 0.0
        self._bg_probe_gen = 0
        self._bg_warm_gen = 0
        self._scan_progress: dict[str, Any] = {
            "active": False,
            "phase": "idle",
            "workspace": "",
            "done": 0,
            "total": 0,
            "files_seen": 0,
        }
        self._scan_cancel_event = threading.Event()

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
        if self._cfg_cache is not None:
            return {
                "last_workspace": self._cfg_cache.get("last_workspace"),
                "workspaces": list(self._cfg_cache.get("workspaces", [])),
            }
        if not self.config_path.exists():
            self._cfg_cache = self._default_config()
            return {"last_workspace": None, "workspaces": []}
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                self._cfg_cache = self._default_config()
                return {"last_workspace": None, "workspaces": []}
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
            parsed_cfg = {"last_workspace": last_ws, "workspaces": cleaned_list}
            self._cfg_cache = parsed_cfg
            return {"last_workspace": last_ws, "workspaces": list(cleaned_list)}
        except (OSError, json.JSONDecodeError):
            self._cfg_cache = self._default_config()
            return {"last_workspace": None, "workspaces": []}

    def _save_config_unlocked(self, cfg: dict[str, Any]) -> None:
        if self._cfg_flush_timer is not None:
            self._cfg_flush_timer.cancel()
            self._cfg_flush_timer = None
        self._write_json_atomic(self.config_path, cfg)
        self._cfg_cache = {
            "last_workspace": cfg.get("last_workspace"),
            "workspaces": list(cfg.get("workspaces", [])),
        }
        self._cfg_dirty = False

    def _schedule_config_flush_unlocked(self, cfg: dict[str, Any]) -> None:
        self._cfg_cache = {
            "last_workspace": cfg.get("last_workspace"),
            "workspaces": list(cfg.get("workspaces", [])),
        }
        self._cfg_dirty = True
        if self._cfg_flush_timer is not None:
            self._cfg_flush_timer.cancel()
        timer = threading.Timer(0.4, self.flush_config)
        timer.daemon = True
        self._cfg_flush_timer = timer
        timer.start()

    def flush_config(self) -> None:
        with self._lock:
            if not self._cfg_dirty or self._cfg_cache is None:
                return
            try:
                self._save_config_unlocked(self._cfg_cache)
            except OSError:
                pass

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

        payload = self.scan_library(override_root=resolved)
        if payload.get("cancelled"):
            return payload

        with self._lock:
            cfg = self._load_config_unlocked()
            others = [w for w in cfg["workspaces"] if w.get("path") != ws_str]
            cfg["workspaces"] = [ws_entry, *others][:30]
            cfg["last_workspace"] = ws_str
            self._schedule_config_flush_unlocked(cfg)
            self.active_workspace = resolved
            payload["workspaces"] = cfg["workspaces"]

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
            self._schedule_config_flush_unlocked(cfg)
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
            if self._meta_cache is not None and self._meta_dirty:
                return self._meta_cache
            return self._default_metadata()
        try:
            st = self.metadata_path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            if self._meta_cache is not None and (self._meta_dirty or self._meta_cache_sig == sig):
                return self._meta_cache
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
            parsed = {
                "version": 2,
                "tag_groups": tag_groups,
                "workspace_tag_groups": ws_tag_groups,
                "workspace_settings": ws_settings,
                "workspaces": workspaces,
            }
            self._meta_cache = parsed
            self._meta_cache_sig = sig
            return parsed
        except (OSError, json.JSONDecodeError):
            return self._meta_cache if self._meta_cache is not None else self._default_metadata()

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
        result = self.scan_library(force_refresh=True)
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
        self.invalidate_workspace_cache(ws_key)

        return cleaned

    def _save_metadata_unlocked(self, data: dict[str, Any]) -> None:
        if self._meta_flush_timer is not None:
            self._meta_flush_timer.cancel()
            self._meta_flush_timer = None
        self._write_json_atomic(self.metadata_path, data)
        self._meta_cache = data
        self._meta_dirty = False
        try:
            st = self.metadata_path.stat()
            self._meta_cache_sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._meta_cache_sig = None

    def _schedule_metadata_flush_unlocked(self) -> None:
        self._meta_dirty = True
        if self._meta_flush_timer is not None:
            self._meta_flush_timer.cancel()
        timer = threading.Timer(1.5, self.flush_metadata)
        timer.daemon = True
        self._meta_flush_timer = timer
        timer.start()

    def flush_metadata(self) -> None:
        with self._lock:
            if not self._meta_dirty or self._meta_cache is None:
                return
            try:
                self._save_metadata_unlocked(self._meta_cache)
            except OSError:
                pass

    def invalidate_workspace_cache(self, ws_key: str | None = None) -> None:
        if ws_key is None:
            self._ws_snapshot_cache.clear()
        else:
            self._ws_snapshot_cache.pop(ws_key, None)

    def get_scan_progress(self) -> dict[str, Any]:
        return dict(self._scan_progress)

    def cancel_scan(self) -> None:
        self._scan_cancel_event.set()
        self._scan_progress["active"] = False
        self._scan_progress["phase"] = "cancelled"

    def note_media_activity(self) -> None:
        """Signal that a user video stream/seek is active so background thumbs yield HDD I/O."""
        self._media_priority_until = time.monotonic() + 0.35

    def _yield_for_media_priority(self) -> None:
        remaining = self._media_priority_until - time.monotonic()
        if remaining > 0:
            time.sleep(min(remaining, 0.35))

    def _find_cached_thumb(self, filename: str) -> Path | None:
        primary = self.thumb_cache_dir / filename
        if primary.exists():
            return primary
        if self.legacy_thumb_cache_dir != self.thumb_cache_dir:
            legacy = self.legacy_thumb_cache_dir / filename
            if legacy.exists():
                return legacy
        return None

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
            return f"{self.thumb_base_url}/thumb/{encoded}?w={ws_token}&v={int(mtime)}"
        return f"{self.thumb_base_url}/thumb/{encoded}?w={ws_token}"

    def _video_thumb_url(
        self, ws_token: str, rel_posix: str, mtime: float | None = None, size: int | None = None
    ) -> str:
        encoded = urllib.parse.quote(rel_posix, safe="/")
        parts = [f"w={ws_token}"]
        if mtime is not None:
            parts.append(f"v={int(mtime)}")
        if size is not None:
            parts.append(f"s={size}")
        return f"{self.thumb_base_url}/video-thumb/{encoded}?{'&'.join(parts)}"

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
        return f"{self.thumb_base_url}/cbz-thumb/{enc_cbz}?w={ws_token}&v={int(mtime)}&p={enc_p}"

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
        cache_name = f"{cache_key}.jpg"
        hit = self._find_cached_thumb(cache_name)
        if hit is not None:
            try:
                return hit.read_bytes(), "image/jpeg", HTTPStatus.OK
            except OSError:
                pass
        cached_path = self.thumb_cache_dir / cache_name

        raw_bytes, mime, code = self.read_cbz_page(raw_rel_cbz, inner_name)
        if raw_bytes is None:
            return None, mime, code

        ext = posixpath.splitext(inner_name)[1].lower()
        if not HAS_IMAGE_THUMB_ENGINE or ext == ".gif" or len(raw_bytes) <= THUMB_SKIP_BYTES:
            return raw_bytes, mime, HTTPStatus.OK

        with self._thumb_inflight_guard:
            key_lock = self._thumb_inflight.get(cache_key)
            if key_lock is None:
                key_lock = threading.Lock()
                self._thumb_inflight[cache_key] = key_lock

        with key_lock:
            hit = self._find_cached_thumb(cache_name)
            if hit is not None:
                try:
                    return hit.read_bytes(), "image/jpeg", HTTPStatus.OK
                except OSError:
                    pass
            self.thumb_cache_dir.mkdir(parents=True, exist_ok=True)
            tid = threading.get_ident()
            out_tmp = self.thumb_cache_dir / f"{cache_key}.{tid}.out.jpg"

            # Fast in-process PIL path (Windows & macOS, ~10ms, zero subprocess)
            if HAS_PIL:
                with self._thumb_sem:
                    thumb_bytes = _make_pil_thumb_bytes(raw_bytes, THUMB_MAX_DIM, 76)
                if thumb_bytes:
                    try:
                        out_tmp.write_bytes(thumb_bytes)
                        os.replace(out_tmp, cached_path)
                    except OSError:
                        pass
                    return thumb_bytes, "image/jpeg", HTTPStatus.OK

            if HAS_SIPS:
                src_tmp = self.thumb_cache_dir / f"{cache_key}.{tid}.src{ext or '.jpg'}"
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

    def _get_image_info_cached(self, path: Path, stat: os.stat_result) -> tuple[int | None, int | None, str | None]:
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        cached = self._img_info_cache.get(key)
        if cached is not None:
            return cached
        info = read_image_info(path)
        self._img_info_cache[key] = info
        return info

    def _probe_one_media(
        self, kind: str, path: Path, stat: os.stat_result
    ) -> tuple[tuple[str, int, int], Any, tuple[str, int, int, str, int | None, int | None, float | None, str, str]]:
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        if kind == "video":
            info = extract_video_fast_info(path, stat)
            rec_at, rec_src, dur, w, h = info
            row = (str(path), stat.st_mtime_ns, stat.st_size, "video", w, h, dur, rec_at, rec_src)
            return key, info, row
        w, h, exif_dt = read_image_info(path)
        info = (w, h, exif_dt)
        row = (str(path), stat.st_mtime_ns, stat.st_size, "img", w, h, None, exif_dt or "", "exif" if exif_dt else "file")
        return key, info, row

    def _start_background_probe(
        self, tasks: list[tuple[str, Path, os.stat_result]], ws_key: str
    ) -> None:
        if not tasks:
            return
        self._bg_probe_gen += 1
        my_gen = self._bg_probe_gen

        def worker() -> None:
            batch: list[tuple[str, int, int, str, int | None, int | None, float | None, str, str]] = []
            for kind, p, st in tasks:
                if my_gen != self._bg_probe_gen:
                    return
                if self._scan_progress.get("active"):
                    time.sleep(0.2)
                self._yield_for_media_priority()
                try:
                    key, info, row = self._probe_one_media(kind, p, st)
                    if kind == "video":
                        self._video_info_cache[key] = info
                    else:
                        self._img_info_cache[key] = info
                    batch.append(row)
                except OSError:
                    continue
                if len(batch) >= 200:
                    self.probe_db.upsert_many(batch)
                    batch.clear()
                    time.sleep(0.02)
            if batch:
                self.probe_db.upsert_many(batch)
            if my_gen == self._bg_probe_gen:
                self.invalidate_workspace_cache(ws_key)

        threading.Thread(target=worker, daemon=True).start()

    def _start_bg_thumb_warmer(
        self, tasks: list[tuple[str, str, Path, int, int]], ws_key: str
    ) -> None:
        """Quietly pre-warm uncached thumbnails on NVMe SSD during idle moments."""
        if not tasks:
            return
        self._bg_warm_gen += 1
        my_gen = self._bg_warm_gen

        def worker() -> None:
            time.sleep(0.6)  # Let visible viewport thumbs finish first
            for kind, rel_posix, path, mtime_ns, size in tasks:
                if my_gen != self._bg_warm_gen:
                    return
                active = self.get_active_root()
                if active is None or str(active) != ws_key:
                    return
                if self._scan_progress.get("active"):
                    return
                self._yield_for_media_priority()
                if kind == "video":
                    cache_name = f"v_{hashlib.sha1(f'vid|{path}|{mtime_ns}|{size}|{THUMB_MAX_DIM}'.encode('utf-8')).hexdigest()[:24]}.jpg"
                    if self._find_cached_thumb(cache_name) is None:
                        self.get_or_create_video_thumbnail(rel_posix)
                else:
                    cache_name = f"{hashlib.sha1(f'{path}|{mtime_ns}|{size}|{THUMB_MAX_DIM}'.encode('utf-8')).hexdigest()[:24]}.jpg"
                    if self._find_cached_thumb(cache_name) is None:
                        self.get_or_create_thumbnail(rel_posix)
                time.sleep(0.01)

        threading.Thread(target=worker, daemon=True).start()

    def _get_image_dims_cached(self, path: Path, stat: os.stat_result) -> tuple[int | None, int | None]:
        w, h, _dt = self._get_image_info_cached(path, stat)
        return w, h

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
        if not HAS_IMAGE_THUMB_ENGINE or suffix == ".gif" or stat.st_size <= THUMB_SKIP_BYTES:
            return target, HTTPStatus.OK

        cache_key = hashlib.sha1(
            f"{target}|{stat.st_mtime_ns}|{stat.st_size}|{THUMB_MAX_DIM}".encode("utf-8")
        ).hexdigest()[:24]
        cache_name = f"{cache_key}.jpg"
        hit = self._find_cached_thumb(cache_name)
        if hit is not None:
            return hit, HTTPStatus.OK
        cached_path = self.thumb_cache_dir / cache_name

        with self._thumb_inflight_guard:
            key_lock = self._thumb_inflight.get(cache_key)
            if key_lock is None:
                key_lock = threading.Lock()
                self._thumb_inflight[cache_key] = key_lock

        with key_lock:
            hit = self._find_cached_thumb(cache_name)
            if hit is not None:
                return hit, HTTPStatus.OK
            self.thumb_cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.thumb_cache_dir / f"{cache_key}.{threading.get_ident()}.tmp.jpg"
            with self._thumb_sem:
                try:
                    # Fast in-process PIL path (Windows & macOS, ~10ms)
                    if HAS_PIL:
                        thumb_bytes = _make_pil_thumb_bytes(target, THUMB_MAX_DIM, 76)
                        if thumb_bytes:
                            tmp_path.write_bytes(thumb_bytes)
                            os.replace(tmp_path, cached_path)
                            return cached_path, HTTPStatus.OK

                    if HAS_SIPS:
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

                    if HAS_WIN_SHELL_THUMB:
                        thumb_bytes = _win_shell_thumb_jpeg(target, THUMB_MAX_DIM, 76)
                        if thumb_bytes:
                            tmp_path.write_bytes(thumb_bytes)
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

    def get_or_create_video_thumbnail(self, raw_rel_path: str) -> tuple[Path | None, int]:
        """Return a fast SSD-cached ~20KB JPEG cover frame for a video file."""
        if not HAS_VIDEO_THUMB_ENGINE:
            return None, HTTPStatus.NOT_FOUND

        target, status_code = self.resolve_media_path(raw_rel_path)
        if target is None:
            return None, status_code

        try:
            stat = target.stat()
        except OSError:
            return None, HTTPStatus.NOT_FOUND

        cache_key = hashlib.sha1(
            f"vid|{target}|{stat.st_mtime_ns}|{stat.st_size}|{THUMB_MAX_DIM}".encode("utf-8")
        ).hexdigest()[:24]
        cache_name = f"v_{cache_key}.jpg"
        hit = self._find_cached_thumb(cache_name)
        if hit is not None:
            return hit, HTTPStatus.OK
        cached_path = self.thumb_cache_dir / cache_name

        with self._thumb_inflight_guard:
            key_lock = self._thumb_inflight.get(cache_name)
            if key_lock is None:
                key_lock = threading.Lock()
                self._thumb_inflight[cache_name] = key_lock

        with key_lock:
            hit = self._find_cached_thumb(cache_name)
            if hit is not None:
                return hit, HTTPStatus.OK
            # Yield briefly if a user video stream/seek just started so playback never stutters
            self._yield_for_media_priority()
            self.thumb_cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.thumb_cache_dir / f"v_{cache_key}.{threading.get_ident()}.tmp.jpg"
            with self._video_thumb_sem:
                self._yield_for_media_priority()
                try:
                    thumb_bytes = _make_video_thumb_bytes(target, THUMB_MAX_DIM, 78)
                    if thumb_bytes:
                        tmp_path.write_bytes(thumb_bytes)
                        os.replace(tmp_path, cached_path)
                        return cached_path, HTTPStatus.OK
                except OSError:
                    pass
                finally:
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
            return None, HTTPStatus.NOT_FOUND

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
        if exact.get("_reset"):
            return exact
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

    def scan_library(self, override_root: Path | None = None, force_refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            cfg = self._load_config_unlocked()
            meta = self._load_metadata_unlocked()
            active_ws = override_root if override_root is not None else self.active_workspace

        workspaces_list = cfg.get("workspaces", [])
        tag_groups = meta.get("tag_groups", DEFAULT_TAG_GROUPS)

        if active_ws is None or not active_ws.exists() or not active_ws.is_dir():
            return {
                "ok": True,
                "platform": sys.platform,
                "needs_workspace": True,
                "workspace": None,
                "workspaces": workspaces_list,
                "settings": {"enable_images": False, "group_image_folders": False, "enable_cbz": False},
                "tag_groups": tag_groups,
                "videos": [],
            }

        video_root = active_ws
        ws_key = str(video_root)
        ws_settings = self._get_workspace_settings(meta, ws_key)
        settings_sig = (
            bool(ws_settings.get("enable_images", False)),
            bool(ws_settings.get("group_image_folders", False)),
            bool(ws_settings.get("enable_cbz", False)),
        )
        try:
            root_mtime_ns = video_root.stat().st_mtime_ns
        except OSError:
            root_mtime_ns = 0

        if not force_refresh:
            snap = self._ws_snapshot_cache.get(ws_key)
            if snap is not None:
                snap_time, snap_root_mtime, snap_settings_sig, snap_payload = snap
                if (
                    (time.monotonic() - snap_time) < 30.0
                    and snap_root_mtime == root_mtime_ns
                    and snap_settings_sig == settings_sig
                ):
                    cached_out = dict(snap_payload)
                    cached_out["workspaces"] = workspaces_list
                    return cached_out

        ws_token = hashlib.sha1(ws_key.encode("utf-8")).hexdigest()[:8]
        ws_tag_groups = self._get_workspace_tag_groups(meta, ws_key)
        enable_images, group_image_folders, enable_cbz = settings_sig
        videos_meta = meta.get("workspaces", {}).get(ws_key, {})
        if not isinstance(videos_meta, dict):
            videos_meta = {}
        fallback_index = self._build_fallback_meta_index(meta, ws_key)

        items: list[dict[str, Any]] = []
        warm_tasks: list[tuple[str, str, Path, int, int]] = []

        self._scan_cancel_event.clear()
        self._scan_progress = {
            "active": True,
            "phase": "listing",
            "workspace": _workspace_name(video_root),
            "done": 0,
            "total": 0,
            "files_seen": 0,
        }
        cancelled = False
        total_items_est = 0
        try:
            folder_batches: list[tuple[Path, list[tuple[Path, str, os.stat_result]]]] = []
            files_seen = 0
            for folder, _dirnames, file_entries in _scandir_walk(video_root, self._scan_cancel_event):
                if self._scan_cancel_event.is_set():
                    cancelled = True
                    break
                if not file_entries:
                    continue
                files_seen += len(file_entries)
                folder_batches.append((folder, file_entries))
                for p, _name, _st in file_entries:
                    ext = p.suffix.lower()
                    if ext in VIDEO_EXTS or (enable_images and ext in IMAGE_EXTS) or (enable_cbz and ext in CBZ_EXTS):
                        total_items_est += 1
                self._scan_progress["total"] = total_items_est
                self._scan_progress["files_seen"] = files_seen

            if cancelled or self._scan_cancel_event.is_set():
                return {"ok": False, "cancelled": True, "error": "已停止載入資料夾"}

            # Deterministic folder ordering after parallel subtree scan
            folder_batches.sort(key=lambda pair: str(pair[0]).lower())

            # Pass 1 (in-memory only, 0 file opens): organize folders, resolve covers, collect uncached probes
            prepared_folders: list[dict[str, Any]] = []
            probe_tasks: list[tuple[str, Path, os.stat_result]] = []
            probe_seen: set[tuple[str, int, int]] = set()

            def _enqueue_probe(kind: str, p: Path, st: os.stat_result) -> None:
                key = (str(p), st.st_mtime_ns, st.st_size)
                if key in probe_seen:
                    return
                if kind == "video":
                    if key in self._video_info_cache:
                        return
                else:
                    if key in self._img_info_cache:
                        return
                probe_seen.add(key)
                probe_tasks.append((kind, p, st))

            for folder, file_entries in folder_batches:
                if self._scan_cancel_event.is_set():
                    return {"ok": False, "cancelled": True, "error": "已停止載入資料夾"}
                is_root = folder == video_root
                stat_map: dict[Path, os.stat_result] = {p: st for p, _name, st in file_entries}
                visible_files = [p for p, _name, _st in file_entries]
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

                used_cover_local_names: set[str] = set()
                used_cover_resolved: set[Path] = set()
                video_records: list[tuple[Path, os.stat_result, str, dict[str, Any], Path | None]] = []

                for vf in video_files:
                    stat = stat_map.get(vf)
                    if stat is None:
                        try:
                            stat = vf.stat()
                        except OSError:
                            continue
                    rel_id = self._rel_posix(video_root, vf)
                    _enqueue_probe("video", vf, stat)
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
                            vf_stem_l = vf.stem.lower()
                            for img in image_files:
                                if img.stem.lower() == vf_stem_l:
                                    cover_path = img
                                    break
                        else:
                            if len(video_files) == 1:
                                cover_path = self._pick_folder_cover(image_files, vf.stem)
                            else:
                                vf_stem_l = vf.stem.lower()
                                same_name = [img for img in image_files if img.stem.lower() == vf_stem_l]
                                if same_name:
                                    cover_path = same_name[0]
                                elif len(image_files) == 1:
                                    cover_path = image_files[0]

                    if cover_path is not None:
                        if cover_path.parent == folder:
                            used_cover_local_names.add(cover_path.name.lower())
                        else:
                            used_cover_resolved.add(cover_path.resolve())
                    video_records.append((vf, stat, rel_id, entry_meta, cover_path))

                remaining_images: list[Path] = []
                if enable_images and image_files:
                    if not used_cover_local_names and not used_cover_resolved:
                        remaining_images = image_files
                    elif not used_cover_resolved:
                        remaining_images = [
                            img for img in image_files if img.name.lower() not in used_cover_local_names
                        ]
                    else:
                        remaining_images = [
                            img for img in image_files
                            if img.name.lower() not in used_cover_local_names
                            and img.resolve() not in used_cover_resolved
                        ]

                    if remaining_images:
                        if not is_root and group_image_folders:
                            rel_folder = self._rel_posix(video_root, folder)
                            comic_id = f"comic:{rel_folder}"
                            c_meta = self._resolve_entry_meta(
                                videos_meta, fallback_index, comic_id, "comic", folder.name
                            )
                            cov_img = remaining_images[0]
                            scov = c_meta.get("cover")
                            if isinstance(scov, str) and scov:
                                cand = (video_root / scov).resolve()
                                if cand.exists() and cand.is_file():
                                    try:
                                        cand.relative_to(video_root)
                                        cov_img = cand
                                    except ValueError:
                                        pass
                            else:
                                for img in remaining_images:
                                    if img.stem.lower() in ("cover", "thumb", "folder"):
                                        cov_img = img
                                        break
                            cov_st = stat_map.get(cov_img)
                            if cov_st is not None:
                                _enqueue_probe("img", cov_img, cov_st)
                        else:
                            for img in remaining_images:
                                st = stat_map.get(img)
                                if st is not None:
                                    _enqueue_probe("img", img, st)

                prepared_folders.append({
                    "folder": folder,
                    "is_root": is_root,
                    "stat_map": stat_map,
                    "visible_files": visible_files,
                    "video_records": video_records,
                    "remaining_images": remaining_images,
                    "skipped_covers": len(image_files) - len(remaining_images) if (enable_images and image_files) else 0,
                    "cbz_files": cbz_files,
                    "subtitle_files": subtitle_files,
                })

            # Pass 2: Parallel header probing for up to SYNC_PROBE_LIMIT uncached files
            self._scan_progress["phase"] = "scanning"
            sync_tasks = probe_tasks[:SYNC_PROBE_LIMIT]
            bg_tasks = probe_tasks[SYNC_PROBE_LIMIT:]
            if sync_tasks:
                new_db_rows: list[tuple[str, int, int, str, int | None, int | None, float | None, str, str]] = []
                probe_total = max(len(sync_tasks), total_items_est)
                self._scan_progress["total"] = probe_total
                probed_done = 0
                with ThreadPoolExecutor(max_workers=6) as ex:
                    futures = [ex.submit(self._probe_one_media, k, p, st) for k, p, st in sync_tasks]
                    for fut in as_completed(futures):
                        if self._scan_cancel_event.is_set():
                            return {"ok": False, "cancelled": True, "error": "已停止載入資料夾"}
                        probed_done += 1
                        if probed_done % 4 == 0 or probed_done == len(sync_tasks):
                            self._scan_progress["done"] = probed_done
                        try:
                            key, info, row = fut.result()
                            if row[3] == "video":
                                self._video_info_cache[key] = info
                            else:
                                self._img_info_cache[key] = info
                            new_db_rows.append(row)
                        except OSError:
                            continue
                self.probe_db.upsert_many(new_db_rows)

            if bg_tasks:
                self._start_background_probe(bg_tasks, ws_key)

            # Pass 3: Assemble API items from in-memory caches
            self._scan_progress["total"] = total_items_est
            done_count = 0

            for pf in prepared_folders:
                if self._scan_cancel_event.is_set():
                    return {"ok": False, "cancelled": True, "error": "已停止載入資料夾"}
                folder: Path = pf["folder"]
                is_root: bool = pf["is_root"]
                stat_map = pf["stat_map"]
                visible_files: list[Path] = pf["visible_files"]
                video_records = pf["video_records"]
                remaining_images: list[Path] = pf["remaining_images"]
                cbz_files: list[Path] = pf["cbz_files"]
                subtitle_files: list[Path] = pf["subtitle_files"]

                # Discover font files in same folder or Fonts/ subfolder (only if folder has videos & subtitles)
                folder_fonts: list[dict[str, str]] = []
                if video_records and subtitle_files:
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
                            fst = stat_map.get(fp) or fp.stat()
                            frel = self._rel_posix(video_root, fp)
                            folder_fonts.append({
                                "name": fp.stem,
                                "filename": fp.name,
                                "url": self._media_url(ws_token, frel, fst.st_mtime),
                            })
                        except OSError:
                            continue

                for vf, stat, rel_id, entry_meta, cover_path in video_records:
                    if self._scan_cancel_event.is_set():
                        return {"ok": False, "cancelled": True, "error": "已停止載入資料夾"}
                    done_count += 1
                    if done_count % 8 == 0 or done_count == total_items_est:
                        self._scan_progress["done"] = done_count

                    file_date = datetime.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d")
                    cache_key = (str(vf), stat.st_mtime_ns, stat.st_size)
                    cached_vinfo = self._video_info_cache.get(cache_key)
                    if cached_vinfo is None:
                        # Fallback for items beyond SYNC_PROBE_LIMIT (will finish in background)
                        ts = stat.st_mtime
                        birth = getattr(stat, "st_birthtime", None)
                        if isinstance(birth, (int, float)) and birth > 631152000:
                            ts = min(ts, birth)
                        cached_vinfo = (
                            datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
                            "file", None, None, None,
                        )
                    recorded_at, recorded_source, mp4_dur, mp4_w, mp4_h = cached_vinfo
                    recorded_date = recorded_at[:10]

                    default_title = (
                        folder.name if (not is_root and len(video_records) == 1) else vf.stem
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
                        duration = mp4_dur

                    width = entry_meta.get("width")
                    height = entry_meta.get("height")
                    if not isinstance(width, int) or width <= 0:
                        width = mp4_w
                    if not isinstance(height, int) or height <= 0:
                        height = mp4_h

                    cover_url = None
                    thumb_url = None
                    if cover_path is not None:
                        try:
                            cov_st = stat_map.get(cover_path) or cover_path.stat()
                            cover_rel = self._rel_posix(video_root, cover_path)
                            cover_url = self._media_url(ws_token, cover_rel, cov_st.st_mtime)
                            thumb_url = self._thumb_url(ws_token, cover_rel, cov_st.st_mtime)
                            if len(warm_tasks) < 300 and cov_st.st_size > THUMB_SKIP_BYTES:
                                warm_tasks.append(("img", cover_rel, cover_path, cov_st.st_mtime_ns, cov_st.st_size))
                        except OSError:
                            cover_url = None
                            thumb_url = None
                    elif HAS_VIDEO_THUMB_ENGINE:
                        thumb_url = self._video_thumb_url(ws_token, rel_id, stat.st_mtime, stat.st_size)
                        if len(warm_tasks) < 300:
                            warm_tasks.append(("video", rel_id, vf, stat.st_mtime_ns, stat.st_size))

                    matched_subs: list[dict[str, str]] = []
                    if subtitle_files:
                        v_stem_l = vf.stem.lower()
                        v_prefix_l = v_stem_l + "."
                        for sf in subtitle_files:
                            s_stem_l = sf.stem.lower()
                            if s_stem_l == v_stem_l or s_stem_l.startswith(v_prefix_l):
                                try:
                                    sst = stat_map.get(sf) or sf.stat()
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
                            "video_url": self._media_url(ws_token, rel_id, stat.st_mtime),
                            "cover_url": cover_url,
                            "thumb_url": thumb_url,
                            "has_cover": cover_url is not None,
                            "subtitles": matched_subs,
                            "fonts": folder_fonts if matched_subs else [],
                            "date": display_date,
                            "file_date": file_date,
                            "has_custom_date": bool(isinstance(custom_date, str) and custom_date.strip()),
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

                if pf["skipped_covers"] > 0:
                    done_count += pf["skipped_covers"]
                    self._scan_progress["done"] = done_count

                if enable_images and remaining_images:
                    if not is_root and group_image_folders:
                        rel_folder = self._rel_posix(video_root, folder)
                        comic_id = f"comic:{rel_folder}"
                        entry_meta = self._resolve_entry_meta(
                            videos_meta, fallback_index, comic_id, "comic", folder.name
                        )

                        pages: list[dict[str, str]] = []
                        total_bytes = 0
                        latest_mtime = 0.0
                        for img in remaining_images:
                            done_count += 1
                            st = stat_map.get(img)
                            if st is None:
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
                                "thumb_url": self._thumb_url(ws_token, rel_img, st.st_mtime),
                            })
                        self._scan_progress["done"] = done_count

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
                                cov_st = stat_map.get(cover_img_path) or cover_img_path.stat()
                                cov_rel = self._rel_posix(video_root, cover_img_path)
                                cover_url = self._media_url(ws_token, cov_rel, cov_st.st_mtime)
                                thumb_url = self._thumb_url(ws_token, cov_rel, cov_st.st_mtime)
                                cov_w, cov_h, _dt = self._img_info_cache.get(
                                    (str(cover_img_path), cov_st.st_mtime_ns, cov_st.st_size),
                                    (None, None, None),
                                )
                                if len(warm_tasks) < 300 and cov_st.st_size > THUMB_SKIP_BYTES:
                                    warm_tasks.append(("img", cov_rel, cover_img_path, cov_st.st_mtime_ns, cov_st.st_size))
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
                    else:
                        rel_folder_str = "" if is_root else self._rel_posix(video_root, folder)
                        for img in remaining_images:
                            if self._scan_cancel_event.is_set():
                                return {"ok": False, "cancelled": True, "error": "已停止載入資料夾"}
                            done_count += 1
                            if done_count % 16 == 0 or done_count == total_items_est:
                                self._scan_progress["done"] = done_count
                            st = stat_map.get(img)
                            if st is None:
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
                            img_url = self._media_url(ws_token, rel_img, st.st_mtime)
                            thumb_url = self._thumb_url(ws_token, rel_img, st.st_mtime)
                            if len(warm_tasks) < 300 and st.st_size > THUMB_SKIP_BYTES:
                                warm_tasks.append(("img", rel_img, img, st.st_mtime_ns, st.st_size))

                            img_w, img_h, exif_dt = self._img_info_cache.get(
                                (str(img), st.st_mtime_ns, st.st_size), (None, None, None)
                            )
                            if exif_dt:
                                recorded_at = exif_dt
                                recorded_date = exif_dt[:10]
                                recorded_source = "exif"
                            else:
                                ts = st.st_mtime
                                birth = getattr(st, "st_birthtime", None)
                                if isinstance(birth, (int, float)) and birth > 631152000:
                                    ts = min(ts, birth)
                                recorded_at = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
                                recorded_date = recorded_at[:10]
                                recorded_source = "file"
                            default_title = img.stem
                            title = (
                                entry_meta.get("title")
                                if isinstance(entry_meta.get("title"), str) and entry_meta.get("title").strip()
                                else default_title
                            )
                            custom_date = entry_meta.get("custom_date")
                            has_custom_date = bool(isinstance(custom_date, str) and custom_date.strip())
                            display_date = custom_date if has_custom_date else file_date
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
                                    "has_custom_date": has_custom_date,
                                    "recorded_at": recorded_at,
                                    "recorded_date": recorded_date,
                                    "recorded_source": recorded_source,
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
                        done_count += 1
                        if done_count % 4 == 0 or done_count == total_items_est:
                            self._scan_progress["done"] = done_count
                        st = stat_map.get(cbz_path)
                        if st is None:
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
                                "thumb_url": self._cbz_thumb_url(ws_token, rel_cbz, inner, st.st_mtime),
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
        finally:
            self._scan_progress = {
                "active": False,
                "phase": "done",
                "workspace": _workspace_name(video_root),
                "done": total_items_est,
                "total": total_items_est,
            }

        items.sort(key=lambda x: (x["date"], x["title"].lower()), reverse=True)
        result_payload = {
            "ok": True,
            "platform": sys.platform,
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
        self._ws_snapshot_cache[ws_key] = (time.monotonic(), root_mtime_ns, settings_sig, result_payload)
        if len(items) <= 2000 and warm_tasks:
            self._start_bg_thumb_warmer(warm_tasks, ws_key)
        return result_payload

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
            entry.pop("_reset", None)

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
            self.invalidate_workspace_cache(ws_key)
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
            changed = False
            if has_dur:
                new_dur = round(float(duration), 2)
                if entry.get("duration") != new_dur:
                    entry["duration"] = new_dur
                    changed = True
            if has_res:
                if entry.get("width") != int(width) or entry.get("height") != int(height):
                    entry["width"] = int(width)
                    entry["height"] = int(height)
                    changed = True
            if changed:
                self._meta_cache = meta
                self._schedule_metadata_flush_unlocked()
                self.invalidate_workspace_cache(ws_key)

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
        self.invalidate_workspace_cache(ws_key)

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
            self.invalidate_workspace_cache(ws_key)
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
        self.invalidate_workspace_cache(ws_key)

        return self._thumb_url(ws_token, normalized, target.stat().st_mtime)

    # ── Safe File Management (Reveal / Rename / Reset / Trash) ──

    def _parse_item_id(self, item_id: str) -> tuple[str, str]:
        raw = item_id.strip()
        if raw.startswith("cbz:"):
            return "cbz", raw[4:]
        if raw.startswith("photo:"):
            return "photo", raw[6:]
        if raw.startswith("comic:"):
            return "comic", raw[6:]
        return "video", raw

    def _format_item_id(self, kind: str, rel_posix: str) -> str:
        if kind == "video":
            return rel_posix
        return f"{kind}:{rel_posix}"

    def _resolve_item_target(self, item_id: str) -> tuple[Path, str, str, Path]:
        video_root = self._require_active_root()
        kind, raw_rel = self._parse_item_id(item_id)
        if not raw_rel:
            raise ValueError("缺少項目路徑")

        normalized = posixpath.normpath("/" + raw_rel).lstrip("/")
        if not normalized or normalized == ".":
            raise ValueError("不可直接對工作區根目錄執行此操作")

        candidates = [normalized]
        nfc = unicodedata.normalize("NFC", normalized)
        nfd = unicodedata.normalize("NFD", normalized)
        if nfc not in candidates:
            candidates.append(nfc)
        if nfd not in candidates:
            candidates.append(nfd)

        expect_dir = kind == "comic"
        for cand in candidates:
            target = (video_root / cand).resolve()
            try:
                target.relative_to(video_root)
            except ValueError as exc:
                raise ValueError("無效的檔案路徑") from exc
            if target == video_root:
                raise ValueError("不可直接對工作區根目錄執行此操作")
            if target.exists() and (target.is_dir() if expect_dir else target.is_file()):
                return video_root, kind, self._rel_posix(video_root, target), target

        raise FileNotFoundError("找不到指定的檔案或資料夾（可能已被移動或刪除）")

    def reveal_item(self, item_id: str) -> dict[str, Any]:
        _root, _kind, _rel, target = self._resolve_item_target(item_id)
        reveal_in_file_manager(target)
        return {"ok": True, "path": str(target)}

    def reset_item_metadata(self, item_id: str) -> dict[str, Any]:
        video_root, _kind, _rel, _target = self._resolve_item_target(item_id)
        ws_key = str(video_root)

        with self._lock:
            meta = self._load_metadata_unlocked()
            ws_bucket = meta["workspaces"].setdefault(ws_key, {})
            existing = ws_bucket.get(item_id)
            preserved: dict[str, Any] = {"_reset": True}
            if isinstance(existing, dict):
                for keep_key in ("duration", "width", "height", "_size"):
                    if keep_key in existing:
                        preserved[keep_key] = existing[keep_key]
            ws_bucket[item_id] = preserved
            self._save_metadata_unlocked(meta)
        self.invalidate_workspace_cache(ws_key)

        return {"ok": True, "id": item_id, "library": self.scan_library(force_refresh=True)}

    def rename_item(self, item_id: str, new_stem_raw: str) -> dict[str, Any]:
        video_root, kind, old_rel, target = self._resolve_item_target(item_id)
        ws_key = str(video_root)

        new_stem = str(new_stem_raw or "").strip()
        if not new_stem:
            raise ValueError("新檔名不可為空白")
        if new_stem in (".", "..") or new_stem.startswith("."):
            raise ValueError("檔名不可為「.」、「..」或以點號開頭")
        if new_stem.endswith(".") or INVALID_FILENAME_RE.search(new_stem):
            raise ValueError('檔名不可包含特殊字元（/ \\ : * ? " < > |）或以點號結尾')

        if kind == "comic":
            new_name = new_stem
        else:
            # Extension is strictly locked for files
            new_name = new_stem + target.suffix

        if new_name == target.name:
            return {
                "ok": True,
                "old_id": item_id,
                "new_id": item_id,
                "new_filename": target.name,
                "unchanged": True,
                "library": self.scan_library(),
            }

        new_path = target.parent / new_name
        try:
            new_path.resolve().relative_to(video_root)
        except ValueError as exc:
            raise ValueError("目標檔名超出工作區範圍") from exc

        is_case_only_rename = False
        if new_path.exists():
            try:
                is_case_only_rename = os.path.samefile(target, new_path)
            except OSError:
                is_case_only_rename = False
            if not is_case_only_rename:
                raise ValueError(f"同資料夾已存在「{new_name}」，請換一個名稱")

        # For videos without an explicit cover in metadata, preserve an existing same-stem cover link
        preserved_cover_rel: str | None = None
        if kind == "video":
            try:
                old_stem_l = target.stem.lower()
                for sib in target.parent.iterdir():
                    if (
                        sib.is_file()
                        and not sib.name.startswith(".")
                        and not sib.name.startswith("._")
                        and sib.suffix.lower() in IMAGE_EXTS
                        and sib.stem.lower() == old_stem_l
                    ):
                        preserved_cover_rel = self._rel_posix(video_root, sib)
                        break
            except OSError:
                preserved_cover_rel = None

        try:
            if is_case_only_rename:
                tmp_hop = target.parent / f".shrink_rename_tmp_{os.getpid()}_{threading.get_ident()}{target.suffix}"
                target.rename(tmp_hop)
                try:
                    tmp_hop.rename(new_path)
                except OSError:
                    tmp_hop.rename(target)
                    raise
            else:
                target.rename(new_path)
        except OSError as exc:
            raise RuntimeError(f"無法重新命名：{exc}") from exc

        new_rel = self._rel_posix(video_root, new_path)
        new_id = self._format_item_id(kind, new_rel)

        with self._lock:
            meta = self._load_metadata_unlocked()
            ws_bucket = meta["workspaces"].setdefault(ws_key, {})

            entry = ws_bucket.pop(item_id, None)
            if not isinstance(entry, dict):
                entry = {}

            if kind == "video" and preserved_cover_rel and not entry.get("cover"):
                entry["cover"] = preserved_cover_rel

            if kind == "comic":
                old_prefix = old_rel + "/"
                new_prefix = new_rel + "/"
                if isinstance(entry.get("cover"), str) and entry["cover"].startswith(old_prefix):
                    entry["cover"] = new_prefix + entry["cover"][len(old_prefix):]

                # Also migrate any child entries inside the renamed folder
                migrated_children: list[tuple[str, str, Any]] = []
                for k in list(ws_bucket.keys()):
                    ckind, crel = self._parse_item_id(k)
                    if crel.startswith(old_prefix):
                        ncrel = new_prefix + crel[len(old_prefix):]
                        nckey = self._format_item_id(ckind, ncrel)
                        cval = ws_bucket.pop(k)
                        if isinstance(cval, dict) and isinstance(cval.get("cover"), str) and cval["cover"].startswith(old_prefix):
                            cval["cover"] = new_prefix + cval["cover"][len(old_prefix):]
                        migrated_children.append((nckey, ncrel, cval))
                for nckey, _ncrel, cval in migrated_children:
                    ws_bucket[nckey] = cval

            if entry:
                ws_bucket[new_id] = entry

            self._save_metadata_unlocked(meta)
        self.invalidate_workspace_cache(ws_key)

        return {
            "ok": True,
            "old_id": item_id,
            "new_id": new_id,
            "new_filename": new_path.name,
            "library": self.scan_library(force_refresh=True),
        }

    def trash_item(self, item_id: str) -> dict[str, Any]:
        video_root, kind, old_rel, target = self._resolve_item_target(item_id)
        ws_key = str(video_root)
        trashed_name = target.name

        move_to_system_trash(target)

        with self._lock:
            meta = self._load_metadata_unlocked()
            ws_bucket = meta["workspaces"].get(ws_key)
            if isinstance(ws_bucket, dict):
                ws_bucket.pop(item_id, None)
                if kind == "comic":
                    old_prefix = old_rel + "/"
                    for k in list(ws_bucket.keys()):
                        _ckind, crel = self._parse_item_id(k)
                        if crel.startswith(old_prefix):
                            ws_bucket.pop(k, None)
                self._save_metadata_unlocked(meta)
        self.invalidate_workspace_cache(ws_key)

        return {
            "ok": True,
            "trashed_id": item_id,
            "trashed_name": trashed_name,
        }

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


class ShrinkHTTPServer(ThreadingHTTPServer):
    """High-throughput local HTTP/1.1 server tuned for Windows loopback & large video libraries."""
    request_queue_size = 128
    daemon_threads = True
    allow_reuse_address = True


class ShrinkRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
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
        if parsed.path.startswith("/video-thumb/"):
            self._serve_video_thumb(parsed.path[len("/video-thumb/"):], head_only=True)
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
            qs = urllib.parse.parse_qs(parsed.query)
            force_refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            self._send_json(self.store.scan_library(force_refresh=force_refresh))
            return

        if path == "/api/scan-progress":
            self._send_json(self.store.get_scan_progress())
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

        if path.startswith("/video-thumb/"):
            self._serve_video_thumb(path[len("/video-thumb/"):], head_only=False)
            return

        if path.startswith("/media/"):
            self._serve_media(path[len("/media/"):], head_only=False)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        try:
            if path == "/api/scan-cancel":
                self.store.cancel_scan()
                self._send_json({"ok": True})
                return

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

            if path == "/api/item/reveal":
                result = self.store.reveal_item(str(body.get("id", "")))
                self._send_json(result)
                return

            if path == "/api/item/rename":
                result = self.store.rename_item(
                    str(body.get("id", "")),
                    str(body.get("new_stem", "")),
                )
                self._send_json(result)
                return

            if path == "/api/item/reset":
                result = self.store.reset_item_metadata(str(body.get("id", "")))
                self._send_json(result)
                return

            if path == "/api/item/trash":
                result = self.store.trash_item(str(body.get("id", "")))
                self._send_json(result)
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
        self.send_header("Access-Control-Allow-Origin", "*")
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
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    def _serve_video_thumb(self, raw_rel_path: str, head_only: bool = False) -> None:
        target, status_code = self.store.get_or_create_video_thumbnail(raw_rel_path)
        if target is None:
            self.send_error(status_code)
            return
        try:
            data = target.read_bytes()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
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

        is_video_stream = mime_type.startswith("video/")
        if is_video_stream and not head_only:
            self.store.note_media_activity()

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
                        elif is_video_stream and file_size > VIDEO_RANGE_CHUNK_STREAM:
                            # Tail-aware moov=END optimization: deliver the full tail (<=32 MB)
                            # in a single read; otherwise cap open-ended chunks so Keep-Alive reuses.
                            remaining_tail = file_size - start
                            if start > 0 and remaining_tail <= VIDEO_TAIL_FULL_THRESHOLD:
                                end = file_size - 1
                            else:
                                cap = VIDEO_RANGE_CHUNK_INITIAL if start == 0 else VIDEO_RANGE_CHUNK_STREAM
                                end = min(file_size - 1, start + cap - 1)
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
            # Allow browser RAM/disk Range cache so hover preview -> player open is instantaneous
            self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()

        if head_only:
            return

        chunk_size = 524288  # 512 KB chunks for fast sequential HDD throughput
        try:
            with target.open("rb", buffering=1048576) as fp:
                fp.seek(start)
                remaining = content_length
                while remaining > 0:
                    chunk = fp.read(min(chunk_size, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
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
    server = ShrinkHTTPServer(("127.0.0.1", port), ShrinkRequestHandler)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"

    # Dedicated sidecar port for thumbnails so Chrome gets 6 extra parallel sockets
    thumb_server: ShrinkHTTPServer | None = None
    thumb_port = find_free_port(actual_port + 1)
    if thumb_port and thumb_port != actual_port:
        try:
            thumb_server = ShrinkHTTPServer(("127.0.0.1", thumb_port), ShrinkRequestHandler)
            actual_thumb_port = thumb_server.server_address[1]
            store.thumb_base_url = f"http://127.0.0.1:{actual_thumb_port}"
            threading.Thread(target=thumb_server.serve_forever, daemon=True).start()
        except OSError:
            thumb_server = None
            store.thumb_base_url = ""

    active_ws = store.get_active_root()
    engines: list[str] = []
    if HAS_PIL:
        engines.append("PIL-Draft")
    elif HAS_SIPS:
        engines.append("sips")
    if HAS_CV2:
        engines.append("OpenCV-FFmpeg")
    elif FFMPEG_BIN:
        engines.append("ffmpeg")
    elif HAS_WIN_SHELL_THUMB:
        engines.append("WinShell")
    elif HAS_MAC_QL_THUMB:
        engines.append("macOS-QuickLook")

    print("=" * 56)
    print(f"  Shrink v{APP_VERSION} 已啟動：{url}")
    if store.thumb_base_url:
        print(f"  縮圖專用通道：{store.thumb_base_url}")
    print(f"  目前工作區　：{active_ws if active_ws else '尚未指定（請於網頁介面選擇資料夾）'}")
    print(f"  資料庫目錄　：{app_dir}")
    print(f"  縮圖快取區　：{store.thumb_cache_dir}")
    print(f"  加速引擎　　：{', '.join(engines) if engines else '標準模式'}")
    print("  （僅限本機連線，完全離線；按 Ctrl+C 或關閉視窗結束）")
    print("=" * 56)

    if not args.no_browser:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止 Shrink。")
    finally:
        store.flush_config()
        store.flush_metadata()
        server.server_close()
        if thumb_server is not None:
            try:
                thumb_server.shutdown()
                thumb_server.server_close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
