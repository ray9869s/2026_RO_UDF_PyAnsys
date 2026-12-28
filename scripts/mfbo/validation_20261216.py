"""Plan, preflight, and sequential Windows host runner for the validation campaign."""

from __future__ import annotations

import argparse
import csv
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
from importlib.metadata import PackageNotFoundError, version
import json
import math
import os
from pathlib import Path, PureWindowsPath
import platform
import shutil
import subprocess
import sys
import time
import traceback
import uuid

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from mfbo import job_queue
from ro import extraction_recovery, q5_recovery, seed3_recovery
from ro import validation_recovery as recovery
from mfbo.validation_worker import Worker, bo_config, disk_check, evaluation_token, verify_bo_reference
from ro.host_lock import host_lock_path
from ro.mesh_spec import read_git_head
from ro.report_binding import report_binding_status
from ro.solver_common import sha256_file
from ro.validation_analysis import (
    bo_report, difference, factorial, history_series, interpolate, matched_comparison, ranking, thesis_check,
)
from ro.validation_campaign import (
    CAMPAIGN, EXTRACT_RECOVERY_CAMPAIGN, FINE, INIT_RECOVERY_CAMPAIGN, RECOVERY_CAMPAIGN, INIT_SOURCE_VELOCITIES, Q1_RECOVERY_CAMPAIGN, Q5_RECOVERY_CAMPAIGN,
    Q6_RECOVERY_CAMPAIGN, R01_RECOVERY_CAMPAIGN, SEED3_RECOVERY_CAMPAIGN, STANDARD, TARGET, UDF, UDF_SHA,
    Blocked, DiskBlocked, Unavailable, atomic_json,
    benchmark_inventory, contained, inventory_counts, plan, planned_root_text,
    historical_path, queue_fingerprint, r2_acceptance, read_object, resolved_sources, r4_sources, source_pair,
    workspace,
)

DEFAULT_ROOT = "C:/ro_data_mfbo/validation_20261216"
DEFAULT_INIT_RECOVERY_ROOT = f"C:/ro_data_mfbo/{INIT_RECOVERY_CAMPAIGN}"
DEFAULT_SOURCE = "C:/ro_data_mfbo"
FIDELITY = REPO / "configs/mfbo_fidelity_table.3d_v1.json"
SUCCESS = {"completed", "skipped"}
TERMINAL = SUCCESS | {"failed", "unavailable"}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


RECOVERY_FLAGS = {"q5_recovery": Q5_RECOVERY_CAMPAIGN, "init_recovery": INIT_RECOVERY_CAMPAIGN,
                  "q1_recovery": Q1_RECOVERY_CAMPAIGN, "r01_recovery": R01_RECOVERY_CAMPAIGN,
                  "q6_recovery": Q6_RECOVERY_CAMPAIGN, "extract_recovery": EXTRACT_RECOVERY_CAMPAIGN,
                  "seed3_recovery": SEED3_RECOVERY_CAMPAIGN}
NEW_STAGES = {Q1_RECOVERY_CAMPAIGN, R01_RECOVERY_CAMPAIGN, Q6_RECOVERY_CAMPAIGN, SEED3_RECOVERY_CAMPAIGN}


def campaign_id(args):
    return next((campaign for flag, campaign in RECOVERY_FLAGS.items() if getattr(args, flag, False)), CAMPAIGN)


def host_only(args):
    if os.name != "nt":
        raise ValueError("Only the plan command runs on WSL. Execution requires Windows Python.")
    os.environ.pop("RO_PROCESS_SCAN", None)
    os.environ["PYFLUENT_PROJECT_ROOT"] = str(REPO)
    os.environ.pop("PYFLUENT_SKIP_VALIDATION", None)
    campaign = campaign_id(args)
    default = DEFAULT_ROOT if campaign == CAMPAIGN else f"{DEFAULT_SOURCE}/{campaign}"
    root = workspace(args.root or default, campaign=campaign)
    source = Path(args.sources)
    if not source.is_absolute() or source.resolve() != source:
        raise ValueError(f"Historical source root must be canonical: {source}")
    if root == source or source.is_relative_to(root):
        raise ValueError("Validation output and historical source paths overlap.")
    if campaign in (EXTRACT_RECOVERY_CAMPAIGN, SEED3_RECOVERY_CAMPAIGN) and root.parent != source:
        raise ValueError(f"The {campaign} recovery root must be a direct child of the source root.")
    return root, source


def job_settings(job):
    if job["group"] == "Q6":
        from ro.mfbo_3d import draw_maximin_lhs

        settings = bo_config(None, job)
        points = draw_maximin_lhs(d_p_min_mm=.6, d_p_max_mm=1., d_h_min_mm=0., d_h_max_mm=.3,
                                  d_f_mm=.4, candidate_grid=17, n=4, seed=job["seed"], m_min_mm=.006)
        settings["resolved_initial_hf"] = [list(p.key()) for p in points]
        settings["resolved_initial_lf"] = settings["resolved_initial_hf"] if job["method"] == "mfbo" else []
        return settings
    if job["kind"] == "extract_only":
        return {"phases": sorted(extraction_recovery.EXTRACT_ONLY_PHASES), "cad_mesh_solve": None,
                "diagnostics": "CP-A/B/C and membrane fields", "native_fidelity": job.get("level"),
                "source": (job.get("source") or {}).get("source_id") or job.get("resolution")}
    if job["group"] == "Q5":
        return {"native_fidelity": job["level"], "udf": UDF, "processors": 50,
                "mesh_family": "original_optimization", "shared_mesh_group": job["mesh_group"]}
    if job["kind"] in ("travel_reference", "historical_extract"):
        return {"pressure": "from_source_manifest", "window": "source_geometry_or_native_fidelity",
                "diagnostics": "CP-A/B/C and membrane fields", "source_sha256": job.get("hashes")}
    return {"udf": UDF, "processors": 50, "surface_min_mm": .006, "surface_max_mm": .035, "cpg": 5,
            "base_bl": 4, "target_y1_um": 2, "membrane_layers_resolved": 5, "peel": 2,
            "max_core_mm": .020 if job["mesh"] == FINE else .034, "bl_offset_method": "last-ratio",
            "min_orthogonal_quality": .05, "max_aspect_ratio_non_prism": 150, "max_prism_aspect_ratio": 250,
            "max_surface_skewness": .85, "solver_cap": 2000, "checkpoint_every": 200,
            "residual_target": 1e-7, "qoi_change_tolerance": 1e-4, "qoi_samples": 100,
            "cp_live": False, "gate": {"lmh_error": 1e-3, "mass_error": 1e-3, "continuity": 1e-4},
            "window": "pillar_family_active_5_to_7" if job.get("dimensions") else "geometry_evaluation_window_table"}


def display_plan(jobs, root, *, detailed, campaign=CAMPAIGN):
    if detailed:
        print(json.dumps({"campaign": campaign, "top_level_records": len(jobs), "fixed_target_lmh": str(TARGET)}))
    else:
        print(f"{campaign}: {len(jobs)} records; fixed target {TARGET} LMH")
    for j in jobs:
        output = root / ("bo" if j["kind"] == "bo" else "jobs") / j["id"]
        if j["kind"] != "bo":
            output = output / "aNN"
        fields = dict(j, output=str(output), resolved_settings=job_settings(j))
        if detailed:
            print(json.dumps(fields, ensure_ascii=False))
        else:
            print(j["id"], j["group"], j["kind"], j.get("geo", j.get("method", "host inventory")),
                  j.get("velocity", j.get("seed", "")), j.get("mesh", ""), j.get("run", ""),
                  j.get("factors", ""), j.get("source_id") or j.get("init_source") or "", output)


