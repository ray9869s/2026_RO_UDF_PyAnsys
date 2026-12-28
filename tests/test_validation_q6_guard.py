"""Q6 searches: the real BO driver path and guards against false completion.

Synthetic trees only. The child scripts are replaced at ``job_queue._run_with_timeout``,
so ``make_drivers`` -> ``_Worker._run`` -> ``guarded_run`` run unmodified.
"""

import csv
import json
from pathlib import Path
import subprocess
import sys

import pytest

from ro import mfbo_3d as bo
from ro.geometry_registry import format_mfbo_pillar_geo_id
from ro.mfbo_adapter import mesh_id_for_settings
from ro.mfbo_fidelity import parse_fidelity_level, run_id_for_level
from ro.solver_common import sha256_file
from ro.validation_campaign import BASE, Blocked, atomic_json, plan, read_object
from ro.validation_search import ControllerError, absorbed_exception, search_integrity

REPO = Path(__file__).resolve().parents[1]
FIDELITY = read_object(REPO / "configs/mfbo_fidelity_table.3d_v1.json")
Q6 = [j for j in plan(FIDELITY) if j["group"] == "Q6"]


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    from mfbo import job_queue, validation_worker as worker
    return dict(job_queue=job_queue, worker=worker)



def write_cad(source, d_p, d_h, n_active=None):
    geo = format_mfbo_pillar_geo_id(d_p, d_h, .4, n_active=n_active)
    directory = source / "mfbo3d/geometries/pillar" / geo
    directory.mkdir(parents=True, exist_ok=True)
    pmdb = directory / f"{geo}.pmdb"
    pmdb.write_bytes(f"pregenerated {geo}".encode())
    inputs = {"geo_id": geo, "d_p_mm": d_p, "d_h_mm": d_h, "d_f_mm": .4}
    if n_active is not None:
        inputs["n_active"] = n_active
    atomic_json(directory / f"{geo}_meta.json", {"geo_id": geo, "inputs": inputs, "pmdb_sha256": sha256_file(pmdb)})
    return geo


def grid_points():
    grid = bo._valid_grid(d_p_min_mm=.6, d_p_max_mm=1., d_h_min_mm=0., d_h_max_mm=.3,
                          d_f_mm=.4, candidate_grid=17, m_min_mm=.006)
    return [(p.d_p_mm, p.d_h_mm) for p in grid.values()]


def arg(argv, flag):
    return argv[argv.index(flag) + 1]


class SyntheticChildren:
    """Stand-in for mesh_mfbo_case.py / solve_mfbo_case.py writing what the adapter reads."""

    def __init__(self, *, valid=True, lmh=24.5):
        self.calls = []
        self.valid = valid
        self.lmh = lmh

    def __call__(self, argv, *, timeout_s, **kwargs):
        assert timeout_s is None
        assert "check" not in kwargs
        assert argv[0] == sys.executable
        assert kwargs["cwd"] == str(REPO)
        assert kwargs["stderr"] is subprocess.STDOUT and kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["shell"] is False and hasattr(kwargs["stdout"], "write")
        env = kwargs["env"]
        root = Path(arg(argv, "--data-root"))
        assert env["RO_DATA_ROOT"] == root.as_posix()
        assert "PYFLUENT_RUN_CONFIG" not in env and "RO_PROCESS_SCAN" not in env
        script = Path(argv[1]).name
        self.calls.append((script, root))
        geo, mesh = arg(argv, "--geo-id"), arg(argv, "--mesh-id")
        if script == "mesh_mfbo_case.py":
            directory = root / "meshes/pillar" / geo / mesh
            atomic_json(directory / "mesh_run_record.json", {"status": "SUCCESS", "wall_time_seconds": 30.0})
            atomic_json(directory / "manifest.json", {"cell_count": 1200, "n_active_cells": 7,
                        "cell_length_x_m": .003465, "periodic_shift_y_m": .003465, "mesh_wall_time_s": 30.0,
                        "mesh_sha256": "c" * 64})
        else:
            assert script == "solve_mfbo_case.py"
            run = arg(argv, "--case")
            leaf = root / "runs/pillar" / geo / mesh / run
            leaf.mkdir(parents=True)
            pair = {}
            for ext, field in (("cas", "final_case_sha256"), ("dat", "final_data_sha256")):
                path = leaf / f"{geo}_{run}_final.{ext}.h5"
                path.write_bytes(f"{geo}{run}{ext}".encode())
                pair[field] = sha256_file(path)
            from test_manifest import run_payload
            atomic_json(leaf / "manifest.json", dict(
                run_payload(), family="pillar", geo_id=geo, mesh_id=mesh, run_id=run, mesh_sha256="c" * 64,
                u_mean_source_mesh_id=mesh, needs_lead_recheck=True,
                udf_version="260822_RO_UDF.c", stop_reason="residual_converged",
                convergence_quality="PASS" if self.valid else "FAIL", solver_wall_time_s=600.0,
                extraction_wall_time_s=60.0, iterations_run=300, continuity_final=1e-5, **pair))
            reports = leaf / "post/reports"
            atomic_json(reports / "extract_source.json", pair)
            with (reports / "summary_metrics_wide.csv").open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["lmh_window_module", "lmh_mass_balance", "area_mem", "pressure_drop_spacer_per_m",
                                 "cpc_window_avg_flux"])
                writer.writerow([self.lmh, 25.0, 1e-5, 60000, 1.03])
        return 0, False


