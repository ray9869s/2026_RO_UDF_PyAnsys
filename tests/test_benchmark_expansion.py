"""campaign_v3 benchmark expansion (bx1): plan, read-only preflight, and the runner end to end.

A synthetic ``campaign_v3`` tree holds the 95 existing keys (31 geometries x 5
velocities minus the 60 candidates) with manifests, finals, bound reports,
case-local UDFs, meshes and converted CAD. The Fluent child is replaced by a
fake ``mesh_study_case`` that writes what the real one writes (manifest, final
pair, bound reports, the validation membrane export) or fails the way the host
can fail (license, no output, CFD failure). Nothing launches Fluent.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from helpers import REPO_ROOT
from ro import benchmark_expansion as bx
from ro.campaign_geo_ids import CAMPAIGN_GEO_ID_ORDER, family_for_geo_id
from ro.infrastructure_failure import classify_stage_failure, decode_output
from ro.mesh_spec import read_git_head
from ro.solver_common import sha256_file
from ro.udf_patch import patch_case_udf
from ro.validation_campaign import PRESSURE, STANDARD, UDF, Blocked, atomic_json, read_object
from ro.validation_membrane import export_window

HEAD = read_git_head(REPO_ROOT)
MASTER = (REPO_ROOT / "udfs" / UDF).read_bytes()
BOUNDARIES = [round(i * 0.003, 6) for i in range(11)]      # 10 cells, 2 inlet buffer cells
SPACER_CELLS = list(range(3, 10))                           # 7 active cells after a 2-cell inlet buffer
LEAD = 4
MATERIALS = "Mixture density state:\n{'option': 'user-defined'}\nMixture viscosity state:\n{'value': 0.001}\n" \
            "Mixture mass diffusivity state:\n{'option': 'user-defined'}\n"
LICENSE = ("Connected License Server List: <Shared_Web_License_Server>\n"
           "Unexpected license problem; exiting.\n")
_GEO_CACHE = {}


@pytest.fixture
def bmod(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    from mfbo import benchmark_expansion as module

    return module


# -- synthetic campaign_v3 -----------------------------------------------------------
def mesh_of(geo):
    return bx.AR250_MESH if geo in bx.AR250_GEOMETRIES else STANDARD


def geo_plan(geo):
    """Mesh manifest, planned run fields and solver settings of one geometry (same for every speed)."""
    if geo not in _GEO_CACHE:
        job = dict(id="x", family=family_for_geo_id(geo), geo=geo, mesh=mesh_of(geo), run="u0p2_p6M", velocity="0.20")
        plan = bx.planned_study(job, "/nonexistent/bx1/jobs/x/a01/d")
        pmdb = f"pmdb {geo}".encode()
        mesh_bytes = f"mesh {geo}".encode()
        o = plan["mesh"]
        manifest = dict(geo_id=geo, mesh_id=job["mesh"], family=job["family"], mesh_sha256=hashlib.sha256(mesh_bytes).hexdigest(),
                        max_size_mm=o["m_max"], min_size_mm=o["m_min"], cpg=o["m_cpg"], bl=o["bl_layers"],
                        peel=o["peel_layers"], geometry_sha256=hashlib.sha256(pmdb).hexdigest(),
                        local_proximity=o.get("local_proximity"), local_face_size=o.get("local_face_size"),
                        membrane_bl_y1=o.get("membrane_bl_y1"), bulk_max_size_mm=o.get("bulk_max_size_mm"),
                        mesh_spec_sha256=o["mesh_spec_sha256"], mesh_spec_effective_sha256=o["mesh_spec_effective_sha256"],
                        cell_count=1000, skewness_max=.5, ortho_min=.2, AR_max=100.0, n_buffer_in=2, n_active_cells=7)
        if o.get("spacer_bl_layers") not in (None, o["bl_layers"]):
            manifest["spacer_bl"] = o["spacer_bl_layers"]
        if o.get("wall_spacer_labels") == []:
            manifest["spacer_boundary_layers"] = "skipped"
        if job["mesh"] == bx.AR250_MESH:
            manifest.update(max_aspect_ratio_threshold=250.0, aspect_ratio_gate="hard")
        plan = bx.planned_study(job, "/nonexistent/bx1/jobs/x/a01/d", manifest)
        fields, settings = bx.expected_run_fields(plan, manifest)
        _GEO_CACHE[geo] = dict(pmdb=pmdb, mesh_bytes=mesh_bytes, mesh_manifest=manifest, fields=fields,
                               settings=settings, family=job["family"], mesh=job["mesh"])
    return _GEO_CACHE[geo]


def run_manifest(geo, run, velocity, *, gate="PASS", **changes):
    g = geo_plan(geo)
    excluded = BOUNDARIES[SPACER_CELLS[LEAD] - 1] - BOUNDARIES[SPACER_CELLS[0] - 1]
    window = BOUNDARIES[SPACER_CELLS[-1]] - BOUNDARIES[SPACER_CELLS[LEAD] - 1]
    manifest = dict(
        schema_version=1, family=g["family"], geo_id=geo, mesh_id=g["mesh"], run_id=run, u_target_ms=float(velocity),
        u_mean_ms=None, **g["fields"],
        solver_settings=dict(g["settings"], viscous_state={"model": "laminar"}, discretization_schemes={"p": "second"},
                             turbulent_schmidt_number=None),
        ramp_full_iteration=150, qoi_stop_reports=["lmh", "dp"], cp_monitor_name="cp_window", cp_monitor_scope="window",
        n_lead_excluded=LEAD, excluded_length_m=excluded, window_length_m=window, window_table_version="2026-10-11",
        window_source="geo_id", window_table_mesh_id=g["mesh"], convergence_quality=gate, stop_reason="max_iter_reached",
        iterations_run=2000, git_head=HEAD, continuity_final=1e-5, mass_balance_relative_error=1e-4,
        lmh_relative_difference=1e-4, monitor_trend_last500_lmh=1e-5, monitor_trend_last500_dp=2e-5,
        solver_wall_time_s=3600.0, extraction_wall_time_s=600.0, convergence_quality_failures=[] if gate == "PASS"
        else ["continuity"])
    manifest["solver_settings"].pop("turbulent_schmidt_number")
    manifest.update(changes)
    return manifest


def write_reports(leaf, geo, velocity, manifest, *, membrane=False, cells=None):
    reports = leaf / "post/reports"
    reports.mkdir(parents=True, exist_ok=True)
    dp = 120000.0 * float(velocity)
    (reports / "summary_metrics_wide.csv").write_text(
        "pressure_drop_spacer_per_m,lmh_window_module,lmh_window_exposed,cp_meanfirst_live_window_avg,"
        "cp_meanfirst_live_window_avg_midplane,cpc_window_avg_flux,c_b_cup_window_mol_m3,c_b_window_mol_m3\n"
        f"{dp},{20 + 10 * float(velocity)},{25 + 10 * float(velocity)},1.2,1.25,1.3,600.0,610.0\n", encoding="utf-8")
    atomic_json(reports / "extract_source.json", {k: manifest[k] for k in ("final_case_sha256", "final_data_sha256")})
    atomic_json(reports / "raw_report_values.json", {"derived_values": dict(
        unit_cell_boundary_x_m=BOUNDARIES, spacer_cell_numbers=SPACER_CELLS, n_lead_excluded=LEAD, n_trail_excluded=0,
        spacer_x_in_m=BOUNDARIES[SPACER_CELLS[0] - 1], spacer_x_out_m=BOUNDARIES[SPACER_CELLS[-1]],
        m_in_with_sources=1e-3 * float(velocity))})
    if membrane:
        window = cells or SPACER_CELLS[LEAD:]
        lo, hi = BOUNDARIES[window[0] - 1], BOUNDARIES[window[-1]]
        faces = [dict(x=x, y=0.0, z=z, area=1e-8, cm=600.0 + i, jw=1e-5, y1=2e-6, yi=0.0, js=1e-7, wall_shear_pa=0.5)
                 for i, (x, z) in enumerate((x, z) for x in np.linspace(lo + 1e-4, hi - 1e-4, 9) for z in (-1, 1))]
        export_window(reports, faces, boundaries=BOUNDARIES, cells=window, midplane=610.0, cup=600.0,
                      bulk_metadata={"boundary_cup_mol_m3": []})


def write_leaf(leaf, geo, velocity, *, gate="PASS", membrane=False, cells=None, **changes):
    run = bx.run_id(velocity)
    leaf.mkdir(parents=True, exist_ok=True)
    pair = []
    for ext in ("cas", "dat"):
        path = leaf / f"{geo}_{run}_final.{ext}.h5"
        path.write_bytes(f"{ext} {geo} {run} {leaf.parts[-6:]}".encode())
        pair.append(sha256_file(path))
    manifest = run_manifest(geo, run, velocity, gate=gate, final_case_sha256=pair[0], final_data_sha256=pair[1],
                            **changes)
    atomic_json(leaf / "manifest.json", manifest)
    (leaf / UDF).write_bytes(patch_case_udf(MASTER, 0, float(velocity)))
    log = leaf / f"{geo}__solver_attempt1.log"
    log.write_text("solver output\nHybrid initialization completed.\n" + MATERIALS, encoding="utf-8")
    atomic_json(leaf / "solver_retry_record.json", {"attempt_logs": [str(log)]})
    (leaf / "fluent-1.trn").write_text("iterate\n", encoding="utf-8")
    write_reports(leaf, geo, velocity, manifest, membrane=membrane, cells=cells)
    return manifest


def build_source(tmp_path, monkeypatch, *, skip=(), extra=()):
    """Synthetic C:/ro_data_mfbo: campaign_v3 with the 95 existing keys, meshes, converted CAD."""
    _, campaign_v3 = bx.drivers()

    source = tmp_path.resolve() / "s"
    monkeypatch.setattr(campaign_v3, "GEOMETRY_ROOT", (source / "geometries_pmdb").as_posix())
    monkeypatch.setattr(bx, "MAX_PATH", 1000)   # pytest temp paths are longer than C:/ro_data_mfbo/bx1
    candidates = {(j["geo"], j["run"]) for j in bx.candidate_jobs(include_sin=True)}
    for geo in CAMPAIGN_GEO_ID_ORDER:
        g = geo_plan(geo)
        family, mesh = g["family"], g["mesh"]
        cad = source / "geometries_pmdb" / family / geo
        cad.mkdir(parents=True)
        (cad / f"{geo}.pmdb").write_bytes(g["pmdb"])
        atomic_json(cad / f"{geo}_meta.json", {"geo_id": geo, "status": "converted",
                                                "pmdb_sha256": hashlib.sha256(g["pmdb"]).hexdigest()})
        atomic_json(source / "geometries_pmdb_parity" / geo / "parity.json",
                    {"geo_id": geo, "status": "passed", "passed": True})
        mdir = source / "campaign_v3/meshes" / family / geo / mesh
        mdir.mkdir(parents=True)
        (mdir / f"{geo}_{mesh}.msh.h5").write_bytes(g["mesh_bytes"])
        atomic_json(mdir / "manifest.json", g["mesh_manifest"])
        atomic_json(mdir / "mesh_run_record.json", {"status": "SUCCESS", "bl_height": 0.004})
        (mdir / f"mesh_log_{mesh}.txt").write_text("Boundary layer first height [mm]: 0.004\n", encoding="utf-8")
        for velocity in bx.GRID_VELOCITIES:
            run = bx.run_id(velocity)
            if ((geo, run) in candidates and (geo, run) not in extra) or (geo, run) in skip:
                continue
            write_leaf(source / "campaign_v3/runs" / family / geo / mesh / run, geo, velocity)
    return source


def tree_fingerprint(root):
    rows = []
    for path in sorted(Path(root).rglob("*")):
        info = path.lstat()
        rows.append((path.relative_to(root).as_posix(), info.st_size, info.st_mtime_ns,
                     sha256_file(path) if path.is_file() else None))
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def args(**overrides):
    base = dict(include_sin=False, reserve_gib=0.0, preferred_free_gib=0.001, verify_final_hashes=False, only=None,
                resume=False, retry_job=None, confirm_production=True, approve=False)
    return SimpleNamespace(**{**base, **overrides})


def preflight(source, **kwargs):
    return bx.preflight_inputs(source, source / "bx1", include_sin=kwargs.pop("include_sin", False), reserve_gib=80,
                               **kwargs)


# -- plan --------------------------------------------------------------------------------
def test_plan_is_the_36_non_sinusoidal_keys_and_sin_only_on_request():
    jobs = bx.candidate_jobs()
    assert len(jobs) == 36 and [j["id"] for j in jobs] == [f"b{i:02d}" for i in range(1, 37)]
    assert {j["family"] for j in jobs} == {"pillar", "ml", "diamond"}
    assert jobs[0]["trial"] and (jobs[0]["geo"], jobs[0]["velocity"], jobs[0]["run"]) == ("P_p80_h00", "0.05", "u0p05_p6M")
    assert not any(j["trial"] for j in jobs[1:])
    every = bx.candidate_jobs(include_sin=True)
    assert len(every) == 60 and [j["family"] for j in every[36:]] == ["sin"] * 24
    assert len({(j["geo"], j["run"]) for j in every}) == 60 and len(bx.grid_keys()) == 155
    assert {j["geo"] for j in every if j["mesh"] == bx.AR250_MESH} == set(bx.AR250_GEOMETRIES)
    assert all(j["mesh"] == bx.AR250_MESH for j in every if j["geo"] == "D1225_a30")
    assert all(j["pressure_pa"] == PRESSURE for j in every)
    assert bx.candidate_problems() == []


@pytest.mark.parametrize("row,match", [
    ((61, 6, "pillar", "P_p80_h00", "0.05", "standard", 1.0, 1.0), "duplicate candidate"),
    ((61, 5, "diamond", "D1225_a30", "0.10", "standard", 1.0, 1.0), "must use ar250"),
    ((61, 5, "diamond", "D1225_a45", "0.30", "standard", 1.0, 1.0), "outside the grid"),
])
def test_a_bad_candidate_table_is_refused(monkeypatch, row, match):
    monkeypatch.setattr(bx, "CANDIDATES", bx.CANDIDATES + (row,))
    assert any(match in p for p in bx.candidate_problems())
    with pytest.raises(ValueError, match=match):
        bx.candidate_jobs()


def test_the_solve_is_the_campaign_v3_command_and_never_meshes(tmp_path):
    jobs = {j["id"]: j for j in bx.candidate_jobs(include_sin=True)}
    data = tmp_path / "bx1/jobs/b01/a01/d"
    argv = bx.study_argv(jobs["b01"], data, python="py")
    assert argv[:2] == ["py", "scripts/mfbo/mesh_study_case.py"]
    assert "--require-mesh" in argv and "--reuse-mesh" not in argv and "--mesh-only" not in argv
    assert argv[argv.index("--data-root") + 1] == data.as_posix()
    for flag, value in (("--geo-id", "P_p80_h00"), ("--case", "u0p05_p6M"), ("--convergence-profile", "campaign_v3"),
                        ("--max-iterations", "2000"), ("--checkpoint-every", "200"), ("--bulk-max-size", "0.034"),
                        ("--max-prism-aspect-ratio", "250"), ("--geometry-suffix", ".pmdb")):
        assert argv[argv.index(flag) + 1] == value
    assert not {"--cp-live", "--init-from", "--resume", "--continue-iterations", "--max-aspect-ratio"} & set(argv)
    contact = bx.study_argv(jobs["b31"], data, python="py", resume=True)
    assert contact[contact.index("--max-aspect-ratio") + 1] == "250" and "--max-prism-aspect-ratio" not in contact
    assert contact[-1] == "--resume"
    plan = bx.planned_study(jobs["b31"], data)
    assert plan["mesh"]["mesh_id"] == bx.AR250_MESH and plan["solver"]["inlet_velocity_value"] == 0.05
    assert bx.template_difference(jobs["b01"], "u0p2_p6M") == ["case_name", "inlet_velocity_value", "run_id"]


@pytest.mark.parametrize("jid", ["b01", "b31"])
def test_planned_settings_equal_what_mesh_study_case_launches(tmp_path, monkeypatch, bmod, jid):
    """The replica of mesh_study_case's override building is checked against the real main."""
    driver, campaign_v3 = bx.drivers()

    job = next(j for j in bx.candidate_jobs(include_sin=True) if j["id"] == jid)
    source = tmp_path.resolve() / "s"
    monkeypatch.setattr(campaign_v3, "GEOMETRY_ROOT", (source / "geometries_pmdb").as_posix())
    g = geo_plan(job["geo"])
    cad = source / "geometries_pmdb" / job["family"] / job["geo"]
    cad.mkdir(parents=True)
    (cad / f"{job['geo']}.pmdb").write_bytes(g["pmdb"])
    atomic_json(cad / f"{job['geo']}_meta.json", {"status": "converted", "pmdb_sha256": hashlib.sha256(g["pmdb"]).hexdigest()})
    atomic_json(source / "geometries_pmdb_parity" / job["geo"] / "parity.json",
                {"geo_id": job["geo"], "status": "passed", "passed": True})
    data = tmp_path.resolve() / "d"
    mesh = data / "meshes" / job["family"] / job["geo"] / job["mesh"]
    mesh.mkdir(parents=True)
    atomic_json(mesh / "manifest.json", g["mesh_manifest"])
    atomic_json(mesh / "mesh_run_record.json", {"status": "SUCCESS", "bl_height": 0.004})
    seen = {}

    def solver(overrides, data_root, run_directory, **kwargs):
        seen["solver"] = dict(overrides)
        run_directory.mkdir(parents=True)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(driver, "launch_meshing", lambda *a, **k: pytest.fail("meshing must not run"))
    monkeypatch.setattr(driver.campaign, "launch_solver", solver)
    monkeypatch.setattr(driver, "extract_and_validate", lambda *a, **k: 0)
    monkeypatch.setattr(driver, "print_study_report", lambda report: None)
    monkeypatch.setattr(driver, "study_report", lambda *a: {})
    monkeypatch.delenv("RO_DATA_ROOT", raising=False)
    assert driver.main(bx.study_argv(job, data)[2:]) == 0
    planned = bx.planned_study(job, data, g["mesh_manifest"])["solver"]
    assert seen["solver"] == planned


