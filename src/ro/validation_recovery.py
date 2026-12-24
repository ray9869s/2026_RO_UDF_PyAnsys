"""Read-only evidence for the 16-job recovery of the 2026-12-16 validation campaign.

Nothing here writes. The production root and every historical source are
inputs. Stage roots are siblings of the production root under the same
parent; the orchestration root only holds plans, progress and summaries.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from ro import q5_recovery
from ro.mfbo_adapter import mesh_id_for_settings
from ro.mfbo_fidelity import parse_fidelity_level, run_id_for_level
from ro.geometry_registry import format_mfbo_pillar_geo_id
from ro.solver_common import sha256_file
from ro.validation_campaign import (
    BASE, CAMPAIGN, HF_SECONDS, INIT_RECOVERY_CAMPAIGN, Q1_RECOVERY_CAMPAIGN, Q5_RECOVERY_CAMPAIGN,
    Q6_RECOVERY_CAMPAIGN, R01_RECOVERY_CAMPAIGN, Blocked, contained, historical_path, number,
    plan, read_object, source_pair,
)
from ro.validation_search import absorbed_exception

PRODUCTION_HEAD = q5_recovery.PRODUCTION_HEAD
Q1_IDS = ("2", "3", "4", "5", "6", "7", "8")
Q6_IDS = ("28", "29", "30", "31")
R01_GEO, R01_RUN = "D0817_a30", BASE
STAGES = (
    dict(name="Q1", flag="--q1-recovery", campaign=Q1_RECOVERY_CAMPAIGN, ids=Q1_IDS),
    dict(name="Q3", flag="--init-recovery", campaign=INIT_RECOVERY_CAMPAIGN, ids=("17A", "17B")),
    dict(name="Q5", flag="--q5-recovery", campaign=Q5_RECOVERY_CAMPAIGN, ids=q5_recovery.IDS),
    dict(name="R01", flag="--r01-recovery", campaign=R01_RECOVERY_CAMPAIGN, ids=("R01",)),
    dict(name="Q6", flag="--q6-recovery", campaign=Q6_RECOVERY_CAMPAIGN, ids=Q6_IDS),
)
ROSTER = tuple(jid for stage in STAGES for jid in stage["ids"])
NOT_COMPLETED = {"failed", "blocked", "unavailable"}


def stage_for(campaign):
    return next(stage for stage in STAGES if stage["campaign"] == campaign)


def q1_plan(fidelity):
    return [j for j in plan(fidelity) if j["group"] == "Q1" and j["id"] in Q1_IDS]


def q6_plan(fidelity):
    return [j for j in plan(fidelity) if j["group"] == "Q6" and j["id"] in Q6_IDS]


def r01_placeholder(fidelity):
    """WSL view. Windows ``prepare`` copies the sealed production R01 record."""
    job = next(j for j in plan(fidelity) if j["id"] == "R01")
    return [{**job, "geo": R01_GEO, "run": R01_RUN,
             "resolution": "sealed production queue record (hashes verified at prepare)"}]


def production(source, fingerprint):
    """The finished production queue, its state and its fingerprint."""
    root = historical_path(source, source / CAMPAIGN)
    queue = read_object(contained(root, root / "validation.queue.json"))
    state = read_object(contained(root, root / "validation.state.json"))
    key = queue.pop("fingerprint", None)
    if (not key or fingerprint(queue) != key or state.get("fingerprint") != key
            or queue.get("campaign_id") != CAMPAIGN or queue.get("git_head") != PRODUCTION_HEAD
            or Path(queue.get("source_root", "")) != source
            or {j["id"] for j in queue["jobs"]} != set(state.get("jobs", {}))
            or any(s["status"] in {"running", "pending", "interrupted"} for s in state["jobs"].values())):
        raise Blocked("Original production queue is unfinished, altered or from another revision.")
    return root, queue, state, key


def roster_status(queue, state):
    """Recovered jobs must not have a completed production receipt, except false-completed Q6."""
    known = {j["id"] for j in queue["jobs"]}
    report = {}
    for jid in ROSTER:
        if jid not in known:
            raise Blocked(f"Recovery job {jid} is not in the production queue.")
        entry = state["jobs"][jid]
        report[jid] = {k: entry.get(k) for k in ("status", "attempt", "reason", "result")}
        if jid not in Q6_IDS and (entry.get("status") not in NOT_COMPLETED or entry.get("result")):
            raise Blocked(f"Production job {jid} is {entry.get('status')}; it must not be recomputed.")
    return report


def q6_production_evidence(root, state):
    """Why the production Q6 records are superseded. Nothing from them is reused."""
    evidence = {}
    for jid in Q6_IDS:
        history = read_object(contained(root, root / "bo" / jid / "validation_history.json")).get("history", [])
        faults = [r.get("failure_reason") for r in history
                  if absorbed_exception(r.get("status"), r.get("failure_reason"), r.get("failure_class"))]
        evidence[jid] = dict(status=state["jobs"][jid].get("status"), evaluations=len(history),
                             statuses=dict(Counter(r.get("status") for r in history)),
                             controller_faults=len(faults), example_fault=faults[0] if faults else None,
                             valid=sum(r.get("status") == "valid" for r in history))
    return evidence


def inspect_q1_cad(source, jobs, cad_root):
    """Exact parametric CAD from an independent recovery, or a fresh generation decision."""
    cad_root = historical_path(source, Path(cad_root))
    decisions = {}
    for job in jobs:
        geo = job["geo"]
        directory = historical_path(source, cad_root / "geometries/pillar" / geo)
        present = [p.name for p in (directory / f"{geo}.pmdb", directory / f"{geo}_meta.json") if p.exists()]
        if not present:
            decisions[geo] = dict(decision="generate", source=None, reason="no recovered CAD")
            continue
        try:
            hashes = q5_recovery.cad_hashes(directory, job, require_timing=False)
        except (Blocked, OSError, ValueError) as exc:
            decisions[geo] = dict(decision="mismatch", source=str(directory), reason=str(exc))
            continue
        meta = read_object(directory / f"{geo}_meta.json")
        timing = read_object(directory / f"{geo}_generate_wall_time.json")
        decisions[geo] = dict(
            decision="reuse", source=str(directory), hashes=hashes,
            dimensions=job["dimensions"], inputs=meta["inputs"],
            provenance={k: meta.get(k) for k in ("backend_version", "ansys_geometry_core_version",
                                                   "node_count", "face_counts")},
            generate_wall_time_s=number(timing.get("generate_wall_time_s")))
    return decisions


def inspect_r01(source, queue, state):
    """The sealed production R01 record and the verified historical final pair."""
    job = next(j for j in queue["jobs"] if j["id"] == "R01")
    entry = state["jobs"]["R01"]
    if (job.get("kind") != "historical_extract" or job.get("geo") != R01_GEO or job.get("run") != R01_RUN
            or job.get("unavailable") or not job.get("hashes") or not job.get("source_id")):
        raise Blocked("Production R01 is not the sealed D0817_a30 u0p2_p6M extraction.")
    if entry.get("status") not in NOT_COMPLETED or entry.get("result"):
        raise Blocked(f"Production R01 is {entry.get('status')}.")
    leaf = historical_path(source, source / job["source_id"])
    manifest, files, hashes = source_pair(leaf)
    if list(hashes) != job["hashes"]:
        raise Blocked(f"R01 final pair differs from the sealed production queue: {leaf}")
    return dict(job=job, production_status=entry.get("status"), production_reason=entry.get("reason"),
                source=str(leaf), final_sha256=list(hashes), manifest_sha256=sha256_file(leaf / "manifest.json"),
                final_bytes=[f.stat().st_size for f in files], udf_version=manifest.get("udf_version"))


def tree_snapshot(directory):
    """Names, sizes and modification times. Cheap enough for multi-GB trees."""
    directory = Path(directory)
    if not directory.exists():
        return None
    return {p.relative_to(directory).as_posix(): [p.stat().st_size, p.stat().st_mtime_ns]
            for p in sorted(directory.rglob("*")) if p.is_file()}


def production_snapshot(root, state):
    """Immutable evidence: queue/state hashes and every recovered job's attempts and BO tree."""
    snapshot = {name: sha256_file(root / name) for name in ("validation.queue.json", "validation.state.json")}
    for jid in ROSTER:
        snapshot[f"jobs/{jid}"] = tree_snapshot(root / "jobs" / jid)
        if jid in Q6_IDS:
            snapshot[f"bo/{jid}"] = tree_snapshot(root / "bo" / jid)
    return snapshot


