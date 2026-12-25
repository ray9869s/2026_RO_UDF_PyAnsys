"""Synthetic data and read-only config checks for the post-thesis campaign."""

from dataclasses import replace
from hashlib import sha256
import json
import math
from pathlib import Path
import sys

import numpy as np
import pytest

from ro import mfbo_3d as bo
from ro.validation_analysis import bo_report, factorial, interpolate, response, thesis_check
from ro.validation_campaign import (
    BASE, CAMPAIGN, FINE, HF_SECONDS, INIT_RECOVERY_CAMPAIGN, PRESSURE, STANDARD, TARGET,
    TRAVEL_HEAD, UDF, UDF_SHA, Blocked, Unavailable, acceptance,
    contained, original_grid_input, plan, read_object, resolved_sources, source_pair, stored_cp, workspace,
)
from ro.validation_membrane import export_window
from ro.solver_common import sha256_file
from ro.udf_patch import patch_case_udf

REPO = Path(__file__).resolve().parents[1]
FIDELITIES = read_object(REPO / "configs/mfbo_fidelity_table.3d_v1.json")


def test_dry_run_counts_fresh_jobs_and_factorial_pairs():
    rows = plan(FIDELITIES)
    assert len(rows) == len({j["id"] for j in rows}) == 87
    assert sum(j["kind"] == "solve" for j in rows) == 33
    assert len([j for j in rows if j["kind"] == "historical_extract"]) == 49
    job17 = next(j for j in rows if j["id"] == "17")
    assert job17["kind"] == "travel_reference"
    assert job17["mesh"] == STANDARD
    assert all(j["mesh"] == FINE for j in rows if j["group"] == "Q4")
    assert [(j["seed"], j["method"]) for j in rows[-4:]] == [
        (2, "hf_bo"), (2, "mfbo"), (3, "hf_bo"), (3, "mfbo"),
    ]
    factorial_jobs = [j for j in rows if j["group"] == "Q5"]
    assert len({j["mesh_group"] for j in factorial_jobs}) == 4
    for first in factorial_jobs:
        paired = [j for j in factorial_jobs if j["mesh_group"] == first["mesh_group"]]
        assert len(paired) == 2
        assert {j["mesh"] for j in paired} == {first["mesh"]}
        assert len({j["run"] for j in paired}) == 2
        assert {j["factors"]["C"] for j in paired} == {-1, 1}
        assert first["level"]["spacer_bl_layers"] == 4
    assert [j["run"] for j in rows if j["group"] == "Q2"] == [
        "u0p157_p6M", "u0p097_p6M", "u0p137_p6M", "u0p173_p6M", "u0p175_p6M", "u0p187_p6M",
    ]


def test_historical_grid_one_ulp_instead_of_micron_rounding():
    canonical = float("0.05625")
    assert original_grid_input(0.056249999999999994, "0.05625")
    assert original_grid_input(canonical, "0.05625")
    assert not original_grid_input(0.056, "0.05625")
    assert not original_grid_input(math.nextafter(canonical, math.inf), "0.05625")


def test_raw_cp_classification_requires_provenance_and_ratio():
    mid = dict(cp_meanfirst_live_window_avg="1.1", cm_area_mean_window_live="110",
               cp_ref_area_live="0", c_b_window_mol_m3="100")
    assert stored_cp(mid) == ("midplane", 1.1)
    assert stored_cp(dict(mid, c_b_cup_window_mol_m3=95)) == ("midplane", 1.1)
    assert stored_cp(dict(mid, c_b_cup_window_mol_m3=100)) == ("unresolved", 1.1)
    assert stored_cp(dict(mid, c_b_cup_window_mol_m3=100, c_b_benchmark_definition="boundary_mixing_cup")) == ("cup_massavg", 1.1)
    assert stored_cp(dict(mid, c_b_cup_window_mol_m3=95, c_b_benchmark_definition="boundary_mixing_cup")) == ("unresolved", 1.1)