# -- preflight ---------------------------------------------------------------------------------
def test_preflight_passes_on_the_audited_inventory_and_writes_nothing(tmp_path, monkeypatch):
    source = build_source(tmp_path, monkeypatch)
    before = tree_fingerprint(source)
    found = preflight(source)
    assert found["problems"] == []
    inv = found["inventory"]
    assert (inv["existing_keys"], inv["geometries"], inv["grid"]) == (95, 31, 155)
    assert len(inv["missing_keys"]) == 60 and len(inv["selected"]) == 36
    assert len(found["jobs"]) == 36 and found["trial"] == "b01"
    assert found["path_budget"]["passed"] and found["disk"]["need_gib"] > 80
    assert {"retained_gib", "staged_mesh_gib", "peak_transient_gib", "failed_retry_gib"} <= set(found["disk"])
    assert all(e["ok"] for e in found["case_udfs"].values())
    assert [r["head"] for r in found["revisions"]] == [HEAD] and found["revisions"][0]["problems"] == []
    assert found["settings"]["b01"]["references"][0]["source_id"].endswith("P_p80_h00/" + STANDARD + "/u0p2_p6M")
    assert found["meshes"]["b31"]["mesh_sha256"] == geo_plan("D1225_a30")["mesh_manifest"]["mesh_sha256"]
    assert tree_fingerprint(source) == before
    assert not (source / "bx1").exists()
    with_sin = preflight(source, include_sin=True)
    assert with_sin["problems"] == [] and len(with_sin["jobs"]) == 60


