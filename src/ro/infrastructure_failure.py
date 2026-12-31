"""Confirmed infrastructure failures of a Fluent stage (licensing), read from its own output.

A stage child (meshing, solve, extraction) that exits non-zero is normally a
CFD stage failure of the design. When its transcript shows that Fluent could
not obtain or keep a license, the design was never evaluated: the outcome is
infrastructure, not an observation.

Only explicit failure messages count. A normal transcript names the license
server (``Connected License Server List: ...``); that line, or any other
mention of licensing, is not a failure. A license signature next to a
finished stage artifact is ambiguous and is never retried or committed
automatically.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path
from typing import Iterable

INFRASTRUCTURE = "infrastructure"
AMBIGUOUS = "ambiguous"

# Explicit messages of Ansys licensing (Shared Web License and FlexNet) that end a session.
LICENSE_FAILURE_PATTERNS = (
    ("license_unexpected_problem", re.compile(r"Unexpected license problem", re.IGNORECASE)),
    ("flexnet_error", re.compile(r"FlexNet Licensing error", re.IGNORECASE)),
    ("license_checkout_failed", re.compile(
        r"license checkout failed|(?:failed|unable|could not|cannot) to check ?out (?:a |the )?license"
        r"|(?:unable|could not|cannot|failed to) (?:obtain|acquire|check ?out) (?:a |the |any )?license",
        re.IGNORECASE)),
    ("license_unavailable", re.compile(
        r"no licenses? (?:is |are )?(?:currently )?available|all licenses are (?:currently )?in use",
        re.IGNORECASE)),
    ("license_server_unreachable", re.compile(
        r"(?:cannot|unable to|could not|failed to) connect to (?:the |any )?license server"
        r"|license server (?:system )?(?:is )?(?:not available|unavailable|down|not responding|unreachable)",
        re.IGNORECASE)),
    ("license_lost", re.compile(
        r"lost (?:the )?(?:connection to (?:the )?)?license(?: server)?\b|license (?:connection |server connection )?"
        r"(?:was |has been )lost",
        re.IGNORECASE)),
)
TRANSCRIPT_SUFFIXES = (".trn", ".log", ".txt", ".out", ".err")
READ_LIMIT = 8 * 2**20


def license_signatures(text: str) -> list[dict]:
    """``[{signature, line}]`` for each explicit license failure line. Mentions are not failures."""
    found = []
    for line in (text or "").splitlines():
        for name, pattern in LICENSE_FAILURE_PATTERNS:
            if pattern.search(line):
                found.append({"signature": name, "line": line.strip()[:500]})
                break
    return found


def _read_text(path: Path) -> str:
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size <= READ_LIMIT:
            data = handle.read()
        else:
            head = handle.read(READ_LIMIT // 2)
            handle.seek(size - READ_LIMIT // 2)
            data = head + b"\n" + handle.read()
    return decode_output(data)


def decode_output(data: bytes) -> str:
    """Text of a Windows log whatever its encoding; never raises.

    UTF-8 and CP949 keep ASCII bytes as they are, so an English license message
    survives ``errors="replace"``. A UTF-16 log (BOM, or NUL bytes between ASCII
    characters, as PowerShell redirection writes) would hide it, so it is decoded
    as UTF-16 first.
    """
    sample = data[:4096]
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    if len(sample) >= 16 and sample[1::2].count(0) > 0.4 * (len(sample) // 2):
        return data.decode("utf-16-le", "replace")
    return data.decode("utf-8", "replace")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(2**20), b""):
            digest.update(block)
    return digest.hexdigest()


def stage_transcripts(root: Path, *, since: float, extra: Iterable[Path] = ()) -> list[Path]:
    """Transcript-like files under ``root`` written at or after ``since``, plus ``extra``.

    Links and reparse points are not followed. Nothing outside ``root`` is listed.
    """
    files, seen = [], set()

    def add(path: Path):
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            files.append(path)

    for path in extra:
        path = Path(path)
        if path.is_file() and not path.is_symlink():
            add(path)

    def walk(directory: Path):
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if entry.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                continue
            if stat.S_ISDIR(info.st_mode):
                walk(Path(entry.path))
            elif entry.name.lower().endswith(TRANSCRIPT_SUFFIXES) and info.st_mtime >= since - 2.0:
                add(Path(entry.path))

    if Path(root).is_dir():
        walk(Path(root))
    return files


def classify_stage_failure(transcripts: Iterable[Path], *, returncode, artifacts: Iterable[Path] = ()) -> dict | None:
    """``None`` unless a failed stage shows an explicit license failure.

    ``{"kind": "infrastructure" | "ambiguous", "signatures": [...], "evidence": [...]}``.
    ``artifacts`` are finished stage outputs (a mesh file, a final case pair);
    one of them next to a license signature makes the failure ambiguous.
    """
    if returncode == 0:
        return None
    signatures, evidence = [], []
    for path in transcripts:
        try:
            hits = license_signatures(_read_text(path))
        except OSError:
            continue
        if hits:
            signatures += [dict(hit, file=str(path)) for hit in hits]
            evidence.append({"file": str(path), "bytes": path.stat().st_size, "sha256": _sha256(path)})
    if not signatures:
        return None
    finished = [str(p) for p in artifacts if Path(p).is_file()]
    return {"kind": AMBIGUOUS if finished else INFRASTRUCTURE, "returncode": returncode,
            "signatures": signatures[:50], "signature_count": len(signatures),
            "evidence": evidence, "finished_artifacts": finished}


class InfrastructureFailure(RuntimeError):
    """A confirmed infrastructure failure of one stage. Not a CFD outcome of the design."""

    failure_class = INFRASTRUCTURE

    def __init__(self, message: str, report: dict | None = None):
        super().__init__(message)
        self.report = report or {}