def test_pressure_log_bracket_and_no_extrapolation():
    a = {"source_id": "a", "dp": 10000, "cp_excess": .1, "definition": "midplane", "family": "pillar"}
    b = {"source_id": "b", "dp": 40000, "cp_excess": .05, "definition": "cup_massavg", "family": "pillar"}
    c = {"source_id": "missing", "dp": 24000, "cp_excess": None}
    result = interpolate([b, c, a], 20000)
    assert result["cp_excess"] == pytest.approx(.075)
    assert result["bracket"] == [a, b]
    assert interpolate([b, a], 41000)["cp_excess"] is None
    assert interpolate([b, a], 40000)["status"] == "exact_observation"
    assert interpolate([b, a, b], 20000)["status"] == "ambiguous_duplicate_pressure"
    assert not thesis_check({"empty": [{**a, "family": "empty"}]})["25000"]["designs"]


def create_pair(base, geo):
    directory = base / "runs/pillar" / geo / STANDARD / BASE
    directory.mkdir(parents=True)
    manifest = dict(family="pillar", geo_id=geo, mesh_id=STANDARD, run_id=BASE)
    for ext, field in (("cas", "final_case_sha256"), ("dat", "final_data_sha256")):
        file = directory / f"{geo}_{BASE}_final.{ext}.h5"
        file.write_bytes(ext.encode())
        manifest[field] = sha256_file(file)
    original = directory / "manifest.json"
    original.write_text(json.dumps(manifest), encoding="utf-8")
    return directory, original


def test_source_hash_dedup_and_unavailable_leave_history_unchanged(tmp_path):
    first, original = create_pair(tmp_path / "campaign_v3", "P_p80_h15")
    second, _ = create_pair(tmp_path / "campaign_v3", "P_p60_h15")
    before = original.read_bytes()
    def item(leaf, groups):
        return {"source_id": leaf.relative_to(tmp_path).as_posix(), "memberships": groups}
    runs = resolved_sources(tmp_path, [item(first, ["R1", "R3"]), item(second, ["R2"])])
    assert runs[0]["memberships"] == ["R1", "R2", "R3"]
    assert runs[0]["aliases"] == [second.relative_to(tmp_path).as_posix()]
    assert len(runs) == 4
    assert all("unavailable" in row for row in runs[1:])
    assert original.read_bytes() == before
    (_, files, _) = source_pair(first)
    files[0].write_bytes(b"changed bytes")
    with pytest.raises(Unavailable, match="SHA-256 mismatch"):
        source_pair(first)


def test_validation_containment(tmp_path):
    root = workspace(tmp_path / CAMPAIGN, campaign=CAMPAIGN)
    assert contained(root, root / "jobs" / "1").is_relative_to(root)
    with pytest.raises(ValueError, match="Unsafe"):
        contained(root, root / ".." / "campaign_v3" / "runs")
    with pytest.raises(ValueError, match="overlaps"):
        workspace(tmp_path / "mfbo3d" / CAMPAIGN, campaign=CAMPAIGN)


def test_acceptance_reports_raw_and_class_without_promotion():
    manifest = dict(convergence_quality="FAIL", convergence_quality_failures=["continuity_final"],
                    continuity_final=1.28e-4, lmh_relative_difference=2e-4,
                    mass_balance_relative_error=2e-4, monitor_trend_last500_lmh=1e-5,
                    monitor_trend_last500_dp=1e-5)
    report = acceptance(manifest, historical="continuity_boundary")
    assert report["raw"]["convergence_quality"] == "FAIL"
    assert report["current_class"] == "continuity_boundary"
    assert report["reconstructed_continuity_boundary"]
    manifest.pop("monitor_trend_last500_dp")
    assert acceptance(manifest, historical="continuity_boundary")["current_class"] == "fail"