def inspection_preview(path):
    """Use only the historic identities shown in the operator's read-only inspection output."""
    known = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        tag, _, body = line.partition(" ")
        if tag not in ("U020", "REFERENCE"):
            continue
        row = json.loads(body)
        if tag == "U020":
            from ro.campaign_geo_ids import family_for_geo_id

            geo, mesh, run = row["geo"], row["mesh"], "u0p2_p6M"
            family = family_for_geo_id(geo)
        else:
            family, geo, mesh, run = PureWindowsPath(row["leaf"]).parts[-4:]
        identity = f"campaign_v3/runs/{family}/{geo}/{mesh}/{run}"
        groups = [key for key, eligible in (
            ("R1", run == "u0p2_p6M" and row["definition"] == "midplane"),
            ("R2", run == "u0p2_p6M" and geo == "P_p100_h00"),
            ("R3", family == "pillar"),
        ) if eligible]
        if groups:
            known[identity] = dict(source_id=identity, memberships=groups, geo=geo, run=run, mesh=mesh,
                                   identity_evidence="operator inspection output")
    if len(known) > 46:
        raise ValueError("More than 46 R1-R3 preview sources; resolve the host inventory explicitly.")
    pending = [{"source_id": None, "memberships": ["R3 (host inventory)"],
                "identity_evidence": "host inventory required"} for _ in range(46 - len(known))]
    return [*known.values(), *pending, *r4_sources()]


def preflight(root, source, *, reserve, free_target):
    if sha256_file(REPO / "udfs" / UDF) != UDF_SHA:
        raise Blocked(f"Unexpected production UDF hash: {UDF}")
    if os.environ.get("RO_FLUENT_MPI", "intel").casefold() != "intel":
        raise Blocked("Validation requires the original Intel MPI setting.")
    job_queue.require_no_live_fluent("validation preflight")
    verified = verify_bo_reference()
    parent = next(p for p in (root, *root.parents) if p.is_dir())
    free = shutil.disk_usage(parent).free / 1024**3
    print(json.dumps({"root": str(root), "sources": str(source), "free_gib": free,
                      "preferred_free_gib": free_target, "reserve_gib": reserve,
                      "passes_production_disk_preflight": free >= free_target,
                      "workspace_host": platform.node(), "git_head": read_git_head(REPO),
                      "verified_bo_reference_functions": verified}))
    from configs import run_config

    names = [source / "campaign_v3/runs", source / "mfbo3d/geometries/pillar",
             REPO / "templates" / run_config.template_case_file_name]
    missing = [str(path) for path in names if not path.exists()]
    if missing:
        raise Blocked(f"Required input is missing: {missing}")
    inventory = benchmark_inventory(source)
    print(json.dumps(inventory_counts(inventory), indent=2))
    if not inventory:
        raise Blocked("Benchmark inventory is empty.")
    for item in inventory:
        if "R2" in item["memberships"]:
            leaf = source / item["source_id"]
            print("R2_EVIDENCE", json.dumps(r2_acceptance(leaf, read_object(leaf / "manifest.json"))))
    print("BO_CAD_PREFLIGHT", json.dumps(bo_cad_preflight(source)))
    return inventory


def initialization_recovery_plan(fidelity):
    return [j for j in plan(fidelity) if j["id"] in INIT_SOURCE_VELOCITIES]


def preflight_initialization_recovery(root, source, jobs, *, reserve, free_target):
    from configs import run_config

    if os.environ.get("RO_FLUENT_MPI", "intel").casefold() != "intel":
        raise Blocked("Validation requires the original Intel MPI setting.")
    if not (REPO / "templates" / run_config.template_case_file_name).is_file():
        raise Blocked("Missing original Fluent template case.")
    job_queue.require_no_live_fluent("initialization recovery preflight")
    parent = next(p for p in (root, *root.parents) if p.is_dir())
    free = shutil.disk_usage(parent).free / 1024**3
    print(json.dumps({"root": str(root), "free_gib": free, "preferred_free_gib": free_target,
                      "reserve_gib": reserve, "passes_production_disk_preflight": free >= free_target}))
    for job in jobs:
        attempt = root / "jobs" / job["id"] / "a01"
        report = Worker(root, source, job, attempt, reserve).inspect_initialization()
        job["init_source_hashes"] = report["source_sha256"]
        print("INIT_PREFLIGHT", json.dumps({"id": job["id"], **report}, ensure_ascii=False))


def preflight_q5(root, source, jobs, fidelity, args):
    from configs import run_config

    job_queue.require_no_live_fluent("Q5 recovery preflight")
    if (sha256_file(REPO / "udfs" / UDF) != UDF_SHA
            or os.environ.get("RO_FLUENT_MPI", "intel").casefold() != "intel"
            or not (REPO / "templates" / run_config.template_case_file_name).is_file()):
        raise Blocked("Check Q5 UDF, Intel MPI and original template case.")
    parent = next(p for p in (root, *root.parents) if p.is_dir())
    free = shutil.disk_usage(parent).free / 1024**3
    inputs = q5_recovery.inspect_sources(root, source, jobs, fidelity, queue_fingerprint)
    print("Q5_PREFLIGHT", json.dumps(dict(inputs, free_gib=free, reserve_gib=args.reserve_gib,
          preferred_free_gib=args.preferred_free_gib, passes_production_disk_preflight=free >= args.preferred_free_gib)))
    return inputs


def stage_plan(campaign, fidelity):
    """WSL-visible roster of one recovery stage."""
    if campaign == Q1_RECOVERY_CAMPAIGN:
        return recovery.q1_plan(fidelity)
    if campaign == Q6_RECOVERY_CAMPAIGN:
        return recovery.q6_plan(fidelity)
    if campaign == R01_RECOVERY_CAMPAIGN:
        return recovery.r01_placeholder(fidelity)
    if campaign == Q5_RECOVERY_CAMPAIGN:
        return q5_recovery.recovery_plan(fidelity)
    if campaign == EXTRACT_RECOVERY_CAMPAIGN:
        return extraction_recovery.placeholder(fidelity)
    if campaign == SEED3_RECOVERY_CAMPAIGN:
        return seed3_recovery.seed3_plan(fidelity)
    return initialization_recovery_plan(fidelity)


def stage_inputs(root, source, campaign, fidelity, args):
    """Read-only evidence for a new recovery stage. Returns (jobs, sealed inputs, problems)."""
    production, queue, state, key = recovery.production(source, queue_fingerprint)
    if campaign == SEED3_RECOVERY_CAMPAIGN:
        return seed3_inputs(root, source, fidelity, production, state, key)
    roster = recovery.roster_status(queue, state)
    stage = recovery.stage_for(campaign)
    inputs = dict(production_fingerprint=key, production_status={j: roster[j] for j in stage["ids"]})
    problems = []
    if campaign == Q1_RECOVERY_CAMPAIGN:
        jobs = recovery.q1_plan(fidelity)
        cad_root = Path(args.q1_cad_root) if args.q1_cad_root else production / "models/v3"
        inputs["q1_cad"] = recovery.inspect_q1_cad(source, jobs, cad_root)
        problems += [f"Q1 CAD {geo}: {d['reason']}" for geo, d in inputs["q1_cad"].items()
                     if d["decision"] == "mismatch"]
    elif campaign == R01_RECOVERY_CAMPAIGN:
        inputs["r01"] = recovery.inspect_r01(source, queue, state)
        jobs = [inputs["r01"]["job"]]
    else:
        jobs = recovery.q6_plan(fidelity)
        inputs["bo_reference_functions"] = verify_bo_reference()
        cad = bo_cad_preflight(source)
        inputs["bo_cad"] = {k: cad[k] for k in ("required", "verified")}
        problems += [f"Pregenerated BO CAD missing or changed: {g}" for g in cad["missing_or_mismatched"]]
        inputs["superseded_production_q6"] = recovery.q6_production_evidence(production, state)
    budget = recovery.path_budget(production, state, fidelity, {stage["name"]: root})
    inputs["path_budget"] = budget
    problems += [f"Path budget exceeded: {name}" for name in budget["failed"]]
    return jobs, inputs, problems