def test_inventory_separates_missing_failed_and_partial_keys(tmp_path, monkeypatch):
    source = build_source(tmp_path, monkeypatch)
    runs = source / "campaign_v3/runs"
    partial = runs / "pillar/P_p80_h15" / STANDARD / "u0p1_p6M"
    (partial / "post/reports/extract_source.json").unlink()
    failed = runs / "ml/M_c267" / STANDARD / "u0p1_p6M"
    for f in failed.glob("*_final.*.h5"):
        f.unlink()
    atomic_json(failed / "manifest.json", {**read_object(failed / "manifest.json"), "stop_reason": "solver_failed"})
    found = preflight(source)
    inv = found["inventory"]
    assert inv["existing_keys"] == 95 and inv["leaf_status"] == {"complete": 93, "partial": 1, "failed": 1}
    assert set(inv["partial_or_failed_keys"]) == {"P_p80_h15/u0p1_p6M", "M_c267/u0p1_p6M"}


@pytest.mark.parametrize("change,match", [
    ("candidate_exists", "already has a campaign_v3 leaf"),
    ("key_missing", "is not in the candidate table"),
    ("aside", "moved-aside leaf"),
    ("wrong_velocity", "does not give run id"),
])
def test_unconfirmed_duplicates_or_identity_errors_block(tmp_path, monkeypatch, change, match):
    if change == "candidate_exists":
        source = build_source(tmp_path, monkeypatch, extra={("P_p80_h00", "u0p05_p6M")})
    elif change == "key_missing":
        source = build_source(tmp_path, monkeypatch, skip={("P_p80_h15", "u0p1_p6M")})
    else:
        source = build_source(tmp_path, monkeypatch)
    if change == "aside":
        (source / "campaign_v3/runs/pillar/P_p80_h00" / STANDARD / "u0p05_p6M.prev_20261201T000000Z").mkdir()
    if change == "wrong_velocity":
        leaf = source / "campaign_v3/runs/pillar/P_p80_h15" / STANDARD / "u0p1_p6M"
        atomic_json(leaf / "manifest.json", {**read_object(leaf / "manifest.json"), "u_target_ms": 0.12})
    assert any(match in p for p in preflight(source)["problems"])