def test_factorial_all_contrasts_are_signed_and_unreplicated():
    rows = []
    for a in (-1, 1):
        for b in (-1, 1):
            for c in (-1, 1):
                v = 10 + a + 2*b + 3*c + 4*a*b + 5*a*c + 6*b*c + 7*a*b*c
                rows.append(dict(factors=dict(A=a, B=b, C=c), response_valid=True,
                                 cp_c_excess=v, installed_lmh=v, pressure_gradient_pa_per_m=v,
                                 solver_s=v, extraction_s=v, standardized_total_s=v))
    result = factorial(rows)
    assert result["complete"]
    assert result["effects"]["cp_c_excess"] == dict(A=2, B=4, C=6, AB=8, AC=10, BC=12, ABC=14)
    assert not factorial(rows[:-1])["complete"]
    rows[0]["response_valid"] = False
    assert not factorial(rows)["effects"]


def test_bo_first_target_during_initialization_at_full_precision():
    almost = float(TARGET) - 1e-10
    history = [dict(step=1, status="valid", fidelity="HF", feasible=True, lmh=almost, sequential=False,
                    cumulative_wall_s=12, cumulative_hf_equivalent=.1),
               dict(step=2, status="valid", fidelity="HF", feasible=True, lmh=float(TARGET), sequential=False,
                    cumulative_wall_s=25, cumulative_hf_equivalent=.2),
               dict(step=3, status="valid", fidelity="HF", feasible=True, lmh=25, sequential=True,
                    cumulative_wall_s=36, cumulative_hf_equivalent=.3)]
    report = bo_report(history, 2)
    assert report["reached_before_first_acquisition"]
    assert report["first_target_attainment"]["step"] == 2
    assert report["target_cost_interpretation"] == "initialization"
    assert report["initialization_cost_s"] == 25
    assert report["final_best_feasible_hf_lmh"] == 25


def test_report_missing_feasibility_and_active_span():
    r = response({"cp_meanfirst_live_window_avg":1.01, "pressure_drop_spacer_per_m":80000,
                  "pp_pressure_drop_periodic_per_m":50000}, valid=True)
    assert r["constraints"]["a"]["feasible"] is False
    assert r["constraints"]["b"]["feasible"] is None


def test_face_export_masks_and_missing_optional_fields(tmp_path):
    faces = [dict(x=.2,y=0,z=1,area=2,cm=101,jw=1.e-6,wall_shear_pa=.3),
             dict(x=1.2,y=0,z=-1,area=1,cm=105,jw=0)]
    export_window(tmp_path, faces, boundaries=[0,1,2], cells=[1,2], midplane=103, cup=108, bulk_metadata={})
    with np.load(tmp_path / "validation_membrane.npz") as payload:
        assert payload["live_a"].tolist() == [True, True]
        assert payload["live_b"].tolist() == [True, False]
        assert payload["positive_flux"].tolist() == [True, False]
        assert np.isnan(payload["js"]).all()
        assert payload["unit_cell_index"].tolist() == [1, 2]
        assert payload["side"].tolist() == ["top", "bottom"]


