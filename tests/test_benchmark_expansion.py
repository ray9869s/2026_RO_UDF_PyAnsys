"""campaign_v3 benchmark expansion (bx1): plan, read-only preflight, and the runner end to end.

A synthetic ``campaign_v3`` tree holds the 95 existing keys (31 geometries x 5
velocities minus the 60 candidates) with manifests, finals, bound reports,
case-local UDFs, meshes and converted CAD. The Fluent child is replaced by a
fake ``mesh_study_case`` that writes what the real one writes (manifest, final
pair, bound reports, the validation membrane export) or fails the way the host
can fail (license, no output, CFD failure). Nothing launches Fluent.
"""

from __future__ import annotations

import collections
import contextlib
import copy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from helpers import REPO_ROOT, load_solver_code
from ro import benchmark_expansion as bx
from ro.campaign_geo_ids import CAMPAIGN_GEO_ID_ORDER, family_for_geo_id
from ro.infrastructure_failure import classify_stage_failure, decode_output
from ro.mesh_spec import read_git_head
from ro.solve_checkpoint import checkpoint_case_path, checkpoint_data_path
from ro.solver_common import sha256_file
from ro.udf_patch import patch_case_udf
from ro.validation_campaign import PRESSURE, STANDARD, UDF, Blocked, atomic_json, read_object
from ro.validation_membrane import export_window

HEAD = read_git_head(REPO_ROOT)
MASTER = (REPO_ROOT / "udfs" / UDF).read_bytes()
WINDOW_TABLE = json.loads((REPO_ROOT / "configs/evaluation_window_table.json").read_text(encoding="utf-8"))
# Case-local UDF digests per target velocity: the solver's patch of the master, as audited on the
# server for all 95 existing leaves (2026-12-31 Stage 0: 69668a501, e140193e2, 4b8798b7f, a744d829a, 7e60347d3).
AUDITED_CASE_UDF = {
    0.05: "69668a5010287a8c16b0fbccad49974b0de29b19fb6ae129d21e7b63ba5e2c8d",
    0.10: "e140193e25586f7eb596c89aaf8fec8f8a72f76b0d177126ab4d78697a3a3077",
    0.15: "4b8798b7f4bce740a4615b54c5c05222c58325d6f86a8c5a11ac3983720d707d",
    0.20: "a744d829a08b5ea4778979d72a8d50df7f3cd65bf779ced231a9042779b6dffe",
    0.25: "7e60347d3a05d85f80e176b38f71fd7d13f94032161cc089ab81caae07f47f48",
}
# Existing leaves whose newest attempt log lacks the fresh-initialization line, and the two
# u0p2 leaves initialised from u0p1 (Stage 0).
NO_FRESH_MARKER = {"D0817_a60", "D1225_a30", "D2450_a30", "S_a193_l6930"}
INIT_FROM = {("D1225_a30", "u0p2_p6M"), ("D2450_a30", "u0p2_p6M")}
# Stage 1 (2026-12-31): what the existing manifests record. The standard meshes predate
# mesh_spec_effective_sha256 while runs since 3c7cf47 record it; 0.20 m/s was solved with cp_window in
# the stop (before 430bf9b); three continued leaves carry a chunk target as their cap, and the stopped
# continue of D2450_a60 left no stop fields.
EFFECTIVE_SHA = "6832b3e5ca66182f8b408b242a10783661cc5ac82a6bb0a0d2aefa4cc448e2c2"
REV_CP_STOP = "ae98e7c9c95e2a3efd56bd045f26d0a29354cfc2"
REV_INIT_FROM = "9e3623664f78f1dfe187bdd83c39f2fc9e190927"
REV_U010_U015 = "8cdc3b701beebe9bd5f0c2dccc72484987e643a9"
REV_U005_U025 = "eb5e8cba5a0f47f786409362a26487692735a0a7"
CAP_2500 = {"D1225_a45", "D1225_a60", "D2450_a60"}
CONTINUE = {"start": 2000, "target": 4000, "continue_every": 500,
            "chunks": [{"iterations": 2500, "stop_reason": "max_iter_reached"}]}


def as_audited(geo, run, manifest):
    """One existing manifest as the server holds it, from the plan-shaped one."""
    m = copy.deepcopy(manifest)
    m["git_head"] = {"u0p1_p6M": REV_U010_U015, "u0p15_p6M": REV_U010_U015}.get(run, REV_U005_U025)
    if run != "u0p2_p6M":
        return m
    if (geo, run) in INIT_FROM:
        return {**m, "git_head": REV_INIT_FROM}
    if geo in bx.AR250_GEOMETRIES:
        return {**m, "git_head": REV_U010_U015}
    m.update(git_head=REV_CP_STOP, qoi_stop_include_cp=True, qoi_stop_reports=[*bx.STOP_REPORTS, "cp_window"])
    m.pop("mesh_spec_effective_sha256")
    if geo in CAP_2500:
        m["solver_settings_attempts"] = [{"solver_attempt_id": "first", "solver_settings": dict(m["solver_settings"])}]
        m["solver_settings"]["max_iterations"] = 2500
        m.update(iterations_run=2500, **{"continue": copy.deepcopy(CONTINUE)})
    if geo == "D2450_a60":
        for key in ("qoi_initial_values_to_ignore", "qoi_previous_values_to_consider", "qoi_stop_criterion",
                    "qoi_stop_include_cp", "qoi_window_after_ramp", "qoi_stop_reports", "cp_monitor_name",
                    "cp_monitor_scope", "ramp_full_iteration"):
            m.pop(key)
        m["final_provenance"] = "repaired_from_iter_2500"
    return m