def make_q6(tmp_path, scripts, monkeypatch, job_id="29"):
    worker_module = scripts["worker"]
    source = tmp_path / "src"
    for point in grid_points():
        write_cad(source, *point)
        write_cad(source, *point, n_active=3)
    root = tmp_path / "vq6"
    job = next(j for j in Q6 if j["id"] == job_id)
    monkeypatch.setattr(worker_module, "disk_check", lambda *a, **k: None)
    fluent_checks = []
    monkeypatch.setattr(scripts["job_queue"], "require_no_live_fluent", fluent_checks.append)
    monkeypatch.setenv("PYFLUENT_RUN_CONFIG", "operator-override")
    monkeypatch.setenv("RO_PROCESS_SCAN", "skip")
    attempt = root / "jobs" / job_id / "a01"
    attempt.mkdir(parents=True)
    w = worker_module.Worker(root, source, job, attempt, 80)
    work = root / "bo" / job_id
    config = worker_module.bo_config(work, job, config_path=work / "experiment.json")
    return w, config, work, fluent_checks


@pytest.mark.parametrize("fidelity", ["HF", "LF"])
def test_q6_initial_evaluation_runs_through_real_guarded_run(tmp_path, scripts, monkeypatch, fidelity):
    """Production Jobs 28-31 died here with NameError: name 'j' is not defined."""
    worker, config, work, checks = make_q6(tmp_path, scripts, monkeypatch)
    children = SyntheticChildren()
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", children)
    design = config.initial_hf[0]
    outcome = worker.evaluator(config, work)(design, fidelity)
    assert outcome.status == "valid", outcome.failure_reason
    assert outcome.measured_wall_s() == pytest.approx(690.0)
    assert [c[0] for c in children.calls] == ["mesh_mfbo_case.py", "solve_mfbo_case.py"]
    token = scripts["worker"].evaluation_token(design, fidelity)
    assert all(c[1] == work / "e" / token / "a01" for c in children.calls)
    assert checks == [f"BO 29 {token}"] * 2
    receipt = read_object(work / "e" / token / "result.json")
    assert receipt["leaf"] and receipt["outcome"]["status"] == "valid"
    assert [s["returncode"] for s in receipt["stage_execution"]] == [0, 0]
    assert read_object(work / "e" / token / "a01/evaluation_request.json")["phase"] == "recorded"
    level = parse_fidelity_level(config.fidelity_settings[fidelity])
    assert Path(receipt["leaf"]).parts[-2:] == (mesh_id_for_settings(level), run_id_for_level(BASE, level))


def test_programming_error_in_guarded_run_is_not_a_cfd_failure(tmp_path, scripts, monkeypatch):
    worker, config, work, _ = make_q6(tmp_path, scripts, monkeypatch)

    def broken(argv, **kwargs):
        raise NameError("name 'j' is not defined")

    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", broken)
    design = config.initial_hf[0]
    with pytest.raises(ControllerError, match="NameError"):
        worker.evaluator(config, work)(design, "HF")
    token = scripts["worker"].evaluation_token(design, "HF")
    assert not (work / "e" / token / "result.json").exists()
    request = read_object(work / "e" / token / "a01/evaluation_request.json")
    assert request["phase"] == "controller_error" and request["failure_class"] == "controller_error"
    # A later run must not silently start a new attempt either.
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", SyntheticChildren())
    with pytest.raises(Blocked, match="controller_error"):
        worker.evaluator(config, work)(design, "HF")