def seed3_inputs(root, source, fidelity, production, state, key):
    """Seed-3 searches 30/31 in their own root; the seed-2 searches of vr6 are verified and kept."""
    jobs = seed3_recovery.seed3_plan(fidelity)
    inputs = dict(production_fingerprint=key, target_lmh=str(TARGET), bo_reference_functions=verify_bo_reference())
    problems = []
    cad = bo_cad_preflight(source)
    inputs["bo_cad"] = {k: cad[k] for k in ("required", "verified")}
    problems += [f"Pregenerated BO CAD missing or changed: {g}" for g in cad["missing_or_mismatched"]]
    try:
        inputs["seed2"] = seed3_recovery.seed2_evidence(source, verify_receipt)
        inputs["seed3_incident"] = seed3_recovery.seed3_incident(source)
    except (Blocked, Unavailable, OSError, ValueError) as exc:
        problems.append(str(exc))
    for jid, job in zip(seed3_recovery.SEED3_IDS, jobs):
        settings = job_settings(job)
        inputs.setdefault("initial_designs", {})[jid] = dict(
            method=job["method"], seed=job["seed"], hf=settings["resolved_initial_hf"],
            lf=settings["resolved_initial_lf"])
    budget = recovery.path_budget(production, state, fidelity, {"Q6": root})
    inputs["path_budget"] = budget
    problems += [f"Path budget exceeded: {name}" for name in budget["failed"]]
    return jobs, inputs, problems


def preflight_stage(root, source, campaign, fidelity, args):
    from configs import run_config

    job_queue.require_no_live_fluent(f"{campaign} preflight")
    if (sha256_file(REPO / "udfs" / UDF) != UDF_SHA
            or os.environ.get("RO_FLUENT_MPI", "intel").casefold() != "intel"
            or not (REPO / "templates" / run_config.template_case_file_name).is_file()):
        raise Blocked("Check the production UDF, Intel MPI and the original template case.")
    parent = next(p for p in (root, *root.parents) if p.is_dir())
    free = shutil.disk_usage(parent).free / 1024**3
    jobs, inputs, problems = stage_inputs(root, source, campaign, fidelity, args)
    print("RECOVERY_PREFLIGHT", json.dumps(dict(campaign=campaign, root=str(root), jobs=[j["id"] for j in jobs],
          free_gib=free, reserve_gib=args.reserve_gib, preferred_free_gib=args.preferred_free_gib,
          passes_production_disk_preflight=free >= args.preferred_free_gib, problems=problems, **inputs),
          ensure_ascii=False))
    if problems:
        raise Blocked("; ".join(problems))
    return jobs, inputs


def preflight_extraction(root, source, args, *, verify=True):
    """Read-only. Which saved finals the extraction-only campaign extracts, and why the others are not."""
    job_queue.require_no_live_fluent("extraction recovery preflight")
    if (sha256_file(REPO / "udfs" / UDF) != UDF_SHA
            or os.environ.get("RO_FLUENT_MPI", "intel").casefold() != "intel"):
        raise Blocked("Check the production UDF and Intel MPI.")
    found = extraction_recovery.inspect(source, verify=verify)
    _, production_queue, _, _ = recovery.production(source, queue_fingerprint)
    jobs = extraction_recovery.queue_jobs(found, production_queue)
    budget = extraction_recovery.path_budget(source, root, jobs)
    disk = extraction_recovery.disk_estimate(jobs)
    timing = extraction_recovery.time_estimate(source, jobs)
    parent = next(p for p in (root, *root.parents) if p.is_dir())
    free = shutil.disk_usage(parent).free / 1024**3
    need = args.reserve_gib + disk["peak_copy_bytes"] / 1024**3 + 3
    problems = [f"Path budget exceeded: {c['job']}" for c in budget["checks"] if not c["ok"]]
    if free < need:
        problems.append(f"{free:.1f} GiB free, need {need:.1f} GiB (reserve, largest copied pair, reports)")
    rows = {jid: {k: d.get(k) for k in ("stage", "decision", "reason", "source_id", "final_sha256",
                                        "recovery_status", "failure_cause", "receipt")}
            for jid, d in found["jobs"].items()}
    print("EXTRACT_PREFLIGHT", json.dumps(dict(
        campaign=EXTRACT_RECOVERY_CAMPAIGN, root=str(root), jobs=rows, queued=[j["id"] for j in jobs],
        extract=[j["id"] for j in jobs if not j.get("unavailable")], stages=found["stages"],
        path_budget=budget, disk=disk, time_estimate=timing, free_gib=free, need_gib=need, problems=problems), ensure_ascii=False))
    if problems:
        raise Blocked("; ".join(problems))
    return jobs, dict(found, path_budget=budget, disk=disk)


def attempt_head(base, jid, entry):
    attempt = entry.get("attempt")
    if not attempt:
        return None
    return read_object(contained(base, base / "jobs" / jid / attempt / "attempt_manifest.json")).get("git_head")


