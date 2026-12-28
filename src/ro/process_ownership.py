"""Which Fluent processes one stage attempt started, proven by identity, and their verified cleanup.

A Fluent launch that fails before PyFluent has a session object (a license
failure, for one) prints no ``FLUENT_LAUNCH`` line, and on Windows Cortex
(``cx2510.exe``) can outlive its launcher. Such a process is owned by the
attempt only with evidence:

- identity is ``(pid, creation time)``, never a PID alone, so a reused PID
  is a different process;
- it was created after the attempt started and was not in the table then;
- it descends from the stage child, seen while the child ran (lineage is
  kept after a parent exits), or its command line names this attempt's
  own data root or server-info file.

New Fluent-family processes without that evidence are reported as
unproven and the caller blocks. Nothing is killed by executable name.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

FLUENT_FAMILY_RE = re.compile(
    r"^(?:fluent|fl_mpi|cortex|cx\d|fl\d|mpiexec|hydra|pmi)[^/\\]*?(?:\.exe)?$", re.IGNORECASE)
EARLY_POLL_S, LATE_POLL_S, EARLY_WINDOW_S = 1.0, 30.0, 180.0
VERIFY_S = 60.0


def windows_process_table():
    """Win32_Process rows with a UTC ISO creation time."""
    if os.name != "nt":
        raise RuntimeError("Process listing requires the Windows host Python.")
    command = ("$ErrorActionPreference='Stop'; @(Get-CimInstance Win32_Process | Select-Object ProcessId,"
               "ParentProcessId,Name,CommandLine,@{n='Created';e={$_.CreationDate.ToUniversalTime()"
               ".ToString('o')}}) | ConvertTo-Json -Compress")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                            capture_output=True, check=True, timeout=60, text=True, encoding="utf-8",
                            errors="replace")
    rows = json.loads(result.stdout.lstrip("﻿") or "[]")
    rows = rows if isinstance(rows, list) else [rows]
    return [_row(r.get("ProcessId"), r.get("ParentProcessId"), r.get("Name"), r.get("CommandLine"),
                 r.get("Created")) for r in rows]


def posix_process_table():
    ticks = os.sysconf("SC_CLK_TCK")
    boot = next(float(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                if line.startswith("btime"))
    rows = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "stat").read_text(errors="replace")
            cmd = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            continue
        name = raw[raw.index("(") + 1:raw.rindex(")")]
        tail = raw.rsplit(")", 1)[-1].split()
        if tail[0] in ("Z", "X"):
            continue
        rows.append(_row(entry.name, tail[1], name, cmd, f"{boot + int(tail[19]) / ticks:.2f}"))
    return rows


def process_table():
    return windows_process_table() if os.name == "nt" else posix_process_table()


def _row(pid, ppid, name, cmd, created):
    return {"pid": int(pid), "ppid": int(ppid or 0), "name": str(name or ""), "cmd": str(cmd or ""),
            "created": str(created or "")}


def _identity(row):
    return (row["pid"], row["created"])


def _time(created):
    """Creation time as epoch seconds (ISO from Windows, seconds from /proc)."""
    from datetime import datetime

    try:
        return float(created)
    except ValueError:
        text = created.rstrip("Z")
        if "." in text:  # .NET writes 7 fractional digits
            head, _, frac = text.partition(".")
            zone = ""
            for sign in "+-":
                if sign in frac:
                    frac, _, zone = frac.partition(sign)
                    zone = sign + zone
            text = f"{head}.{frac[:6]}{zone}"
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is None:
            from datetime import timezone
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()


def default_killer(pid):
    if os.name == "nt":
        return subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, text=True,
                              timeout=60, check=False).returncode
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    return 0


class OwnershipUnproven(RuntimeError):
    """New Fluent processes exist whose ownership by this attempt cannot be proven."""


class AttemptProcesses:
    """Observe the processes one stage child starts, then stop the ones it left."""

    def __init__(self, *, markers=(), lister=process_table, killer=default_killer, clock=time.time,
                 sleep=time.sleep, early_poll_s=EARLY_POLL_S, late_poll_s=LATE_POLL_S, verify_s=VERIFY_S):
        self.markers = [m for m in (str(x) for x in markers) if m]
        self.lister, self.killer, self.clock, self.sleep = lister, killer, clock, sleep
        self.early_poll_s, self.late_poll_s, self.verify_s = early_poll_s, late_poll_s, verify_s
        self.baseline, self.observed, self.roots = set(), {}, []
        self.errors, self.started = [], None
        self._stop = threading.Event()
        self._thread = None

    # -- observation -------------------------------------------------------
    def start(self):
        self.started = self.clock()
        self.baseline = {_identity(r) for r in self.lister()}
        return self

    def attach(self, proc):
        """Called with the stage child right after it started."""
        self.roots.append(int(proc.pid))
        self.observe()
        self._thread = threading.Thread(target=self._poll, daemon=True)
        self._thread.start()

    def _poll(self):
        while not self._stop.is_set():
            elapsed = self.clock() - self.started
            self._stop.wait(self.early_poll_s if elapsed < EARLY_WINDOW_S else self.late_poll_s)
            if not self._stop.is_set():
                self.observe()

    def observe(self, table=None):
        """Record every live descendant of the child roots (by identity)."""
        try:
            table = self.lister() if table is None else table
        except Exception as exc:  # noqa: BLE001 - recorded; ownership then stays unproven
            self.errors.append(f"{type(exc).__name__}: {exc}")
            return None
        by_pid = {r["pid"]: r for r in table}
        for row in table:
            if _identity(row) in self.baseline:
                continue
            if row["pid"] in self.roots or self._descends(row, by_pid):
                self.observed.setdefault(_identity(row), row)
        return table

    def _descends(self, row, by_pid):
        """Parent chain reaches a root or an observed process created no later than its child."""
        seen, current = set(), row
        while current["ppid"] and current["ppid"] not in seen:
            seen.add(current["ppid"])
            if current["ppid"] in self.roots:
                return True
            parents = [o for o in self.observed.values() if o["pid"] == current["ppid"]]
            if any(_time(p["created"]) <= _time(current["created"]) + 1.0 for p in parents):
                return True
            parent = by_pid.get(current["ppid"])
            if parent is None or _time(parent["created"]) > _time(current["created"]) + 1.0:
                return False
            current = parent
        return False

    # -- classification ----------------------------------------------------
    def classify(self, table):
        """``(owned, unproven)`` live Fluent-family rows created since the attempt started."""
        owned, unproven = [], []
        for row in table:
            if _identity(row) in self.baseline or row["pid"] == os.getpid():
                continue
            if _identity(row) in self.observed:
                owned.append(row)
                continue
            if not FLUENT_FAMILY_RE.match(row["name"]):
                continue
            created = _time(row["created"])
            if created + 1.0 < self.started:
                continue  # existed before (baseline listing raced): not new, not ours
            if any(m and m.casefold() in row["cmd"].casefold() for m in self.markers):
                owned.append(row)
            else:
                unproven.append(row)
        return owned, unproven

    # -- cleanup -------------------------------------------------------------
    def finish(self):
        """Stop observing, stop the owned processes left behind and verify. Never raises."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
        report = {"started": self.started, "roots": self.roots, "markers": self.markers,
                  "observed": sorted(f"{r['pid']}:{r['name']}" for r in self.observed.values()),
                  "poll_errors": list(self.errors), "listing_errors": [], "owned_left": [], "killed": [], "survivors": [],
                  "unproven": [], "verified": False}
        try:
            table = self.observe()
            if table is None:
                raise RuntimeError(self.errors[-1])
            report["poll_errors"] = list(self.errors)
            owned, unproven = self.classify(table)
            report["owned_left"] = [_describe(r) for r in owned]
            report["unproven"] = [_describe(r) for r in unproven]
            targets = {_identity(r): r for r in owned}
            for row in sorted(targets.values(), key=lambda r: _time(r["created"]), reverse=True):
                current = {_identity(r) for r in self.lister()}
                if _identity(row) in current:  # same pid and creation time: never a reused pid
                    self.killer(row["pid"])
                    report["killed"].append(_describe(row))
            deadline = self.clock() + self.verify_s
            while True:
                live = {_identity(r) for r in self.lister()}
                survivors = [r for k, r in targets.items() if k in live]
                if not survivors or self.clock() >= deadline:
                    break
                self.sleep(1.0)
            report["survivors"] = [_describe(r) for r in survivors]
            report["verified"] = not survivors
        except Exception as exc:  # noqa: BLE001
            report["listing_errors"].append(f"{type(exc).__name__}: {exc}")
        return report


def _describe(row):
    return {"pid": row["pid"], "ppid": row["ppid"], "name": row["name"], "created": row["created"]}


def cleanup_problem(report) -> str | None:
    """Why the next stage must not start, or None."""
    if report.get("listing_errors"):
        return f"process table unreadable: {report['listing_errors'][-1]}"
    if report.get("survivors"):
        return f"owned Fluent processes survived cleanup: {report['survivors']}"
    if report.get("unproven"):
        return f"new Fluent processes of unproven ownership: {report['unproven']}"
    return None
