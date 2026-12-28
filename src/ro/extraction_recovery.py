"""Extraction-only follow-up of the 16-job recovery (campaign ``vrx``).

At f0f17cf the report worker accepted a validation membrane export only below a
directory named ``validation_20261216``. Every recovery stage that asks for the
CP-A/B/C and per-face export (Q1, Q3, Q5 diagnostics, R01) therefore solved and
then failed its extraction before Fluent started. Q6 runs native extraction only.

This module decides, without writing anything, which saved finals can be
extracted again:

- Q1 2-8, Q3 17A/17B, Q5 25/26B: the final pair the recovery stage solved, when
  its solve phase completed, its extraction failed on that guard (the extract
  attempt log says so), and the manifest, case-local UDF, mesh, CAD and
  initialization or native-solve evidence still verify.
- R01: the verified ``campaign_v3`` final pair from the sealed production queue.

A recovery job that completed is not extracted again. A job whose evidence does
not verify, or that failed for another reason, is recorded as ineligible with
the reason. No CAD, meshing or solve is ever requested.
"""

from __future__ import annotations

import re
from pathlib import Path

from ro import q5_recovery
from ro import validation_recovery as recovery
from ro.solver_common import sha256_file
from ro.udf_patch import patch_case_udf
from ro.validation_campaign import (
    CAMPAIGN, FINAL_FIELDS, PRESSURE, RECOVERY_CAMPAIGN, UDF, UDF_SHA,
    Blocked, Unavailable, contained, historical_path, leaf_identity, number, plan, queue_fingerprint,
    read_object, source_pair,
)

TARGETS = (("Q1", recovery.Q1_IDS), ("Q3", ("17A", "17B")), ("Q5", q5_recovery.IDS), ("R01", ("R01",)))
IDS = tuple(jid for _, ids in TARGETS for jid in ids)
OWNER = {jid: name for name, ids in TARGETS for jid in ids}
SOLVE_PHASE = {"Q1": "solve", "Q3": "solve", "Q5": "native_solve_extract"}
EXTRACT_PHASE = {"Q1": "extract", "Q3": "extract", "Q5": "diagnostic_extract"}
GUARD_MESSAGE = "Validation membrane export requires an isolated validation leaf."
ACTIVE = {"pending", "running", "interrupted"}
EXTRACT_ONLY_KINDS = {"extract_only", "historical_extract", "travel_reference"}
EXTRACT_ONLY_PHASES = {"copy_source", "extract"}


class Ineligible(Exception):
    """This saved final cannot be extracted again; the reason is recorded."""


def stages():
    return {stage["name"]: stage for stage in recovery.STAGES}


def stage_records(source, stage):
    """A recovery stage's sealed queue and state. Read-only."""
    root = historical_path(source, source / stage["campaign"])
    queue = read_object(contained(root, root / "validation.queue.json"))
    state = read_object(contained(root, root / "validation.state.json"))
    key = queue.pop("fingerprint", None)
    if (not key or queue_fingerprint(queue) != key or state.get("fingerprint") != key
            or queue.get("campaign_id") != stage["campaign"] or Path(queue.get("source_root", "")) != source
            or [j["id"] for j in queue["jobs"]] != list(stage["ids"])):
        raise Blocked(f"Recovery stage {stage['name']} has no sealed queue and state: {root}")
    return root, dict(queue, fingerprint=key), state


# Stages whose jobs never feed an extraction. Q6 holds the BO searches: their seed-3 jobs are
# replaced in their own root after the license outage, so their state does not gate extraction.
# The sealed queue is still required, and the final combination verifies the seed-2 receipts.
INDEPENDENT_STAGES = ("Q6",)


def recovery_finished(source):
    """Every stage of the recovery ran; no extraction-relevant job is pending, running or interrupted."""
    records = {}
    for name, stage in stages().items():
        root, queue, state = stage_records(source, stage)
        active = {jid: e.get("status") for jid, e in state.get("jobs", {}).items() if e.get("status") in ACTIVE}
        if name in INDEPENDENT_STAGES:
            records[name] = (root, queue, state)
            continue
        if active or set(state.get("jobs", {})) != set(stage["ids"]):
            raise Blocked(f"Recovery stage {name} is not finished: {active or 'no state'}")
        records[name] = (root, queue, state)
    return records