@pytest.mark.parametrize("change,match", [
    ("mesh_bytes", "Mesh file SHA-256 differs"),
    ("residual", "solver_settings.residual_target"),
    ("profile", "qoi_stop_criterion"),
    ("udf_missing", "case-local UDF missing"),
    ("udf_patched", "bytes differ from the independent patch"),
    ("unknown_head", "is not in this repository"),
    ("parity", "Parity record did not pass"),
    ("bms020_reference", "no complete existing leaf"),
])
def test_wrong_hash_setting_udf_or_revision_blocks(tmp_path, monkeypatch, change, match):
    source = build_source(tmp_path, monkeypatch)
    ref = source / "campaign_v3/runs/pillar/P_p80_h00" / STANDARD / "u0p2_p6M"
    manifest = read_object(ref / "manifest.json")
    if change == "mesh_bytes":
        (source / "campaign_v3/meshes/pillar/P_p80_h00" / STANDARD / f"P_p80_h00_{STANDARD}.msh.h5").write_bytes(b"x")
    elif change == "residual":
        atomic_json(ref / "manifest.json", {**manifest, "solver_settings": {**manifest["solver_settings"],
                                                                            "residual_target": 1e-6}})
    elif change == "profile":
        atomic_json(ref / "manifest.json", {**manifest, "qoi_stop_criterion": 1e-3})
    elif change == "udf_missing":
        (ref / UDF).unlink()
    elif change == "udf_patched":
        (ref / UDF).write_bytes(patch_case_udf(MASTER, 0, 0.3))   # patched for another velocity
    elif change == "unknown_head":
        atomic_json(ref / "manifest.json", {**manifest, "git_head": "f" * 40})
    elif change == "parity":
        atomic_json(source / "geometries_pmdb_parity/P_p80_h00/parity.json", {"geo_id": "P_p80_h00", "status": "failed"})
    elif change == "bms020_reference":
        directory = source / "campaign_v3/runs/ml/M_c400"
        for leaf in directory.glob(f"{STANDARD}/*"):
            leaf.rename(leaf.with_name(leaf.name + ".prev_20261201T000000Z"))
    assert any(match in p for p in preflight(source)["problems"]), preflight(source)["problems"][:5]