def test_wsl_plan_exercises_real_cli_without_writing(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    from mfbo.validation_20261216 import main
    assert main(["plan", "--root", str(tmp_path / CAMPAIGN), "--detailed"]) == 0
    assert not list(tmp_path.iterdir())


def test_init_recovery_has_a_separate_two_job_plan(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    from mfbo.validation_20261216 import main

    assert main(["plan", "--init-recovery", "--detailed"]) == 0
    header, first, second = map(json.loads, capsys.readouterr().out.splitlines())
    assert header["campaign"] == INIT_RECOVERY_CAMPAIGN
    assert header["top_level_records"] == 2
    assert [j["id"] for j in (first, second)] == ["17A", "17B"]
    assert all(INIT_RECOVERY_CAMPAIGN in j["output"] and j["mesh"] == STANDARD
               and j["velocity"] == "0.200" and j["pressure_pa"] == PRESSURE for j in (first, second))
    assert all(j["init_source"].endswith("/" + run)
               for j, run in zip((first, second), ("u0p15_p6M", "u0p25_p6M")))
    active = tmp_path / CAMPAIGN
    with pytest.raises(ValueError):
        workspace(active, campaign=INIT_RECOVERY_CAMPAIGN)
    with pytest.raises(ValueError, match="production campaign"):
        workspace(active / INIT_RECOVERY_CAMPAIGN, campaign=INIT_RECOVERY_CAMPAIGN)
    assert workspace(tmp_path / INIT_RECOVERY_CAMPAIGN, campaign=INIT_RECOVERY_CAMPAIGN) == (
        tmp_path / INIT_RECOVERY_CAMPAIGN)


def test_init_recovery_prepare_and_summary_do_not_touch_production(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    from contextlib import nullcontext
    from mfbo import validation_20261216 as cli

    active = tmp_path / CAMPAIGN
    active.mkdir()
    protected = active / "validation.queue.json"
    protected.write_bytes(b"original sealed queue")
    recovery = tmp_path / INIT_RECOVERY_CAMPAIGN
    monkeypatch.setattr(cli, "host_only", lambda args: (recovery, tmp_path))
    monkeypatch.setattr(cli, "runner_lock", lambda *args: nullcontext())

    def synthetic_preflight(root, source, jobs, **kwargs):
        for j in jobs:
            j["init_source_hashes"] = [j["id"] + "-cas", j["id"] + "-dat"]

    monkeypatch.setattr(cli, "preflight_initialization_recovery", synthetic_preflight)
    assert cli.main(["preflight", "--init-recovery"]) == 0
    assert not recovery.exists()
    assert cli.main(["prepare", "--init-recovery"]) == 0
    sealed = read_object(recovery / "validation.queue.json")
    assert sealed["campaign_id"] == INIT_RECOVERY_CAMPAIGN
    assert [j["init_source_hashes"] for j in sealed["jobs"]] == [
        ["17A-cas", "17A-dat"], ["17B-cas", "17B-dat"],
    ]
    with pytest.raises(Blocked, match="altered configuration"):
        cli.main(["status"])
    assert cli.main(["summarize", "--init-recovery"]) == 0
    assert (recovery / "validation_summary.csv").is_file()
    assert read_object(recovery / "validation_comparisons.json")
    assert protected.read_bytes() == b"original sealed queue"
    assert list(active.iterdir()) == [protected]


def test_transactional_history_restores_without_repeating_evaluation(tmp_path):
    source = json.loads((REPO / "configs/mfbo_3d_experiment.v2.json").read_text())
    source.update(reference_hf_wall_s=HF_SECONDS)
    cfg = tmp_path / "experiment.json"
    cfg.write_text(json.dumps(source), encoding="utf-8")
    config = bo.load_experiment(cfg, repo_root=REPO, data_root=tmp_path, method_override="hf_bo")
    config = replace(config, budget_hf_equivalent=.01, max_sequential=0)
    destination = tmp_path / "search"

    def fake(design, fidelity):
        return bo.PillarOutcome(design.d_p_mm, design.d_h_mm, fidelity, "valid", lmh=24.,
                                cp_average=1.01, dp_per_l=20000, mesh_wall_time_s=2.,
                                solver_wall_time_s=3., extraction_wall_time_s=4.)

    result = bo.run_optimization(config, fake, destination, transactional_history=True)
    assert (destination / "validation_history.json").is_file()
    before = read_object(destination / "validation_history.json")["history"]
    # The atomic snapshot is authoritative even if the convenience history export is interrupted.
    (destination / "history.json").write_text("{", encoding="utf-8")
    def fail_if_repeated(*args):
        pytest.fail(f"Duplicate evaluation: {args}")
    repeat = bo.run_optimization(config, fail_if_repeated, destination, transactional_history=True)
    assert repeat["cumulative_wall_s"] == result["cumulative_wall_s"]
    assert read_object(destination / "validation_history.json")["history"] == before


def test_runner_preserves_completed_work_and_stops_on_disk(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from ro.validation_campaign import DiskBlocked

    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    from mfbo import validation_20261216 as runner
    root = tmp_path / CAMPAIGN
    root.mkdir()
    actions = []

    class SyntheticWorker:
        def __init__(self, root, source, job, attempt, reserve, **kwargs):
            self.job = job

        def run(self):
            actions.append(self.job["id"])
            if self.job["id"] == "2" and actions.count("2") == 1:
                raise DiskBlocked("synthetic reached reserve")
            return {}

    monkeypatch.setattr(runner, "Worker", SyntheticWorker)
    monkeypatch.setattr(runner, "runner_lock", lambda *args: nullcontext())
    monkeypatch.setattr(runner, "disk_check", lambda *args: None)
    queue = {"fingerprint": "synthetic", "inventory": [], "jobs": [
        dict(id=str(i), group="Q1", kind="solve", mesh=STANDARD) for i in (1, 2, 3)
    ]}
    args = SimpleNamespace(resume=False, new_attempt=None, retry_job=None, preferred_free_gib=250., reserve_gib=30.)
    assert runner.run_queue(root, tmp_path, queue, args) == 2
    data = read_object(root / "validation.state.json")
    assert [data["jobs"][i]["status"] for i in ("1","2","3")] == ["completed", "blocked", "pending"]
    args.resume = True
    assert runner.run_queue(root, tmp_path, queue, args) == 0
    assert actions == ["1", "2", "2", "3"]


def test_extract_only_stages_and_removes_only_verified_local_pair(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    from mfbo.validation_20261216 import clean_verified_copy
    from mfbo.validation_worker import safe_copy

    history, _ = create_pair(tmp_path / "campaign_v3", "P_p80_h15")
    m, files, hashes = source_pair(history)
    root = tmp_path / CAMPAIGN
    leaf = root / "jobs/R01/a01/d" / history.relative_to(tmp_path / "campaign_v3")
    for file in files:
        safe_copy(root, file, leaf / file.name)
    clean_verified_copy(root, {"copied_final_cleanup": True, "leaf": str(leaf), "pair_sha256": hashes})
    assert all(p.is_file() for p in files)
    assert not list(leaf.glob("*.h5"))


def test_initialization_materials_require_source_attempt_readback(tmp_path, monkeypatch):
    from ro.validation_campaign import Blocked
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    from mfbo.validation_worker import source_material_states

    with pytest.raises(Blocked, match="log unavailable"):
        source_material_states(tmp_path)
    log = tmp_path / "solver_attempt1.log"
    (tmp_path / "solver_retry_record.json").write_text(
        json.dumps({"attempt_logs": [str(log)]}), encoding="utf-8")
    log.write_text("Mixture density state:\n{'value': 998.2}\n"
                   "Mixture viscosity state:\n{'value': 0.000893}\n"
                   "Mixture mass diffusivity state:\n{'value': 2e-09}\n", encoding="utf-8")
    observed, source = source_material_states(tmp_path)
    assert observed["density"]["value"] == 998.2
    assert source["sha256"] == sha256_file(log)


INIT_HASHES = {
    "17A": (0.15, "4b8798b7f4bce740a4615b54c5c05222c58325d6f86a8c5a11ac3983720d707d"),
    "17B": (0.25, "7e60347d3a05d85f80e176b38f71fd7d13f94032161cc089ab81caae07f47f48"),
}


@pytest.fixture(params=INIT_HASHES)
def initialization_source(request, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    from mfbo.validation_worker import Worker

    job = next(j for j in plan(FIDELITIES) if j["id"] == request.param)
    velocity, udf_hash = INIT_HASHES[job["id"]]
    root = tmp_path / INIT_RECOVERY_CAMPAIGN
    worker = Worker(root, tmp_path, job, root / "jobs" / job["id"] / "a01", 30)
    _, settings, *_ = worker.v3_templates(job)
    leaf = tmp_path / job["init_source"]
    leaf.mkdir(parents=True)
    manifest = dict(family=job["family"], geo_id=job["geo"], mesh_id=STANDARD, run_id=leaf.name,
                    mesh_sha256="test-mesh", convergence_quality="PASS", stop_reason="qoi_converged",
                    iterations_run=1200, u_target_ms=velocity, p_gauge_pa=PRESSURE,
                    udf_version=UDF, analytic_cwall=1, git_head=TRAVEL_HEAD,
                    solver_settings=dict(max_iterations=2000, residual_target=1e-7,
                                         viscous_model="laminar", operating_pressure=101325))
    for ext, field in (("cas", "final_case_sha256"), ("dat", "final_data_sha256")):
        file = leaf / f"{job['geo']}_{leaf.name}_final.{ext}.h5"
        file.write_bytes(ext.encode())
        manifest[field] = sha256_file(file)
    (leaf / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    log = leaf / "solver_attempt1.log"
    log.write_text("Mixture density state:\n{'value': 998.2}\n"
                   "Mixture viscosity state:\n{'value': 0.000893}\n"
                   "Mixture mass diffusivity state:\n{'value': 2e-09}\n", encoding="utf-8")
    (leaf / "solver_retry_record.json").write_text(json.dumps({"attempt_logs": [str(log)]}), encoding="utf-8")
    master = (REPO / "udfs" / UDF).read_bytes()
    assert sha256(master).hexdigest() == UDF_SHA
    # Historical fixture uses an independent, single-literal change to the tracked master.
    historical = master.replace(b"#define U_TARGET                  0.2",
                                f"#define U_TARGET                  {velocity}".encode())
    assert sha256(historical).hexdigest() == udf_hash
    assert patch_case_udf(master, 0, velocity) == historical
    (leaf / UDF).write_bytes(historical)
    return worker, leaf, settings, manifest, historical


def test_initialization_accepts_exact_historical_udf(initialization_source):
    worker, leaf, settings, _, historical = initialization_source
    evidence = worker.initialization_evidence("test-mesh", settings)
    velocity, udf_hash = INIT_HASHES[worker.job["id"]]
    assert evidence["udf_compatibility"] == {
        "master_sha256": UDF_SHA, "source_case_sha256": udf_hash, "target_case_sha256": UDF_SHA,
        "salt_yi_index": 0, "source_velocity_m_s": velocity, "target_velocity_m_s": 0.2,
    }
    assert (leaf / UDF).read_bytes() == historical
    assert not worker.root.exists()


@pytest.mark.parametrize(("old", "new"), [
    (b"2.50e-12", b"3.50e-12"),   # water permeability
    (b"2.50e-8", b"3.50e-8"),     # salt permeability
    (b"4958.0", b"4960.0"),      # osmotic coefficient
    (b"SALT_YI_INDEX   0", b"SALT_YI_INDEX   1"),
    (b"U_TARGET                  ", b"U_TARGET "),
    (b"U_TARGET                  0.", b"U_TARGET                  1."),
    (b"\n", b"\r\n"),
])
def test_initialization_rejects_changed_source_bytes(initialization_source, old, new):
    worker, leaf, settings, _, historical = initialization_source
    changed = historical.replace(old, new, 1)
    assert changed != historical
    (leaf / UDF).write_bytes(changed)
    with pytest.raises(Blocked, match="source UDF bytes differ"):
        worker.initialization_evidence("test-mesh", settings)


def test_initialization_rejects_wrong_master(initialization_source, tmp_path):
    from mfbo.validation_worker import initialization_udf_evidence

    worker, leaf, _, _, historical = initialization_source
    master = tmp_path / UDF
    master.write_bytes(historical)
    with pytest.raises(Blocked, match="master UDF SHA-256 differs"):
        initialization_udf_evidence(master, leaf / UDF, source_velocity=INIT_HASHES[worker.job["id"]][0],
                                    target_velocity=0.2)


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("u_target_ms", 0.2, "source velocity"),
    ("mesh_sha256", "different-mesh", "mesh SHA-256"),
    ("solver_settings", {"max_iterations": 600}, "solver settings"),
    ("analytic_cwall", 0, "solver settings"),
])
def test_initialization_rejects_incompatible_manifest(initialization_source, field, value, reason):
    worker, leaf, settings, manifest, _ = initialization_source
    manifest[field] = value
    (leaf / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(Blocked, match=reason):
        worker.initialization_evidence("test-mesh", settings)


def test_initialization_rejects_swapped_source_run(initialization_source):
    worker, _, settings, _, _ = initialization_source
    other = "17A" if worker.job["id"] == "17B" else "17B"
    worker.job["init_source"] = next(j["init_source"] for j in plan(FIDELITIES) if j["id"] == other)
    with pytest.raises(Blocked, match="source or target identity"):
        worker.initialization_evidence("test-mesh", settings)


def test_initialized_target_rejects_historical_pair_or_udf(initialization_source):
    worker, source, settings, _, historical = initialization_source
    evidence = worker.initialization_evidence("test-mesh", settings)
    leaf = worker.data / "target"
    leaf.mkdir(parents=True)
    (worker.attempt / "initialization.json").write_text(
        json.dumps({**evidence, "target_run": str(leaf)}), encoding="utf-8")
    source_hashes = evidence["source_sha256"]
    target = dict(mesh_sha256="test-mesh", u_target_ms=0.2, p_gauge_pa=PRESSURE, udf_version=UDF,
                  final_case_sha256="new_case", final_data_sha256="new_data",
                  init_from=dict(run_id=source.name, final_case_sha256=source_hashes[0],
                                 final_data_sha256=source_hashes[1]))
    manifest_file = leaf / "manifest.json"
    manifest_file.write_text(json.dumps(target), encoding="utf-8")
    target_udf = leaf / UDF
    target_udf.write_bytes((REPO / "udfs" / UDF).read_bytes())
    worker.verify_initialized_target(leaf, "test-mesh")
    target_udf.write_bytes(historical)
    with pytest.raises(Blocked, match="verified fresh initialization"):
        worker.verify_initialized_target(leaf, "test-mesh")
    target_udf.write_bytes((REPO / "udfs" / UDF).read_bytes())
    target.update(zip(("final_case_sha256", "final_data_sha256"), source_hashes))
    manifest_file.write_text(json.dumps(target), encoding="utf-8")
    with pytest.raises(Blocked, match="verified fresh initialization"):
        worker.verify_initialized_target(leaf, "test-mesh")


def test_target_udf_is_patched_for_target_and_checked_before_compile(initialization_source, tmp_path):
    from helpers import load_solver_code

    worker, leaf, settings, _, historical = initialization_source
    udf = worker.initialization_evidence("test-mesh", settings)["udf_compatibility"]
    solver = load_solver_code("validation_init_target_udf")
    target = tmp_path / "target_udf.c"
    solver.copy_and_patch_udf_to_case_folder(REPO / "udfs" / UDF, target, 0, 0.2)
    solver.verify_validation_init_udf(udf, udf_path=target, salt_yi_index=0, velocity=0.2)
    with pytest.raises(RuntimeError, match="VALIDATION_INIT_INCOMPATIBLE"):
        solver.verify_validation_init_udf(udf, udf_path=target, salt_yi_index=1, velocity=0.2)
    with pytest.raises(RuntimeError, match="VALIDATION_INIT_INCOMPATIBLE"):
        solver.verify_validation_init_udf(udf, udf_path=target, salt_yi_index=0, velocity=udf["source_velocity_m_s"])
    target.write_bytes(historical)
    with pytest.raises(RuntimeError, match="VALIDATION_INIT_INCOMPATIBLE"):
        solver.verify_validation_init_udf(udf, udf_path=target, salt_yi_index=0, velocity=0.2)
    assert (leaf / UDF).read_bytes() == historical