def longest(directory):
    directory = Path(directory)
    lengths = [len(str(p)) for p in directory.rglob("*")] if directory.is_dir() else []
    return max(lengths, default=None)


def longest_by_child(directory):
    """Longest path below each top-level entry (workflow files, checkpoints, post, ...)."""
    directory = Path(directory)
    if not directory.is_dir():
        return {}
    return {child.name: max([len(str(child))] + [len(str(p)) for p in child.rglob("*")])
            for child in directory.iterdir()}


def attempt_dir(root, state, jid):
    attempt = state["jobs"].get(jid, {}).get("attempt")
    return None if not attempt else root / "jobs" / jid / attempt


def path_budget(production_root, state, fidelity, roots):
    """Predicted longest Fluent path per stage against the longest path production wrote.

    Prediction = recovery directory + the longest relative path inside a
    production directory of the same kind with ids at least as long.
    """
    budget = longest(production_root)
    jobs = {j["id"]: j for j in plan(fidelity)}
    first = jobs["1"]
    hf = parse_fidelity_level(fidelity["HF_m"])
    lf = parse_fidelity_level(fidelity["LF_d"])
    checks = []

    def check(stage, recovery, analog, *, enforced=True):
        inner = None if longest(analog) is None else longest(analog) - len(str(analog))
        predicted = None if inner is None else len(str(recovery)) + inner
        shift = len(str(recovery)) - len(str(analog))
        checks.append(dict(stage=stage, recovery=str(recovery), analog=str(analog), predicted=predicted,
                           enforced=enforced, ok=None if predicted is None or budget is None
                           else predicted <= budget,
                           subtrees={name: n + shift for name, n in sorted(longest_by_child(analog).items())}))

    def leaf(base, job):
        return base / "d/runs" / job["family"] / job["geo"] / job["mesh"] / job["run"]

    job1 = attempt_dir(production_root, state, "1")
    if job1 is not None and "Q1" in roots:
        for jid in Q1_IDS:
            j = jobs[jid]
            check(f"Q1:{jid}:mesh", roots["Q1"] / "models/v3/meshes" / j["family"] / j["geo"] / j["mesh"],
                  production_root / "models/v3/meshes" / first["family"] / first["geo"] / first["mesh"])
            check(f"Q1:{jid}:leaf", leaf(roots["Q1"] / "jobs" / jid / "a01", j), leaf(job1, first))
    q3 = attempt_dir(production_root, state, "15")
    if q3 is not None and "Q3" in roots:
        for jid in ("17A", "17B"):
            check(f"Q3:{jid}:leaf", leaf(roots["Q3"] / "jobs" / jid / "a01", jobs[jid]),
                  leaf(q3, jobs["15"]), enforced=False)
    r01 = attempt_dir(production_root, state, "R01")
    if r01 is not None and "R01" in roots:
        check("R01:attempt", roots["R01"] / "jobs/R01/a01", r01)
    token = "0" * 16
    for stage, jid in (("Q6", "28"), ("Q6S", "29")):
        if stage not in roots:
            continue
        for name, level, analog in (("HF", hf, "25C"), ("LF", lf, "26C")):
            a = attempt_dir(production_root, state, analog)
            if a is None:
                continue
            j = jobs[analog]
            geo = format_mfbo_pillar_geo_id(.75, .05625, .4,
                                            n_active=level["n_active"] if level.get("extended") else None)
            data = roots[stage] / "bo" / jid / "e" / token / "a01"
            mesh, run = mesh_id_for_settings(level), run_id_for_level(BASE, level)
            # The mesh analog holds the meshing workflow files; the leaf analog holds
            # the solve, checkpoints and the validation extraction.
            check(f"{stage}:{name}:mesh", data / "meshes/pillar" / geo / mesh,
                  production_root / "models/q5" / j["mesh_group"] / "meshes/pillar" / j["geo"] / j["mesh"])
            check(f"{stage}:{name}:leaf", data / "runs/pillar" / geo / mesh / run, leaf(a, j))
    for name in ("Q1", "R01", "Q6", "Q6S"):
        if name in roots and not any(c["stage"].startswith(name + ":") for c in checks):
            checks.append(dict(stage=f"{name}:no_production_analog", recovery=str(roots[name]), analog=None,
                               predicted=None, enforced=True, ok=None))
    failed = [c for c in checks if c["enforced"] and c["ok"] is not True]
    return dict(production_longest_path=budget, checks=checks, passed=budget is not None and not failed,
                failed=[c["stage"] for c in failed])