def test_validation_solves_at_a_candidate_condition_block_but_extracts_do_not(tmp_path, monkeypatch):
    source = build_source(tmp_path, monkeypatch)
    root = source / "validation_20261216"
    jobs = [dict(id="9", group="Q2", kind="solve", family="pillar", geo="P_p80_h00", velocity="0.050",
                 pressure_pa=PRESSURE, mesh=STANDARD, run="u0p05_p6M"),
            dict(id="21", group="Q4", kind="solve", family="pillar", geo="P_p60_h30", velocity="0.25",
                 pressure_pa=PRESSURE, mesh=STANDARD.removesuffix("034") + "020", run="u0p25_p6M"),
            dict(id="R01", group="R", kind="historical_extract", geo="P_p60_h00", velocity=0.05, mesh=STANDARD)]
    atomic_json(root / "validation.queue.json", {"jobs": jobs})
    atomic_json(root / "validation.state.json", {"jobs": {"9": {"status": "failed"}}})
    found = preflight(source)
    overlap = found["validation_overlap"]
    assert [d["candidate"] for d in overlap["duplicates"]] == ["b01"]
    assert [r["candidate"] for r in overlap["related"]] == ["b10"]
    assert any("was already solved in validation_20261216 job 9" in p for p in found["problems"])


def test_a_path_over_the_windows_limit_blocks(tmp_path, monkeypatch):
    source = build_source(tmp_path, monkeypatch)
    baseline = preflight(source)["path_budget"]["checks"]
    monkeypatch.setattr(bx, "MAX_PATH", max(c["predicted"] for c in baseline))
    assert preflight(source)["path_budget"]["passed"]
    ref = source / "campaign_v3/runs/pillar/P_p80_h00" / STANDARD / "u0p2_p6M"
    deep = ref / "libudf" / ("x" * 90)
    deep.mkdir(parents=True)
    (deep / "z.obj").write_bytes(b"")
    found = preflight(source)
    assert any(p.startswith("path too long") and "b01" in p for p in found["problems"])


