"""Container-level truncation check for watched video files.

A writer that copies a file into a watched folder exposes it under its final
name from the first byte.  The settle window only proves that size and mtime
stopped changing for a moment, which is exactly what a copy stalled on a full
disk looks like: on 2026-12-06 amane's cross-device copy paused for more than
180 s and a 6.1 GB prefix of a 6.7 GB movie was uploaded and deleted at source.

Parsing the ISO base media file format box chain catches that prefix cheaply:
every box declares its own length, and the movie index (moov) is written last,
so a truncated file either overruns EOF inside a box or never reaches its
index.  Only the top level is walked, which is a handful of seeks per file.
"""
from __future__ import annotations

from pathlib import Path

# Extensions whose container structure is parseable without external tools.
CHECKED_EXT = frozenset({".mp4", ".m4v", ".mov"})

# Files below this size are not worth a parse and are never real episodes.
MIN_CHECK_BYTES = 64 * 1024

MODE_OFF = "off"
MODE_MP4 = "mp4"
MODES = (MODE_OFF, MODE_MP4)

# Top-level boxes a real movie file can carry.  Anything else found after the
# last complete box is trailing padding, not a box: aggregator releases append a
# few dozen bytes of filler (repeated letters, a long digit run) after mdat, and
# reading that filler as a header reported healthy 6 GB files as "box declares
# 900 MB past EOF" (2026-12-08, ten of sixty sampled files).  Only a box whose
# type is known can prove a real overrun.
KNOWN_BOX_TYPES = frozenset(
    {
        b"ftyp",
        b"styp",
        b"moov",
        b"moof",
        b"mdat",
        b"mfra",
        b"meco",
        b"sidx",
        b"ssix",
        b"prft",
        b"emsg",
        b"pdin",
        b"free",
        b"skip",
        b"wide",
        b"uuid",
        b"meta",
        b"udta",
    }
)

# Filler longer than this is not padding any more; something went wrong.
TRAILING_LIMIT = 1024 * 1024


def mp4_truncation(path: Path, *, size: int | None = None) -> str | None:
    """Describe why an ISO base media file is truncated, or return None."""
    try:
        total = size if size is not None else path.stat().st_size
    except OSError as exc:
        return f"cannot stat: {exc}"
    seen_ftyp = False
    seen_index = False
    offset = 0
    try:
        handle = path.open("rb")
    except OSError as exc:
        return f"cannot open: {exc}"
    junk = ""
    with handle:
        while offset + 8 <= total:
            handle.seek(offset)
            header = handle.read(8)
            if len(header) < 8:
                junk = f"box header truncated at offset {offset}"
                break
            box_size = int.from_bytes(header[0:4], "big")
            box_type = header[4:8]
            header_len = 8
            if box_size == 1:
                extra = handle.read(8)
                if len(extra) < 8:
                    junk = f"64-bit box size truncated at offset {offset}"
                    break
                box_size = int.from_bytes(extra, "big")
                header_len = 16
            elif box_size == 0:
                box_size = total - offset
            if not all(32 <= byte < 127 for byte in box_type):
                if not seen_ftyp:
                    return f"invalid box type at offset {offset}"
                junk = f"invalid box type at offset {offset}"
                break
            name = box_type.decode("ascii")
            if box_size < header_len:
                if not seen_ftyp:
                    return f"invalid {name} box size {box_size} at offset {offset}"
                junk = f"invalid {name} box size {box_size} at offset {offset}"
                break
            end = offset + box_size
            if end > total:
                if box_type not in KNOWN_BOX_TYPES:
                    # Filler that happens to look like a header, not a real box.
                    junk = f"invalid {name} box size {box_size} at offset {offset}"
                    break
                return (
                    f"{name} box declares {box_size} B at offset {offset}, "
                    f"{end - total} B past EOF"
                )
            if box_type == b"ftyp":
                seen_ftyp = True
            elif box_type in {b"moov", b"moof"}:
                seen_index = True
            offset = end
    if not seen_ftyp:
        return "no ftyp box; not an ISO base media file"
    if not seen_index:
        return "no moov/moof atom; the file was truncated before its index was written"
    if junk and total - offset > TRAILING_LIMIT:
        return f"{junk}; {total - offset} B of trailing data"
    return None


def checked_ext(ext: str) -> bool:
    """True when this extension (with or without the dot) is container-checked."""
    suffix = (ext or "").lower()
    if suffix and not suffix.startswith("."):
        suffix = "." + suffix
    return suffix in CHECKED_EXT


def problem(path: Path, *, ext: str, size: int, mode: str = MODE_MP4) -> str | None:
    """Return a human readable reason when ``path`` must not be uploaded."""
    if mode == MODE_OFF:
        return None
    if not checked_ext(ext):
        return None
    if size < MIN_CHECK_BYTES:
        return None
    return mp4_truncation(path, size=size)
