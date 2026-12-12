# SPDX-License-Identifier: Apache-2.0
"""Validate the small, self-contained review archive received at intake."""

import base64
import binascii
import io
import re
import stat
import zipfile
import zlib
from pathlib import PurePosixPath

MAX_ARCHIVE = 40 * 1024
MAX_ENCODED = (MAX_ARCHIVE + 2) // 3 * 4
MAX_CONTENT = 2 * 1024 * 1024
MAX_ENTRIES = 32
SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_ .-]{0,95}")
IMAGE_SIGNATURES = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
}


def _path(info):
    name = info.filename.removesuffix("/") if info.is_dir() else info.filename
    segments = name.split("/")
    if (
        info.orig_filename != info.filename
        or len(name) > 256
        or len(segments) > 8
        or any(not SEGMENT.fullmatch(part) or part.endswith((".", " ")) for part in segments)
    ):
        raise ValueError("Review bundle contains an unsupported path.")
    mode = stat.S_IFMT(info.external_attr >> 16)
    if mode not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG):
        raise ValueError("Review bundle may contain only regular files and directories.")
    return PurePosixPath(name)


def _validate_content(path, body):
    suffix = path.suffix.lower()
    if suffix == ".md":
        text = body.decode("utf-8")
        if not text.strip() or any(not (c.isprintable() or c in "\r\n\t") for c in text):
            raise ValueError("The Markdown review must be nonempty UTF-8 text.")
    elif suffix in IMAGE_SIGNATURES:
        if not body.startswith(IMAGE_SIGNATURES[suffix]):
            raise ValueError("An attachment does not match its image format.")
    elif suffix == ".webp":
        if not (body.startswith(b"RIFF") and body[8:12] == b"WEBP"):
            raise ValueError("An attachment does not match its image format.")
    else:
        raise ValueError("Use Markdown, PNG, JPEG, GIF or WebP in the review bundle.")


def decode_bundle(encoded):
    """Return validated relative paths and their original bytes; never extract a ZIP on disk."""
    if len(encoded) > MAX_ENCODED:
        raise ValueError("The encoded review bundle exceeds the size limit.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("Send the review ZIP as standard base64.") from None
    if not raw.startswith(b"PK\x03\x04") or len(raw) > MAX_ARCHIVE:
        raise ValueError("Send a nonempty review ZIP of at most 40 KiB.")

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES or sum(i.file_size for i in entries) > MAX_CONTENT:
                raise ValueError("Review bundle exceeds the unpacked size or entry limit.")
            paths = {}
            canonical = {}
            seen = set()
            for info in entries:
                path = _path(info)
                key = path.as_posix().lower()
                if key in seen:
                    raise ValueError("Review bundle contains duplicate paths.")
                seen.add(key)
                for part in (path, *path.parents[:-1]):
                    name = part.as_posix()
                    if canonical.setdefault(name.lower(), name) != name:
                        raise ValueError("Review bundle contains inconsistent path casing.")
                if info.is_dir():
                    if info.file_size:
                        raise ValueError("Review bundle contains an invalid directory.")
                    continue
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise ValueError("Use a ZIP with stored or deflated files.")
                paths[path] = info
            if any(parent in paths for path in paths for parent in path.parents):
                raise ValueError("Review bundle contains a file used as a directory.")
            if sum(path.suffix.lower() == ".md" for path in paths) != 1:
                raise ValueError("Include exactly one Markdown review in the bundle.")
            files = {}
            for path, info in paths.items():
                with archive.open(info) as stream:
                    body = stream.read(info.file_size + 1)
                if len(body) != info.file_size:
                    raise ValueError("Review bundle file size did not match its ZIP entry.")
                _validate_content(path, body)
                files[path] = body
            return files
    except UnicodeError:
        raise ValueError("The Markdown review must be nonempty UTF-8 text.") from None
    except (NotImplementedError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error):
        raise ValueError("The review ZIP could not be read.") from None