# -- runner -----------------------------------------------------------------------------------
class CleanWatch:
    def __init__(self, markers):
        self.markers = markers

    def start(self):
        return self

    def attach(self, proc):
        pass

    def finish(self):
        return {"owned_left": [], "killed": [], "survivors": [], "unproven": [], "listing_errors": [],
                "poll_errors": [], "verified": True}


class FakeStudy:
    """Stands in for ``mesh_study_case.py``: writes what the real command writes, or fails like the host."""

    def __init__(self):
        self.calls = []
        self.behaviour = {}

    def __call__(self, argv, *, timeout_s, on_start=None, cwd=None, env=None, stdout=None, stderr=None):
        value = {argv[i]: argv[i + 1] for i in range(1, len(argv) - 1) if argv[i].startswith("--")}
        geo, run, data = value["--geo-id"], value["--case"], Path(value["--data-root"])
        assert env["RO_VALIDATION_MEMBRANE"] == "1" and Path(env["RO_DATA_ROOT"]) == data
        assert "--require-mesh" in argv and "--reuse-mesh" not in argv
        mesh = bx.AR250_MESH if "--max-aspect-ratio" in argv else STANDARD
        velocity = next(j["velocity"] for j in bx.candidate_jobs(include_sin=True) if j["geo"] == geo and j["run"] == run)
        family = family_for_geo_id(geo)
        leaf = data / "runs" / family / geo / mesh / run
        mode = "resume" if "--resume" in argv else "fresh"
        self.calls.append((geo, run, mode, data.parents[1].name))
        if on_start:
            on_start(SimpleNamespace(pid=4242))
        behaviour = self.behaviour.get((geo, run), [])
        action = behaviour.pop(0) if behaviour else "ok"
        assert (data / "meshes" / family / geo / mesh / f"{geo}_{mesh}.msh.h5").is_file()
        if action == "license":
            stdout.write(LICENSE.encode())
            return 1, False
        if action == "no_output":
            stdout.write(b"Traceback: ValueError: Refusing to reuse mesh leaf\n")
            return 1, False
        if action == "cfd_fail":
            leaf.mkdir(parents=True, exist_ok=True)
            (leaf / "fluent-1.trn").write_text("Divergence detected in AMG solver\n", encoding="utf-8")
            return 1, False
        if action == "interrupt_after_final":
            write_leaf(leaf, geo, velocity)
            for f in (leaf / "post").rglob("*"):
                if f.is_file():
                    f.unlink()
            raise KeyboardInterrupt
        if mode == "resume" and all((leaf / f"{geo}_{run}_final.{e}.h5").is_file() for e in ("cas", "dat")):
            manifest = read_object(leaf / "manifest.json")
            write_reports(leaf, geo, velocity, manifest, membrane=True)
            return 0, False
        changes = {"gate": "FAIL"} if action == "gate_fail" else {}
        if action == "bad_setting":
            changes["residual_target_override"] = True
        manifest = write_leaf(leaf, geo, velocity, membrane=True, gate=changes.pop("gate", "PASS"),
                              cells=SPACER_CELLS[LEAD - 1:] if action == "one_buffer" else None)
        if changes.get("residual_target_override"):
            manifest["solver_settings"]["residual_target"] = 1e-6
            atomic_json(leaf / "manifest.json", manifest)
        return 0, False


@pytest.fixture
def bench(tmp_path, monkeypatch, bmod):
    source = build_source(tmp_path, monkeypatch)
    fake = FakeStudy()
    monkeypatch.setattr(bmod.job_queue, "_run_with_timeout", fake)
    monkeypatch.setattr(bmod, "process_watch", CleanWatch)
    monkeypatch.setattr(bmod, "LOCK", lambda root, name: contextlib.nullcontext())
    monkeypatch.setattr(bmod.job_queue, "require_no_live_fluent", lambda job: None)
    monkeypatch.setattr(bmod, "free_gib", lambda root: 1e6)
    paths = lambda a: bmod.checked_paths(str(source / "bx1"), str(source))  # noqa: E731
    original = tree_fingerprint(source)

    def main(*argv):
        return bmod.main(list(argv) + ["--reserve-gib", "0", "--preferred-free-gib", "0.001"], paths=paths)

    return SimpleNamespace(source=source, root=source / "bx1", fake=fake, main=main, original=original,
                           v3=lambda: tree_fingerprint(source / "campaign_v3"))


def state(bench):
    return read_object(bench.root / "validation.state.json")["jobs"]


def prepared(bench, *flags):
    assert bench.main("prepare", *flags) == 0
    return read_object(bench.root / "validation.queue.json")


def test_prepare_refuses_any_problem_and_creates_nothing(bench):
    (bench.source / "campaign_v3/meshes/pillar/P_p80_h00" / STANDARD / f"P_p80_h00_{STANDARD}.msh.h5").write_bytes(b"x")
    with pytest.raises(Blocked, match="nothing prepared"):
        bench.main("prepare")
    assert not bench.root.exists()