def layout(geo):
    """Cell boundaries from the geometry's real window-table row; the inlet buffer is 1.7 cells long."""
    row = WINDOW_TABLE[geo]
    lead = row["n_lead_excluded"]
    dx = row["excluded_length_m"] / lead
    active = lead + round(row["window_length_m"] / dx)
    buffer_in = 1.7 * dx
    boundaries = [0.0] + [buffer_in + i * dx for i in range(active + 1)] + [buffer_in + active * dx + 2 * dx]
    spacer = list(range(2, 2 + active))
    return dict(row=row, lead=lead, boundaries=boundaries, spacer=spacer, cells=spacer[lead:])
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
        else:
            manifest.pop("mesh_spec_effective_sha256")   # as on the server
        plan = bx.planned_study(job, "/nonexistent/bx1/jobs/x/a01/d", manifest)
        fields, settings = bx.expected_run_fields(plan, manifest)
        planned = dict(planned_fields=fields, planned_solver_settings=settings,
                       planned_stop_record=bx.expected_stop_record(plan))
        _GEO_CACHE[geo] = dict(planned=planned, plan=plan, pmdb=pmdb, mesh_bytes=mesh_bytes, mesh_manifest=manifest, fields=fields,
                               settings=settings, family=job["family"], mesh=job["mesh"])
    return _GEO_CACHE[geo]