def combine_final(root, source, queue, state, fidelity):
    """One summary of all 87 records: production, recovery stages and the extraction-only campaign.

    Each job is taken from exactly one place: the extraction-only receipt when that
    campaign holds the job, otherwise its recovery stage, otherwise production.
    Nothing outside ``root`` is written.
    """
    production, pqueue, pstate, key = recovery.production(source, queue_fingerprint)
    sealed = read_object(historical_path(source, source / RECOVERY_CAMPAIGN / "recovery_plan.json"))
    if (not sealed or sealed.get("production_fingerprint") != key
            or recovery.production_snapshot(production, pstate) != sealed.get("production_snapshot")):
        raise Blocked("The production campaign changed after the recovery plan was sealed.")
    inputs = queue["recovery_inputs"]
    if (extraction_recovery.recovery_plan_sha256(source) != inputs["recovery_plan_sha256"]
            or inputs["production_fingerprint"] != key):
        raise Blocked("The recovery plan or production changed after the extraction recovery was prepared.")
    records = extraction_recovery.recovery_finished(source)
    for name, (sroot, squeue, _) in records.items():
        if inputs["stages"][name] != dict(root=str(sroot), queue_fingerprint=squeue["fingerprint"],
                                          git_head=squeue["git_head"]):
            raise Blocked(f"Recovery stage {name} changed after the extraction recovery was prepared.")
    # Seeds 3 (30, 31) come from their own root; the outage-contaminated vr6 searches are evidence only.
    seed3_root, seed3_queue, seed3_state = seed3_recovery.sealed_seed3(source)
    sealed3 = seed3_queue["recovery_inputs"]
    if (sealed3["production_fingerprint"] != key
            or sealed3["seed2"]["queue_fingerprint"] != inputs["stages"]["Q6"]["queue_fingerprint"]
            or sealed3["seed2"] != seed3_recovery.seed2_evidence(source, verify_receipt)):
        raise Blocked("Production or the seed-2 searches changed after the seed-3 recovery was prepared.")
    owner = {jid: stage["name"] for stage in recovery.STAGES for jid in stage["ids"]}
    extracted = {j["id"]: j for j in queue["jobs"]}
    if not set(extracted) <= set(extraction_recovery.IDS):
        raise Blocked("The extraction recovery queue holds a job outside its roster.")
    merged, results, bases, provenance, used = {}, {}, {}, {}, set()
    for job in pqueue["jobs"]:
        jid = job["id"]
        original = pstate["jobs"][jid]
        if jid in extracted:
            origin, base = "extraction_recovery", root
            entry = state.get("jobs", {}).get(jid, {"status": "pending"})
        elif jid in seed3_recovery.SEED3_IDS:
            origin, base, entry = "recovery:Q6-seed3", seed3_root, seed3_state["jobs"][jid]
        elif jid in owner:
            origin, (base, _, sstate) = f"recovery:{owner[jid]}", records[owner[jid]]
            entry = sstate["jobs"][jid]
        else:
            origin, base, entry = "production", production, original
        path = contained(base, base / entry["result"]) if entry.get("result") else None
        r = {}
        if path is not None:
            if path in used:
                raise Blocked(f"Receipt counted twice: {path}")
            used.add(path)
            r = results[jid] = read_object(path)
            if origin != "production":
                verify_receipt(base, r)
            bases[jid] = base
        merged[jid] = {**entry, "id": jid, "result": None if path is None else str(path)}
        historical = job["kind"] in ("historical_extract", "travel_reference")
        row = dict(job_id=jid, group=job["group"], kind=job["kind"], origin=origin,
                   original_campaign=CAMPAIGN, original_status=original.get("status"),
                   original_attempt=original.get("attempt"), receipt=None if path is None else str(path),
                   receipt_sha256=None if path is None else sha256_file(path),
                   source_job_id=jid, source_final_sha256=r.get("pair_sha256"),
                   numerical_gate=dict(native=r.get("native_acceptance", r.get("source_acceptance", r.get("acceptance"))),
                                       diagnostic=r.get("diagnostic_gate", {}).get("convergence_quality"),
                                       response_valid=r.get("response", {}).get("valid")))
        campaign = Path(base).name
        if origin == "extraction_recovery":
            d = extracted[jid].get("source") or extracted[jid].get("extraction_recovery")
            solved = d["decision"] == "extract"
            row.update(solver_campaign=d["source_campaign"], solver_revision=d.get("solver_revision"),
                       solver_attempt=d.get("source_attempt"), solver_status="completed" if solved
                       else (d.get("recovery_status") or {}).get("status"),
                       recovery_stage_status=d.get("recovery_status"), source_id=d.get("source_id"),
                       extraction_campaign=campaign, extractor_revision=attempt_head(base, jid, entry),
                       extraction_attempt=entry.get("attempt"), extraction_status=entry.get("status"),
                       extraction_reason=entry.get("reason"),
                       source_final_sha256=d.get("final_sha256") or r.get("pair_sha256"))
        else:
            head = attempt_head(base, jid, entry)
            source_manifest = r.get("source_provenance", {}).get("source_manifest", {})
            row.update(solver_campaign=str(job.get("source_id") or "").split("/")[0] if historical else campaign,
                       solver_revision=source_manifest.get("git_head") if historical else head,
                       solver_attempt=None if historical else entry.get("attempt"),
                       solver_status=("completed" if r else None) if historical else entry.get("status"),
                       extraction_campaign=campaign, extractor_revision=head,
                       extraction_attempt=entry.get("attempt"), extraction_status=entry.get("status"),
                       extraction_reason=entry.get("reason"))
        if job["group"] == "Q6" and r:
            row["search_integrity"] = r.get("bo", {}).get("search_integrity")
            row["infrastructure"] = r.get("bo", {}).get("infrastructure")
        if jid in seed3_recovery.SEED2_IDS:
            row["seed2_evidence"] = sealed3["seed2"]["jobs"][jid]
        if jid in seed3_recovery.SEED3_IDS:
            row["superseded_attempt"] = dict(sealed3["seed3_incident"][jid], campaign=Q6_RECOVERY_CAMPAIGN)
            row["excluded_from_scientific_comparison"] = [f"{Q6_RECOVERY_CAMPAIGN}/bo/{jid}"]
        provenance[jid] = row
    if list(provenance) != [j["id"] for j in pqueue["jobs"]] or len(results) != len(used):
        raise Blocked("Final combination does not hold every job exactly once.")
    summarize(root, {**pqueue, "fingerprint": key}, {"jobs": merged}, results=results, roots=bases)
    q5 = None
    q5_root, q5_queue, q5_state = records["Q5"]
    if all(state.get("jobs", {}).get(j, {}).get("status") == "completed" or
           (j not in extracted and q5_state["jobs"][j]["status"] == "completed") for j in q5_recovery.IDS):
        q5 = q5_recovery.combine(q5_root, source, q5_queue, q5_state, fidelity, verify_receipt,
                                 extracted={j: (root, state) for j in q5_recovery.IDS if j in extracted})
        atomic_json(contained(root, root / "q5_combined.json"), q5)
    counts = dict(total=len(provenance), completed=sum(p["extraction_status"] in SUCCESS for p in provenance.values()),
                  solver_completed=sum(p["solver_status"] in SUCCESS for p in provenance.values()),
                  by_origin={o: sum(p["origin"] == o for p in provenance.values())
                             for o in dict.fromkeys(p["origin"] for p in provenance.values())},
                  extraction_recovery={jid: provenance[jid]["extraction_status"] for jid in extracted})
    atomic_json(contained(root, root / "final_provenance.json"), dict(
        created_at=utc_now(), git_head=read_git_head(REPO), production_fingerprint=key,
        production_immutable=True, recovery_plan_sha256=inputs["recovery_plan_sha256"],
        extraction_queue_fingerprint=queue["fingerprint"], q5_combined=q5 is not None,
        superseded_production_q6=sealed.get("superseded_production_q6"),
        seed3_recovery=dict(root=str(seed3_root), queue_fingerprint=seed3_queue["fingerprint"],
                            target_lmh=sealed3["target_lmh"], incident=sealed3["seed3_incident"]),
        counts=counts, jobs=provenance))
    print("FINAL_COMBINED", json.dumps(counts))
    return 0


def bo_cad_preflight(source):
    from ro.geometry_registry import format_mfbo_pillar_geo_id
    from ro.mfbo_3d import _valid_grid
    from ro.mfbo_adapter import PillarDesign, _geometry_inputs_match

    grid = _valid_grid(d_p_min_mm=.6, d_p_max_mm=1., d_h_min_mm=0., d_h_max_mm=.3,
                       d_f_mm=.4, candidate_grid=17, m_min_mm=.006)
    errors = []
    for point in grid.values():
        for count in (7, 3):
            geo = format_mfbo_pillar_geo_id(point.d_p_mm, point.d_h_mm, .4, count)
            directory = source / "mfbo3d/geometries/pillar" / geo
            try:
                meta = read_object(directory / f"{geo}_meta.json")
                pmdb = directory / f"{geo}.pmdb"
                if (not _geometry_inputs_match(meta.get("inputs"), geo, PillarDesign(point.d_p_mm, point.d_h_mm, .4))
                        or not meta.get("pmdb_sha256") or not pmdb.is_file()
                        or pmdb.resolve() != pmdb or sha256_file(pmdb) != meta["pmdb_sha256"]):
                    errors.append(geo)
            except (OSError, ValueError):
                errors.append(geo)
    return {"required": 2*len(grid), "verified": 2*len(grid)-len(errors), "missing_or_mismatched": errors}