def test_child_stage_failure_stays_a_cfd_failure(tmp_path, scripts, monkeypatch):
    """A mesher that ran and failed (its record says FAILED) is a CFD stage failure of the design."""
    worker, config, work, _ = make_q6(tmp_path, scripts, monkeypatch)

    def failed_mesh(argv, **kwargs):
        directory = Path(arg(argv, "--data-root")) / "meshes/pillar" / arg(argv, "--geo-id") / arg(argv, "--mesh-id")
        atomic_json(directory / "mesh_run_record.json", {"status": "FAILED", "error": "volume meshing failed"})
        return 1, False

    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", failed_mesh)
    outcome = worker.evaluator(config, work)(config.initial_hf[0], "HF")
    assert outcome.status == "execution_failed" and outcome.failure_class == "mesh"
    assert absorbed_exception(outcome.status, outcome.failure_reason, outcome.failure_class) is None


def test_child_failure_without_fluent_output_is_not_a_design_observation(tmp_path, scripts, monkeypatch):
    """The adapter labels it infrastructure; without a confirmed cause it blocks instead of being recorded."""
    worker, config, work, _ = make_q6(tmp_path, scripts, monkeypatch)
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", lambda argv, **kwargs: (1, False))
    design = config.initial_hf[0]
    with pytest.raises(Blocked, match="without a confirmed cause") as caught:
        worker.evaluator(config, work)(design, "HF")
    assert caught.value.failure_class == "infrastructure_ambiguous"
    parent = work / "e" / scripts["worker"].evaluation_token(design, "HF")
    assert not (parent / "result.json").exists()
    assert read_object(parent / "a01/evaluation_request.json")["phase"] == "infrastructure_blocked"


@pytest.mark.parametrize("stage", ["mesh_mfbo_case.py", "solve_mfbo_case.py"])
def test_runner_os_error_is_infrastructure_not_a_cfd_failure(tmp_path, scripts, monkeypatch, stage):
    """Windows smoke: solve returncode null, execution_failed/leaf_not_successful.

    ``_Worker._run`` turns an OSError from the runner into DriverFailed(stage, None),
    which reads as a CFD stage failure. The child never returned, so it is a fault.
    """
    worker, config, work, _ = make_q6(tmp_path, scripts, monkeypatch)
    children = SyntheticChildren()

    def runner(argv, **kwargs):
        if Path(argv[1]).name == stage:
            raise FileNotFoundError(3, "The system cannot find the path specified", "C:/long/path")
        return children(argv, **kwargs)

    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", runner)
    design = config.initial_hf[0]
    with pytest.raises(Blocked, match=r"not a CFD result \(infrastructure\): FileNotFoundError: .*C:/long/path"):
        worker.evaluator(config, work)(design, "LF")
    data = work / "e" / scripts["worker"].evaluation_token(design, "LF") / "a01"
    request = read_object(data / "evaluation_request.json")
    assert request["phase"] == "controller_error" and request["failure_class"] == "infrastructure"
    stages = json.loads((data / "external_stage_execution.json").read_text(encoding="utf-8"))
    assert stages[-1]["script"] == stage and stages[-1]["returncode"] is None
    assert stages[-1]["error"].startswith("FileNotFoundError: ")
    assert not (data.parent / "result.json").exists()


def test_runner_programming_error_is_a_controller_error(tmp_path, scripts, monkeypatch):
    worker, config, work, _ = make_q6(tmp_path, scripts, monkeypatch)
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout",
                        lambda argv, **kwargs: (_ for _ in ()).throw(KeyError("argv")))
    with pytest.raises(ControllerError, match="controller_error"):
        worker.evaluator(config, work)(config.initial_hf[0], "HF")


def test_absorbed_exception_outside_drivers_is_detected():
    assert absorbed_exception("execution_failed", "NameError: name 'j' is not defined", None) == "NameError"
    assert absorbed_exception("execution_failed", "DriverFailed: extract exited 1. Child log: x", None) is None
    assert absorbed_exception("execution_failed", "leaf_not_successful", "mesh") is None
    assert absorbed_exception("invalid", "missing_qoi", None) is None