def run_manifest(geo, run, velocity, *, gate="PASS", **changes):
    g = geo_plan(geo)
    row = layout(geo)["row"]
    manifest = dict(
        schema_version=1, family=g["family"], geo_id=geo, mesh_id=g["mesh"], run_id=run, u_target_ms=float(velocity),
        u_mean_ms=None, **g["fields"],
        solver_settings=dict(g["settings"], viscous_state={"model": "laminar"}, discretization_schemes={"p": "second"},
                             turbulent_schmidt_number=None),
        **g["planned"]["planned_stop_record"],
        n_lead_excluded=row["n_lead_excluded"], excluded_length_m=row["excluded_length_m"],
        window_length_m=row["window_length_m"], window_table_version=row["date"],
        window_source="geo_row_production_mesh", window_table_mesh_id=row["mesh_id"], convergence_quality=gate, stop_reason="max_iter_reached",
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
    lay = layout(geo)
    b, spacer = lay["boundaries"], lay["spacer"]
    atomic_json(reports / "raw_report_values.json", {"derived_values": dict(
        unit_cell_boundary_x_m=b, spacer_cell_numbers=spacer, n_lead_excluded=lay["lead"], n_trail_excluded=0,
        spacer_x_in_m=b[spacer[0] - 1], spacer_x_out_m=b[spacer[-1]], m_in_with_sources=1e-3 * float(velocity))})
    if membrane:
        window = cells(lay) if callable(cells) else lay["cells"]
        lo, hi = b[window[0] - 1], b[window[-1]]
        faces = [dict(x=x, y=0.0, z=z, area=1e-8, cm=600.0 + i, jw=1e-5, y1=2e-6, yi=0.0, js=1e-7, wall_shear_pa=0.5)
                 for i, (x, z) in enumerate((x, z) for x in np.linspace(lo + 1e-4, hi - 1e-4, 9) for z in (-1, 1))]
        export_window(reports, faces, boundaries=b, cells=window, midplane=610.0, cup=600.0,
                      bulk_metadata={"boundary_cup_mol_m3": []})


def write_leaf(leaf, geo, velocity, *, gate="PASS", membrane=False, cells=None, fresh=True, audited=False, **changes):
    run = bx.run_id(velocity)
    leaf.mkdir(parents=True, exist_ok=True)
    pair = []
    for ext in ("cas", "dat"):
        path = leaf / f"{geo}_{run}_final.{ext}.h5"
        path.write_bytes(f"{ext} {geo} {run} {leaf.parts[-6:]}".encode())
        pair.append(sha256_file(path))
    manifest = run_manifest(geo, run, velocity, gate=gate, final_case_sha256=pair[0], final_data_sha256=pair[1],
                            **changes)
    if audited:
        manifest = as_audited(geo, run, manifest)
    atomic_json(leaf / "manifest.json", manifest)
    (leaf / UDF).write_bytes(patch_case_udf(MASTER, 0, float(velocity)))
    log = leaf / f"{geo}__{leaf.parts[-2]}__{run}__solver_attempt1.log"
    start = "Hybrid initialization completed.\n" if fresh else "restart_continuation: skipping hybrid initialization\n"
    log.write_text("solver output\n" + start + MATERIALS, encoding="utf-8")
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
    template = tmp_path.resolve() / "template_RO_setup.cas.h5"
    template.write_bytes(b"template case")
    monkeypatch.setattr(bx, "template_path", lambda: template)
    monkeypatch.setattr(bx, "TEMPLATE_SHA", sha256_file(template))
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
            init = {"leaf": f"campaign_v3/runs/{family}/{geo}/{mesh}/u0p1_p6M"} if (geo, run) in INIT_FROM else None
            write_leaf(source / "campaign_v3/runs" / family / geo / mesh / run, geo, velocity, audited=True,
                       fresh=geo not in NO_FRESH_MARKER, **({"init_from": init} if init else {}))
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
    assert {r["head"] for r in found["revisions"]} == {REV_CP_STOP, REV_INIT_FROM, REV_U010_U015, REV_U005_U025}
    assert all(r["problems"] == [] for r in found["revisions"])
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
        if action in ("cfd_fail", "cfd_fail_other"):
            leaf.mkdir(parents=True, exist_ok=True)
            (leaf / "fluent-1.trn").write_text("iterate\n", encoding="utf-8")
            message = (f"2026-12-31T0{len(self.calls) % 10}:00:00Z pid={4000 + len(self.calls)} Error: Divergence "
                       f"detected in AMG solver for {geo} {run} at {leaf}\n" if action == "cfd_fail"
                       else f"Error: floating point exception in {geo} after {len(self.calls)} iterations\n")
            stdout.write(message.encode())
            return 1, False
        if action == "interrupt_at_checkpoint":
            write_leaf(leaf, geo, velocity, stop_reason="RUNNING", iterations_run=400)
            for f in [*leaf.glob("*_final.*.h5"), *(f for f in (leaf / "post").rglob("*") if f.is_file())]:
                f.unlink()
            manifest = read_object(leaf / "manifest.json")
            for key in ("final_case_sha256", "final_data_sha256", "convergence_quality"):
                manifest.pop(key)
            atomic_json(leaf / "manifest.json", manifest)
            case = checkpoint_case_path(leaf, geo, run, 400)
            case.write_bytes(b"case")
            checkpoint_data_path(case).write_bytes(b"data")
            stdout.write(b"Hybrid initialization completed.\n")   # the worker output is teed to the stage log
            stdout.flush()
            raise KeyboardInterrupt
        if mode == "resume" and action == "ok" and not list(leaf.glob("*_final.*.h5")):
            # A resume starts the attempt logs again at 1 and overwrites the one with the fresh line.
            write_leaf(leaf, geo, velocity, membrane=True, fresh=False)
            log = next(leaf.glob("*solver_attempt1.log"))
            log.write_text("checkpoint_resume: iteration 400\n" + MATERIALS, encoding="utf-8")
            return 0, False
        if action in ("cp_in_stop", "cap_2500", "no_effective_hash"):
            manifest = write_leaf(leaf, geo, velocity, membrane=True)
            if action == "cp_in_stop":
                manifest.update(qoi_stop_include_cp=True, qoi_stop_reports=[*bx.STOP_REPORTS, "cp_window"])
            elif action == "cap_2500":
                manifest["solver_settings"]["max_iterations"] = 2500
            else:
                manifest.pop("mesh_spec_effective_sha256")
            atomic_json(leaf / "manifest.json", manifest)
            return 0, False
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
        if action == "init_from_log":
            write_leaf(leaf, geo, velocity, membrane=True)
            log = next(leaf.glob("*solver_attempt1.log"))
            log.write_text(log.read_text() + "init_from: reading the source final data instead of hybrid\n")
            return 0, False
        changes = {"gate": "FAIL"} if action == "gate_fail" else {}
        if action == "bad_setting":
            changes["residual_target_override"] = True
        manifest = write_leaf(leaf, geo, velocity, membrane=True, gate=changes.pop("gate", "PASS"),
                              cells=(lambda lay: lay["spacer"][lay["lead"] - 1:]) if action == "one_buffer" else None,
                              fresh=action != "no_fresh_marker")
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
        "case_udf", "settings_as_planned", "settings_vs_existing", "material_readbacks", "window_layout", "inlet_flow_scaling", "mesh_sha256",
        "initialization"}
    layout_ = next(c for c in receipt["checks"] if c["name"] == "window_layout")["detail"]
    lay = layout("P_p80_h00")
    assert layout_["evaluation_cells"] == lay["cells"] and layout_["crop_x_min_m"] == lay["boundaries"][lay["cells"][0] - 1]
    assert layout_["n_lead_excluded"] == 3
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
    ("no_fresh_marker", "blocked", "verification", False),
    ("init_from_log", "blocked", "verification", False),
    ("cp_in_stop", "blocked", "verification", False),
    ("cap_2500", "blocked", "verification", False),
    ("no_effective_hash", "blocked", "verification", False),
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


