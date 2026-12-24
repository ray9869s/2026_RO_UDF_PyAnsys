"""Unattended sequential recovery of the 16 unfinished validation jobs.

Order: Q1 (2-8), Q3 (17A/17B), Q5 (25/26B), R01, Q6 (28-31). Every stage keeps
its own root, queue, state and receipts and runs through
``validation_20261216.py`` in a child process that inherits this console.
The orchestration root holds only the sealed plan, progress and the combined
summary. The production root and all historical sources are read-only.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from mfbo import job_queue  # noqa: E402
from mfbo import validation_20261216 as stage_cli  # noqa: E402
from ro import validation_recovery as recovery  # noqa: E402
from ro.mesh_spec import read_git_head  # noqa: E402
from ro.solver_common import sha256_file  # noqa: E402
from ro.validation_campaign import (  # noqa: E402
    CAMPAIGN, Q6_SMOKE_CAMPAIGN, RECOVERY_CAMPAIGN, Blocked, Unavailable, atomic_json, contained, read_object, workspace,
)

DEFAULT_ROOT = f"{stage_cli.DEFAULT_SOURCE}/{RECOVERY_CAMPAIGN}"
STAGE_SCRIPT = SCRIPTS / "mfbo" / "validation_20261216.py"
STOP_STAGES = {"pending", "running", "interrupted"}
STOP_CLASSES = {"disk", "infrastructure"}
GIB = 1024**3


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def stage_roots(root):
    return {stage["name"]: root.parent / stage["campaign"] for stage in recovery.STAGES}


def stage_argv(stage, command, args, root, *extra):
    argv = [command, stage["flag"], "--root", str(root), "--sources", str(args.sources),
            "--reserve-gib", str(args.reserve_gib), "--preferred-free-gib", str(args.stage_start_free_gib)]
    if stage["name"] == "Q1" and args.q1_cad_root:
        argv += ["--q1-cad-root", args.q1_cad_root]
    return argv + list(extra)


def call_stage(argv):
    """One child per stage command. No pipes: Discovery and Fluent need the console."""
    return subprocess.run([sys.executable, "-B", str(STAGE_SCRIPT), *argv], cwd=REPO, check=False).returncode


def host_only(args):
    if os.name != "nt":
        raise ValueError("Only plan runs on WSL. Recovery execution requires Windows Python.")
    root = workspace(args.root or DEFAULT_ROOT, campaign=RECOVERY_CAMPAIGN)
    source = Path(args.sources)
    if not source.is_absolute() or source.resolve() != source or root.parent != source:
        raise ValueError("The recovery root must be a direct child of the canonical historical source root.")
    return root, source


@contextmanager
def orchestrator_lock(root):
    """One orchestrator per recovery root. Each child also takes the host lock."""
    root.mkdir(parents=True, exist_ok=True)
    path = contained(root, root / "orchestrator.lock")
    with path.open("a+b", buffering=0) as handle:
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise Blocked(f"Another recovery orchestrator is running: {path}") from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise Blocked(f"Another recovery orchestrator is running: {path}") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def display(fidelity, root, *, detailed):
    roots = stage_roots(root)
    order = 0
    for stage in recovery.STAGES:
        for job in stage_cli.stage_plan(stage["campaign"], fidelity):
            order += 1
            row = dict(order=order, stage=stage["name"], id=job["id"], group=job["group"], kind=job["kind"],
                       geo=job.get("geo"), mesh=job.get("mesh"), run=job.get("run"), velocity=job.get("velocity"),
                       seed=job.get("seed"), method=job.get("method"), init_source=job.get("init_source"),
                       stage_root=str(roots[stage["name"]]), stage_flag=stage["flag"])
            if detailed:
                print(json.dumps({**row, "job": job}, ensure_ascii=False))
            else:
                print(order, stage["name"], job["id"], job["kind"], job.get("geo") or job.get("method"),
                      job.get("velocity") or job.get("seed") or "", roots[stage["name"]])
    return order


def receipts(root, state):
    found = {}
    for jid, entry in state["jobs"].items():
        if entry.get("result"):
            found[jid] = read_object(contained(root, root / entry["result"]))
    return found


def evidence(root, source, fidelity):
    """Everything the sealed plan records. Read-only."""
    production, queue, state, key = recovery.production(source, stage_cli.queue_fingerprint)
    roster = recovery.roster_status(queue, state)
    budget = recovery.path_budget(production, state, fidelity,
                                  stage_roots(root) | {"Q6S": source / Q6_SMOKE_CAMPAIGN})
    estimate = recovery.estimates(production, state, receipts(production, state))
    # ``production_roster_status`` is the production record of each recovered job.
    # The sealed plan's ``roster`` is the ordered list of recovered job ids.
    return dict(production_root=str(production), production_fingerprint=key, production_roster_status=roster,
                superseded_production_q6=recovery.q6_production_evidence(production, state),
                production_snapshot=recovery.production_snapshot(production, state),
                path_budget=budget, estimates=estimate)


def free_gib(root):
    parent = next(p for p in (root, *root.parents) if p.is_dir())
    return shutil.disk_usage(parent).free / GIB


def preflight(root, source, fidelity, args, *, quiet=False):
    job_queue.require_no_live_fluent("recovery preflight")
    found = evidence(root, source, fidelity)
    upper = found["estimates"]["total_retained_bytes_upper"] / GIB
    free = free_gib(root)
    disk = dict(free_gib=free, reserve_gib=args.reserve_gib, estimated_retained_upper_gib=upper,
                preferred_free_gib=args.preferred_free_gib,
                passes=free - args.reserve_gib >= upper and free >= args.preferred_free_gib)
    if not quiet:
        print("RECOVERY_ROSTER", json.dumps(found["production_roster_status"], ensure_ascii=False))
        print("SUPERSEDED_Q6", json.dumps(found["superseded_production_q6"]))
        print("PATH_BUDGET", json.dumps(found["path_budget"]))
        print("ESTIMATES", json.dumps(found["estimates"]))
        print("DISK", json.dumps(disk))
    failures = []
    if not found["path_budget"]["passed"]:
        failures.append(f"path budget: {found['path_budget']['failed']}")
    if not disk["passes"]:
        failures.append("estimated retained bytes exceed free space minus reserve")
    return found, disk, failures


def stage_state(root):
    return read_object(contained(root, root / "validation.state.json")) if root.is_dir() else {}


def progress_path(root):
    return contained(root, root / "recovery_progress.json")


def record(root, stage, **fields):
    data = read_object(progress_path(root))
    data.setdefault("stages", {}).setdefault(stage, []).append({"utc": utc_now(), **fields})
    atomic_json(progress_path(root), data)


SEALED_FIELDS = ("git_head", "production_fingerprint", "production_snapshot", "q1_cad_root",
                 "superseded_production_q6", "roster", "stage_roots")


def seal(header, found):
    """One plan object. A field recorded twice is an error, never an override."""
    overlap = sorted(header.keys() & found.keys())
    if overlap:
        raise ValueError(f"Recovery plan fields recorded twice: {overlap}")
    return {**header, **found}


def load_sealed(root, source):
    """The sealed plan, checked the way ``run`` and ``combine`` use it."""
    sealed = read_object(contained(root, root / "recovery_plan.json"))
    if not sealed:
        raise Blocked("Prepare the recovery first.")
    missing = [k for k in SEALED_FIELDS if k not in sealed]
    if missing:
        raise Blocked(f"Sealed recovery plan lacks {missing}.")
    if sealed["git_head"] != read_git_head(REPO):
        raise Blocked("Workspace revision differs from the sealed recovery plan.")
    if sealed["roster"] != list(recovery.ROSTER) or \
            sealed["stage_roots"] != {k: str(v) for k, v in stage_roots(root).items()}:
        raise Blocked("Sealed recovery roster or stage roots differ from this revision.")
    production, _, state, key = recovery.production(source, stage_cli.queue_fingerprint)
    if key != sealed["production_fingerprint"] or \
            recovery.production_snapshot(production, state) != sealed["production_snapshot"]:
        raise Blocked("The production campaign changed after the recovery plan was sealed.")
    return sealed


def run(root, source, fidelity, args):
    sealed = load_sealed(root, source)
    if (args.q1_cad_root or None) not in (None, sealed.get("q1_cad_root")):
        raise Blocked("--q1-cad-root differs from the sealed recovery plan.")
    args.q1_cad_root = sealed.get("q1_cad_root")
    roots = stage_roots(root)
    errors = False
    for stage in recovery.STAGES:
        if (root / "STOP").is_file():
            print("RECOVERY STOP file observed before the next stage.", flush=True)
            return 2
        sroot = roots[stage["name"]]
        before = stage_state(sroot).get("jobs", {})
        if before and all(before[j]["status"] in stage_cli.SUCCESS for j in stage["ids"]):
            print(f"RECOVERY {stage['name']} already completed", flush=True)
            continue
        extra = ["--confirm-production"] + (["--resume"] if args.resume else [])
        print(f"RECOVERY START {stage['name']} {utc_now()}", flush=True)
        code = call_stage(stage_argv(stage, "run", args, sroot, *extra))
        jobs = stage_state(sroot).get("jobs", {})
        statuses = {j: {k: jobs.get(j, {}).get(k) for k in ("status", "failure_class", "reason")}
                    for j in stage["ids"]}
        record(root, stage["name"], exit_code=code, jobs=statuses)
        print(f"RECOVERY END {stage['name']} exit={code} {json.dumps(statuses)}", flush=True)
        if any(s["status"] not in stage_cli.SUCCESS for s in statuses.values()):
            errors = True
        if code == 1 or any(s["status"] in STOP_STAGES or s["status"] is None
                            or s["failure_class"] in STOP_CLASSES for s in statuses.values()):
            print(f"RECOVERY STOPPED after {stage['name']}: review before --resume.", flush=True)
            return 2
    return 2 if errors else 0


def combine(root, source, fidelity, args):
    """One summary over 71 original and 16 recovered top-level records."""
    sealed = read_object(contained(root, root / "recovery_plan.json"))
    production, queue, state, key = recovery.production(source, stage_cli.queue_fingerprint)
    immutable = recovery.production_snapshot(production, state) == sealed.get("production_snapshot")
    if key != sealed.get("production_fingerprint") or not immutable:
        raise Blocked("The production campaign changed after the recovery plan was sealed.")
    roots = stage_roots(root)
    owner = {jid: stage for stage in recovery.STAGES for jid in stage["ids"]}
    merged, results, bases, provenance = {}, {}, {}, {}
    for job in queue["jobs"]:
        jid = job["id"]
        stage = owner.get(jid)
        base = roots[stage["name"]] if stage else production
        entry = stage_state(base).get("jobs", {}).get(jid, {"status": "pending"}) if stage else state["jobs"][jid]
        path = contained(base, base / entry["result"]) if entry.get("result") else None
        if path is not None:
            results[jid] = read_object(path)
            if stage or args.verify_production_artifacts:
                stage_cli.verify_receipt(base, results[jid])
            bases[jid] = base
        merged[jid] = {**entry, "id": jid, "result": None if path is None else str(path)}
        provenance[jid] = dict(origin=f"recovery:{stage['name']}" if stage else "production", root=str(base),
                               status=entry.get("status"), failure_class=entry.get("failure_class"),
                               receipt=None if path is None else str(path),
                               receipt_sha256=None if path is None else sha256_file(path))
        if stage and stage["name"] == "Q6" and jid in results:
            provenance[jid]["search_integrity"] = results[jid].get("bo", {}).get("search_integrity")
    stage_cli.summarize(root, {**queue, "fingerprint": key}, {"jobs": merged}, results=results, roots=bases)
    atomic_json(contained(root, root / "recovery_provenance.json"), dict(
        created_at=utc_now(), git_head=read_git_head(REPO), production_fingerprint=key,
        production_immutable=immutable, jobs=provenance,
        superseded_production_q6=sealed.get("superseded_production_q6"),
        counts=dict(total=len(provenance), recovered=sum(j in owner for j in provenance),
                    completed=sum(p["status"] in stage_cli.SUCCESS for p in provenance.values()))))
    print("RECOVERY_COMBINED", json.dumps({j: p["status"] for j, p in provenance.items() if j in owner}))
    return 0


QUEUE = "validation.queue.json"
ORCHESTRATION_UNSTARTED = {"orchestrator.lock"}


def audit_prepared(root):
    """Read-only. Is every existing stage root a queue that was prepared and never run?

    ``prepare`` writes only ``validation.queue.json``. A run adds the state, the
    locks and ``jobs``/``bo``/``models``/``m``. A root holding anything else, or a
    plan or progress in the orchestration root, is not retirable.
    """
    head = read_git_head(REPO)
    stages, problems = {}, []
    for stage in recovery.STAGES:
        sroot = stage_roots(root)[stage["name"]]
        row = dict(root=str(sroot))
        stages[stage["name"]] = row
        if not sroot.exists() and not sroot.is_symlink():
            row["verdict"] = "absent"
            continue
        found = []
        if sroot.is_symlink() or not sroot.is_dir() or sroot.resolve() != sroot:
            found.append("not a plain directory")
        else:
            entries = sorted(p.name for p in sroot.iterdir())
            row["entries"] = entries
            if entries != [QUEUE] or not (sroot / QUEUE).is_file() or (sroot / QUEUE).is_symlink():
                found.append(f"holds more than the prepared queue: {entries}")
            else:
                queue = read_object(sroot / QUEUE)
                given = queue.pop("fingerprint", None)
                row.update(queue_git_head=queue.get("git_head"), queue_sha256=sha256_file(sroot / QUEUE),
                           queue_created_at=queue.get("created_at"),
                           jobs=[j.get("id") for j in queue.get("jobs", [])])
                if not given or stage_cli.queue_fingerprint(queue) != given:
                    found.append("queue fingerprint does not verify")
                if queue.get("campaign_id") != stage["campaign"] or row["jobs"] != list(stage["ids"]):
                    found.append("queue campaign or jobs differ from this stage")
        if found:
            row.update(verdict="not_retirable", problems=found)
            problems += [f"{stage['name']}: {p}" for p in found]
        else:
            row["verdict"] = "current" if row["queue_git_head"] == head else "unstarted_other_revision"
    orchestration = dict(root=str(root), entries=sorted(p.name for p in root.iterdir()) if root.is_dir() else [])
    extra = sorted(set(orchestration["entries"]) - ORCHESTRATION_UNSTARTED)
    if extra:
        problems.append(f"orchestration root holds {extra}: a sealed plan or a run exists")
    stale = [name for name, row in stages.items() if row["verdict"] == "unstarted_other_revision"]
    return dict(git_head=head, stages=stages, orchestration=orchestration, problems=problems,
                stale=stale, retirable=bool(stale) and not problems)


def retire_prepared(root, source, args):
    """Move unstarted stage roots from another revision aside. Nothing is deleted or edited."""
    if not args.confirm_retire:
        raise Blocked("retire-prepared requires --confirm-retire after reviewing audit-prepared.")
    job_queue.require_no_live_fluent("recovery retire-prepared")
    report = audit_prepared(root)
    print("RECOVERY_AUDIT", json.dumps(report, ensure_ascii=False))
    if not report["retirable"]:
        raise Blocked(f"Nothing safely retirable: stale={report['stale']} problems={report['problems']}")
    destination = source / f"vr_retired_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    destination.mkdir()
    receipt = contained(destination, destination / "retirement.json")
    moves = {name: dict(source=report["stages"][name]["root"],
                        destination=str(destination / Path(report["stages"][name]["root"]).name),
                        queue_sha256=report["stages"][name]["queue_sha256"]) for name in report["stale"]}
    atomic_json(receipt, dict(created_at=utc_now(), git_head=report["git_head"], audit=report, moves=moves,
                              phase="moving"))
    for name, move in moves.items():
        os.rename(move["source"], move["destination"])
        if sha256_file(Path(move["destination"]) / QUEUE) != move["queue_sha256"]:
            raise Blocked(f"Retired queue changed while moving: {move['destination']}")
        move["moved_at"] = utc_now()
        atomic_json(receipt, dict(read_object(receipt), moves=moves))
    atomic_json(receipt, dict(read_object(receipt), phase="moved"))
    print("RECOVERY_RETIRED", json.dumps(dict(receipt=str(receipt), moves=moves)))
    return 0


def smoke_q6(source, fidelity_name, args):
    """One fresh evaluation of Job 29's first initial design through guarded_run and the real drivers."""
    from mfbo import validation_worker

    root = workspace(source / Q6_SMOKE_CAMPAIGN, campaign=Q6_SMOKE_CAMPAIGN)
    if root.exists() and any(root.iterdir()):
        raise Blocked(f"The Q6 smoke root must be unused; move the previous smoke aside first: {root}")
    job = next(j for j in recovery.q6_plan(read_object(stage_cli.FIDELITY)) if j["id"] == "29")
    validation_worker.verify_bo_reference()
    job_queue.require_no_live_fluent("Q6 smoke")
    root.mkdir(parents=True)
    with stage_cli.runner_lock(root, "q6-smoke"):
        attempt = root / "jobs" / job["id"] / "a01"
        attempt.mkdir(parents=True)
        worker = validation_worker.Worker(root, source, job, attempt, args.reserve_gib)
        work = root / "bo" / job["id"]
        config = validation_worker.bo_config(work, job, config_path=work / "experiment.json")
        design = config.initial_hf[0]
        outcome = worker.evaluator(config, work)(design, fidelity_name)
        token = validation_worker.evaluation_token(design, fidelity_name)
        receipt = read_object(work / "e" / token / "result.json")
    report = dict(design=[design.d_p_mm, design.d_h_mm], fidelity=fidelity_name, status=outcome.status,
                  failure_reason=outcome.failure_reason, measured_wall_s=outcome.measured_wall_s(),
                  leaf=receipt.get("leaf"), stages=receipt.get("stage_execution"),
                  common_v3_gate=receipt.get("common_v3_diagnostic", {}).get("convergence_quality"))
    print("Q6_SMOKE", json.dumps(report))
    return 0 if outcome.status == "valid" else 2


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("command", choices=("plan", "preflight", "prepare", "run", "status", "combine", "smoke-q6",
                                         "audit-prepared", "retire-prepared"))
    cli.add_argument("--smoke-fidelity", choices=("LF", "HF"), default="LF")
    cli.add_argument("--root", help=f"Orchestration root (default {DEFAULT_ROOT}). Stage roots are siblings.")
    cli.add_argument("--sources", default=stage_cli.DEFAULT_SOURCE)
    cli.add_argument("--detailed", action="store_true")
    cli.add_argument("--q1-cad-root")
    cli.add_argument("--preferred-free-gib", type=float, default=250,
                     help="Free space required by the orchestrator preflight before the first stage.")
    cli.add_argument("--stage-start-free-gib", type=float, default=100,
                     help="Free space each stage needs when its queue first starts (passed as --preferred-free-gib).")
    cli.add_argument("--reserve-gib", type=float, default=80, help="Runtime reserve kept before every phase.")
    cli.add_argument("--resume", action="store_true")
    cli.add_argument("--confirm-production", action="store_true")
    cli.add_argument("--confirm-retire", action="store_true",
                     help="retire-prepared: move unstarted stage roots of another revision aside.")
    cli.add_argument("--verify-production-artifacts", action="store_true",
                     help="combine: also re-hash production report artifacts and final pairs.")
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    fidelity = read_object(stage_cli.FIDELITY)
    if args.command == "plan":
        root = Path(args.root or DEFAULT_ROOT)
        count = display(fidelity, root, detailed=args.detailed)
        if count != len(recovery.ROSTER):
            raise ValueError(f"Expected {len(recovery.ROSTER)} recovery jobs, planned {count}.")
        return 0
    root, source = host_only(args)
    if not 0 <= args.reserve_gib < args.stage_start_free_gib:
        raise ValueError("Use 0 <= --reserve-gib < --stage-start-free-gib.")
    if args.command == "smoke-q6":
        return smoke_q6(source, args.smoke_fidelity, args)
    if args.command == "status":
        for stage in recovery.STAGES:
            sroot = stage_roots(root)[stage["name"]]
            jobs = stage_state(sroot).get("jobs", {})
            # A prepared queue without state has not started: pending, as the stage CLI reports it.
            default = "pending" if (sroot / QUEUE).is_file() else "not_prepared"
            for jid in stage["ids"]:
                entry = jobs.get(jid, {})
                print(stage["name"], jid, entry.get("status", default), entry.get("attempt", ""),
                      entry.get("failure_class") or "", entry.get("reason") or "")
        return 0
    if args.command == "preflight":
        _, _, failures = preflight(root, source, fidelity, args)
        codes = {stage["name"]: call_stage(stage_argv(stage, "preflight", args, stage_roots(root)[stage["name"]]))
                 for stage in recovery.STAGES if not stage_state(stage_roots(root)[stage["name"]])}
        print("STAGE_PREFLIGHT", json.dumps(codes))
        failures += [f"stage {name} preflight exited {code}" for name, code in codes.items() if code]
        if failures:
            raise Blocked("; ".join(failures))
        return 0
    with orchestrator_lock(root):
        if args.command == "prepare":
            plan_file = contained(root, root / "recovery_plan.json")
            if plan_file.exists():
                raise Blocked(f"Refusing to overwrite the sealed recovery plan: {plan_file}")
            found, disk, failures = preflight(root, source, fidelity, args)
            if failures:
                raise Blocked("; ".join(failures))
            for stage in recovery.STAGES:
                sroot = stage_roots(root)[stage["name"]]
                existing = read_object(sroot / "validation.queue.json") if sroot.is_dir() else {}
                if existing:
                    if (existing.get("campaign_id") != stage["campaign"]
                            or existing.get("git_head") != read_git_head(REPO)):
                        raise Blocked(f"Stage {stage['name']} has a queue from another revision: {sroot}. "
                                      "Review audit-prepared; retire-prepared moves unstarted queues aside.")
                    print(f"RECOVERY {stage['name']} already prepared at {sroot}")
                    continue
                if call_stage(stage_argv(stage, "prepare", args, sroot, "--detailed")):
                    raise Blocked(f"Stage {stage['name']} preparation failed; the earlier stages stay prepared.")
            header = dict(
                schema_version=1, campaign_id=RECOVERY_CAMPAIGN, production_campaign=CAMPAIGN,
                created_at=utc_now(), git_head=read_git_head(REPO), source_root=str(source),
                order=[s["name"] for s in recovery.STAGES], roster=list(recovery.ROSTER),
                stage_roots={k: str(v) for k, v in stage_roots(root).items()},
                reserve_gib=args.reserve_gib, preferred_free_gib=args.preferred_free_gib,
                q1_cad_root=args.q1_cad_root, disk=disk)
            sealed = seal(header, found)
            atomic_json(plan_file, sealed)
            if read_object(plan_file) != json.loads(json.dumps(sealed)):
                raise Blocked(f"Sealed recovery plan did not read back unchanged: {plan_file}")
            load_sealed(root, source)
            print(f"RECOVERY_PREPARED {plan_file}")
            return 0
        if args.command == "audit-prepared":
            report = audit_prepared(root)
            print("RECOVERY_AUDIT", json.dumps(report, ensure_ascii=False))
            return 0 if report["retirable"] else 2
        if args.command == "retire-prepared":
            return retire_prepared(root, source, args)
        if args.command == "run":
            if not args.confirm_production:
                raise Blocked("Recovery launch requires --confirm-production.")
            return run(root, source, fidelity, args)
        q5 = next(s for s in recovery.STAGES if s["name"] == "Q5")
        q5_jobs = stage_state(stage_roots(root)["Q5"]).get("jobs", {})
        if q5_jobs and all(q5_jobs[j]["status"] == "completed" for j in q5["ids"]):
            if call_stage(stage_argv(q5, "combine-q5", args, stage_roots(root)["Q5"])):
                raise Blocked("combine-q5 failed.")
        return combine(root, source, fidelity, args)


def entry(argv=None):
    """Console exit code. Anything else, such as a TypeError, keeps its traceback."""
    try:
        return main(argv)
    except (Blocked, Unavailable, OSError, ValueError, job_queue.QueueError) as exc:
        print(f"RECOVERY: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(entry())