def placeholder(fidelity):
    """WSL view of the extraction-only roster. Windows ``prepare`` seals the evidence."""
    jobs = {j["id"]: j for j in plan(fidelity)}
    return [{**{k: jobs[jid].get(k) for k in ("id", "group", "family", "geo", "mesh", "run", "velocity")},
             "kind": "extract_only", "stage": OWNER[jid],
             "resolution": "verified final pair of the recovery stage" if OWNER[jid] != "R01"
             else "verified campaign_v3 final pair from the sealed production queue"} for jid in IDS]


def file_record(source, path):
    path = historical_path(source, Path(path))
    if not path.is_file() or path.resolve() != path:
        raise Ineligible(f"Missing or linked evidence: {path}")
    return path.relative_to(source).as_posix(), sha256_file(path)


def expected_case_udf(velocity):
    master = (Path(__file__).resolve().parents[2] / "udfs" / UDF).read_bytes()
    if sha256_file(Path(__file__).resolve().parents[2] / "udfs" / UDF) != UDF_SHA:
        raise Blocked("The repository UDF differs from the validated UDF.")
    return patch_case_udf(master, 0, velocity)


def initialized_target_matches(evidence, manifest, leaf_udf_sha256, job, leaf, mesh_sha256):
    """The target solved from the verified 0.15/0.25 m/s source, not from itself or another field."""
    udfs = evidence.get("udf_compatibility", {})
    init = manifest.get("init_from", {}) or {}
    hashes = [init.get("final_case_sha256"), init.get("final_data_sha256")]
    return not (evidence.get("source_id") != job["init_source"] or evidence.get("target_run") != str(leaf)
                or init.get("run_id") != Path(job["init_source"]).name
                or hashes != evidence.get("source_sha256") or manifest.get("mesh_sha256") != mesh_sha256
                or manifest.get("u_target_ms") != 0.2 or manifest.get("p_gauge_pa") != PRESSURE
                or manifest.get("udf_version") != UDF or leaf_udf_sha256 != udfs.get("target_case_sha256")
                or [manifest.get("final_case_sha256"), manifest.get("final_data_sha256")] == hashes)


def extract_logs(leaf, geo, mesh, run):
    def attempt(path):
        found = re.search(r"__extract_attempt(\d+)\.log$", path.name)
        return int(found.group(1)) if found else -1
    return sorted(leaf.glob(f"{geo}__{mesh}__{run}__extract_attempt*.log"), key=attempt)