# -- Stage 0 findings ---------------------------------------------------------------------------
def test_patch_case_udf_reproduces_every_audited_velocity_digest():
    """The master holds U_TARGET 0.2 and SALT_YI_INDEX 0 with LF ends: 0.20 m/s is the master itself."""
    for velocity, digest in AUDITED_CASE_UDF.items():
        assert hashlib.sha256(patch_case_udf(MASTER, 0, velocity)).hexdigest() == digest
        assert bx.planned_udf(str(velocity)) == digest
    assert AUDITED_CASE_UDF[0.20] == hashlib.sha256(MASTER).hexdigest() == bx.UDF_SHA


def test_existing_case_udfs_are_one_digest_per_velocity(tmp_path, monkeypatch):
    source = build_source(tmp_path, monkeypatch)
    found = preflight(source)["case_udf_by_velocity"]
    assert found["problems"] == []
    assert {float(v): set(d["digests"]) for v, d in found["by_velocity"].items()} == {
        v: {d} for v, d in AUDITED_CASE_UDF.items()}
    leaf = source / "campaign_v3/runs/pillar/P_p80_h15" / STANDARD / "u0p1_p6M"
    (leaf / UDF).write_bytes(patch_case_udf(MASTER, 0, 0.2))
    assert any("case-local UDFs at 0.1 m/s" in p for p in preflight(source)["problems"])


def test_existing_initialization_is_provenance_and_never_blocks(tmp_path, monkeypatch):
    """Leaves without the fresh-initialization line or initialised from u0p1 still serve as references."""
    source = build_source(tmp_path, monkeypatch)
    found = preflight(source)
    assert found["problems"] == []
    assert len(found["inventory"]["initialized_from"]) == 2
    refs = {r["source_id"].split("/")[-1]: r for r in found["settings"]["b31"]["references"]}
    assert refs["u0p2_p6M"]["initialization"].startswith("init_from ") and not refs["u0p2_p6M"]["mismatches"]


def test_window_inherits_the_production_mesh_row(tmp_path):
    """P_p80_h00 as recorded on the server: the row of max085 applied to the benchmark mesh."""
    manifest = dict(mesh_id=STANDARD, window_table_mesh_id="max085_min006_cpg5_bl4_peel2",
                    window_source="geo_row_production_mesh", window_table_version="2026-10-11", n_lead_excluded=3,
                    excluded_length_m=0.010395, window_length_m=0.01386)
    assert bx.window_provenance("P_p80_h00", manifest) == []
    assert bx.window_provenance("D0817_a60", {**manifest, **{k: WINDOW_TABLE["D0817_a60"][v] for k, v in (
        ("n_lead_excluded", "n_lead_excluded"), ("excluded_length_m", "excluded_length_m"),
        ("window_length_m", "window_length_m"), ("window_table_mesh_id", "mesh_id"))}}) == []
    assert any("n_lead_excluded" in p for p in bx.window_provenance("P_p80_h00", {**manifest, "n_lead_excluded": 4}))
    assert any("window_source" in p for p in bx.window_provenance("P_p80_h00", {**manifest, "window_source": "geo_id"}))
    assert any("not recorded" in p for p in bx.window_provenance("P_p80_h00", {**manifest, "window_length_m": None}))


def test_a_diamond_buffer_is_not_one_cell_long(bench, bmod):
    """D1225_a30: 15 lead cells, a 1.7-cell inlet buffer; the crop comes from the recorded spacer cells."""
    lay = layout("D1225_a30")
    assert lay["lead"] == 15 and lay["boundaries"][1] != lay["boundaries"][2] - lay["boundaries"][1]
    approve_trial(bench)
    assert bench.main("run", "--confirm-production", "--only", "b31") == 0
    receipt = read_object(bench.root / state(bench)["b31"]["result"])
    detail = next(c for c in receipt["checks"] if c["name"] == "window_layout")["detail"]
    assert detail["evaluation_cells"] == lay["cells"] and detail["crop_x_min_m"] == lay["boundaries"][lay["cells"][0] - 1]
    init = next(c for c in receipt["checks"] if c["name"] == "initialization")["detail"]
    assert init["new"]["fresh"] and any(p["init_from"] for p in init["existing_provenance"])


@pytest.mark.parametrize("scope,blocks", [("one", False), ("all", True)])
def test_a_field_missing_on_existing_leaves_is_not_filled_in(tmp_path, monkeypatch, scope, blocks):
    source = build_source(tmp_path, monkeypatch)
    leaves = sorted((source / "campaign_v3/runs/pillar/P_p80_h00" / STANDARD).iterdir())
    for leaf in [l for l in leaves if l.name == "u0p2_p6M"] if scope == "one" else leaves:
        manifest = read_object(leaf / "manifest.json")
        manifest.pop("qoi_stop_criterion")
        manifest.pop("mesh_spec_effective_sha256", None)
        atomic_json(leaf / "manifest.json", manifest)
    found = preflight(source)
    missing = [p for p in found["problems"] if "records qoi_stop_criterion as planned" in p]
    assert bool(missing) is blocks and not any("mesh_spec_effective_sha256" in p for p in found["problems"])
    refs = found["settings"]["b01"]["references"]
    assert all("qoi_stop_criterion" in r["unverifiable"] for r in refs[:1])
    assert "mesh_spec_effective_sha256" in refs[0]["reconstructed"]


