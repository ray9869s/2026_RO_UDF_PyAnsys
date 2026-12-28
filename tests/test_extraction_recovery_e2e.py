"""The f0f17cf extraction failure, then the extraction-only campaign ``vrx``, end to end.

1. The recovery orchestrator runs every stage on a synthetic workspace with the
   report worker's f0f17cf guard: Q1, Q3, Q5 and R01 solve (or stage) and then fail
   their membrane extraction exactly as on the Windows host; Q6 completes natively.
2. ``validation_20261216.py --extract-recovery`` plans, preflights and prepares
   from those stage roots, runs (interrupted once, refused without --resume,
   resumed), and ``combine-final`` joins production, recovery and extraction.
3. The seed-3 searches (Jobs 30, 31) failed in ``vr6`` during the 2026-12-26
   license outage. ``--seed3-recovery`` reruns them fresh in ``vr7``; the seed-2
   searches of ``vr6`` are verified and kept, and ``combine-final`` takes 30/31
   from ``vr7`` only.

Real code: both CLIs' ``main``, every stage's preflight/prepare/run, ``run_queue``,
``Worker.extract``/``historical``/``solve_factorial``/``extraction_only``/
``clone_solution``, the source evidence (``ro.extraction_recovery``), the membrane
guard ``membrane_leaf`` the report worker calls, receipts, ``summarize`` and both
combines. The report worker child itself is replaced at ``_common.launch_extract``
by a stand-in that applies the f0f17cf or the current guard to the same arguments
and writes synthetic reports. Q1/Q3 mesh+solve write a synthetic final leaf and
then run the real extraction phase. Windows host calls are replaced as in
``test_validation_recovery_e2e``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from ro import extraction_recovery as er, mfbo_3d as bo, validation_recovery as recovery
from ro.solver_common import sha256_file
from ro.validation_campaign import (
    CAMPAIGN, EXTRACT_RECOVERY_CAMPAIGN, Q6_RECOVERY_CAMPAIGN, RECOVERY_CAMPAIGN, SEED3_RECOVERY_CAMPAIGN, UDF,
    Blocked, atomic_json, membrane_leaf, read_object,
)
from helpers import check_path_room, require_path_room
from test_validation_recovery_e2e import (  # noqa: F401  (fixture)
    JOBS, Host, build_source, files, scripts, touch, write_reports,
)

REPO = Path(__file__).resolve().parents[1]
# Longest path below the test directory: the Q5 recovery leaf's extract attempt log
# s/validation_20261216_q5_recovery/jobs/26B/a01/d/runs/.../<geo>__<mesh>__<run>__extract_attempt1.log
EXTRACT_TREE = 224


class Extractor:
    """The report worker child: the guard of one revision, then synthetic reports."""

    def __init__(self, mode):
        self.mode = mode
        self.calls = []
        self.fail_other = set()
        self.interrupt = set()

    def __call__(self, data_root, run_directory, case, *, geo_id, mesh_id, run_id, extra_argv=None, **kwargs):
        from batch_report_extract import extract_attempt_log_path

        leaf = Path(run_directory)
        self.calls.append(leaf)
        log = extract_attempt_log_path(leaf, geo_id, mesh_id, run_id, len(er.extract_logs(leaf, geo_id, mesh_id,
                                                                                          run_id)) + 1)
        jid = leaf.parts[-8]
        try:
            if jid in self.fail_other:
                raise RuntimeError("Fluent license checkout failed")
            if os.environ.get("RO_VALIDATION_MEMBRANE") == "1":
                if self.mode == "f0f17cf":
                    if next((p for p in leaf.absolute().parents if p.name == CAMPAIGN), None) is None:
                        raise ValueError(er.GUARD_MESSAGE)
                else:
                    membrane_leaf(leaf, requested=str(leaf), data_root=str(data_root),
                                  outputs=(leaf / "post", leaf / "post/reports"))
        except (ValueError, RuntimeError) as exc:
            log.write_text(f"Traceback (most recent call last):\n{type(exc).__name__}: {exc}\n", encoding="utf-8")
            return subprocess.CompletedProcess([], 1)
        if jid in self.interrupt:
            self.interrupt.discard(jid)
            raise KeyboardInterrupt()
        write_reports(leaf)
        atomic_json(leaf / "manifest.json", dict(read_object(leaf / "manifest.json"), extraction_wall_time_s=33.0))
        log.write_text("extract ok\n", encoding="utf-8")
        return subprocess.CompletedProcess([], 0)


LICENSE_OUTAGE = b"Connected License Server List: <Shared_Web_License_Server>\nUnexpected license problem; exiting.\n"


def simulate_seed3_outage(source):
    """vr6 as the 2026-12-26 outage left it: 30/31 failed, every evaluation with a license error."""
    vr6 = source / Q6_RECOVERY_CAMPAIGN
    state = read_object(vr6 / "validation.state.json")
    for jid in ("30", "31"):
        state["jobs"][jid].update(status="failed", failure_class="no_cfd_observation", result=None,
                                  reason="SearchIncomplete: no_cfd_observation")
        for attempt in (vr6 / "bo" / jid / "e").glob("*/a*"):
            for path in attempt.rglob("*_final.*.h5"):
                path.unlink()
            touch(attempt / "driver_logs/mesh__outage.log", LICENSE_OUTAGE)
    atomic_json(vr6 / "validation.state.json", state)


class _Time:
    """``time`` for the native BO with an instant backoff wait."""

    def __init__(self, waits):
        import time
        self._time, self.waits = time, waits

    def sleep(self, seconds):
        self.waits.append(seconds)

    def __getattr__(self, name):
        return getattr(self._time, name)


def seed3_args(source):
    return ["--seed3-recovery", "--root", str(source / SEED3_RECOVERY_CAMPAIGN), "--sources", str(source),
            "--reserve-gib", "0", "--preferred-free-gib", "1"]


def run_seed3(cli, source, capsys, *, expected_incident):
    """Preflight, prepare and run the fresh seed-3 searches; returns the sealed inputs."""
    vr7, args = source / SEED3_RECOVERY_CAMPAIGN, seed3_args(source)
    capsys.readouterr()
    assert cli.main(["plan", "--seed3-recovery"]) == 0
    assert [line.split()[0] for line in capsys.readouterr().out.splitlines()[1:]] == ["30", "31"]
    assert cli.main(["preflight", *args]) == 0 and not vr7.exists()
    assert cli.main(["prepare", *args]) == 0
    inputs = read_object(vr7 / "validation.queue.json")["recovery_inputs"]
    assert {j: (d["evaluation_directories"], d["license_affected"], d["final_pairs"], d["status"])
            for j, d in inputs["seed3_incident"].items()} == expected_incident
    assert all(d["excluded_from_scientific_comparison"] for d in inputs["seed3_incident"].values())
    assert set(inputs["seed2"]["jobs"]) == {"28", "29"} and inputs["path_budget"]["passed"]
    assert inputs["target_lmh"] == "24.3895015837008"
    assert inputs["initial_designs"]["30"]["seed"] == inputs["initial_designs"]["31"]["seed"] == 3
    return inputs


def install(scripts, monkeypatch, tmp_path, extractor):
    """The e2e host with the real extraction phase and the f0f17cf-era solve state."""
    w = scripts.worker
    real_extract = w.Worker.extract
    host = Host(scripts, monkeypatch, tmp_path)
    host.interrupts.update(Q5=0, Q6=0)
    monkeypatch.setattr(w.Worker, "extract", real_extract)
    monkeypatch.setattr(w._common, "launch_extract", extractor)
    head = scripts.cli.read_git_head(REPO)
    udf = er.expected_case_udf(0.2)
    original_launch = w.Worker.launch

    def launch(self, script, args, **kwargs):
        original_launch(self, script, args, **kwargs)
        if script.endswith("solve_mfbo_case.py"):
            leaf = self.data / "runs/pillar" / self.job["geo"] / self.job["mesh"] / self.job["run"]
            atomic_json(leaf / "manifest.json", dict(read_object(leaf / "manifest.json"), stop_reason="hf_monitor_stable",
                        u_target_ms=0.2, p_gauge_pa=6e6, git_head=head))
            (leaf / UDF).write_bytes(udf)

    def solve_v3(self):
        """Mesh and solve are synthetic; the extraction phase that follows is the real one."""
        j = self.job
        host.calls.append((j["id"], "solve_v3"))
        family, geo, mesh, run = (j[k] for k in ("family", "geo", "mesh", "run"))
        digest = sha256_file(REPO / "udfs" / UDF)[:63] + "e"
        info = {"mesh_sha256": digest, "geo_id": geo, "mesh_id": mesh}
        if j.get("dimensions"):
            model = self.safe(self.root / "models/v3")
            g = self.ensure_cad(model, j)          # real sealed CAD staging
            atomic_json(model / "meshes" / family / geo / mesh / "manifest.json", info)
            local_g = self.data / "geometries" / family / geo
            self.copy(g / f"{geo}_meta.json", local_g / f"{geo}_meta.json")
        atomic_json(self.data / "meshes" / family / geo / mesh / "manifest.json", info)
        atomic_json(self.attempt / "resolved_settings.json", {"mesh_manifest": info})
        leaf = self.data / "runs" / family / geo / mesh / run

        def solve():
            leaf.mkdir(parents=True)
            pair = {}
            for ext, field in (("cas", "final_case_sha256"), ("dat", "final_data_sha256")):
                pair[field] = sha256_file(touch(leaf / f"{geo}_{run}_final.{ext}.h5", (j["id"] + ext).encode()))
            manifest = dict(geo_id=geo, run_id=run, mesh_id=mesh, family=family, mesh_sha256=digest,
                            iterations_run=1400, convergence_quality="PASS", stop_reason="residual_converged",
                            udf_version=UDF, solver_wall_time_s=5400.0, continuity_final=1e-5,
                            u_target_ms=0.2, p_gauge_pa=6e6, git_head=head, analytic_cwall=1, **pair)
            (leaf / UDF).write_bytes(udf)
            if j.get("init_source"):
                hashes = j.get("init_source_hashes") or ["1" * 64, "2" * 64]
                manifest["init_from"] = dict(run_id=Path(j["init_source"]).name, final_case_sha256=hashes[0],
                                             final_data_sha256=hashes[1])
                atomic_json(self.attempt / "initialization.json", dict(
                    source_id=j["init_source"], source_sha256=hashes, target_run=str(leaf), target_velocity="0.200",
                    udf_compatibility=dict(target_case_sha256=sha256_file(leaf / UDF))))
            atomic_json(leaf / "manifest.json", manifest)

        self.phase("solve", solve)
        if j.get("init_source"):
            self.verify_initialized_target(leaf, digest)
        self.phase("extract", lambda: self.extract(leaf), extra_gib=3)
        raise AssertionError("the f0f17cf guard refuses every recovery leaf")

    monkeypatch.setattr(w.Worker, "launch", launch)
    monkeypatch.setattr(w.Worker, "solve_v3", solve_v3)
    return host


def short_tmp(tmp_path_factory):
    """A fresh directory directly below the basetemp (``e0``, ``e1``, ...).

    ``tmp_path`` is named after the test (31 characters for these two), which with
    EXTRACT_TREE leaves no room under the Windows 260-character limit even for a
    short ``C:/pt/MMDDHHMMSS`` basetemp. The tree below it is unchanged.
    """
    return tmp_path_factory.mktemp("e")


def test_extraction_only_recovery_end_to_end(tmp_path_factory, scripts, monkeypatch, capsys):
    tmp_path = short_tmp(tmp_path_factory)
    require_path_room(tmp_path, EXTRACT_TREE)
    source = tmp_path / "s"
    production = build_source(source, monkeypatch)
    extractor = Extractor("f0f17cf")
    extractor.fail_other.add("8")
    host = install(scripts, monkeypatch, tmp_path, extractor)
    o, cli = scripts.orchestrator, scripts.cli
    root = source / RECOVERY_CAMPAIGN
    common = ["--root", str(root), "--sources", str(source), "--reserve-gib", "0",
              "--stage-start-free-gib", "1", "--preferred-free-gib", "0"]
    monkeypatch.chdir(tmp_path)

    # 1. The recovery as it ran at f0f17cf: every membrane extraction is refused.
    assert o.main(["preflight", *common]) == 0
    assert o.main(["prepare", *common]) == 0
    assert o.main(["run", *common, "--confirm-production"]) == 2
    roots = o.stage_roots(root)
    for name, ids in er.TARGETS:
        jobs = read_object(roots[name] / "validation.state.json")["jobs"]
        assert {j: (jobs[j]["status"], jobs[j]["reason"]) for j in ids} == {
            j: ("failed", "RuntimeError: extract exited 1") for j in ids}
    assert all(e["status"] == "completed" for e in read_object(roots["Q6"] / "validation.state.json")["jobs"].values())
    simulate_seed3_outage(source)
    for leaf in extractor.calls:
        log = er.extract_logs(leaf, *leaf.parts[-3:])[-1].read_text(encoding="utf-8")
        assert (er.GUARD_MESSAGE in log) == (leaf.parts[-8] != "8")
        # The current guard accepts each of these leaves while its job runs.
        assert leaf.parents[4].name == "d" and leaf.parents[8].name in {r.name for r in roots.values()}

    # A final pair that no longer matches its manifest is not extracted.
    tampered = next((roots["Q1"] / "jobs/7/a01/d/runs").rglob("*_final.dat.h5"))
    tampered.write_bytes(b"changed")

    # 2. The extraction-only campaign.
    vrx = source / EXTRACT_RECOVERY_CAMPAIGN
    args = ["--extract-recovery", "--root", str(vrx), "--sources", str(source), "--reserve-gib", "0",
            "--preferred-free-gib", "1"]
    before = {r: files(r) for r in (production, source / "campaign_v3", *roots.values(), root)}
    calls, children = len(host.calls), len(host.children.calls)
    capsys.readouterr()
    assert cli.main(["plan", "--extract-recovery"]) == 0
    assert [line.split()[0] for line in capsys.readouterr().out.splitlines()[1:]] == list(er.IDS)
    assert cli.main(["preflight", *args]) == 0 and not vrx.exists()
    capsys.readouterr()
    assert cli.main(["prepare", *args]) == 0
    queue = read_object(vrx / "validation.queue.json")
    decisions = queue["recovery_inputs"]["jobs"]
    assert {j: d["decision"] for j, d in decisions.items()} == {
        **{j: "extract" for j in er.IDS}, "7": "ineligible", "8": "ineligible"}
    assert "SHA-256 mismatch" in decisions["7"]["reason"] and "another reason" in decisions["8"]["reason"]
    assert [j["id"] for j in queue["jobs"]] == list(er.IDS)
    assert {j["id"] for j in queue["jobs"] if j.get("unavailable")} == {"7", "8"}
    assert decisions["17A"]["initialization"]["source_id"] == JOBS["17A"]["init_source"]
    assert decisions["25"]["mesh_sha256"] == decisions["26B"]["mesh_sha256"]
    assert decisions["R01"]["source_id"].startswith("campaign_v3/")
    assert queue["recovery_inputs"]["path_budget"]["passed"]
    with pytest.raises(Blocked, match="Refusing to overwrite"):
        cli.main(["prepare", *args])
    with pytest.raises(Blocked, match="--confirm-production"):
        cli.main(["run", *args])

    # The current guard, through the same child boundary. Job 3 is interrupted once.
    extractor.mode = "current"
    extractor.fail_other.clear()
    extractor.interrupt.add("3")
    first = len(extractor.calls)
    assert cli.main(["run", *args, "--confirm-production"]) == 2
    state = read_object(vrx / "validation.state.json")["jobs"]
    assert (state["2"]["status"], state["3"]["status"]) == ("completed", "interrupted")
    with pytest.raises(Blocked, match="--resume"):
        cli.main(["run", *args, "--confirm-production"])
    # Same size and timestamp, other bytes: the run-time comparison passes, the copy's SHA-256 does not.
    six = next((roots["Q1"] / "jobs/6/a01/d/runs").rglob("*_final.cas.h5"))
    original, stamp = six.read_bytes(), six.stat()
    six.write_bytes(bytes(b ^ 1 for b in original))
    os.utime(six, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert cli.main(["run", *args, "--confirm-production", "--resume"]) == 0
    six.write_bytes(original)
    os.utime(six, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    state = read_object(vrx / "validation.state.json")["jobs"]
    assert {j: e["status"] for j, e in state.items()} == {
        **{j: "completed" for j in er.IDS}, "6": "unavailable", "7": "unavailable", "8": "unavailable"}
    assert "SHA-256 mismatch" in state["6"]["reason"]
    assert cli.main(["run", *args, "--confirm-production"]) == 0    # nothing is extracted twice
    extracted = extractor.calls[first:]
    assert len(extracted) == 10 and all(p.is_relative_to(vrx) for p in extracted)   # 3 twice: interrupted once

    # No CAD, mesh or solve; the working copies are gone, the receipts keep the provenance.
    assert host.calls[calls:] == [] and len(host.children.calls) == children
    for jid in ("2", "3", "4", "5", "17A", "17B", "25", "26B", "R01"):
        r = read_object(vrx / state[jid]["result"])
        assert not list(Path(r["leaf"]).glob("*_final.*.h5")) and r["copied_final_cleanup"]
        assert r["response"]["installed_lmh"] == 24.0
        if jid != "R01":
            x = r["extraction_recovery"]
            assert x["extraction_campaign"] == EXTRACT_RECOVERY_CAMPAIGN and x["failure_cause"] == "isolation_guard"
            assert list(r["pair_sha256"]) == x["final_sha256"] and x["source_attempt"] == "a01"
            assert r["recovery_extraction_s"] == 33.0 and r["historical_solver_s"] in (5400.0, 60)
    q5 = read_object(vrx / state["25"]["result"])
    assert (q5["solver_s"], q5["extraction_s"], q5["diagnostic_extraction_s"]) == (60, 12, 33.0)
    assert q5["native_acceptance"]["raw"]["convergence_quality"] == "PASS" and q5["factors"] == JOBS["25"]["factors"]
    assert read_object(vrx / state["17B"]["result"])["initialization"]["source_id"] == JOBS["17B"]["init_source"]
    assert read_object(vrx / state["2"]["result"])["cad_provenance"]["decision"] == "reuse"

    # 3. Without the seed-3 searches there is no final combination.
    with pytest.raises(Blocked, match="seed-3 recovery has no sealed queue"):
        cli.main(["combine-final", *args])
    seed3 = run_seed3(cli, source, capsys, expected_incident={j: (len(list((roots["Q6"] / "bo" / j / "e").glob(
        "*/a*"))),) * 2 + (0, "failed") for j in ("30", "31")})
    assert cli.main(["run", *seed3_args(source), "--confirm-production"]) == 0

    # 4. One combination over 87 records, each job once.
    capsys.readouterr()
    assert cli.main(["combine-final", *args]) == 0
    final = read_object(vrx / "final_provenance.json")
    jobs = final["jobs"]
    assert list(jobs) == [j["id"] for j in read_object(production / "validation.queue.json")["jobs"]]
    assert len(jobs) == len(JOBS) == 87
    assert final["counts"]["by_origin"] == {"production": 71, "extraction_recovery": 12, "recovery:Q6": 2,
                                            "recovery:Q6-seed3": 2}
    assert jobs["30"]["superseded_attempt"]["campaign"] == Q6_RECOVERY_CAMPAIGN
    assert jobs["31"]["excluded_from_scientific_comparison"] == ["vr6/bo/31"]
    assert jobs["28"]["seed2_evidence"] == seed3["seed2"]["jobs"]["28"]
    assert final["counts"]["completed"] == 71 + 4 + 9 and final["counts"]["solver_completed"] == 71 + 4 + 10
    two, six, eight, r01 = jobs["2"], jobs["6"], jobs["8"], jobs["R01"]
    assert (two["solver_campaign"], two["extraction_campaign"]) == ("vrec_20261216_q1", EXTRACT_RECOVERY_CAMPAIGN)
    assert two["solver_revision"] == two["extractor_revision"] == cli.read_git_head(REPO)
    assert (two["solver_status"], two["extraction_status"], two["solver_attempt"]) == ("completed", "completed", "a01")
    assert two["source_final_sha256"] == decisions["2"]["final_sha256"]
    assert two["numerical_gate"]["native"] is not None and two["original_status"] == "failed"
    assert (six["solver_status"], six["extraction_status"]) == ("completed", "unavailable")
    assert (eight["solver_status"], eight["extraction_status"]) == ("failed", "unavailable")
    assert r01["solver_campaign"] == "campaign_v3" and r01["extraction_status"] == "completed"
    assert jobs["28"]["origin"] == "recovery:Q6" and jobs["28"]["search_integrity"]["completed"] is True
    assert jobs["1"]["origin"] == "production" and jobs["1"]["extraction_campaign"] == CAMPAIGN
    receipts = [p["receipt"] for p in jobs.values() if p["receipt"]]
    assert len(receipts) == len(set(receipts))
    assert final["q5_combined"] and (vrx / "q5_combined.json").is_file()
    assert (vrx / "validation_summary.csv").is_file() and "FINAL_COMBINED" in capsys.readouterr().out

    # Production, campaign_v3, every recovery stage and the orchestration root are unchanged.
    assert {r: files(r) for r in before} == before
    check_path_room(tmp_path, EXTRACT_TREE)


def test_extraction_only_jobs_cannot_generate_cad_mesh_or_solve(tmp_path, scripts, monkeypatch):
    w = scripts.worker
    monkeypatch.setattr(w, "disk_check", lambda *a, **k: 1e15)
    monkeypatch.setattr(scripts.job_queue, "require_no_live_fluent", lambda *a: None)
    root = tmp_path / EXTRACT_RECOVERY_CAMPAIGN
    attempt = root / "jobs/2/a01"
    attempt.mkdir(parents=True)
    for kind in ("extract_only", "historical_extract"):
        worker = w.Worker(root, tmp_path, {"id": "2", "kind": kind, "group": "Q1"}, attempt, 0)
        for name in ("cad", "stage_cad", "mesh", "copy_mesh", "solve", "native_solve_extract",
                     "copy_initialization", "diagnostic_extract"):
            with pytest.raises(Blocked, match="must not run phase"):
                worker.phase(name, lambda: None)
        for script in ("scripts/generate_pillar_cad.py", "scripts/mfbo/mesh_mfbo_case.py",
                       "scripts/mfbo/solve_mfbo_case.py"):
            with pytest.raises(Blocked, match="must not launch"):
                worker.launch(script, [])
        assert worker.phase("copy_source", lambda: 7) == 7


def test_a_completed_recovery_job_is_not_extracted_again(tmp_path):
    source = tmp_path / "s"
    root = source / "vrec_20261216_q1"
    receipt = root / "jobs/2/a01/result.json"
    atomic_json(receipt, {"response": {"installed_lmh": 24.0}})
    queue = dict(campaign_id="vrec_20261216_q1", fingerprint="k", git_head="h", jobs=[JOBS["2"]])
    state = dict(jobs={"2": dict(status="completed", attempt="a01", result="jobs/2/a01/result.json")})
    decided = er.decide(source, "Q1", "2", {"Q1": (root, queue, state)}, (None, None, None, None), verify=True)
    assert decided["decision"] == "completed" and decided["receipt_sha256"] == sha256_file(receipt)
    found = {"jobs": {jid: decided if jid == "2" else dict(stage=er.OWNER[jid], decision="ineligible", reason="x")
                      for jid in er.IDS}}
    jobs = er.queue_jobs(found, {"jobs": list(JOBS.values())})
    assert [j["id"] for j in jobs] == [jid for jid in er.IDS if jid != "2"]
    assert all(j["unavailable"] == "Saved final not extractable: x" for j in jobs)


F0F17CF = "f0f17cf93fea3367a8c8a1af5b5982aca2d30ddb"


def test_all_twelve_finals_written_by_f0f17cf_are_extracted_once(tmp_path_factory, scripts, monkeypatch, capsys):
    """The recovery tree is written by the f0f17cf code itself; vrx reads it with this revision.

    Job 2 runs alone first (``--only 2``), then the rest; Job 2 is not extracted again.
    """
    tmp_path = short_tmp(tmp_path_factory)
    require_path_room(tmp_path, EXTRACT_TREE)
    checkout, source = tmp_path / "f0", tmp_path / "s"
    subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", str(REPO), str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "checkout", "-q", "--detach", F0F17CF], check=True)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYFLUENT_PROJECT_ROOT")}
    done = subprocess.run([sys.executable, str(REPO / "tests/f0f17cf_recovery_driver.py"), str(checkout), str(source)],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=1200)
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-4000:]
    ran = json.loads(next(line for line in done.stdout.splitlines()
                          if line.startswith("F0F17CF_RECOVERY ")).split(" ", 1)[1])
    assert ran["head"] == F0F17CF and ran["codes"] == [0, 0, 2]
    for jid in er.IDS:
        assert ran["states"][jid] == dict(status="failed", reason="RuntimeError: extract exited 1",
                                          failure_class="controller_error")
    # Seed 2 completed; seed 3 ran only during the license outage and failed, as on Windows.
    assert all(ran["states"][jid]["status"] == "completed" for jid in ("28", "29"))
    assert {jid: ran["states"][jid]["failure_class"] for jid in ("30", "31")} == {
        "30": "no_cfd_observation", "31": "no_cfd_observation"}

    extractor = Extractor("current")
    host = install(scripts, monkeypatch, tmp_path, extractor)
    cli = scripts.cli
    roots = [source / s["campaign"] for s in recovery.STAGES]
    keep = [source / CAMPAIGN, source / "campaign_v3", source / RECOVERY_CAMPAIGN, *roots]
    before = {r: files(r) for r in keep}
    vrx = source / EXTRACT_RECOVERY_CAMPAIGN
    args = ["--extract-recovery", "--root", str(vrx), "--sources", str(source), "--reserve-gib", "0",
            "--preferred-free-gib", "1"]
    monkeypatch.chdir(tmp_path)
    assert cli.main(["prepare", *args]) == 0
    queue = read_object(vrx / "validation.queue.json")
    decisions = queue["recovery_inputs"]["jobs"]
    assert {j: (d["decision"], d.get("reason")) for j, d in decisions.items()} == {
        j: ("extract", None) for j in er.IDS}
    assert all(decisions[j]["failure_cause"] == "isolation_guard" for j in er.IDS if j != "R01")
    assert [j["id"] for j in queue["jobs"]] == list(er.IDS) and not any(j.get("unavailable") for j in queue["jobs"])
    assert decisions["17A"]["initialization"]["source_id"].endswith("u0p15_p6M")
    assert {decisions[j]["source_id"].split("/")[-1] for j in ("25", "26B")} == {"u0p2_p6M_hfm", "u0p2_p6M_lfd"}
    capsys.readouterr()

    # First real job alone; the others stay pending.
    with pytest.raises(ValueError, match="--only"):
        cli.main(["run", *args, "--confirm-production", "--only", "28"])
    assert cli.main(["run", *args, "--confirm-production", "--only", "2"]) == 0
    state = read_object(vrx / "validation.state.json")["jobs"]
    assert {j: e["status"] for j, e in state.items()} == {j: "completed" if j == "2" else "pending" for j in er.IDS}
    assert [p.parts[-8] for p in extractor.calls] == ["2"]
    two = read_object(vrx / state["2"]["result"])
    # Then the rest; Job 2 is verified, not extracted again.
    assert cli.main(["run", *args, "--confirm-production"]) == 0
    state = read_object(vrx / "validation.state.json")["jobs"]
    assert {j: e["status"] for j, e in state.items()} == {j: "completed" for j in er.IDS}
    assert sorted(p.parts[-8] for p in extractor.calls) == sorted(er.IDS)
    assert read_object(vrx / state["2"]["result"]) == two
    assert not [c for c in host.calls if c[1] in ("solve_v3", "mesh_mfbo_case", "solve_mfbo_case")]
    for jid in er.IDS:
        r = read_object(vrx / state[jid]["result"])
        assert r["copied_final_cleanup"] and not list(Path(r["leaf"]).glob("*_final.*.h5"))
    q5 = read_object(vrx / state["25"]["result"])
    assert (q5["solver_s"], q5["extraction_s"], q5["diagnostic_extraction_s"]) == (60.0, 12.0, 33.0)

    # Seed 3 in vr7: the outage is still there at first, so the search stops after the
    # bounded retries of its first candidate and Job 31 is not started; nothing is recorded.
    vr6 = source / Q6_RECOVERY_CAMPAIGN
    incident = {j: (n, n, 0, "failed") for j, n in (("30", 28), ("31", 32))}
    run_seed3(cli, source, capsys, expected_incident=incident)
    waits, launches = [], []
    monkeypatch.setattr(bo, "time", _Time(waits))
    healthy = host.children

    def outage(argv, **kwargs):
        launches.append(argv[argv.index("--data-root") + 1])
        kwargs["stdout"].write(LICENSE_OUTAGE)
        return 1, False

    monkeypatch.setattr(scripts.job_queue, "_run_with_timeout", outage)
    vr7 = source / SEED3_RECOVERY_CAMPAIGN
    assert cli.main(["run", *seed3_args(source), "--confirm-production"]) == 2
    jobs7 = read_object(vr7 / "validation.state.json")["jobs"]
    assert (jobs7["30"]["status"], jobs7["30"]["failure_class"], jobs7["31"]["status"]) == (
        "blocked", "infrastructure", "pending")
    assert len(launches) == 3 and len({Path(p).parent for p in launches}) == 1 and waits == [300.0, 600.0]
    work = vr7 / "bo/30"
    assert not read_object(work / "validation_history.json").get("history")
    assert not list(work.glob("e/*/result.json"))
    pending = read_object(work / "pending_candidate.json")
    assert pending["history_steps"] == 0 and len(read_object(work / "infrastructure_incidents.json")["incidents"]) == 3
    # The license service is back: the same candidate is evaluated first, then both searches finish.
    monkeypatch.setattr(scripts.job_queue, "_run_with_timeout", healthy)
    assert cli.main(["run", *seed3_args(source), "--confirm-production", "--resume"]) == 0
    jobs7 = read_object(vr7 / "validation.state.json")["jobs"]
    assert {j: e["status"] for j, e in jobs7.items()} == {"30": "completed", "31": "completed"}
    history = read_object(work / "validation_history.json")["history"]
    assert [history[0]["d_p_mm"], history[0]["d_h_mm"], history[0]["fidelity"]] == [
        pending["design"]["d_p_mm"], pending["design"]["d_h_mm"], pending["fidelity"]]
    assert not (work / "pending_candidate.json").exists()
    receipt = read_object(vr7 / jobs7["30"]["result"])
    assert receipt["bo"]["infrastructure"]["incidents"] == 3 and receipt["bo"]["infrastructure"]["charged_to_budget_s"] == 0
    assert all(r["status"] == "valid" for r in history)

    assert cli.main(["combine-final", *args]) == 0
    final = read_object(vrx / "final_provenance.json")
    assert final["counts"]["by_origin"] == {"production": 71, "extraction_recovery": 12, "recovery:Q6": 2,
                                            "recovery:Q6-seed3": 2}
    assert final["counts"]["completed"] == final["counts"]["solver_completed"] == 87
    assert len({p["receipt"] for p in final["jobs"].values()}) == 87
    for jid in ("30", "31"):
        assert final["jobs"][jid]["origin"] == "recovery:Q6-seed3"
        assert final["jobs"][jid]["superseded_attempt"]["license_affected"] == incident[jid][0]
        assert Path(final["jobs"][jid]["receipt"]).is_relative_to(vr7)
    for jid in ("28", "29"):
        assert Path(final["jobs"][jid]["receipt"]).is_relative_to(vr6)
        assert final["jobs"][jid]["seed2_evidence"]["license_scan"]["license_affected"] == 0
    for jid in er.IDS:
        p = final["jobs"][jid]
        assert (p["solver_status"], p["extraction_status"], p["extraction_campaign"]) == (
            "completed", "completed", EXTRACT_RECOVERY_CAMPAIGN)
        if jid != "R01":
            assert p["solver_revision"] == F0F17CF and p["solver_campaign"] != EXTRACT_RECOVERY_CAMPAIGN
    assert final["q5_combined"]
    assert {r: files(r) for r in keep} == before
    longest = max(len(str(p)) - len(str(tmp_path)) - 1 for p in source.rglob("*"))
    assert longest <= EXTRACT_TREE
    # Time estimate: the same geometry's own measurement wins over the group mean (R01 D0817_a30).
    r01 = source / decisions["R01"]["source_id"] / "manifest.json"
    atomic_json(r01, dict(read_object(r01), extraction_wall_time_s=9000.0))
    timing = er.time_estimate(source, queue["jobs"])["per_job"]
    assert timing["R01"] == dict(estimate_s=9000.0, basis="same geometry", same_geometry_s=[9000.0])
    assert timing["2"]["basis"] in ("same geometry", "group analog mean")