def test_failed_search_with_only_programming_errors_is_not_completed(tmp_path, scripts, monkeypatch):
    """Reproduce Job 31: every initial evaluation failed in the controller."""
    worker, config, work, _ = make_q6(tmp_path, scripts, monkeypatch, job_id="31")
    monkeypatch.setattr(scripts["worker"], "verify_bo_reference", lambda: ["checked"])
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout",
                        lambda argv, **kwargs: (_ for _ in ()).throw(TypeError("bad call")))
    with pytest.raises(ControllerError):
        worker.search()
    history = read_object(work / "validation_history.json").get("history", [])
    assert history == []


@pytest.mark.parametrize("rows,status,completed", [
    ([], "no_evaluation", False),
    ([dict(status="execution_failed", failure_reason="NameError: name 'j' is not defined", failure_class=None,
           sequential=False, fidelity="HF")] * 4, "controller_error", False),
    ([dict(status="execution_failed", failure_reason="leaf_not_successful", failure_class="mesh",
           sequential=False, fidelity="HF")] * 4, "no_cfd_observation", False),
    ([dict(status="invalid", failure_reason="convergence_quality", failure_class=None, bound=True,
           sequential=False, fidelity="HF")] * 4, "no_valid_cfd_observation", False),
    ([dict(status="valid", bound=True, sequential=False, fidelity="HF", feasible=False)] * 4,
     "no_feasible_design", True),
    ([dict(status="valid", bound=True, sequential=False, fidelity="HF", feasible=True),
      dict(status="execution_failed", failure_reason="leaf_not_successful", failure_class="solver",
           sequential=False, fidelity="HF")] * 2, "feasible_found", True),
])
def test_search_integrity(rows, status, completed):
    result = search_integrity(rows, initial_count=4)
    assert (result["status"], result["completed"]) == (status, completed)


def test_completed_search_with_receipts_and_resume_without_double_charge(tmp_path, scripts, monkeypatch):
    worker, config, work, _ = make_q6(tmp_path, scripts, monkeypatch, job_id="28")
    monkeypatch.setattr(scripts["worker"], "verify_bo_reference", lambda: ["checked"])
    from dataclasses import replace
    small = replace(config, max_sequential=0)
    monkeypatch.setattr(scripts["worker"], "bo_config", lambda *a, **k: small)
    children = SyntheticChildren()
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", children)
    # Interrupt once after the second receipt is committed and before the journal absorbs it.
    original = bo._absorb
    state = {"n": 0}

    def flaky(*args, **kwargs):
        state["n"] += 1
        if state["n"] == 2:
            raise KeyboardInterrupt()
        return original(*args, **kwargs)

    monkeypatch.setattr(bo, "_absorb", flaky)
    with pytest.raises(KeyboardInterrupt):
        worker.search()
    runs_before = len(children.calls)
    monkeypatch.setattr(bo, "_absorb", original)
    result = worker.search()
    integrity = result["bo"]["search_integrity"]
    assert integrity["status"] == "feasible_found" and integrity["counts"]["valid_observations"] >= 4
    history = read_object(work / "validation_history.json")["history"]
    assert len({(r["d_p_mm"], r["d_h_mm"], r["fidelity"]) for r in history}) == len(history)
    # The receipt written before the interruption is replayed: no new mesh or solve for it.
    solved = [c for c in children.calls if c[0] == "solve_mfbo_case.py"]
    assert len(solved) == len(history)
    assert runs_before == 4
    assert history[-1]["cumulative_wall_s"] == pytest.approx(sum(r["charged_wall_s"] for r in history))


def test_native_infrastructure_backoff_opens_a_new_attempt(tmp_path, scripts, monkeypatch):
    worker, config, work, _ = make_q6(tmp_path, scripts, monkeypatch)
    calls = {"n": 0}
    children = SyntheticChildren()

    def flaky(argv, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("Fluent did not become ready")
        return children(argv, **kwargs)

    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", flaky)
    evaluate = worker.evaluator(config, work)
    design = config.initial_hf[0]
    with pytest.raises(bo.InfrastructureUnavailable):
        evaluate(design, "HF")
    outcome = evaluate(design, "HF")
    token = scripts["worker"].evaluation_token(design, "HF")
    assert outcome.status == "valid"
    assert read_object(work / "e" / token / "a01/evaluation_request.json")["phase"] == "infrastructure_retry"
    assert Path(read_object(work / "e" / token / "result.json")["leaf"]).is_relative_to(work / "e" / token / "a02")