def test_raw_gate_and_reconstruction_are_kept_apart(tmp_path, monkeypatch):
    source = build_source(tmp_path, monkeypatch)
    leaf = source / "campaign_v3/runs/pillar/P_p80_h15" / STANDARD / "u0p1_p6M"
    atomic_json(leaf / "manifest.json", {**read_object(leaf / "manifest.json"), "convergence_quality": "FAIL"})
    inv = preflight(source)["inventory"]
    assert inv["quality"] == {"PASS": 94, "FAIL": 1}
    assert sum(inv["reconstructed_quality"].values()) == 95
    assert inv["stop_reasons"] == {"max_iter_reached": 95} and inv["leaf_status"] == {"complete": 95}


def test_failure_signature_ignores_geometry_time_pid_and_paths(bmod):
    a = bmod.failure_signature("fresh", "x\n2026-12-31T01:00:00Z pid=4001 Error: Divergence detected for P_p80_h00 "
                                        "u0p05_p6M at C:/ro_data_mfbo/bx1/jobs/b02/a01/d\n")
    b = bmod.failure_signature("fresh", "2026-12-31T09:12:00Z pid=777 Error: Divergence detected for D1225_a30 "
                                        "u0p25_p6M at /tmp/x/bx1/jobs/b31/a03/d\nok\n")
    assert a == b and "Divergence" in a
    assert a != bmod.failure_signature("fresh", "Error: floating point exception")


def test_three_consecutive_execution_failures_block_the_queue(bench):
    approve_trial(bench)
    for geo in ("P_p100_h30", "P_p100_h00", "P_p100_h15"):
        bench.fake.behaviour[(geo, "u0p05_p6M")] = ["cfd_fail"]
    assert bench.main("run", "--confirm-production") == 2
    queue_state = read_object(bench.root / "validation.state.json")
    jobs = queue_state["jobs"]
    assert [jobs[j]["status"] for j in ("b02", "b03", "b04", "b05")] == ["failed", "failed", "failed", "pending"]
    assert queue_state["queue_block"]["same_cause"] and queue_state["failure_streak"]["count"] == 3
    with pytest.raises(Blocked, match="consecutive execution failures"):
        bench.main("run", "--confirm-production")
    bench.fake.behaviour[("P_p60_h30", "u0p05_p6M")] = ["cfd_fail_other"]
    assert bench.main("run", "--confirm-production", "--resume") == 2   # the streak was kept: blocks at once
    queue_state = read_object(bench.root / "validation.state.json")
    assert queue_state["failure_streak"]["count"] == 4 and not queue_state["queue_block"]["same_cause"]
    assert queue_state["jobs"]["b06"]["status"] == "pending"
    assert bench.main("run", "--confirm-production", "--resume") == 2   # failed keys stay failed, the rest run
    queue_state = read_object(bench.root / "validation.state.json")
    assert queue_state["failure_streak"]["count"] == 0 and queue_state["failure_streak_history"][-1]["reset_by"] == "b06"


def test_failures_separated_by_a_success_or_a_quality_hold_do_not_block(bench):
    approve_trial(bench)
    bench.fake.behaviour[("P_p100_h30", "u0p05_p6M")] = ["cfd_fail"]
    bench.fake.behaviour[("P_p100_h00", "u0p05_p6M")] = ["cfd_fail_other"]
    bench.fake.behaviour[("P_p100_h15", "u0p05_p6M")] = ["gate_fail"]
    bench.fake.behaviour[("P_p60_h30", "u0p05_p6M")] = ["cfd_fail"]
    assert bench.main("run", "--confirm-production") == 2
    queue_state = read_object(bench.root / "validation.state.json")
    assert "queue_block" not in queue_state and queue_state["jobs"]["b36"]["status"] == "completed"
    assert queue_state["jobs"]["b04"]["quality"] == "hold" and queue_state["failure_streak"]["count"] == 0


def test_template_change_after_prepare_is_detected(bench):
    approve_trial(bench)
    bx.template_path().write_bytes(b"another template")
    with pytest.raises(Blocked, match="evidence changed after preparation"):
        bench.main("run", "--confirm-production")


def test_staged_mesh_is_an_independent_read_only_copy(bench):
    approve_trial(bench)
    name = f"P_p80_h00_{STANDARD}.msh.h5"
    original = bench.source / "campaign_v3/meshes/pillar/P_p80_h00" / STANDARD / name
    model = bench.root / "models/meshes/pillar/P_p80_h00" / STANDARD / name
    attempt = bench.root / "jobs/b01/a01/d/meshes/pillar/P_p80_h00" / STANDARD / name
    assert not os.path.samefile(original, model) and os.path.samefile(model, attempt)
    assert not os.access(model, os.W_OK) and not os.access(attempt, os.W_OK) and os.access(original, os.W_OK)
    receipt = read_object(bench.root / state(bench)["b01"]["result"])
    assert next(c for c in receipt["checks"] if c["name"] == "staged_mesh_unchanged")["ok"]


