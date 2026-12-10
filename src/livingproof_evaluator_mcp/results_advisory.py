# SPDX-License-Identifier: Apache-2.0
"""Read an immutable Results run into the offline advisory lifecycle."""

import json
import os
import stat
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from livingproof_results import Run, RunVerificationError
from livingproof_results.run import RUN_FILE

from livingproof_evaluator_mcp.advisory_state import Request


def _manifest_bytes(path: Path) -> bytes:
    # Use the same no-follow behavior as Results for artifact hashing. Nonblocking
    # open also avoids waiting on a FIFO if a path changes between checks.
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("run.json must be a regular file")
    flags = os.O_RDONLY
    for flag in ("O_BINARY", "O_NONBLOCK", "O_NOFOLLOW"):
        flags |= getattr(os, flag, 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise ValueError("run.json changed while opening")
        return handle.read()


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("run.json contains a duplicate object key")
        obj[key] = value
    return obj


def request_from_run(
    folder: Path, *, request_id: UUID, opened_at: datetime, deadline: datetime
) -> Request:
    """Validate a local, immutable Results run and bind the exact manifest bytes.

    Decode one snapshot for both hashing and the released Results validator.
    Results owns the manifest schema, safe artifact paths, and hash checks.
    This function neither changes a run nor persists any side records.
    """
    folder = Path(folder)
    if folder.is_symlink() or not folder.is_dir():
        raise RunVerificationError(folder, ["Run folder must be a real directory."])
    try:
        snapshot = _manifest_bytes(folder / RUN_FILE)
        manifest = json.loads(snapshot.decode("utf-8"), object_pairs_hook=_unique_object)
    except (OSError, ValueError) as exc:
        raise RunVerificationError(folder, [str(exc)]) from exc

    run = Run(folder, manifest).verify()
    try:
        if _manifest_bytes(folder / RUN_FILE) != snapshot:
            raise ValueError("run.json changed during verification")
    except (OSError, ValueError) as exc:
        raise RunVerificationError(folder, [str(exc)]) from exc

    return Request(
        run.id, request_id, sha256(snapshot).hexdigest(), manifest["verdict"], opened_at, deadline
    )