def solved_leaf(source, name, root, queue, job, entry, *, verify):
    """Evidence that one recovery job solved and failed only on the isolation guard."""
    jid = job["id"]
    status = {k: entry.get(k) for k in ("status", "attempt", "reason", "failure_class")}
    if entry.get("status") != "failed" or not entry.get("attempt"):
        raise Ineligible(f"recovery status is {entry.get('status')}, not a failed extraction")
    attempt = historical_path(source, root / "jobs" / jid / entry["attempt"])
    phases = read_object(attempt / "phases.json")
    solve, extract = phases.get(SOLVE_PHASE[name]) or [], phases.get(EXTRACT_PHASE[name]) or []
    if not solve or solve[-1].get("status") != "completed":
        raise Ineligible(f"no completed {SOLVE_PHASE[name]} phase")
    if not extract or extract[-1].get("status") != "failed":
        raise Ineligible(f"the {EXTRACT_PHASE[name]} phase did not fail")
    later = [p for p, runs in phases.items() if runs and runs[-1].get("started", 0) > extract[-1]["started"]]
    if later:
        raise Ineligible(f"phases ran after the failed extraction: {later}")
    family, geo, mesh, run = leaf_identity(job)
    leaf = attempt / "d/runs" / family / geo / mesh / run
    logs = extract_logs(leaf, geo, mesh, run)
    if not logs:
        raise Ineligible("no extract attempt log in the leaf")
    if GUARD_MESSAGE not in logs[-1].read_text(encoding="utf-8", errors="replace"):
        raise Ineligible(f"extraction failed for another reason (see {logs[-1].name})")
    try:
        manifest, files, pair = source_pair(leaf, verify=verify)
    except Unavailable as exc:
        raise Ineligible(str(exc)) from exc
    run_info = read_object(attempt / "attempt_manifest.json")
    if run_info.get("git_head") != queue["git_head"] or manifest.get("git_head") not in (None, queue["git_head"]):
        raise Ineligible("attempt or solver revision differs from the stage queue")
    if (manifest.get("stop_reason") in (None, "", "RUNNING") or not (number(manifest.get("iterations_run")) or 0) > 0
            or number(manifest.get("u_target_ms")) != float(job["velocity"])
            or number(manifest.get("p_gauge_pa")) != PRESSURE or manifest.get("udf_version") != UDF
            or not manifest.get("mesh_sha256") or manifest.get("run_id") != run):
        raise Ineligible("solver manifest is unfinished or names another operating point, UDF or mesh")
    udf = leaf / UDF
    if not udf.is_file() or udf.read_bytes() != expected_case_udf(manifest["u_target_ms"]):
        raise Ineligible("case-local UDF differs from the validated UDF patched for this velocity")
    mesh_sha256 = manifest["mesh_sha256"]
    local_mesh = attempt / "d/meshes" / family / geo / mesh / "manifest.json"
    if read_object(local_mesh).get("mesh_sha256") != mesh_sha256:
        raise Ineligible("attempt mesh manifest differs from the solver manifest")
    meta_path = attempt / "d/geometries" / family / geo / f"{geo}_meta.json"
    meta = None
    if meta_path.is_file():
        path, digest = file_record(source, meta_path)
        meta = dict(path=path, sha256=digest)
    artifacts = dict([file_record(source, local_mesh)])
    evidence = dict(
        stage=name, source_campaign=queue["campaign_id"], source_queue_fingerprint=queue["fingerprint"],
        source_id=leaf.relative_to(source).as_posix(), source_job_id=jid, source_attempt=entry["attempt"],
        solver_revision=queue["git_head"], recovery_status=status, failure_cause="isolation_guard",
        extract_log=file_record(source, logs[-1])[0], final_sha256=list(pair),
        final_bytes=[f.stat().st_size for f in files], final_mtime_ns=[f.stat().st_mtime_ns for f in files],
        manifest_sha256=sha256_file(leaf / "manifest.json"), case_udf_sha256=sha256_file(udf),
        mesh_sha256=mesh_sha256, mesh_manifest=read_object(local_mesh), geometry_meta=meta,
        solve_phase_wall_s=solve[-1].get("wall_s"),
        native_convergence_quality=manifest.get("convergence_quality"))
    if name == "Q1":
        if manifest.get("init_from"):
            raise Ineligible("Q1 final was initialized from another solution")
        resolved = read_object(attempt / "resolved_settings.json")
        canonical = root / "models/v3/meshes" / family / geo / mesh / "manifest.json"
        if (resolved.get("mesh_manifest", {}).get("mesh_sha256") != mesh_sha256
                or read_object(canonical).get("mesh_sha256") != mesh_sha256):
            raise Ineligible("Q1 resolved settings or canonical mesh differ from the solve")
        cad = queue.get("recovery_inputs", {}).get("q1_cad", {}).get(geo)
        model = root / "models/v3/geometries" / family / geo
        if not cad or cad.get("decision") not in ("reuse", "generate"):
            raise Ineligible("no sealed Q1 CAD decision")
        cad_files = dict(file_record(source, model / n) for n in (f"{geo}.pmdb", f"{geo}_meta.json"))
        if cad["decision"] == "reuse" and any(cad["hashes"].get(Path(p).name) != d for p, d in cad_files.items()):
            raise Ineligible("Q1 model CAD differs from the sealed CAD")
        artifacts.update(cad_files)
        artifacts.update([file_record(source, attempt / "resolved_settings.json"), file_record(source, canonical)])
        evidence["cad_provenance"] = cad
    elif name == "Q3":
        init = read_object(attempt / "initialization.json")
        if (not initialized_target_matches(init, manifest, sha256_file(udf), job, leaf, mesh_sha256)
                or (job.get("init_source_hashes") is not None and init.get("source_sha256") != job["init_source_hashes"])
                or read_object(attempt / "resolved_settings.json").get("mesh_manifest", {}).get("mesh_sha256")
                != mesh_sha256):
            raise Ineligible("Q3 initialization provenance does not verify")
        artifacts.update([file_record(source, attempt / "initialization.json"),
                          file_record(source, attempt / "resolved_settings.json")])
        evidence["initialization"] = {k: init.get(k) for k in ("source_id", "source_sha256", "udf_compatibility",
                                                               "target_velocity", "target_run")}
    else:
        native = read_object(attempt / "native.json")
        binding_file = root / "m/shared_mesh.json"
        binding = read_object(binding_file)
        shared = root / "m/meshes/pillar" / geo / mesh / "manifest.json"
        nm = native.get("manifest", {})
        if (tuple(nm.get(k) for k in FINAL_FIELDS) != pair or nm.get("mesh_sha256") != mesh_sha256
                or binding.get(f"{geo}_{mesh}.msh.h5") != mesh_sha256
                or read_object(shared).get("mesh_sha256") != mesh_sha256
                or manifest.get("init_from") or not number(nm.get("iterations_run"))):
            raise Ineligible("Q5 native solve, shared mesh or pairing evidence differs")
        for path, digest in native.get("report_hashes", {}).items():
            if file_record(source, path)[1] != digest:
                raise Ineligible(f"Q5 native report changed: {path}")
        timing = root / "m/geometries/pillar" / geo / f"{geo}_generate_wall_time.json"
        records = dict(native_record=file_record(source, attempt / "native.json"),
                       shared_mesh_manifest=file_record(source, shared),
                       cad_timing=file_record(source, timing) if timing.is_file() else None)
        artifacts.update([file_record(source, attempt / "native.csv"), file_record(source, binding_file),
                          *(r for r in records.values() if r)])
        evidence.update({k: r and r[0] for k, r in records.items()})
        evidence.update(native_convergence_quality=nm.get("convergence_quality"),
                        cad_source=queue.get("q5_sources", {}).get("cad_source"),
                        cad_staging_s=sum(p.get("wall_s") or 0 for p in phases.get("stage_cad", [])),
                        level=job["level"], factors=job["factors"], mesh_group=job["mesh_group"])
    evidence["source_artifacts"] = artifacts
    return evidence