# -- Stage 1 findings (2026-12-31 preflight on the server: 106 mismatches) ---------------------------
def audited(geo, run, **changes):
    velocity = {bx.run_id(v): v for v in bx.GRID_VELOCITIES}[run]
    return {**as_audited(geo, run, run_manifest(geo, run, velocity)), **changes}


def test_the_106_server_mismatches_are_explained_and_recorded(tmp_path, monkeypatch, capsys, bmod):
    """70 effective-hash, 30 CP-stop and 6 cap comparisons, on exactly the leaves the server listed."""
    source = build_source(tmp_path, monkeypatch)
    found = preflight(source)
    assert found["problems"] == []
    rows = [(jid, r) for jid, s in found["settings"].items() for r in s["references"]]
    no_mesh_hash = {jid for jid, m in found["meshes"].items() if m["mesh_spec_effective_sha256"] is None}
    assert len(no_mesh_hash) == 34 and no_mesh_hash.isdisjoint({"b31", "b32"})
    recorded = [(jid, r) for jid, r in rows if jid in no_mesh_hash
                and "mesh_spec_effective_sha256" not in r["unverifiable"]]
    assert len(recorded) == 70 and len({r["source_id"] for _, r in recorded}) == 35
    assert {s["planned_fields"]["mesh_spec_effective_sha256"] for s in found["settings"].values()} == {EFFECTIVE_SHA}
    rules = collections.Counter(v["rule"] for _, r in rows for v in r["variations"])
    assert rules == {"cp_window_in_stop_before_430bf9b": 30, "continue_target_recorded_as_cap_before_2728bc0": 6}
    varied = found["historical_variations"]
    assert all(name.endswith("/u0p2_p6M") for name in varied) and len(varied) == 16
    capped = {name.split("/")[3]: e for name, e in varied.items() if e["execution"][bx.CAP_KEY] == 2500}
    assert set(capped) == CAP_2500
    assert all(e["execution"]["archived_caps"] == [2000] and e["execution"]["iterations_run"] == 2500
               for e in capped.values())
    # Each velocity keeps its own record; the planned policy is the one of 0.05 and 0.25 m/s.
    table = found["execution_policy"]["existing_by_velocity"]
    assert len(table["u0p2_p6M"]) == 4 and all(len(table[r]) == 1 for r in table if r != "u0p2_p6M")
    assert found["execution_policy"]["planned"]["u0p05_p6M"] == table["u0p05_p6M"][0]["policy"]
    bmod.print_preflight(dict(found), 1e6, args())
    out = capsys.readouterr().out
    assert out.count("\nVARIATION ") == 15 + 3 and "\nPOLICY u0p25_p6M 5 leaves" in out and "PROBLEM" not in out


def test_effective_hash_is_computed_as_the_solver_stamps_it():
    """Recorded on the mesh or not, the planned value is what solver_code_260616 writes on the run."""
    solver = load_solver_code()
    for geo in ("P_p80_h00", "D1225_a30"):
        g = geo_plan(geo)
        recorded = {**g["mesh_manifest"], "mesh_spec_effective_sha256": EFFECTIVE_SHA}
        absent = {k: v for k, v in recorded.items() if k != "mesh_spec_effective_sha256"}
        for manifest in (recorded, absent):
            stamped = {}
            solver._stamp_campaign_provenance(stamped, SimpleNamespace(**g["plan"]["solver"]), manifest)
            fields, _ = bx.expected_run_fields(g["plan"], manifest)
            assert fields["mesh_spec_effective_sha256"] == stamped["mesh_spec_effective_sha256"] == EFFECTIVE_SHA
            assert fields["mesh_spec_sha256"] == stamped["mesh_spec_sha256"] != EFFECTIVE_SHA
        assert bx.effective_spec_evidence(g["plan"], recorded)["recorded_on_mesh"] == EFFECTIVE_SHA
        assert bx.effective_spec_evidence(g["plan"], absent)["basis"].startswith("not recorded")
        with pytest.raises(ValueError, match="mesh manifest " + "a" * 64):
            bx.effective_spec_evidence(g["plan"], {**absent, "mesh_spec_effective_sha256": "a" * 64})
        with pytest.raises(ValueError, match="parameters differ.*bulk_max_size_mm"):
            bx.effective_spec_evidence(g["plan"], {**absent, "bulk_max_size_mm": 0.020})
    # The fingerprint does not separate _ar250 from the standard mesh; id and file hash do.
    assert geo_plan("D1225_a30")["mesh_manifest"]["mesh_id"] != geo_plan("D1225_a45")["mesh_manifest"]["mesh_id"]


def test_planned_stop_record_uses_the_solver_names():
    source = bx.literal_assignments((REPO_ROOT / "scripts/solver_code_260616.py").read_text(encoding="utf-8"))
    config = bx.literal_assignments((REPO_ROOT / "configs/run_config.py").read_text(encoding="utf-8"))
    assert bx.STOP_REPORTS == (config["qoi_convergence_report_name"], source["QOI_STOP_PRESSURE_REPORT_NAME"])
    assert geo_plan("P_p80_h00")["planned"]["planned_stop_record"] == dict(
        ramp_full_iteration=150, qoi_stop_reports=["lmh_udm_avg", "pressure_drop_spacer"],
        cp_monitor_name="cp_window", cp_monitor_scope="window")