def process_identity(pid):
    script = (
        f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' -ErrorAction Stop; "
        "$os=Get-CimInstance Win32_OperatingSystem -ErrorAction Stop; "
        "@{created_utc=$(if($p){$p.CreationDate.ToUniversalTime().ToString('o')}); "
        "command=$p.CommandLine; boot_utc=$os.LastBootUpTime.ToUniversalTime().ToString('o')} | ConvertTo-Json -Compress"
    )
    command = subprocess.run(["powershell.exe", "-NoProfile", "-Command", script], timeout=30,
                             check=True, text=True, errors="replace", capture_output=True)
    return json.loads(command.stdout)


@contextmanager
def runner_lock(root, name):
    """OS-held validation lock and host-wide exclusion compatible with the existing runner."""
    import msvcrt

    mutex = contained(root, root / "validation.lock")
    owner = contained(root, root / "lock_owner.json")
    host = host_lock_path().expanduser().resolve()
    with mutex.open("a+b", buffering=0) as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise Blocked(f"Validation lock is live: {owner}") from exc
        try:
            if host.exists():
                before = read_object(owner)
                # Only a recorded previous lease from this validation runner may be recovered.
                pid = job_queue._read_lock_pid(host)
                current = process_identity(pid)
                if (before.get("pid") != pid or before.get("host") != platform.node()
                        or before.get("host_lock") != str(host) or not before.get("created_utc")
                        or not before.get("boot_utc") or not before.get("process_command")
                        or current.get("created_utc") or job_queue.pid_is_alive(pid)):
                    raise Blocked(f"Host lock belongs to another or live runner: {host}")
                job_queue.require_no_live_fluent("stale validation lease")
            host.parent.mkdir(parents=True, exist_ok=True)
            job_queue._acquire_lock(host)
            try:
                identity = process_identity(os.getpid())
                atomic_json(owner, dict(pid=os.getpid(), host=platform.node(), started_at=utc_now(),
                                        host_lock=str(host), queue=name, command=sys.argv,
                                        created_utc=identity.get("created_utc"), boot_utc=identity.get("boot_utc"),
                                        process_command=identity.get("command")))
                yield
            finally:
                job_queue._release_lock(host)
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def read_results(root, state):
    result = {}
    for entry in state["jobs"].values():
        if entry.get("result"):
            path = contained(root, root / entry["result"])
            result[entry["id"]] = read_object(path)
    return result


def verify_receipt(root, data):
    for raw, digest in data.get("artifacts", {}).items():
        path = contained(root, Path(raw))
        if not path.is_file() or sha256_file(path) != digest:
            raise Blocked(f"Completed validation output changed: {path}")
    if data.get("pair_sha256") and not data.get("copied_final_cleanup"):
        _, _, actual = source_pair(contained(root, Path(data["leaf"])))
        if tuple(data["pair_sha256"]) != actual:
            raise Blocked(f"Completed validation CFD identity changed: {data['leaf']}")


def clean_verified_copy(root, result):
    if not result.get("copied_final_cleanup"):
        return
    verify_receipt(root, result)
    leaf = contained(root, Path(result["leaf"]))
    geo, run = leaf.parts[-3], leaf.name
    for ext, digest in zip(("cas", "dat"), result["pair_sha256"]):
        path = contained(root, leaf / f"{geo}_{run}_final.{ext}.h5")
        if path.is_file():
            if sha256_file(path) != digest:
                raise Blocked(f"Refusing to remove changed temporary copy: {path}")
            path.unlink()


