"""Fresh seed-3 searches (Jobs 30 and 31) after the 2026-12-26 license outage. Read-only evidence.

The Q6 recovery root (``vr6``) stays as it is. Its seed-2 searches (28, 29)
completed with no license-affected evaluation and are kept; their receipts and
final summaries are verified and sealed here. Its seed-3 searches (30, 31)
ran only during the outage: every evaluation failed on licensing, so nothing
from them is reused or compared. They stay as incident evidence. The new
searches run in their own short root, with the original seed-3 initial
designs and the unchanged protocol.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from ro import extraction_recovery
from ro.infrastructure_failure import license_signatures, stage_transcripts
from ro.solver_common import sha256_file
from ro.validation_campaign import (
    SEED3_RECOVERY_CAMPAIGN, TARGET, Blocked, contained, historical_path, read_object,
)
from ro import validation_recovery as recovery

SEED2_IDS = ("28", "29")
SEED3_IDS = ("30", "31")
ACTIVE = {"pending", "running", "interrupted"}


def seed3_plan(fidelity):
    jobs = [j for j in recovery.q6_plan(fidelity) if j["id"] in SEED3_IDS]
    if [j["id"] for j in jobs] != list(SEED3_IDS) or any(j["seed"] != 3 for j in jobs):
        raise Blocked("The seed-3 recovery roster is not Jobs 30 and 31 with seed 3.")
    return jobs


def q6_records(source):
    """The sealed ``vr6`` queue and state."""
    return extraction_recovery.stage_records(source, extraction_recovery.stages()["Q6"])


def _history(root, jid):
    work = contained(root, root / "bo" / jid)
    history_file = work / "validation_history.json"
    summary_file = work / "validation_bo_summary.json"
    return work, history_file, summary_file, read_object(history_file).get("history", [])


def search_facts(history):
    valid = [r for r in history if r.get("status") == "valid"]
    hf = [r for r in valid if r.get("fidelity") == "HF" and r.get("feasible") and r.get("lmh") is not None]
    best = max(hf, key=lambda r: r["lmh"], default=None)
    return dict(evaluations=len(history), statuses=dict(Counter(r.get("status") for r in history)),
                valid_hf=sum(r.get("fidelity") == "HF" for r in valid),
                valid_lf=sum(r.get("fidelity") == "LF" for r in valid),
                best_feasible_hf_lmh=None if best is None else best["lmh"],
                best_feasible_hf_design=None if best is None else [best["d_p_mm"], best["d_h_mm"]],
                cumulative_hf_equivalent=history[-1].get("cumulative_hf_equivalent") if history else None,
                target_lmh=str(TARGET))


def license_affected(directory):
    """Number of evaluation attempts under ``directory`` with an explicit license failure."""
    attempts = sorted(p for p in Path(directory).glob("e/*/a*") if p.is_dir() and not p.is_symlink())
    affected = 0
    for attempt in attempts:
        for path in stage_transcripts(attempt, since=0.0):
            try:
                if license_signatures(path.read_text(encoding="utf-8", errors="replace")):
                    affected += 1
                    break
            except OSError:
                continue
    finals = sum(1 for a in attempts for _ in a.glob("runs/*/*/*/*/*_final.cas.h5"))
    return dict(evaluation_directories=len(attempts), license_affected=affected, final_pairs=finals)


def seed2_evidence(source, verify_receipt):
    """The completed seed-2 searches: verified receipts and hashed final summaries."""
    root, queue, state = q6_records(source)
    evidence = {}
    for jid in SEED2_IDS:
        entry = state["jobs"][jid]
        if entry.get("status") != "completed" or not entry.get("result"):
            raise Blocked(f"Seed-2 Job {jid} is {entry.get('status')} in {root}; it must be a completed search.")
        receipt = contained(root, root / entry["result"])
        result = read_object(receipt)
        verify_receipt(root, result)
        work, history_file, summary_file, history = _history(root, jid)
        summary = read_object(summary_file)
        integrity = (summary.get("search_integrity") or {})
        if (not integrity.get("completed") or result.get("bo", {}).get("search_integrity") != integrity
                or Path(result.get("history", "")) != history_file):
            raise Blocked(f"Seed-2 Job {jid} summary does not match its receipt: {summary_file}")
        evidence[jid] = dict(root=str(root), attempt=entry.get("attempt"), receipt=str(receipt),
                             receipt_sha256=sha256_file(receipt), history_sha256=sha256_file(history_file),
                             summary_sha256=sha256_file(summary_file), search_integrity=integrity,
                             license_scan=license_affected(work), **search_facts(history))
    return dict(queue_fingerprint=queue["fingerprint"], jobs=evidence)


def seed3_incident(source):
    """The contaminated seed-3 searches in ``vr6``: incident evidence, excluded from comparison."""
    root, _, state = q6_records(source)
    incident = {}
    for jid in SEED3_IDS:
        entry = state["jobs"][jid]
        if entry.get("status") in ACTIVE or entry.get("status") == "completed":
            raise Blocked(f"Seed-3 Job {jid} is {entry.get('status')} in {root}; only a finished, failed "
                          "search is replaced.")
        work, history_file, _, history = _history(root, jid)
        incident[jid] = dict(root=str(root), status=entry.get("status"), failure_class=entry.get("failure_class"),
                             reason=entry.get("reason"), attempt=entry.get("attempt"),
                             history_sha256=sha256_file(history_file) if history_file.is_file() else None,
                             excluded_from_scientific_comparison=True, **license_affected(work),
                             **search_facts(history))
    return incident


def sealed_seed3(source):
    """The prepared seed-3 root, its sealed queue and state (read-only)."""
    from ro.validation_campaign import queue_fingerprint

    root = historical_path(source, source / SEED3_RECOVERY_CAMPAIGN)
    queue = read_object(contained(root, root / "validation.queue.json"))
    state = read_object(contained(root, root / "validation.state.json"))
    key = queue.pop("fingerprint", None)
    if (not key or queue_fingerprint(queue) != key or state.get("fingerprint") != key
            or queue.get("campaign_id") != SEED3_RECOVERY_CAMPAIGN or Path(queue.get("source_root", "")) != source
            or [j["id"] for j in queue["jobs"]] != list(SEED3_IDS)):
        raise Blocked(f"The seed-3 recovery has no sealed queue and state: {root}")
    active = {jid: e.get("status") for jid, e in state.get("jobs", {}).items() if e.get("status") in ACTIVE}
    if active or set(state.get("jobs", {})) != set(SEED3_IDS):
        raise Blocked(f"The seed-3 recovery is not finished: {active or 'no state'}")
    return root, dict(queue, fingerprint=key), state