def test_stop_rule_is_read_from_each_original_revision():
    old = ("7f4ad9bbc0295a6667eea7ebb3e54de29362ccc1", "ffd53e1ed214f900896e5005cd505cdc12fcf7c0", REV_CP_STOP)
    for head in old:
        assert bx.revision_stop_rule(head) == dict(cp_always_in_stop=True, continue_inherits_rule=False)
    for head in (REV_INIT_FROM, REV_U010_U015, REV_U005_U025):
        assert bx.revision_stop_rule(head) == dict(cp_always_in_stop=False, continue_inherits_rule=True)
    assert bx.revision_stop_rule("f" * 40)["cp_always_in_stop"] is None


def without(manifest, *keys):
    return {k: v for k, v in manifest.items() if k not in keys}


@pytest.mark.parametrize("geo,run,change,key", [
    # CP in the stop: another velocity, the infeasible live monitor, code that does not explain it.
    ("P_p80_h00", "u0p1_p6M", lambda m: {**m, "qoi_stop_include_cp": True, "git_head": REV_CP_STOP,
                                         "qoi_stop_reports": [*bx.STOP_REPORTS, "cp_window"]}, "qoi_stop_include_cp"),
    ("P_p80_h00", "u0p2_p6M", lambda m: {**m, "qoi_stop_reports": [*bx.STOP_REPORTS, "cp_live"],
                                         "cp_monitor_name": "cp_live"}, "qoi_stop_include_cp"),
    ("P_p80_h00", "u0p2_p6M", lambda m: without(m, "qoi_stop_reports"), "qoi_stop_include_cp"),
    ("P_p80_h00", "u0p2_p6M", lambda m: {**m, "git_head": REV_U010_U015}, "qoi_stop_include_cp"),
    ("P_p80_h00", "u0p2_p6M", lambda m: {**m, "qoi_stop_include_cp": False}, "qoi_stop_reports"),
    ("P_p80_h00", "u0p2_p6M", lambda m: {**m, "cp_monitor_scope": "full_membrane"}, "cp_monitor_scope"),
    # A cap that the leaf's own continue and first attempt do not explain.
    ("D1225_a45", "u0p2_p6M", lambda m: without(m, "continue"), "max_iterations"),
    ("D1225_a45", "u0p2_p6M", lambda m: without(m, "solver_settings_attempts"), "max_iterations"),
    ("D1225_a45", "u0p2_p6M", lambda m: {**m, "solver_settings": {**m["solver_settings"], "max_iterations": 2600}},
     "max_iterations"),
    ("D1225_a45", "u0p2_p6M", lambda m: {**m, "run_id": "u0p1_p6M"}, "max_iterations"),
    ("P_p80_h00", "u0p2_p6M", lambda m: {**m, "solver_settings": {**m["solver_settings"], "max_iterations": 2500}},
     "max_iterations"),
    # Nothing else has a rule.
    ("P_p80_h00", "u0p1_p6M", lambda m: {**m, "mesh_spec_effective_sha256": "a" * 64}, "mesh_spec_effective_sha256"),
    ("P_p80_h00", "u0p2_p6M", lambda m: {**m, "p_gauge_pa": 5.5e6}, "p_gauge_pa"),
    ("P_p80_h00", "u0p2_p6M", lambda m: {**m, "ramp_full_iteration": 100}, "ramp_full_iteration"),
    ("D1225_a45", "u0p2_p6M", lambda m: {**m, "solver_settings": {**m["solver_settings"], "residual_target": 1e-6}},
     "residual_target"),
])
def test_an_unexplained_difference_still_blocks(geo, run, change, key):
    planned = geo_plan(geo)["planned"]
    assert bx.compare_reference(planned, audited(geo, run))["mismatches"] == []
    found = bx.compare_reference(planned, change(audited(geo, run)))
    assert any(key in m for m in found["mismatches"]), found


def test_a_continue_under_the_later_code_keeps_the_old_stop_rule():
    planned = geo_plan("P_p80_h00")["planned"]
    leaf = audited("P_p80_h00", "u0p2_p6M", git_head=REV_U010_U015, **{"continue": CONTINUE})
    found = bx.compare_reference(planned, leaf)
    assert found["mismatches"] == [] and "keeps the stop rule" in found["variations"][0]["basis"]


def test_a_historical_variation_never_applies_to_the_new_run():
    planned = geo_plan("D1225_a45")["planned"]
    new = run_manifest("D1225_a45", "u0p05_p6M", "0.05")
    assert bx.new_run_problems(planned, new) == []
    problems = bx.new_run_problems(planned, audited("D1225_a45", "u0p2_p6M"))
    assert {p.split(":")[0] for p in problems} == {"qoi_stop_include_cp", "qoi_stop_reports", bx.CAP_KEY,
                                                    "mesh_spec_effective_sha256"}
    # Values only the solve knows are still compared with every existing leaf.
    other = {**new, "solver_settings": {**new["solver_settings"], "viscous_state": {"model": "k-omega"}}}
    found = bx.compare_reference(planned, audited("D1225_a45", "u0p2_p6M"), new=other)
    assert [m.split(":")[0] for m in found["mismatches"]] == ["solver_settings.viscous_state"]