def summarize(root, queue, state, *, results=None, roots=None):
    """Write the summary CSV/JSON into ``root``.

    The combined recovery summary passes ``results`` read from several roots
    and ``roots`` naming the root that contains each job's receipts.
    """
    if not state.get("jobs"):
        state = {"jobs": {j["id"]: {"id": j["id"], "status": "pending"} for j in queue["jobs"]}}
    results = read_results(root, state) if results is None else results
    roots = roots or {}
    inventory = queue["inventory"]
    extracts = {}
    for j in queue["jobs"]:
        result = results.get(j["id"], {}).get("response")
        if j["kind"] == "historical_extract" and result:
            for key in [j["source_id"], *j.get("aliases", [])]:
                extracts[key] = result
    series = {name: history_series(inventory, extracts, name) for name in ("stored", "A", "B")}
    analysis = {"thesis": thesis_check(series["stored"]), "q2": {}, "q3": {}, "q4": {}, "matched_r4": {}}
    rows, numeric_q5 = [], []
    historical = {row["source_id"]: row for row in inventory}
    q1_matches = {}
    q1_all = {}
    r4_matches = {}
    r4_originals = {}
    for j in queue["jobs"]:
        jid = j["id"]
        r = results.get(jid, {})
        definition = r.get("response", {})
        status = state["jobs"][jid]
        row = {"job_id": jid, "group": j["group"], "status": status["status"],
               "attempt": status.get("attempt"), "geo": j.get("geo"), "mesh": j.get("mesh"),
               "run": j.get("run"), "u_m_s": j.get("velocity"), "configured_inputs": j,
               "reason": status.get("reason"), "result_path": status.get("result"),
               **{k: v for k, v in definition.items() if k not in ("cp", "constraints")},
               **{f"cp_{key}_excess": v for key, v in definition.get("cp", {}).items()}}
        row["native_acceptance"] = r.get("native_acceptance", r.get("source_acceptance", r.get("acceptance", j.get("acceptance"))))
        row["diagnostic_acceptance"] = r.get("diagnostic_gate", {}).get("convergence_quality")
        row["constraints"] = definition.get("constraints")
        row["mesh_sha256"] = r.get("mesh_sha256")
        for key in ("solver_s", "extraction_s", "mesh_s", "cad_s", "standardized_total_s", "wall_time_s"):
            row[key] = r.get(key)
        rows.append(row)
        if j["group"] == "Q1" and definition:
            q1_all[jid] = definition
            if jid in ("1", "2", "3"):
                q1_matches[j["geo"]] = definition
        if "R4" in j.get("memberships", []) and definition:
            r4_matches[j["geo"]] = definition
            if r.get("original_response"):
                r4_originals[j["geo"]] = r["original_response"]
        if j["group"] == "Q3" and definition:
            reference = results.get("17", {}).get("response", {})
            analysis["q3"][jid] = {
                "velocity_m_s": j["velocity"], "initialization_source": j.get("init_source", j.get("source_id")),
                "mode": j["kind"], "response": definition,
                "cp_delta_from_020_travel": {k: difference(cp, reference.get("cp", {}).get(k))
                                             for k, cp in definition["cp"].items()},
                "source_or_new_acceptance": row["native_acceptance"],
            }
        if j["group"] == "Q5" and definition:
            native_cp = r.get("native_cp_c_modulus")
            row["native_cp_c_excess"] = None if native_cp is None else native_cp-1
            numeric_q5.append({**row, "cp_c_excess": row["native_cp_c_excess"], "factors": j["factors"],
                               "response_valid": definition.get("valid")})
        if j["group"] == "Q2" and definition:
            dp = definition["pressure_gradient_pa_per_m"]
            comparison = {"target_pa_per_m": j["target_pa_per_m"], "achieved_pa_per_m": dp,
                          "target_deviation": difference(dp, j["target_pa_per_m"]), "series": {}}
            for name, cp_key in (("stored","a"),("A","a"),("B","b")):
                ref = interpolate(series[name].get(j["geo"], []), dp)
                direct = definition["cp"][cp_key]
                comparison["series"][name] = {**ref, "direct_cp_excess": direct,
                                               "error": difference(direct, ref["cp_excess"])}
            analysis["q2"][jid] = comparison
            row["interpolation"] = comparison
        if j["group"] == "Q4" and definition:
            previous = results.get(j.get("comparison_job"), {}).get("response")
            if previous is None and j.get("comparison_source") in historical:
                h = historical[j["comparison_source"]]
                previous = {"pressure_gradient_pa_per_m": h["dp"], "installed_lmh": h["lmh"], "exposed_lmh": h.get("exposed_lmh"),
                            "cp": {"a": h["cp"]-1 if h["definition"] == "cup_massavg" and h["cp"] is not None else None,
                                   "b": None if h["midplane_cp"] is None else h["midplane_cp"]-1,
                                   "c": h.get("cp_c_excess")}}
            if previous:
                analysis["q4"][jid] = {"cp": {k: difference(v, previous["cp"].get(k)) for k, v in definition["cp"].items()},
                                       **{k: difference(definition[k], previous.get(k)) for k in
                                          ("installed_lmh","exposed_lmh","pressure_gradient_pa_per_m")}}
                row["mesh_refinement_comparison"] = analysis["q4"][jid]
        if j["group"] == "Q6" and r.get("history"):
            from ro.mfbo_3d import PillarPoint

            base = roots.get(jid, root)
            history_file = contained(base, Path(r["history"]))
            history = read_object(history_file).get("history", [])
            for event in history:
                point = PillarPoint(event["d_p_mm"], event["d_h_mm"])
                token = evaluation_token(point, event["fidelity"])
                path = contained(base, history_file.parent / "e" / token / "result.json")
                evaluation = read_object(path)
                v3_gate = evaluation.get("common_v3_diagnostic", {}).get("convergence_quality")
                rows.append({"job_id": jid, "group": "Q6", "method": j["method"], "seed": j["seed"],
                             "record_type": "bo_evaluation", "diagnostic_acceptance": v3_gate,
                             "result_path": str(path), "leaf": evaluation.get("leaf"), **event})
    for geo in q1_matches.keys() & r4_matches.keys():
        analysis["matched_r4"][geo] = matched_comparison(q1_matches[geo], r4_matches[geo])
        if geo in r4_originals:
            old_cp_c = r4_originals[geo]["cp"]["c"]
            analysis["matched_r4"][geo].update(
                historical_original_cp_c_excess=old_cp_c,
                reextracted_minus_original_hf_cp_c=difference(r4_matches[geo]["cp"]["c"], old_cp_c),
                new_v3_cp_c_minus_original_hf_cp_c=difference(q1_matches[geo]["cp"]["c"], old_cp_c),
                new_v3_cp_a_minus_original_hf_cp_c=difference(q1_matches[geo]["cp"]["a"], old_cp_c),
            )
    analysis["ranking"] = {"Q1": {k: ranking(q1_all, k) for k in "abc"},
                           "matched_new": {k: ranking(q1_matches, k) for k in "abc"},
                           "matched_reextracted_hf": {k: ranking(r4_matches, k) for k in "abc"},
                           "matched_original_hf_native": ranking(r4_originals, "c")}
    groups = {}
    for j in queue["jobs"]:
        if j["group"] == "Q5":
            r = results.get(j["id"], {})
            if r.get("mesh_sha256"):
                groups.setdefault(j["mesh_group"], set()).add(r["mesh_sha256"])
    analysis["q5"] = factorial(numeric_q5) if all(len(v) == 1 for v in groups.values()) else {
        "complete": False, "reason": "paired_mesh_hash_mismatch"}
    analysis["q5"]["mesh_sha256_by_ab"] = {k: sorted(v) for k, v in groups.items()}
    hf = next((r for r in numeric_q5 if r["job_id"] == "25C"), None)
    if hf:
        analysis["q5"]["relative_to_fresh_hf"] = {
            r["job_id"]: {field: difference(r.get(field), hf.get(field)) for field in
                          ("installed_lmh", "cp_c_excess", "pressure_gradient_pa_per_m",
                           "solver_s", "extraction_s", "standardized_total_s")}
            for r in numeric_q5
        }
    fields = list(dict.fromkeys(k for row in rows for k in row))
    csv_path = contained(root, root / "validation_summary.csv")
    tmp = csv_path.with_name(csv_path.name + f".tmp_{uuid.uuid4().hex[:8]}")
    with tmp.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
                          for k, v in row.items()} for row in rows)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, csv_path)
    atomic_json(contained(root, root / "validation_comparisons.json"), analysis)