def test_trial_alone_then_review_then_the_remaining_35(bench, bmod, capsys):
    v3 = bench.v3()
    queue = prepared(bench)
    assert len(queue["jobs"]) == 36 and queue["trial"] == "b01" and queue["include_sin"] is False
    with pytest.raises(Blocked, match="single trial first"):
        bench.main("run", "--confirm-production")
    with pytest.raises(Blocked, match="single trial first"):
        bench.main("run", "--confirm-production", "--only", "b02")
    with pytest.raises(Blocked, match="--confirm-production"):
        bench.main("run", "--only", "b01")
    assert bench.main("run", "--confirm-production", "--only", "b01") == 0
    assert [c[:3] for c in bench.fake.calls] == [("P_p80_h00", "u0p05_p6M", "fresh")]
    jobs = state(bench)
    assert jobs["b01"]["status"] == "completed" and jobs["b01"]["quality"] == "pass"
    assert all(jobs[j]["status"] == "pending" for j in jobs if j != "b01")
    receipt = read_object(bench.root / jobs["b01"]["result"])
    assert receipt["checks_passed"] and {c["name"] for c in receipt["checks"]} >= {
        "case_udf", "settings_vs_existing", "material_readbacks", "window_layout", "inlet_flow_scaling", "mesh_sha256",
        "initialization"}
    layout = next(c for c in receipt["checks"] if c["name"] == "window_layout")["detail"]
    assert layout["evaluation_cells"] == [7, 8, 9] and layout["crop_x_min_m"] == BOUNDARIES[6]
    assert receipt["metrics"]["areas"]["window_m2"] > 0 and receipt["metrics"]["bulk"]["cup_massavg"] == 600.0
    assert bench.main("review-trial") == 0
    assert "TRIAL_REVIEW" in capsys.readouterr().out and not (bench.root / "trial_review.json").exists()
    assert bench.main("review-trial", "--approve") == 0
    assert bench.main("run", "--confirm-production") == 0
    jobs = state(bench)
    assert all(e["status"] == "completed" for e in jobs.values())
    assert len(bench.fake.calls) == 36 and [c[0] for c in bench.fake.calls].count("P_p80_h00") == 2
    assert bench.fake.calls.count(("P_p80_h00", "u0p05_p6M", "fresh", "b01")) == 1   # trial reused, not solved again
    summary = read_object(bench.root / "benchmark_expansion_summary.json")
    assert sorted(summary["categories"]["accepted"]) == sorted(jobs)
    assert bench.v3() == v3 and not (bench.source / "campaign_v3" / "bx1").exists()
    # A second run re-hashes every receipt and starts nothing.
    assert bench.main("run", "--confirm-production") == 0 and len(bench.fake.calls) == 36


def test_trial_with_failed_quality_cannot_be_approved(bench):
    prepared(bench)
    bench.fake.behaviour[("P_p80_h00", "u0p05_p6M")] = ["gate_fail"]
    assert bench.main("run", "--confirm-production", "--only", "b01") == 0
    assert state(bench)["b01"]["quality"] == "hold"
    assert bench.main("review-trial", "--approve") == 1
    assert not (bench.root / "trial_review.json").exists()
    with pytest.raises(Blocked, match="single trial first"):
        bench.main("run", "--confirm-production")


def approve_trial(bench):
    prepared(bench)
    assert bench.main("run", "--confirm-production", "--only", "b01") == 0
    assert bench.main("review-trial", "--approve") == 0


def test_quality_hold_is_kept_apart_and_the_queue_continues(bench):
    approve_trial(bench)
    bench.fake.behaviour[("P_p100_h30", "u0p05_p6M")] = ["gate_fail"]
    assert bench.main("run", "--confirm-production") == 0
    jobs = state(bench)
    assert jobs["b02"]["status"] == "completed" and jobs["b02"]["quality"] == "hold"
    summary = read_object(bench.root / "benchmark_expansion_summary.json")
    assert summary["categories"]["quality_hold"] == ["b02"] and len(summary["categories"]["accepted"]) == 35


def test_license_failure_stops_the_queue_records_nothing_and_resumes_in_a_new_attempt(bench):
    approve_trial(bench)
    bench.fake.behaviour[("P_p100_h30", "u0p05_p6M")] = ["license"]
    assert bench.main("run", "--confirm-production") == 2
    jobs = state(bench)
    assert jobs["b02"]["status"] == "blocked" and jobs["b02"]["failure_class"] == "infrastructure"
    assert jobs["b03"]["status"] == "pending" and not jobs["b02"].get("result")
    evidence = read_object(bench.root / "jobs/b02/a01/infrastructure_failure.json")
    assert evidence["kind"] == "infrastructure" and evidence["signatures"][0]["signature"] == "license_unexpected_problem"
    calls = len(bench.fake.calls)
    assert bench.main("run", "--confirm-production") == 2 and len(bench.fake.calls) == calls   # blocked needs --resume
    assert bench.main("run", "--confirm-production", "--resume") == 0
    jobs = state(bench)
    assert jobs["b02"]["status"] == "completed" and jobs["b02"]["attempt"] == "a02"
    assert (bench.root / "jobs/b02/a01/infrastructure_failure.json").is_file()


