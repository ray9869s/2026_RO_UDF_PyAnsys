"""Session-bound quality evidence for the isolated three-cell BL12 mesh."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import time
import uuid

from ro.expression_window import marker, scheme_marker_command
from ro.mesh_common import _parse_surface_skewness_table, _SURFACE_SKEWNESS_HEADER
from ro.solver_common import sha256_file

RECOVERY_ENV = "RO_Q5_RECOVERY_MESH"


def workflow_paths(directory):
    """Conservative Windows budget for Fluent's nested workflow state files."""
    result = []
    for stem in ("s", "v"):
        workflow = directory / f"{stem}_workflow_files"
        result.extend((directory / f"{stem}.msh.h5", workflow / f"{stem}.wft",
                       workflow / "TaskObject3.msh.h5"))
    if any(len(str(path).encode("utf-16-le")) // 2 >= 240 for path in result):
        raise ValueError(f"Shorten the Q5 recovery root for Fluent workflow files: {directory}")
    return result


class MeshTranscript:
    """One stream, two fenced windows. Never select a transcript by filename age alone."""

    def __init__(self, log, geometry, mesh_id):
        self.log = Path(log)
        self.directory = self.log.parent
        self.snapshot = self.directory / "q5_quality.txt"
        if self.log.exists() or self.snapshot.exists():
            raise RuntimeError("Existing recovery transcript requires review.")
        self.previous = set(self.directory.glob("fluent-*.trn"))
        self.token = uuid.uuid4().hex
        self.started_ns = time.time_ns()
        self.evidence = dict(token=self.token, geo_id=geometry.stem, mesh_id=mesh_id,
                             geometry_sha256=sha256_file(geometry), started_ns=self.started_ns,
                             worker_pid=os.getpid(), stages={})
        self.identity = f"{self.token}_{geometry.stem}_{mesh_id}"
        self.native = None

    def emit(self, session, name):
        command = scheme_marker_command("RO_Q5_" + name, self.identity)
        session.scheme.exec([command], wait=True, silent=False)

    def _window(self, path, start, end):
        if not path.is_file() or path.is_symlink() or path.resolve() != path:
            return None
        stat = path.stat()
        if stat.st_mtime_ns < self.started_ns:
            return None
        if getattr(stat, "st_birthtime_ns", self.started_ns) < self.started_ns:
            return None
        raw = path.read_bytes()
        text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
        # Fluent can both echo the command and display the marker.
        before, found, _ = text.partition(marker("RO_Q5_" + end, self.identity))
        _, began, window = before.rpartition(marker("RO_Q5_" + start, self.identity))
        if not found or not began:
            return None
        if start == "BEGIN":
            table = _parse_surface_skewness_table(window)
            if table is None:
                if _SURFACE_SKEWNESS_HEADER.search(window):
                    raise RuntimeError(f"Malformed surface quality table: {path}")
                return None
            if not table["surface_face_count"]:
                raise RuntimeError(f"Empty surface quality table: {path}")
        return window, dict(path=str(path), fallback=path != self.log,
                            size_at_read=len(raw), mtime_ns=stat.st_mtime_ns,
                            prefix_sha256=hashlib.sha256(raw).hexdigest())

    def capture(self, stage, *, timeout=30.0):
        start, end = {"surface": ("BEGIN", "SURFACE"), "volume": ("SURFACE", "END")}[stage]
        started = time.monotonic()
        deadline = started + timeout
        while True:
            result = self._window(self.log, start, end)
            if result is not None:
                break
            # Give the streaming callback time to write before looking at native output.
            if time.monotonic() >= min(started + 1, deadline):
                fresh = set(self.directory.glob("fluent-*.trn")) - self.previous
                candidates = [(p, data) for p in fresh if (data := self._window(p, start, end))]
                if not candidates and time.monotonic() < deadline:
                    time.sleep(0.2)
                    continue
                if len(candidates) != 1:
                    raise RuntimeError(f"Missing or ambiguous session-bound {stage} transcript: "
                                       f"{len(candidates)} matches in {sorted(map(str, fresh))}")
                path, result = candidates[0]
                if self.native is not None and path != self.native:
                    raise RuntimeError("Native transcript changed within the meshing session.")
                self.native = path
                break
            time.sleep(0.2)
        window, source = result
        source["wait_s"] = time.monotonic() - started
        self.evidence["stages"][stage] = source
        with self.snapshot.open("x" if stage == "surface" else "a", encoding="utf-8") as handle:
            handle.write("\n" + window + "\n")
        self.evidence["snapshot_sha256"] = sha256_file(self.snapshot)
        print(f"Q5_TRANSCRIPT {stage} {source}", flush=True)
        return self.snapshot