def decide(source, name, jid, records, production_records, *, verify):
    root, queue, state = records[name]
    _, pqueue, pstate, _ = production_records
    entry = state["jobs"][jid]
    base = dict(stage=name, source_campaign=queue["campaign_id"],
                recovery_status={k: entry.get(k) for k in ("status", "attempt", "reason", "failure_class")})
    if entry.get("status") == "completed" and entry.get("result"):
        receipt = contained(root, root / entry["result"])
        return dict(base, decision="completed", receipt=receipt.relative_to(source).as_posix(),
                    receipt_sha256=sha256_file(receipt))
    try:
        if name == "R01":
            found = recovery.inspect_r01(source, pqueue, pstate)
            leaf = Path(found["source"])
            return dict(base, decision="extract", source_id=leaf.relative_to(source).as_posix(),
                        source_job_id=jid, final_sha256=found["final_sha256"],
                        manifest_sha256=found["manifest_sha256"], final_bytes=found["final_bytes"],
                        solver_revision=read_object(leaf / "manifest.json").get("git_head"),
                        source_campaign=leaf.relative_to(source).parts[0])
        job = next(j for j in queue["jobs"] if j["id"] == jid)
        return dict(decision="extract", **solved_leaf(source, name, root, queue, job, entry, verify=verify))
    except (Ineligible, Blocked, OSError, ValueError, KeyError) as exc:
        return dict(base, decision="ineligible", reason=f"{type(exc).__name__}: {exc}")


def inspect(source, fidelity=None, *, verify=True):
    """Every extraction-only decision, sealed by ``prepare`` and compared again by ``run``."""
    production_records = recovery.production(source, queue_fingerprint)
    records = recovery_finished(source)
    decisions = {jid: decide(source, OWNER[jid], jid, records, production_records, verify=verify) for jid in IDS}
    return dict(production_fingerprint=production_records[3], recovery_plan_sha256=recovery_plan_sha256(source),
                stages={name: dict(root=str(r), queue_fingerprint=q["fingerprint"], git_head=q["git_head"])
                        for name, (r, q, _) in records.items()},
                jobs=decisions)


def inspect_job(source, jid):
    """One job's decision as ``run`` sees it (final pairs are hashed while they are copied)."""
    return decide(source, OWNER[jid], jid, recovery_finished(source),
                  recovery.production(source, queue_fingerprint), verify=False)


def recovery_plan_sha256(source):
    path = historical_path(source, source / RECOVERY_CAMPAIGN / "recovery_plan.json")
    return sha256_file(path) if path.is_file() else None