def run_queue(root, source, queue, args, *, smoke=False):
    state_name = f"{queue['jobs'][0]['id']}.state.json" if smoke else "validation.state.json"
    state_file = contained(root, root / state_name)
    key = queue["fingerprint"]
    state = read_object(state_file) or {"fingerprint": key, "jobs": {
        j["id"]: dict(id=j["id"], status="pending", attempts=[]) for j in queue["jobs"]}}
    if state["fingerprint"] != key or set(state["jobs"]) != {j["id"] for j in queue["jobs"]}:
        raise Blocked("Queue/state identity mismatch.")
    expected_rev = queue.get("git_head")
    if expected_rev and expected_rev != read_git_head(REPO):
        raise Blocked("Workspace revision differs from the sealed queue.")
    errors = False
    with runner_lock(root, "smoke" if smoke else "production"):
        if not smoke and not any(e["attempts"] for e in state["jobs"].values()):
            disk_check(root, args.preferred_free_gib)
        only = getattr(args, "only", None)
        for j in queue["jobs"]:
            entry = state["jobs"][j["id"]]
            if only and j["id"] not in only:
                continue
            if (root / "STOP").is_file():
                print("STOP file observed before next job.")
                break
            if entry["status"] in TERMINAL and not (
                entry["status"] == "failed" and j["id"] in (args.new_attempt, args.retry_job)
            ):
                if entry.get("result"):
                    try:
                        verify_receipt(root, read_object(contained(root, root / entry["result"])))
                    except (OSError, Blocked, Unavailable) as exc:
                        entry.update(status="blocked", reason=str(exc))
                        atomic_json(state_file, state)
                        errors = True
                if entry["status"] == "failed":
                    errors = True
                continue
            old = entry["attempts"][-1] if entry["attempts"] else None
            if entry["status"] == "blocked" and not args.resume:
                errors = True
                continue
            # A crash leaves "running"; Ctrl+C records "interrupted". Both need an explicit --resume.
            if entry["status"] in ("running", "interrupted"):
                entry["status"] = "interrupted"
                atomic_json(state_file, state)
                if not args.resume:
                    raise Blocked("Interrupted queue. Use explicit --resume after host checks.")
            if old and args.new_attempt == j["id"]:
                previous = contained(root, root / old["directory"])
                if j["kind"] == "solve" and any((previous / "d/runs").rglob("*_final.cas.h5")):
                    raise Blocked("Prior solve has a final file. Use --resume --retry-job after review.")
                old = None
            if old is None:
                name = f"a{len(entry['attempts'])+1:02d}"
                directory = contained(root, root / ("smoke" if smoke else "jobs") / j["id"] / name)
                directory.mkdir(parents=True, exist_ok=False)
                old = {"attempt": name, "directory": directory.relative_to(root).as_posix(), "started_at": utc_now()}
                entry["attempts"].append(old)
            directory = contained(root, root / old["directory"])
            result_path = contained(root, directory / "result.json")
            entry.update(status="running", attempt=old["attempt"], reason=None, failure_class=None)
            atomic_json(state_file, state)
            print(f"JOB {j['id']} {j['group']} {old['attempt']} {utc_now()}", flush=True)
            try:
                disk_check(root, args.reserve_gib)
                if result_path.is_file():
                    result = read_object(result_path)
                    verify_receipt(root, result)
                else:
                    packages = {}
                    for package in ("ansys-fluent-core", "ansys-geometry-core", "numpy"):
                        try:
                            packages[package] = version(package)
                        except PackageNotFoundError:
                            packages[package] = None
                    atomic_json(directory / "attempt_manifest.json", {
                        "campaign_id": queue.get("campaign_id", CAMPAIGN), "job": j, "attempt": old["attempt"],
                        "started_at": old["started_at"], "git_head": read_git_head(REPO),
                        "udf_source_sha256": UDF_SHA, "python": sys.version, "packages": packages,
                        "host": platform.node(), "platform": platform.platform(),
                        "host_logical_cpu_count": os.cpu_count(), "settings": job_settings(j),
                        "source_root": str(source), "output_root": str(directory),
                    })
                    worker = Worker(root, source, j, directory, args.reserve_gib, smoke=smoke,
                                    retry_incomplete=args.new_attempt == j["id"])
                    if queue.get("campaign_id") == Q5_RECOVERY_CAMPAIGN:
                        worker.q5_sources = queue["q5_sources"]
                    if queue.get("campaign_id") == Q1_RECOVERY_CAMPAIGN:
                        worker.recovery_cad = queue["recovery_inputs"]["q1_cad"]
                    started = time.time()
                    result = worker.run()
                    result["wall_time_s"] = time.time() - started
                    atomic_json(result_path, result)
                clean_verified_copy(root, result)
                entry.update(status="completed", result=result_path.relative_to(root).as_posix())
            except DiskBlocked as exc:
                entry.update(status="blocked", reason=str(exc), failure_class="disk")
                print(f"BLOCKED {j['id']}: {exc}")
                errors = True
                break
            except (Unavailable, Blocked, job_queue.QueueError) as exc:
                entry.update(status="unavailable" if isinstance(exc, Unavailable) else "blocked", reason=str(exc),
                             failure_class="infrastructure" if isinstance(exc, job_queue.QueueError) else
                             getattr(exc, "failure_class", None))
                if isinstance(exc, job_queue.QueueError) or str(entry["failure_class"] or "").startswith("infrastructure"):
                    # A license or process failure would repeat in every later job: stop the queue.
                    print(f"{entry['status']} {j['id']}: {exc}")
                    errors = True
                    break
                errors |= isinstance(exc, Blocked)
                print(f"{entry['status']} {j['id']}: {exc}")
            except (Exception, KeyboardInterrupt) as exc:
                out_of_space = isinstance(exc, OSError) and (exc.errno == errno.ENOSPC or getattr(exc, "winerror", 0) == 112)
                entry.update(status="interrupted" if isinstance(exc, KeyboardInterrupt) else
                             "blocked" if out_of_space else "failed", reason=f"{type(exc).__name__}: {exc}",
                             failure_class="infrastructure" if out_of_space or isinstance(exc, OSError) else
                             getattr(exc, "failure_class", "controller_error"))
                with (directory / "errors.log").open("a", encoding="utf-8") as handle:
                    handle.write(traceback.format_exc())
                print(f"{entry['status']} {j['id']} ({entry['failure_class']}): {entry['reason']} "
                      f"[traceback: {directory / 'errors.log'}]", flush=True)
                errors = True
                if out_of_space or isinstance(exc, KeyboardInterrupt):
                    break
            finally:
                old["last_status"] = entry["status"]
                old["last_update_utc"] = utc_now()
                atomic_json(state_file, state)
                if not smoke:
                    summarize(root, queue, state)
    return 2 if errors else 0


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("command", choices=("plan", "preflight", "prepare", "run", "status", "summarize", "smoke",
                                         "combine-q5", "combine-final"))
    cli.add_argument("--root")
    recovery = cli.add_mutually_exclusive_group()
    recovery.add_argument("--init-recovery", action="store_true", help="Use a separate queue containing only 17A/17B.")
    recovery.add_argument("--q5-recovery", action="store_true", help="Use a separate queue containing only 25/26B.")
    recovery.add_argument("--q1-recovery", action="store_true", help="Separate queue for Q1 jobs 2-8.")
    recovery.add_argument("--r01-recovery", action="store_true", help="Separate extraction-only queue for R01.")
    recovery.add_argument("--q6-recovery", action="store_true", help="Separate queue for fresh searches 28-31.")
    recovery.add_argument("--seed3-recovery", action="store_true",
                          help="Fresh seed-3 searches 30/31 in their own root (vr6 and its seed-2 searches are kept).")
    recovery.add_argument("--extract-recovery", action="store_true",
                          help="Extraction-only queue for the saved Q1/Q3/Q5 finals and R01 (no CAD, mesh or solve).")
    cli.add_argument("--q1-cad-root", help="Root holding geometries/pillar/<geo> of the recovered Q1 CAD "
                     "(default: the production models/v3).")
    cli.add_argument("--sources", default=DEFAULT_SOURCE)
    cli.add_argument("--detailed", action="store_true")
    cli.add_argument("--inspection-log", type=Path, help="Optional operator output for the read-only WSL plan.")
    cli.add_argument("--smoke-case", choices=("v3", "r4", "r2"), default="v3")
    cli.add_argument("--preferred-free-gib", type=float, default=250)
    cli.add_argument("--reserve-gib", type=float, default=30)
    cli.add_argument("--resume", action="store_true")
    retries = cli.add_mutually_exclusive_group()
    retries.add_argument("--new-attempt", metavar="JOB_ID")
    retries.add_argument("--retry-job", metavar="JOB_ID", help="Retry a failed job in its existing attempt.")
    cli.add_argument("--confirm-production", action="store_true")
    cli.add_argument("--only", action="append", metavar="JOB_ID",
                     help="extract-recovery run: process only these jobs; the others stay pending.")
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    fidelity = read_object(FIDELITY)
    campaign = campaign_id(args)
    if args.command == "combine-q5" and not args.q5_recovery:
        raise ValueError("combine-q5 requires --q5-recovery.")
    if args.command == "combine-final" and not args.extract_recovery:
        raise ValueError("combine-final requires --extract-recovery.")
    if args.command == "plan":
        if campaign != CAMPAIGN:
            jobs = stage_plan(campaign, fidelity)
            display_plan(jobs,
                         planned_root_text().with_name(campaign), detailed=args.detailed, campaign=campaign)
        else:
            sources = inspection_preview(args.inspection_log) if args.inspection_log else None
            display_plan(plan(fidelity, sources), planned_root_text(), detailed=args.detailed)
        return 0
    root, source = host_only(args)
    if (not math.isfinite(args.reserve_gib) or not math.isfinite(args.preferred_free_gib)
            or not 0 <= args.reserve_gib < args.preferred_free_gib):
        raise ValueError("Disk budgets must be finite, with 0 <= reserve < preferred.")
    queue_path = contained(root, root / "validation.queue.json")
    if args.command in {"preflight", "prepare"}:
        if args.q5_recovery:
            jobs = q5_recovery.recovery_plan(fidelity)
            inputs = preflight_q5(root, source, jobs, fidelity, args)
            inventory = []
        elif campaign in NEW_STAGES:
            jobs, inputs = preflight_stage(root, source, campaign, fidelity, args)
            inventory = []
        elif campaign == EXTRACT_RECOVERY_CAMPAIGN:
            jobs, inputs = preflight_extraction(root, source, args)
            inventory = []
        elif args.init_recovery:
            jobs = initialization_recovery_plan(fidelity)
            preflight_initialization_recovery(root, source, jobs, reserve=args.reserve_gib,
                                              free_target=args.preferred_free_gib)
            inventory = []
        else:
            inventory = preflight(root, source, reserve=args.reserve_gib, free_target=args.preferred_free_gib)
            jobs = plan(fidelity, resolved_sources(source, inventory)) if args.detailed or args.command == "prepare" else []
        if args.command == "preflight":
            if args.detailed:
                display_plan(jobs, root, detailed=True, campaign=campaign)
            return 0
        if queue_path.exists():
            raise Blocked(f"Refusing to overwrite existing queue: {queue_path}")
        queue = dict(schema_version=1, campaign_id=campaign, created_at=utc_now(),
                     git_head=read_git_head(REPO), source_root=str(source), inventory=inventory, jobs=jobs)
        if args.q5_recovery:
            if root.exists() and any(root.iterdir()):
                raise Blocked("Q5 recovery requires an unused output root.")
            queue["q5_sources"] = inputs
        if campaign in NEW_STAGES or campaign == EXTRACT_RECOVERY_CAMPAIGN:
            if root.exists() and any(root.iterdir()):
                raise Blocked(f"{campaign} requires an unused output root.")
            queue["recovery_inputs"] = inputs
        atomic_json(queue_path, dict(queue, fingerprint=queue_fingerprint(queue)))
        display_plan(jobs, root, detailed=args.detailed, campaign=campaign)
        return 0
    if args.command == "smoke":
        if args.q5_recovery:
            raise ValueError("Q5 recovery cannot run a production smoke job.")
        if args.init_recovery:
            raise ValueError("The two-job initialization recovery uses preflight, prepare and run.")
        inventory = preflight(root, source, reserve=args.reserve_gib, free_target=args.preferred_free_gib)
        root.mkdir(parents=True, exist_ok=True)
        if args.smoke_case == "v3":
            case = plan(fidelity)[0]
        else:
            flag = args.smoke_case.upper()
            candidates = list(r4_sources()) if flag == "R4" else inventory
            item = next(r for r in candidates if flag in r["memberships"])
            case = {**item, "kind": "historical_extract", "group": "R"}
        smoke_jobs = [{**case, "id": f"smoke-{args.smoke_case}"}]
        return run_queue(root, source, {"jobs": smoke_jobs, "fingerprint": queue_fingerprint(smoke_jobs)},
                         args, smoke=True)
    queue = read_object(queue_path)
    given = queue.pop("fingerprint", None)
    if (not given or queue_fingerprint(queue) != given or queue.get("source_root") != str(source)
            or queue.get("campaign_id") != campaign):
        raise Blocked("Missing queue, altered configuration or historical source root mismatch.")
    if args.init_recovery and [j["id"] for j in queue["jobs"]] != list(INIT_SOURCE_VELOCITIES):
        raise Blocked("Unexpected roster in the initialization recovery queue.")
    if args.q5_recovery and queue["jobs"] != q5_recovery.recovery_plan(fidelity):
        raise Blocked("Unexpected Q5 recovery jobs or settings.")
    if campaign in (Q1_RECOVERY_CAMPAIGN, Q6_RECOVERY_CAMPAIGN, SEED3_RECOVERY_CAMPAIGN) and \
            queue["jobs"] != stage_plan(campaign, fidelity):
        raise Blocked(f"Unexpected {campaign} jobs or settings.")
    if campaign == R01_RECOVERY_CAMPAIGN and queue["jobs"] != [queue["recovery_inputs"]["r01"]["job"]]:
        raise Blocked("Unexpected R01 recovery job.")
    if campaign == EXTRACT_RECOVERY_CAMPAIGN and queue["jobs"] != extraction_recovery.queue_jobs(
            queue["recovery_inputs"], recovery.production(source, queue_fingerprint)[1]):
        raise Blocked("Unexpected extraction recovery jobs.")
    queue["fingerprint"] = given
    state = read_object(contained(root, root / "validation.state.json"))
    if args.command == "combine-q5":
        with runner_lock(root, "combine-q5"):
            inputs = q5_recovery.inspect_sources(root, source, queue["jobs"], fidelity, queue_fingerprint)
            if inputs != queue["q5_sources"]:
                raise Blocked("Q5 production inputs changed after preparation.")
            combined = q5_recovery.combine(root, source, queue, state, fidelity, verify_receipt)
            atomic_json(contained(root, root / "q5_combined.json"), combined)
            print("Q5_COMBINED", json.dumps(combined["analysis"]))
        return 0
    if args.command == "combine-final":
        with runner_lock(root, "combine-final"):
            return combine_final(root, source, queue, state, fidelity)
    if args.command == "status":
        for j in queue["jobs"]:
            record = state.get("jobs", {}).get(j["id"], {})
            print(j["id"], j["group"], record.get("status", "pending"), record.get("attempt", ""),
                  record.get("failure_class") or "", record.get("reason") or "", record.get("result") or "")
        return 0
    if args.command == "summarize":
        with runner_lock(root, "summary"):
            summarize(root, queue, state)
        return 0
    if not args.confirm_production:
        raise Blocked("Production launch requires --confirm-production.")
    if args.q5_recovery and preflight_q5(root, source, queue["jobs"], fidelity, args) != queue["q5_sources"]:
        raise Blocked("Q5 CAD or production evidence changed after preparation.")
    if campaign in NEW_STAGES:
        sealed = queue["recovery_inputs"]
        _, current, problems = stage_inputs(root, source, campaign, fidelity, args)
        keys = {Q1_RECOVERY_CAMPAIGN: ("production_fingerprint", "q1_cad"),
                R01_RECOVERY_CAMPAIGN: ("production_fingerprint", "r01"),
                Q6_RECOVERY_CAMPAIGN: ("production_fingerprint", "bo_reference_functions", "bo_cad"),
                SEED3_RECOVERY_CAMPAIGN: ("production_fingerprint", "bo_reference_functions", "bo_cad", "seed2",
                                          "initial_designs")}[campaign]
        if problems or any(current.get(k) != sealed.get(k) for k in keys):
            raise Blocked(f"{campaign} production evidence changed after preparation: {problems}")
    if campaign == EXTRACT_RECOVERY_CAMPAIGN:
        sealed = queue["recovery_inputs"]
        current = extraction_recovery.inspect(source, verify=False)
        changed = [k for k in ("production_fingerprint", "recovery_plan_sha256", "stages") if current[k] != sealed[k]]
        # A job sealed as ineligible stays unavailable; final pairs are hashed again while copied.
        changed += [jid for jid, d in current["jobs"].items()
                    if sealed["jobs"][jid]["decision"] != "ineligible" and d != sealed["jobs"][jid]]
        if changed:
            raise Blocked(f"Extraction recovery evidence changed after preparation: {changed}")
    if args.only and (campaign != EXTRACT_RECOVERY_CAMPAIGN
                      or not set(args.only) <= {job["id"] for job in queue["jobs"]}):
        raise ValueError("--only selects existing jobs of the extraction recovery queue.")
    selected = args.new_attempt or args.retry_job
    if selected and (not args.resume or selected not in {job["id"] for job in queue["jobs"]}):
        raise ValueError("An explicit retry requires --resume and an existing job id.")
    return run_queue(root, source, queue, args)


def entry(argv=None):
    """Console exit code, as the recovery orchestrator sees it from the child process."""
    try:
        return main(argv)
    except (Blocked, Unavailable, OSError, ValueError, job_queue.QueueError) as exc:
        print(f"VALIDATION: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(entry())
