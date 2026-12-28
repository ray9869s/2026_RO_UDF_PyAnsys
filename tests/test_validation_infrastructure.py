"""License outages and orphaned Fluent processes in the validation BO searches.

The 2026-12-26 Windows incident: during a network/license outage every Fluent
stage of the seed-3 searches exited with ``Unexpected license problem; exiting.``,
was recorded as a failed design observation, and the optimizer kept proposing
candidates (28 and 32 evaluations); 60 Cortex processes were left behind.

These tests run the real ``Worker.evaluator`` -> ``make_drivers`` ->
``guarded_run`` path with the stage children replaced at
``job_queue._run_with_timeout`` (as ``test_validation_q6_guard`` does), and the
real native optimizer.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ro import mfbo_3d as bo
from ro.host_lock import fluent_processes
from ro.infrastructure_failure import classify_stage_failure, license_signatures
from ro.process_ownership import AttemptProcesses, cleanup_problem
from ro.validation_campaign import (
    Q6_RECOVERY_CAMPAIGN, SEED3_RECOVERY_CAMPAIGN, Blocked, InfrastructureBlocked, atomic_json, read_object,
)
from test_validation_q6_guard import SyntheticChildren, arg, make_q6, scripts  # noqa: F401  (fixture)

LICENSE_SERVER = "Connected License Server List: <Shared_Web_License_Server>\n"
UNEXPECTED = "Unexpected license problem; exiting.\n"


class CleanWatch:
    """A process observer that saw nothing left behind."""

    def __init__(self, markers):
        self.markers = markers

    def start(self):
        return self

    def attach(self, proc):
        pass

    def finish(self):
        return {"owned_left": [], "killed": [], "survivors": [], "unproven": [], "listing_errors": [],
                "poll_errors": [], "verified": True}


@pytest.fixture
def q6(tmp_path, scripts, monkeypatch):
    monkeypatch.setattr(scripts["worker"], "process_watch", CleanWatch)
    return make_q6(tmp_path, scripts, monkeypatch, job_id="30")


def stage(argv):
    return Path(argv[1]).name


def write(kwargs, text):
    kwargs["stdout"].write(text.encode())


class Children(SyntheticChildren):
    """Healthy children unless a rule says otherwise. ``rules[script](argv, kwargs)`` may return a code."""

    def __init__(self, **rules):
        super().__init__()
        self.rules, self.launches = rules, []

    def __call__(self, argv, **kwargs):
        self.launches.append((stage(argv), arg(argv, "--data-root")))
        rule = self.rules.get(stage(argv))
        if rule is not None:
            code = rule(argv, kwargs)
            if code is not None:
                return code, False
        write(kwargs, LICENSE_SERVER)   # a normal transcript names the license server
        return super().__call__(argv, **kwargs)


def license_failure(argv, kwargs):
    write(kwargs, LICENSE_SERVER + UNEXPECTED)
    return 1


# ----------------------------------------------------------------------------- classification

def test_only_explicit_license_failures_are_signatures():
    normal = LICENSE_SERVER + "Checking license...\nLicense server: 1055@host\nlicense will expire in 30 days\n"
    assert license_signatures(normal) == []
    for line in ("Unexpected license problem; exiting.", "FlexNet Licensing error:-15,10",
                 "Unable to check out a license for feature cfd_base", "No licenses are available",
                 "Cannot connect to license server", "Lost connection to the license server",
                 "License server connection was lost"):
        assert license_signatures(line), line


def test_stage_classification(tmp_path):
    log = tmp_path / "mesh.log"
    log.write_text(LICENSE_SERVER + UNEXPECTED, encoding="utf-8")
    assert classify_stage_failure([log], returncode=0) is None          # a finished stage is not a failure
    found = classify_stage_failure([log], returncode=1)
    assert found["kind"] == "infrastructure" and found["signatures"][0]["signature"] == "license_unexpected_problem"
    assert found["evidence"][0]["sha256"] and found["evidence"][0]["file"] == str(log)
    mesh = tmp_path / "x.msh.h5"
    mesh.write_bytes(b"mesh")
    assert classify_stage_failure([log], returncode=1, artifacts=[mesh])["kind"] == "ambiguous"
    log.write_text(LICENSE_SERVER + "Error: volume meshing failed\n", encoding="utf-8")
    assert classify_stage_failure([log], returncode=1) is None


def test_cortex_counts_as_a_live_fluent_process():
    """The orphans were cx2510.exe, which the live-Fluent check did not list."""
    rows = [{"ProcessId": 7, "Name": "cx2510.exe"}, {"ProcessId": 8, "Name": "notepad.exe"}]
    assert fluent_processes(rows) == ["pid=7 cx2510.exe"]


# ----------------------------------------------------------------------------- the evaluator

def test_license_failure_at_first_mesh_launch_is_not_an_observation(q6, scripts, monkeypatch):
    worker, config, work, _ = q6
    children = Children(**{"mesh_mfbo_case.py": license_failure})
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", children)
    design = config.initial_hf[0]
    with pytest.raises(bo.InfrastructureUnavailable, match="license_unexpected_problem"):
        worker.evaluator(config, work)(design, "HF")
    parent = work / "e" / scripts["worker"].evaluation_token(design, "HF")
    assert not (parent / "result.json").exists()
    evidence = read_object(parent / "a01/infrastructure_failure.json")
    assert evidence["kind"] == "infrastructure" and evidence["stage"] == "mesh_mfbo_case.py"
    assert evidence["signatures"][0]["line"] == UNEXPECTED.strip() and evidence["evidence"][0]["sha256"]
    assert read_object(parent / "a01/evaluation_request.json")["phase"] == "infrastructure_retry"
    ledger = read_object(work / "infrastructure_incidents.json")["incidents"]
    assert len(ledger) == 1 and ledger[0]["excluded_from_budget"] and ledger[0]["consumed_s"] >= 0
    assert [s for s, _ in children.launches] == ["mesh_mfbo_case.py"]        # no solve after it


def test_a_transcript_that_names_the_license_server_is_a_normal_result(q6, scripts, monkeypatch):
    worker, config, work, _ = q6
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", Children())
    outcome = worker.evaluator(config, work)(config.initial_hf[0], "HF")
    assert outcome.status == "valid"
    assert not (work / "infrastructure_incidents.json").exists()


def test_a_real_meshing_failure_stays_a_cfd_failure(q6, scripts, monkeypatch):
    def failed_mesh(argv, kwargs):
        write(kwargs, LICENSE_SERVER + "Error: volume meshing failed (negative cell volume)\n")
        directory = Path(arg(argv, "--data-root")) / "meshes/pillar" / arg(argv, "--geo-id") / arg(argv, "--mesh-id")
        atomic_json(directory / "mesh_run_record.json", {"status": "FAILED"})
        return 1

    worker, config, work, _ = q6
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", Children(**{"mesh_mfbo_case.py": failed_mesh}))
    outcome = worker.evaluator(config, work)(config.initial_hf[0], "HF")
    assert (outcome.status, outcome.failure_class) == ("execution_failed", "mesh")
    assert not (work / "infrastructure_incidents.json").exists()


def test_license_lost_during_the_solve_is_infrastructure(q6, scripts, monkeypatch):
    def lost(argv, kwargs):
        write(kwargs, LICENSE_SERVER + "iter 120\nLost connection to the license server\n")
        return 1

    worker, config, work, _ = q6
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", Children(**{"solve_mfbo_case.py": lost}))
    with pytest.raises(bo.InfrastructureUnavailable, match="license_lost"):
        worker.evaluator(config, work)(config.initial_hf[0], "HF")


def test_license_failure_after_the_final_pair_is_ambiguous(q6, scripts, monkeypatch):
    """The native extraction runs inside the solve child: the pair exists, so nothing is retried or recorded."""
    worker, config, work, _ = q6
    healthy = SyntheticChildren()

    def extraction_lost(argv, kwargs):
        healthy(argv, **kwargs)
        write(kwargs, "Unexpected license problem; exiting.\n")
        return 1

    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", Children(**{"solve_mfbo_case.py": extraction_lost}))
    design = config.initial_hf[0]
    with pytest.raises(InfrastructureBlocked, match="finished artifact") as caught:
        worker.evaluator(config, work)(design, "HF")
    assert caught.value.failure_class == "infrastructure_ambiguous"
    parent = work / "e" / scripts["worker"].evaluation_token(design, "HF")
    assert not (parent / "result.json").exists()
    assert read_object(parent / "a01/infrastructure_failure.json")["finished_artifacts"]


def test_a_process_of_unproven_ownership_blocks_the_next_stage(q6, scripts, monkeypatch):
    class Unproven(CleanWatch):
        def finish(self):
            return dict(super().finish(), unproven=[{"pid": 4242, "name": "cx2510.exe", "created": "1"}])

    worker, config, work, _ = q6
    children = Children()
    monkeypatch.setattr(scripts["worker"], "process_watch", Unproven)
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", children)
    with pytest.raises(InfrastructureBlocked, match="unproven ownership"):
        worker.evaluator(config, work)(config.initial_hf[0], "HF")
    assert [s for s, _ in children.launches] == ["mesh_mfbo_case.py"]
    assert not list(work.glob("e/*/result.json")) and not (work / "infrastructure_incidents.json").exists()


# ----------------------------------------------------------------------------- the search

class Waits:
    def __init__(self):
        import time
        self._time, self.waits = time, []

    def sleep(self, seconds):
        self.waits.append(seconds)

    def __getattr__(self, name):
        return getattr(self._time, name)


def comparable(history):
    return [(r["d_p_mm"], r["d_h_mm"], r["fidelity"], r["status"], r["cumulative_hf_equivalent"]) for r in history]


def test_outage_stops_the_search_without_observations_and_resumes_the_same_candidate(
        tmp_path, scripts, monkeypatch):
    w = scripts["worker"]
    monkeypatch.setattr(w, "process_watch", CleanWatch)
    waits = Waits()
    monkeypatch.setattr(bo, "time", waits)
    # The reference: the same search with no outage.
    reference, config, reference_work, _ = make_q6(tmp_path / "ref", scripts, monkeypatch, job_id="30")
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", Children())
    reference.search()
    expected = read_object(reference_work / "validation_history.json")["history"]

    worker, config, work, _ = make_q6(tmp_path / "out", scripts, monkeypatch, job_id="30")
    outage = Children(**{"mesh_mfbo_case.py": license_failure, "solve_mfbo_case.py": license_failure})
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", outage)
    with pytest.raises(InfrastructureBlocked, match="3 consecutive infrastructure failures"):
        worker.search()
    # Three launches of one candidate (bounded), the native waits between them, nothing recorded.
    assert len(outage.launches) == 3 and len({Path(root).parent for _, root in outage.launches}) == 1
    assert waits.waits == [300.0, 600.0]
    assert not read_object(work / "validation_history.json").get("history")
    assert not list(work.glob("e/*/result.json"))
    pending = read_object(work / "pending_candidate.json")
    assert pending["history_steps"] == 0 and len(read_object(work / "infrastructure_incidents.json")["incidents"]) == 3

    # A resumed controller must evaluate that candidate first.
    resumed = w.Worker(worker.root, worker.sources, worker.job, worker.attempt, 80)
    other = next(p for p in config.initial_hf if w.evaluation_token(p, "HF") != pending["token"])
    with pytest.raises(Blocked, match="another candidate"):
        resumed.evaluator(config, work)(other, "HF")

    healthy = Children()
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", healthy)
    result = resumed.search()
    history = read_object(work / "validation_history.json")["history"]
    # Same trajectory and the same charged budget as without the outage: downtime is not charged.
    assert comparable(history) == comparable(expected)
    assert result["bo"]["infrastructure"]["incidents"] == 3
    assert result["bo"]["infrastructure"]["charged_to_budget_s"] == 0
    assert result["bo"]["infrastructure"]["native_wait_s"] == 900.0
    assert not (work / "pending_candidate.json").exists()
    assert read_object(work / "infrastructure_incidents.json")["resolved"][0]["token"] == pending["token"]


def test_infrastructure_limit_is_bounded(monkeypatch, scripts):
    w = scripts["worker"]
    monkeypatch.setenv(w.INFRA_LIMIT_ENV, "1")
    assert w.infrastructure_limit() == 1
    for bad in ("0", "11", "x"):
        monkeypatch.setenv(w.INFRA_LIMIT_ENV, bad)
        with pytest.raises(ValueError):
            w.infrastructure_limit()


# ----------------------------------------------------------------------------- process ownership

class Table:
    """A mutable process table; ``kill`` removes a pid as taskkill would."""

    def __init__(self, rows):
        self.rows = [dict(r) for r in rows]
        self.killed = []

    def __call__(self):
        return [dict(r) for r in self.rows]

    def kill(self, pid):
        self.killed.append(pid)
        self.rows = [r for r in self.rows if r["pid"] != pid]


def row(pid, ppid, name, created, cmd=""):
    return {"pid": pid, "ppid": ppid, "name": name, "created": str(created), "cmd": cmd}


def watch(table, **kwargs):
    return AttemptProcesses(lister=table, killer=table.kill, clock=lambda: 1000.0, sleep=lambda s: None,
                            verify_s=0.0, **kwargs)


def test_orphaned_cortex_of_this_attempt_is_stopped_and_nothing_else():
    table = Table([row(50, 4, "cx2510.exe", 10), row(60, 4, "fluent.exe", 20)])   # earlier, unrelated sessions
    w = watch(table, markers=["C:/ro_data_mfbo/vr7/bo/30/e/abc/a01"])
    w.start()
    w.roots.append(100)
    table.rows += [row(100, 9, "python.exe", 1001), row(101, 100, "fluent.exe", 1002), row(102, 101, "cx2510.exe", 1003)]
    w.observe()
    # The launcher and the child exit; Cortex stays (its parent pid is dead).
    table.rows = [r for r in table.rows if r["pid"] not in (100, 101)]
    report = w.finish()
    assert table.killed == [102] and report["verified"] and cleanup_problem(report) is None
    assert {r["pid"] for r in table.rows} == {50, 60}


def test_a_reused_pid_is_never_killed_and_unproven_processes_block():
    table = Table([])
    w = watch(table)
    w.start()
    w.roots.append(100)
    table.rows += [row(100, 9, "python.exe", 1001), row(102, 100, "cx2510.exe", 1003)]
    w.observe()
    # 102 exits and its pid is reused by an unrelated Cortex started by someone else.
    table.rows = [row(102, 4, "cx2510.exe", 1500), row(103, 4, "notepad.exe", 1600)]
    report = w.finish()
    assert table.killed == []
    assert [r["pid"] for r in report["unproven"]] == [102]
    assert "unproven ownership" in cleanup_problem(report)


def test_server_info_identity_proves_ownership_without_lineage():
    marker = "C:/ro_data_mfbo/vr7/bo/30/e/abc/a01"
    table = Table([])
    w = watch(table, markers=[marker])
    w.start()
    table.rows += [row(300, 4, "cx2510.exe", 1010, cmd=f"cx2510.exe -sifile={marker}/serverinfo-1.txt")]
    report = w.finish()
    assert table.killed == [300] and report["verified"]


def test_a_survivor_or_an_unreadable_table_blocks():
    table = Table([])
    w = AttemptProcesses(lister=table, killer=lambda pid: None, clock=lambda: 1000.0, sleep=lambda s: None,
                         verify_s=0.0)
    w.start()
    w.roots.append(100)
    table.rows += [row(100, 9, "python.exe", 1001), row(101, 100, "cx2510.exe", 1002)]
    w.observe()
    report = w.finish()
    assert [r["pid"] for r in report["survivors"]] == [100, 101] and "survived" in cleanup_problem(report)

    def broken():
        raise RuntimeError("CIM unavailable")

    w = AttemptProcesses(lister=Table([]), killer=lambda pid: None, clock=lambda: 1000.0)
    w.start()
    w.lister = broken
    assert "unreadable" in cleanup_problem(w.finish())


# ----------------------------------------------------------------------------- seed-3 root

def test_seed3_root_is_as_short_as_vr6():
    """Every BO path in vr7 has exactly the length the Q6 recovery already produced on Windows."""
    assert len(SEED3_RECOVERY_CAMPAIGN) == len(Q6_RECOVERY_CAMPAIGN)


def test_seed3_roster_is_jobs_30_and_31_with_seed_3(scripts):
    from ro import seed3_recovery
    from test_validation_q6_guard import FIDELITY

    jobs = seed3_recovery.seed3_plan(FIDELITY)
    assert [(j["id"], j["method"], j["seed"]) for j in jobs] == [("30", "hf_bo", 3), ("31", "mfbo", 3)]


def test_seed2_receipts_must_verify(tmp_path, monkeypatch):
    """A changed seed-2 summary stops the seed-3 preparation and the final combination."""
    from ro import seed3_recovery

    root = tmp_path / "vr6"
    work = root / "bo/28"
    history = [{"status": "valid", "fidelity": "HF", "feasible": True, "lmh": 24.4, "d_p_mm": .75, "d_h_mm": .075,
                "cumulative_hf_equivalent": 22.1}]
    atomic_json(work / "validation_history.json", {"history": history})
    integrity = {"status": "feasible_found", "completed": True}
    atomic_json(work / "validation_bo_summary.json", {"search_integrity": integrity})
    atomic_json(root / "jobs/28/a01/result.json", {"bo": {"search_integrity": integrity},
                                                   "history": str(work / "validation_history.json")})
    state = {"jobs": {"28": {"status": "completed", "result": "jobs/28/a01/result.json", "attempt": "a01"},
                      "29": {"status": "completed", "result": "jobs/28/a01/result.json", "attempt": "a01"}}}
    monkeypatch.setattr(seed3_recovery, "q6_records", lambda source: (root, {"fingerprint": "k"}, state))
    monkeypatch.setattr(seed3_recovery, "SEED2_IDS", ("28",))
    evidence = seed3_recovery.seed2_evidence(tmp_path, lambda base, r: None)
    facts = evidence["jobs"]["28"]
    assert (facts["best_feasible_hf_lmh"], facts["best_feasible_hf_design"], facts["valid_hf"]) == (24.4, [.75, .075], 1)
    atomic_json(work / "validation_bo_summary.json", {"search_integrity": {"status": "no_feasible_design",
                                                                          "completed": True}})
    with pytest.raises(Blocked, match="does not match its receipt"):
        seed3_recovery.seed2_evidence(tmp_path, lambda base, r: None)
    state["jobs"]["28"]["status"] = "failed"
    with pytest.raises(Blocked, match="must be a completed search"):
        seed3_recovery.seed2_evidence(tmp_path, lambda base, r: None)


def test_seed3_incident_requires_a_finished_failed_search(tmp_path, monkeypatch):
    from ro import seed3_recovery

    root = tmp_path / "vr6"
    for jid in ("30", "31"):
        attempt = root / "bo" / jid / "e/tok/a01"
        (attempt / "driver_logs").mkdir(parents=True)
        (attempt / "driver_logs/mesh.log").write_text(LICENSE_SERVER + UNEXPECTED, encoding="utf-8")
        atomic_json(root / "bo" / jid / "validation_history.json", {"history": [{"status": "execution_failed"}]})
    state = {"jobs": {"30": {"status": "failed"}, "31": {"status": "running"}}}
    monkeypatch.setattr(seed3_recovery, "q6_records", lambda source: (root, {"fingerprint": "k"}, state))
    with pytest.raises(Blocked, match="only a finished, failed search is replaced"):
        seed3_recovery.seed3_incident(tmp_path)
    state["jobs"]["31"]["status"] = "failed"
    incident = seed3_recovery.seed3_incident(tmp_path)
    assert {j: (d["evaluation_directories"], d["license_affected"], d["final_pairs"]) for j, d in incident.items()} \
        == {"30": (1, 1, 0), "31": (1, 1, 0)}
    assert json.dumps(incident) and all(d["excluded_from_scientific_comparison"] for d in incident.values())