def queue_jobs(found, production_queue):
    """One queue record per job to extract or to record as ineligible. Completed jobs are left out."""
    original = {j["id"]: j for j in production_queue["jobs"]}
    jobs = []
    for jid in IDS:
        d = found["jobs"][jid]
        o = original[jid]
        if d["decision"] == "completed":
            continue
        if jid == "R01" and d["decision"] == "extract":
            jobs.append({**o, "extraction_recovery": d})
            continue
        family, geo, mesh, run = leaf_identity(o) or tuple(o.get(k) for k in ("family", "geo", "mesh", "run"))
        job = dict(id=jid, group=o["group"], kind="extract_only", family=family, geo=geo, mesh=mesh, run=run,
                   velocity=o.get("velocity"), pressure_pa=o.get("pressure_pa"), original_job=o, source=d)
        # Fields the summary reads from a job record (factorial and initialization analysis).
        job.update({k: o[k] for k in ("level", "factors", "mesh_group", "init_source", "dimensions") if k in o})
        if d["decision"] != "extract":
            job["unavailable"] = f"Saved final not extractable: {d['reason']}"
        jobs.append(job)
    return jobs


def target_leaf(root, job, attempt="a01"):
    family, geo, mesh, run = leaf_identity(job)
    return root / "jobs" / job["id"] / attempt / "d/runs" / family / geo / mesh / run


def path_budget(source, root, jobs):
    """Each working copy against the same layout under the production root, which production extracted."""
    checks = []
    for job in jobs:
        if job.get("unavailable"):
            continue
        leaf, analog = target_leaf(root, job), target_leaf(source / CAMPAIGN, job)
        checks.append(dict(job=job["id"], target=len(str(leaf)), production_layout=len(str(analog)),
                           ok=len(str(leaf)) <= len(str(analog))))
    return dict(checks=checks, passed=all(c["ok"] for c in checks))


ANALOGS = {"Q1": ("1",), "Q3": ("15", "16", "18", "19"), "Q5": ("25C", "26C", "26", "27", "25B", "27B")}


def time_estimate(source, jobs):
    """Measured extraction time per job (estimates only).

    Preferred: the same geometry, from production receipts (diagnostic extraction for
    Q5) or the source manifest's own extraction record. Otherwise the mean of the
    group's production analogs (R01: every R receipt).
    """
    production, queue, state, _ = recovery.production(source, queue_fingerprint)
    records = {j["id"]: j for j in queue["jobs"]}

    def receipt(jid):
        entry = state["jobs"].get(jid, {})
        return read_object(contained(production, production / entry["result"])) if entry.get("result") else {}

    def key(jid):
        return "diagnostic_extraction_s" if records[jid]["group"] == "Q5" else "extraction_s"

    def mean(values):
        values = [v for v in values if v]
        return sum(values) / len(values) if values else None

    analog = {name: mean(number(receipt(j).get(key(j))) for j in ids) for name, ids in ANALOGS.items()}
    analog["R01"] = mean(number(receipt(j).get("extraction_s")) for j in state["jobs"] if re.fullmatch(r"R\d+", j))
    per_job = {}
    for job in jobs:
        if job.get("unavailable"):
            continue
        geo = job.get("geo")
        same = [number(receipt(j).get(key(j))) for j, r in records.items()
                if r.get("geo") == geo and r["group"] == records[job["id"]]["group"] and j != job["id"]]
        d = job.get("source") or job.get("extraction_recovery") or {}
        # The Q5 source manifest holds the native (mfbo profile) extraction, not the diagnostic one.
        if d.get("source_id") and records[job["id"]]["group"] != "Q5":
            same.append(number(read_object(historical_path(source, source / d["source_id"] / "manifest.json"))
                               .get("extraction_wall_time_s")))
        geometry = [v for v in same if v]
        per_job[job["id"]] = dict(estimate_s=max(geometry) if geometry else analog[OWNER[job["id"]]],
                                  basis="same geometry" if geometry else "group analog mean",
                                  same_geometry_s=geometry)
    return dict(analog_extraction_s=analog, per_job=per_job,
                total_s=sum(v["estimate_s"] for v in per_job.values() if v["estimate_s"]),
                incomplete=[j for j, v in per_job.items() if v["estimate_s"] is None])


def disk_estimate(jobs):
    """Peak bytes: the largest copied final pair (each copy is removed after its receipt) plus reports."""
    sizes = [sum((job.get("source") or job.get("extraction_recovery") or {}).get("final_bytes") or [0])
             for job in jobs if not job.get("unavailable")]
    return dict(per_job_bytes=sizes, peak_copy_bytes=max(sizes, default=0), total_copied_bytes=sum(sizes))