def edit(leaf, change):
    atomic_json(leaf / "manifest.json", change(read_object(leaf / "manifest.json")))


def test_preflight_finds_what_would_only_block_after_the_trial(tmp_path, monkeypatch):
    source = build_source(tmp_path, monkeypatch)
    runs = source / "campaign_v3/runs"
    # Another policy at a planned velocity; leaves that disagree; no material readback for the trial.
    edit(runs / "empty/REF_empty" / STANDARD / "u0p05_p6M", lambda m: {**m, "qoi_stop_criterion": 1e-4,
         "qoi_stop_include_cp": True, "qoi_stop_reports": [*bx.STOP_REPORTS, "cp_window"]})
    edit(runs / "ml/M_c400" / STANDARD / "u0p1_p6M", lambda m: {
        **m, "solver_settings": {**m["solver_settings"], "discretization_schemes": {"p": "first"}}})
    for leaf in (runs / "pillar/P_p80_h00" / STANDARD).iterdir():
        for log in leaf.glob("*solver_attempt1.log"):
            log.write_text("Hybrid initialization completed.\n", encoding="utf-8")
    problems = preflight(source)["problems"]
    for text in ("u0p05_p6M: 1 existing leaves at this velocity record qoi_stop_include_cp=True",
                 "existing leaves disagree on solver_settings.discretization_schemes",
                 "no existing leaf has material readbacks to compare the trial with"):
        assert any(text in p for p in problems), (text, problems[:5])
    assert not any("P_p100_h30" in p for p in problems)


def test_receipts_and_queue_keep_the_historical_variations(bench):
    """D1225_a45 (CP in the stop, cap 2500) and D2450_a60 (stop fields lost) through the runner."""
    approve_trial(bench)
    queue = read_object(bench.root / "validation.queue.json")
    assert len(queue["inputs"]["historical_variations"]) == 16
    trial = read_object(bench.root / state(bench)["b01"]["result"])
    for jid, rules in (("b23", 2), ("b29", 1)):
        assert bench.main("run", "--confirm-production", "--only", jid) == 0
        receipt = read_object(bench.root / state(bench)[jid]["result"])
        detail = {c["name"]: c["detail"] for c in receipt["checks"]}
        old = next(r for r in detail["settings_vs_existing"] if r["source_id"].endswith("u0p2_p6M"))
        assert len(old["variations"]) == rules and old["mismatches"] == []
        assert detail["settings_as_planned"]["recorded"][bx.CAP_KEY] == 2000
    detail = {c["name"]: c["detail"] for c in trial["checks"]}
    assert detail["settings_as_planned"]["recorded"]["qoi_stop_include_cp"] is False
    assert [v["rule"] for r in detail["settings_vs_existing"] for v in r["variations"]] == [
        "cp_window_in_stop_before_430bf9b"]


def test_a_changed_historical_record_blocks_after_prepare(bench):
    approve_trial(bench)
    edit(bench.source / "campaign_v3/runs/diamond/D1225_a45" / STANDARD / "u0p2_p6M",
         lambda m: {**m, "iterations_run": 3000})
    with pytest.raises(Blocked, match="evidence changed after preparation"):
        bench.main("run", "--confirm-production")


def test_an_interrupted_solve_resumes_from_its_checkpoint_and_verifies(bench):
    """The resume overwrites the attempt log with the fresh line; the stage log still proves it."""
    prepared(bench)
    bench.fake.behaviour[("P_p80_h00", "u0p05_p6M")] = ["interrupt_at_checkpoint"]
    assert bench.main("run", "--confirm-production", "--only", "b01") == 2
    assert bench.main("run", "--confirm-production", "--only", "b01", "--resume") == 0
    receipt = read_object(bench.root / state(bench)["b01"]["result"])
    assert receipt["modes"] == ["fresh", "checkpoint"]
    init = next(c["detail"] for c in receipt["checks"] if c["name"] == "initialization")
    assert init["ok"] and init["new"]["fresh"] == [] and init["new"]["fresh_stage_logs"] == ["stage_01_fresh.log"]
    assert bench.main("review-trial", "--approve") == 0


def test_a_checkpoint_of_other_settings_is_not_resumed(bench):
    approve_trial(bench)
    bench.fake.behaviour[("P_p100_h30", "u0p05_p6M")] = ["interrupt_at_checkpoint"]
    assert bench.main("run", "--confirm-production") == 2
    edit(bx.attempt_leaf(bench.root, next(j for j in bx.candidate_jobs() if j["id"] == "b02")),
         lambda m: {**m, "qoi_stop_include_cp": True})
    assert bench.main("run", "--confirm-production", "--resume") == 2
    assert "not solved with this key's settings" in state(bench)["b02"]["reason"] and state(bench)["b03"]["status"] == "pending"
