"""Synthetic data and read-only config checks for the post-thesis campaign."""

from dataclasses import replace
import json
import math
from pathlib import Path
import sys

import numpy as np
import pytest

from ro import mfbo_3d as bo
from ro.validation_analysis import bo_report, factorial, interpolate, response, thesis_check
from ro.validation_campaign import (
    BASE, CAMPAIGN, FINE, HF_SECONDS, STANDARD, TARGET, Unavailable, acceptance,
    contained, original_grid_input, plan, read_object, resolved_sources, source_pair, stored_cp, workspace,
)
from ro.validation_membrane import export_window
from ro.solver_common import sha256_file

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
    root = workspace(tmp_path / CAMPAIGN)
    assert contained(root, root / "jobs" / "1").is_relative_to(root)
    with pytest.raises(ValueError, match="Unsafe"):
        contained(root, root / ".." / "campaign_v3" / "runs")
    with pytest.raises(ValueError, match="overlaps"):
        workspace(tmp_path / "mfbo3d" / CAMPAIGN)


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