def test_unproven_process_blocks_and_nothing_is_killed(bench, bmod, monkeypatch):
    approve_trial(bench)

    class Unproven(CleanWatch):
        def finish(self):
            return {**super().finish(), "verified": False,
                    "unproven": [{"pid": 77, "ppid": 1, "name": "fl_mpi2510.exe", "created": "x"}]}

    monkeypatch.setattr(bmod, "process_watch", Unproven)
    assert bench.main("run", "--confirm-production") == 2
    jobs = state(bench)
    assert jobs["b02"]["status"] == "blocked" and jobs["b02"]["failure_class"] == "infrastructure"
    assert "unproven ownership" in jobs["b02"]["reason"] and jobs["b03"]["status"] == "pending"


@pytest.mark.parametrize("action,status,cls,continues", [
    ("no_output", "blocked", "infrastructure_ambiguous", False),
    ("cfd_fail", "failed", "cfd_stage", True),
    ("bad_setting", "blocked", "verification", False),
    ("one_buffer", "blocked", "verification", False),
])
def test_stage_failures_are_classified(bench, action, status, cls, continues):
    approve_trial(bench)
    bench.fake.behaviour[("P_p100_h30", "u0p05_p6M")] = [action]
    assert bench.main("run", "--confirm-production") == 2
    jobs = state(bench)
    assert (jobs["b02"]["status"], jobs["b02"]["failure_class"]) == (status, cls)
    assert (jobs["b03"]["status"] == "completed") is continues


def test_interrupted_final_pair_is_extracted_without_solving_again(bench):
    approve_trial(bench)
    bench.fake.behaviour[("P_p100_h30", "u0p05_p6M")] = ["interrupt_after_final"]
    assert bench.main("run", "--confirm-production") == 2
    assert state(bench)["b02"]["status"] == "interrupted"
    with pytest.raises(Blocked, match="Interrupted queue"):
        bench.main("run", "--confirm-production")
    assert bench.main("run", "--confirm-production", "--resume") == 0
    calls = [c for c in bench.fake.calls if c[0] == "P_p100_h30" and c[1] == "u0p05_p6M"]
    assert [c[2:] for c in calls] == [("fresh", "b02"), ("resume", "b02")]
    receipt = read_object(bench.root / state(bench)["b02"]["result"])
    assert receipt["modes"] == ["fresh", "extract"] and state(bench)["b02"]["attempt"] == "a01"


def test_changed_receipt_or_evidence_blocks(bench):
    approve_trial(bench)
    assert bench.main("run", "--confirm-production", "--only", "b02") == 0
    npz = bench.root / "jobs/b02/a01/d/runs/pillar/P_p100_h30" / STANDARD / "u0p05_p6M/post/reports/validation_membrane.npz"
    npz.write_bytes(npz.read_bytes() + b"x")
    assert bench.main("run", "--confirm-production") == 2
    assert state(bench)["b02"]["status"] == "blocked" and state(bench)["b02"]["failure_class"] == "receipt"
    ref = bench.source / "campaign_v3/runs/pillar/P_p60_h00" / STANDARD / "u0p2_p6M/manifest.json"
    atomic_json(ref, {**read_object(ref), "processor_count": 32})
    with pytest.raises(Blocked, match="evidence changed after preparation"):
        bench.main("run", "--confirm-production", "--resume")


def test_disk_shortfall_blocks_before_the_stage(bench, bmod, monkeypatch):
    approve_trial(bench)
    monkeypatch.setattr(bmod.bx, "job_stage_need_gib", lambda disk, jid: 1e9)
    assert bench.main("run", "--confirm-production") == 2
    assert state(bench)["b02"]["failure_class"] == "disk" and len(bench.fake.calls) == 1


def test_sinusoidal_keys_run_only_when_prepared_with_them(bench):
    queue = prepared(bench, "--include-sin")
    assert len(queue["jobs"]) == 60 and queue["jobs"][-1]["geo"] == "S_a193_l1733"
    assert queue["jobs"][-1]["mesh"] == bx.AR250_MESH


def test_stop_file_and_root_guards(bench, bmod, tmp_path):
    approve_trial(bench)
    (bench.root / "STOP").write_text("", encoding="utf-8")
    assert bench.main("run", "--confirm-production") == 0 and len(bench.fake.calls) == 1
    with pytest.raises(ValueError):
        bmod.checked_paths(str(bench.source / "campaign_v3" / "bx1"), str(bench.source))
    with pytest.raises(ValueError, match="direct child"):
        bmod.checked_paths(str(tmp_path.resolve() / "elsewhere" / "bx1"), str(bench.source))


def test_utf16_and_cp949_logs_still_show_a_license_failure(tmp_path):
    for name, data in (("u16.log", LICENSE.encode("utf-16")), ("u16le.log", LICENSE.encode("utf-16-le")),
                       ("cp949.log", "한글 출력\n".encode("cp949") + LICENSE.encode())):
        path = tmp_path / name
        path.write_bytes(data)
        found = classify_stage_failure([path], returncode=1)
        assert found and found["kind"] == "infrastructure", name
    assert "Unexpected license problem" in decode_output(LICENSE.encode("utf-16-le"))


def test_plan_runs_on_wsl_without_touching_disk(bmod, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert bmod.main(["plan"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("bx1: 36 keys") and "b01" in out and "TRIAL" in out and "S_a" not in out
    assert list(tmp_path.iterdir()) == []
    if os.name != "nt":
        with pytest.raises(ValueError, match="Only the plan command runs on WSL"):
            bmod.main(["preflight"])