def tree_bytes(directory):
    directory = Path(directory)
    return sum(p.stat().st_size for p in directory.rglob("*") if p.is_file()) if directory.is_dir() else None


def q6_counts(budget_hf=11 * 3600 / HF_SECONDS, ratio=0.54, max_sequential=24):
    """Most HF and LF leaves one search can retain under the expected-cost stop.

    Initial HF (4), MFBO initial LF (4), sequential queries and one final HF.
    """
    mf_left = budget_hf - 4 - 4 * ratio
    pairs = [(h, l) for h in range(max_sequential + 1) for l in range(max_sequential + 1 - h)
             if h + ratio * l <= mf_left + 1e-9]
    hf_bo = 4 + min(max_sequential, int(budget_hf - 4 + 1e-9)) + 1
    return dict(hf_bo=dict(hf=hf_bo, lf=0), mfbo_pairs=[(4 + h + 1, 4 + l) for h, l in pairs])


def estimates(production_root, state, receipts):
    """Measured production analogues for wall time and retained bytes. All values are estimates."""
    def wall(jid):
        return number(receipts.get(jid, {}).get("wall_time_s"))

    def size(jid):
        base = attempt_dir(production_root, state, jid)
        return None if base is None else tree_bytes(base)

    def mean(values):
        values = [v for v in values if v is not None]
        return None if not values else sum(values) / len(values)

    q1_mesh = tree_bytes(production_root / "models/v3/meshes/pillar")
    q5_hf, q5_lf = size("25C"), size("26C")
    q5_mesh = tree_bytes(production_root / "models/q5")
    counts = q6_counts()
    per_hf = None if q5_hf is None or q5_mesh is None else q5_hf + q5_mesh / 4
    per_lf = None if q5_lf is None or q5_mesh is None else q5_lf + q5_mesh / 4
    mf_upper = None if per_hf is None or per_lf is None else max(h * per_hf + l * per_lf
                                                                  for h, l in counts["mfbo_pairs"])
    hf_upper = None if per_hf is None else counts["hf_bo"]["hf"] * per_hf
    seconds = dict(
        Q1=None if wall("1") is None else 7 * wall("1"),
        Q3=None if mean([wall(j) for j in ("15", "16", "18", "19")]) is None
        else 2 * mean([wall(j) for j in ("15", "16", "18", "19")]),
        Q5=None if mean([wall(j) for j in ("25C", "26C", "26", "27", "25B", "27B")]) is None
        else 2 * mean([wall(j) for j in ("25C", "26C", "26", "27", "25B", "27B")]),
        R01=max((v for v in (wall(j) for j, e in state["jobs"].items() if j.startswith("R")) if v), default=None),
        Q6=4 * 11 * 3600,
    )
    retained = dict(
        Q1=None if size("1") is None else 7 * size("1") + (q1_mesh or 0),
        Q3=None if mean([size(j) for j in ("15", "16", "18", "19")]) is None
        else 2 * 2 * mean([size(j) for j in ("15", "16", "18", "19")]),
        Q5=None if size("25B") is None else 2 * size("25B") + (q5_mesh or 0) / 4,
        R01=size("R01"),
        Q6=None if hf_upper is None or mf_upper is None else 2 * hf_upper + 2 * mf_upper,
    )
    return dict(wall_s=seconds, total_wall_s=sum(v for v in seconds.values() if v),
                retained_bytes_upper=retained,
                total_retained_bytes_upper=sum(v for v in retained.values() if v),
                q6_leaf_bytes=dict(hf=per_hf, lf=per_lf), q6_max_leaves=dict(
                    hf_bo=counts["hf_bo"], mfbo_worst=max(counts["mfbo_pairs"], key=lambda p: (p[0], p[1]))),
                incomplete=[k for k, v in {**seconds, **retained}.items() if v is None])
