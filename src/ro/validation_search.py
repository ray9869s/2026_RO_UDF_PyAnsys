"""Separate CFD outcomes from controller faults in validation BO searches.

``LiveEvaluator`` turns any exception that escapes the adapter into an
``execution_failed`` outcome. That is the native optimizer's contract and is
not changed here. The validation journal must still not record a Python
error in the controller as a CFD design failure, nor report a search whose
evaluations never produced CFD output as completed.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from ro.mfbo_adapter import Drivers

CFD_STATUSES = frozenset({"valid", "invalid", "diverged"})
# A driver whose child script exited non-zero is a stage failure of the CFD
# pipeline. The adapter records it as an execution failure of that design.
STAGE_FAILURES = frozenset({"DriverFailed"})
INFRASTRUCTURE_NAMES = frozenset({
    "OSError", "IOError", "EnvironmentError", "PermissionError", "FileNotFoundError",
    "FileExistsError", "IsADirectoryError", "NotADirectoryError", "BlockingIOError",
    "ChildProcessError", "ConnectionError", "BrokenPipeError", "TimeoutError",
    "InterruptedError", "ProcessLookupError", "QueueError", "DiskBlocked",
})
_EXCEPTION_REASON = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*): ")


class ControllerError(RuntimeError):
    """Programming or controller fault. The evaluation is not a CFD result."""

    failure_class = "controller_error"


class SearchIncomplete(RuntimeError):
    """The search ended without the CFD evidence a completed search needs."""

    def __init__(self, failure_class: str, message: str):
        super().__init__(message)
        self.failure_class = failure_class


def fault_class(exc: BaseException) -> str:
    """``infrastructure`` for host/OS faults, else ``controller_error``."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    return "infrastructure" if names & INFRASTRUCTURE_NAMES else "controller_error"


def absorbed_exception(status: str | None, failure_reason: str | None, failure_class: str | None) -> str | None:
    """Exception class name when ``LiveEvaluator`` absorbed a non-CFD error.

    Adapter failures carry reasons such as ``leaf_not_successful`` and a
    stage failure class. ``LiveEvaluator`` formats an escaped exception as
    ``"<Type>: <message>"`` with no class. ``DriverFailed`` (a child stage
    exited non-zero) stays a CFD stage failure.
    """
    if status != "execution_failed" or failure_class is not None or not failure_reason:
        return None
    match = _EXCEPTION_REASON.match(failure_reason)
    if match is None or match.group(1) in STAGE_FAILURES:
        return None
    return match.group(1)


def absorbed_fault_class(name: str) -> str:
    return "infrastructure" if name in INFRASTRUCTURE_NAMES else "controller_error"


def guard_drivers(drivers: Drivers, faults: list[BaseException]) -> Drivers:
    """Record any driver exception other than a child-stage ``DriverFailed``.

    The exception still propagates, so the adapter and ``LiveEvaluator``
    behave exactly as before. The caller inspects ``faults`` afterwards.
    """
    def wrap(call):
        def guarded(**kwargs):
            try:
                return call(**kwargs)
            except BaseException as exc:
                # By name, as the adapter does: a reloaded module has another class object.
                if type(exc).__name__ not in STAGE_FAILURES:
                    faults.append(exc)
                raise
        return guarded

    return Drivers(generate=wrap(drivers.generate), mesh=wrap(drivers.mesh),
                   solve=wrap(drivers.solve), extract=wrap(drivers.extract))


def search_integrity(rows: Iterable[Mapping[str, Any]], *, initial_count: int) -> dict[str, Any]:
    """Classify a finished search from its journal rows and receipt evidence.

    Each row needs ``status``, ``failure_reason``, ``failure_class``,
    ``sequential``, ``fidelity``, ``feasible`` and ``bound`` (the receipt
    names a run leaf whose reports bind to its final pair).
    """
    rows = list(rows)
    initial = [r for r in rows if not r.get("sequential")]
    cfd = [r for r in rows if r.get("status") in CFD_STATUSES and r.get("bound")]
    valid = [r for r in cfd if r.get("status") == "valid"]
    faults = [r for r in rows if absorbed_exception(r.get("status"), r.get("failure_reason"),
                                                     r.get("failure_class"))]
    stage = [r for r in rows if r.get("status") == "execution_failed" and r not in faults]
    unbound = [r for r in rows if r.get("status") in CFD_STATUSES and not r.get("bound")]
    feasible_hf = [r for r in valid if r.get("fidelity") == "HF" and r.get("feasible")]
    counts = dict(evaluations=len(rows), initial=len(initial), planned_initial=initial_count,
                  cfd_observations=len(cfd), valid_observations=len(valid),
                  cfd_stage_failures=len(stage), controller_faults=len(faults),
                  unbound_cfd_rows=len(unbound), feasible_hf=len(feasible_hf))
    if not rows:
        status = "no_evaluation"
    elif faults:
        status = "controller_error"
    elif len(initial) != initial_count:
        status = "initialization_incomplete"
    elif not cfd:
        status = "no_cfd_observation"
    elif not valid:
        status = "no_valid_cfd_observation"
    elif not feasible_hf:
        status = "no_feasible_design"
    else:
        status = "feasible_found"
    return dict(status=status, completed=status in ("feasible_found", "no_feasible_design"),
                counts=counts, controller_fault_reasons=[r.get("failure_reason") for r in faults])
