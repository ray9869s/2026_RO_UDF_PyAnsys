"""Read-only plan and evidence for the campaign_v3 benchmark expansion (``bx1``).

The benchmark grid is 31 geometries x 5 target velocities (0.05 .. 0.25 m/s)
at 6 MPa: 155 keys, 95 of them solved by ``campaign_v3``. The 60 missing keys
are the candidate table below (from the 2026-12-31 server audit). The default
plan is the 36 non-sinusoidal keys; the 24 sinusoidal keys are planned only
when explicitly requested.

Every new solve is the original ``campaign_v3`` solve command for that key
(``campaign_v3.solve_jobs``), with ``--require-mesh`` (never meshes, never
makes CAD) and a data root inside ``bx1``. Nothing here writes: ``campaign_v3``,
the CAD root and the validation roots are only read. Problems are returned as
text so the caller can print them and refuse to prepare.
"""

from __future__ import annotations

import ast
import copy
import functools
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
from collections import Counter
from pathlib import Path

from ro.campaign_geo_ids import CAMPAIGN_GEO_ID_ORDER, family_for_geo_id
from ro.mesh_spec import effective_settings_sha256, legacy_manifest_mismatches
from ro.monitor_change import CP_MONITOR_WINDOW
from ro.solver_common import make_base_case_name, sha256_file
from ro.validation_campaign import (
    ALL_CAMPAIGNS, BENCHMARK_EXPANSION_CAMPAIGN, PRESSURE, STANDARD, UDF, UDF_SHA, Blocked, historical_path, number,
    read_object,
)

REPO = Path(__file__).resolve().parents[2]
CAMPAIGN = BENCHMARK_EXPANSION_CAMPAIGN
AR250_MESH = STANDARD + "_ar250"
BENCHMARK_MESHES = (STANDARD, AR250_MESH)
GRID_VELOCITIES = ("0.05", "0.10", "0.15", "0.20", "0.25")
EXPECTED_EXISTING_KEYS = 95
EXPECTED_GEOMETRIES = 31
# Geometries whose benchmark mesh is the hard global aspect ceiling (contact geometries).
AR250_GEOMETRIES = frozenset({"D1225_a30", "S_a072_l1733", "S_a144_l1733", "S_a193_l1733"})
SIN = "sin"
# The pillar geometries that the 25 kPa/m comparison excluded come first; the
# first condition is the explicit single trial.
TRIAL_ID = "b01"
MAX_PATH = 259
GIB = 1024**3
TEMP_ALLOWANCE_GIB = 2.0
REPORT_ALLOWANCE_GIB = 1.0
FLOW_SCALING_TOLERANCE = 0.02
# templates/template_RO_setup.cas.h5 in every Windows checkout (Stage 0, 2026-12-31). It is not in git
# and no original run recorded its hash: the trial checks its physics through Fluent's readbacks.
TEMPLATE_SHA = "0800c6970ed0ad1aee0eb25a8ab1344d1c83e53a0dbea9ceee3fb680bde35b6d"
# Consecutive execution failures (any cause) that stop the queue. License failures and
# processes of unproven ownership stop it at the first occurrence.
FAILURE_STREAK_LIMIT = 3

# order, group, family, geometry, velocity m/s, mesh, audit median solve+extract hours, final pair GiB
CANDIDATES = (
    (1, 1, "pillar", "P_p80_h00", "0.05", "standard", 1.768, 1.268),
    (2, 1, "pillar", "P_p100_h30", "0.05", "standard", 1.498, 1.265),
    (3, 1, "pillar", "P_p100_h00", "0.05", "standard", 1.578, 1.232),
    (4, 1, "pillar", "P_p100_h15", "0.05", "standard", 1.948, 1.285),
    (5, 2, "pillar", "P_p60_h30", "0.05", "standard", 1.333, 1.317),
    (6, 2, "pillar", "P_p80_h30", "0.05", "standard", 1.357, 1.292),
    (7, 2, "pillar", "P_p60_h15", "0.05", "standard", 1.474, 1.330),
    (8, 2, "pillar", "P_p60_h00", "0.05", "standard", 1.551, 1.288),
    (9, 3, "pillar", "P_p80_h00", "0.25", "standard", 1.768, 1.268),
    (10, 3, "pillar", "P_p60_h30", "0.25", "standard", 1.333, 1.317),
    (11, 3, "pillar", "P_p80_h30", "0.25", "standard", 1.357, 1.292),
    (12, 3, "pillar", "P_p60_h15", "0.25", "standard", 1.474, 1.330),
    (13, 3, "pillar", "P_p100_h30", "0.25", "standard", 1.498, 1.265),
    (14, 3, "pillar", "P_p60_h00", "0.25", "standard", 1.551, 1.288),
    (15, 3, "pillar", "P_p100_h00", "0.25", "standard", 1.578, 1.232),
    (16, 3, "pillar", "P_p100_h15", "0.25", "standard", 1.948, 1.285),
    (17, 4, "ml", "M_c400", "0.05", "standard", 1.523, 1.450),
    (18, 4, "ml", "M_c400", "0.25", "standard", 1.523, 1.450),
    (19, 4, "ml", "M_c160", "0.05", "standard", 5.832, 1.493),
    (20, 4, "ml", "M_c160", "0.25", "standard", 5.832, 1.493),
    (21, 5, "diamond", "D0817_a60", "0.05", "standard", 3.212, 0.513),
    (22, 5, "diamond", "D0817_a60", "0.25", "standard", 3.212, 0.513),
    (23, 5, "diamond", "D1225_a45", "0.05", "standard", 3.670, 0.654),
    (24, 5, "diamond", "D1225_a45", "0.25", "standard", 3.670, 0.654),
    (25, 5, "diamond", "D1225_a60", "0.05", "standard", 3.987, 0.639),
    (26, 5, "diamond", "D1225_a60", "0.25", "standard", 3.987, 0.639),
    (27, 5, "diamond", "D0817_a45", "0.05", "standard", 4.231, 0.427),
    (28, 5, "diamond", "D0817_a45", "0.25", "standard", 4.231, 0.427),
    (29, 5, "diamond", "D2450_a60", "0.05", "standard", 4.407, 1.150),
    (30, 5, "diamond", "D2450_a60", "0.25", "standard", 4.407, 1.150),
    (31, 5, "diamond", "D1225_a30", "0.05", "ar250", 4.683, 1.068),
    (32, 5, "diamond", "D1225_a30", "0.25", "ar250", 4.683, 1.068),
    (33, 5, "diamond", "D0817_a30", "0.05", "standard", 5.879, 0.790),
    (34, 5, "diamond", "D0817_a30", "0.25", "standard", 5.879, 0.790),
    (35, 5, "diamond", "D2450_a30", "0.05", "standard", 7.594, 2.012),
    (36, 5, "diamond", "D2450_a30", "0.25", "standard", 7.594, 2.012),
    (37, 6, "sin", "S_a072_l6930", "0.05", "standard", 8.282, 1.975),
    (38, 6, "sin", "S_a072_l6930", "0.15", "standard", 8.282, 1.975),
    (39, 6, "sin", "S_a072_l6930", "0.25", "standard", 8.282, 1.975),
    (40, 6, "sin", "S_a144_l1733", "0.05", "ar250", 8.387, 2.015),
    (41, 6, "sin", "S_a144_l1733", "0.15", "ar250", 8.387, 2.015),
    (42, 6, "sin", "S_a144_l1733", "0.25", "ar250", 8.387, 2.015),
    (43, 6, "sin", "S_a072_l1733", "0.05", "ar250", 8.816, 1.981),
    (44, 6, "sin", "S_a072_l1733", "0.15", "ar250", 8.816, 1.981),
    (45, 6, "sin", "S_a072_l1733", "0.25", "ar250", 8.816, 1.981),
    (46, 6, "sin", "S_a072_l3465", "0.05", "standard", 9.046, 1.951),
    (47, 6, "sin", "S_a072_l3465", "0.15", "standard", 9.046, 1.951),
    (48, 6, "sin", "S_a072_l3465", "0.25", "standard", 9.046, 1.951),
    (49, 6, "sin", "S_a193_l3465", "0.05", "standard", 9.228, 1.978),
    (50, 6, "sin", "S_a193_l3465", "0.15", "standard", 9.228, 1.978),
    (51, 6, "sin", "S_a193_l3465", "0.25", "standard", 9.228, 1.978),
    (52, 6, "sin", "S_a144_l6930", "0.05", "standard", 9.272, 1.978),
    (53, 6, "sin", "S_a144_l6930", "0.15", "standard", 9.272, 1.978),
    (54, 6, "sin", "S_a144_l6930", "0.25", "standard", 9.272, 1.978),
    (55, 6, "sin", "S_a193_l6930", "0.05", "standard", 9.527, 1.987),
    (56, 6, "sin", "S_a193_l6930", "0.15", "standard", 9.527, 1.987),
    (57, 6, "sin", "S_a193_l6930", "0.25", "standard", 9.527, 1.987),
    (58, 6, "sin", "S_a193_l1733", "0.05", "ar250", 9.940, 2.092),
    (59, 6, "sin", "S_a193_l1733", "0.15", "ar250", 9.940, 2.092),
    (60, 6, "sin", "S_a193_l1733", "0.25", "ar250", 9.940, 2.092),
)

# Physics constants of configs/run_config.py whose literal value must equal the
# value at every original solve revision. Others are listed, not enforced.
CRITICAL_RUN_CONFIG = (
    "processor_count", "fluent_mpi", "operating_pressure", "template_case_file_name", "udf_source_file_name",
    "viscous_model", "residual_target", "max_iterations", "ramp_full_iteration",
    "campaign_v3_qoi_stop_criterion", "campaign_v3_qoi_previous_values_to_consider", "qoi_initial_values_to_ignore",
    "target_species_name",
)
CRITICAL_BATCH_CONFIG = ("common_solver_settings",)
SOLVER_FILES = ("configs/run_config.py", "configs/batch_config.py", "scripts/solver_code_260616.py",
                "src/ro/solver_common.py", "src/ro/udf_patch.py", "src/ro/convergence_stop.py",
                "scripts/batch_solver_sweep.py", "scripts/mfbo/mesh_study_case.py", "scripts/mfbo/solve_campaign_case.py",
                f"udfs/{UDF}")
POST_FILES = ("scripts/pyfluent_report_extract.py", "configs/post_config.py", "configs/evaluation_window_table.json",
              "src/ro/cp_concentration_stats.py", "src/ro/bulk_cup.py", "src/ro/convergence_quality.py",
              "src/ro/evaluation_window_table.py", "src/ro/fluent_report_helpers.py", "src/ro/monitor_change.py",
              "src/ro/validation_membrane.py")
# Run manifest fields a new solve must share with every existing leaf of the same geometry and mesh.
RUN_SETTING_FIELDS = ("p_gauge_pa", "inlet_bc_type", "udf_version", "analytic_cwall", "checkpoint_every",
                      "mesh_sha256", "mesh_spec_sha256", "mesh_spec_effective_sha256", "fluent_mpi",
                      "processor_count", "qoi_stop_criterion", "qoi_previous_values_to_consider",
                      "qoi_initial_values_to_ignore", "qoi_stop_include_cp", "qoi_window_after_ramp")
SOLVER_SETTING_FIELDS = ("max_iterations", "residual_target", "operating_pressure", "viscous_model")
# Fields only a finished solve or extraction records, with no value planned beforehand:
# the new run is compared with every existing leaf, and preflight requires the existing
# leaves to agree with each other (no new solve could match both sides of a disagreement).
POST_RUN_FIELDS = ("n_lead_excluded", "excluded_length_m", "window_length_m", "window_table_version",
                   "window_source", "window_table_mesh_id")
POST_RUN_SOLVER_FIELDS = ("viscous_state", "discretization_schemes", "turbulent_schmidt_number")
# The campaign_v3 stop: residuals plus these monitors (solver_code_260616). cp_window is always
# recorded as a diagnostic; it is in the stop only when qoi_stop_include_cp is True.
STOP_REPORTS = ("lmh_udm_avg", "pressure_drop_spacer")
CP_MONITOR_SCOPE = "window"
# Execution policy: when the iterations end, never what is solved. A difference from the plan
# is accepted only through historical_variations(), from the leaf's own record and git history.
STOP_POLICY_KEYS = ("qoi_stop_include_cp", "qoi_stop_reports")
CAP_KEY = "solver_settings.max_iterations"
POLICY_KEYS = (*STOP_POLICY_KEYS, "cp_monitor_name", "cp_monitor_scope", CAP_KEY)
# Every historical difference found by the 2026-12-31 preflight is on a 0.20 m/s leaf.
HISTORICAL_VARIATION_RUNS = ("u0p2_p6M",)
# A new run must record these; elsewhere a missing value is listed, not refused.
REQUIRED_NEW_KEYS = ("mesh_sha256", "mesh_spec_sha256", "mesh_spec_effective_sha256", *POLICY_KEYS)
RAW_LAYOUT_FIELDS = ("unit_cell_boundary_x_m", "spacer_cell_numbers", "n_lead_excluded", "n_trail_excluded",
                     "spacer_x_in_m", "spacer_x_out_m", "spacer_length_m", "n_inlet_spacer_cells_excluded")
FAILED_STOPS = {"stop_reason_determination_failed", "iteration_unknown", "unknown_early_stop", "solver_failed"}
ASIDE_MARKERS = (".prev", ".incomplete", ".tmp", ".copy_", ".smoke", ".old", ".bak")


# -- plan ------------------------------------------------------------------------
def run_id(velocity):
    return make_base_case_name(float(velocity), PRESSURE)


def candidate_jobs(*, include_sin=False):
    """Queue jobs in table order. Sinusoidal keys only when explicitly requested."""
    problems = candidate_problems()
    if problems:
        raise ValueError("; ".join(problems))
    jobs = []
    for order, group, family, geo, velocity, mesh, hours, gib in CANDIDATES:
        if family == SIN and not include_sin:
            continue
        jobs.append(dict(id=f"b{order:02d}", order=order, group=f"G{group}", kind="benchmark_solve",
                         family=family, geo=geo, velocity=velocity, pressure_pa=PRESSURE, run=run_id(velocity),
                         mesh=AR250_MESH if mesh == "ar250" else STANDARD, mesh_kind=mesh,
                         audit_hours=hours, audit_pair_gib=gib, trial=order == 1))
    return jobs


def candidate_problems():
    problems = []
    keys = [(geo, velocity) for _, _, _, geo, velocity, *_ in CANDIDATES]
    for key, count in Counter(keys).items():
        if count > 1:
            problems.append(f"duplicate candidate {key}")
    if [row[0] for row in CANDIDATES] != list(range(1, len(CANDIDATES) + 1)):
        problems.append("candidate order is not 1..N")
    for order, _, family, geo, velocity, mesh, *_ in CANDIDATES:
        if geo not in CAMPAIGN_GEO_ID_ORDER or family_for_geo_id(geo) != family:
            problems.append(f"{order}: {geo} is not a campaign {family} geometry")
        if velocity not in GRID_VELOCITIES:
            problems.append(f"{order}: velocity {velocity} is outside the grid")
        if (mesh == "ar250") != (geo in AR250_GEOMETRIES):
            problems.append(f"{order}: {geo} must use {'ar250' if geo in AR250_GEOMETRIES else 'standard'}")
    counts = Counter(row[2] for row in CANDIDATES)
    if dict(counts) != {"pillar": 16, "ml": 4, "diamond": 16, "sin": 24}:
        problems.append(f"candidate family counts {dict(counts)}")
    first = CANDIDATES[0]
    if (first[3], first[4]) != ("P_p80_h00", "0.05"):
        problems.append("the trial is not P_p80_h00 at 0.05 m/s")
    return problems


def grid_keys():
    return {(geo, run_id(v)) for geo in CAMPAIGN_GEO_ID_ORDER for v in GRID_VELOCITIES}


def drivers():
    """``mfbo.mesh_study_case`` and ``campaign_v3`` (scripts on sys.path; import starts nothing)."""
    scripts = str(REPO / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import campaign_v3
    import mfbo.mesh_study_case as mesh_study

    return mesh_study, campaign_v3


def study_argv(job, data_root, *, python=None, resume=False):
    """The campaign_v3 solve command of this key, on ``data_root``, never meshing."""
    mesh_study, cv3 = drivers()
    spec_path = REPO / "configs" / "mesh_spec_v3.json"
    spec = mesh_study.load_mesh_spec(spec_path)
    emitted = cv3.solve_jobs(spec, spec_path, run_id_filter=[job["run"]], geo_ids=[job["geo"]],
                             max_aspect_ratio=250 if job["mesh"] == AR250_MESH else None)
    if len(emitted) != 1:
        raise ValueError(f"campaign_v3 emits {len(emitted)} solve jobs for {job['id']}")
    argv = list(emitted[0]["argv"])
    if argv.count("--reuse-mesh") != 1 or argv[1] != "scripts/mfbo/mesh_study_case.py":
        raise ValueError(f"Unexpected campaign_v3 solve command for {job['id']}: {argv}")
    argv[argv.index("--reuse-mesh")] = "--require-mesh"
    position = argv.index("--data-root") + 1
    if argv[position] != cv3.DATA_ROOT:
        raise ValueError("campaign_v3 data root changed")
    argv[position] = Path(data_root).as_posix()
    argv[0] = python or sys.executable
    if resume:
        argv.append("--resume")
    return argv


def planned_study(job, data_root, mesh_manifest=None):
    """The mesh and solver overrides ``mesh_study_case`` builds from ``study_argv`` (same calls, same order)."""
    mesh_study, _ = drivers()
    args = mesh_study.build_parser().parse_args(study_argv(job, data_root)[2:])
    changes = mesh_study.collect_overrides(
        m_max=args.m_max, m_min=args.m_min, m_cpg=args.m_cpg, bl_layers=args.bl_layers,
        bl_height_factor=args.bl_first_height_factor, spacer_bl_layers=args.spacer_bl_layers,
        local_proximity=mesh_study._json_object("--local-proximity", args.local_proximity),
        local_face_size=mesh_study._json_object("--local-face-size", args.local_face_size),
        membrane_bl_y1_um=args.membrane_bl_y1_um, membrane_bl_layers=args.membrane_bl_layers,
        bulk_max_size_mm=args.bulk_max_size, peel_layers=args.peel_layers, max_aspect_ratio=args.max_aspect_ratio)
    case, template, _ = mesh_study.load_mesh_template(args.geo_id)
    family = case["family"]
    spec_path = mesh_study.resolve_spec_path(args.mesh_spec)
    spec = mesh_study.load_mesh_spec(spec_path)
    mesh_study.require_changes_match(changes, mesh_study.family_settings(spec, family))
    spec_effective = mesh_study.effective_mesh_settings(spec, family, args.geo_id)
    provenance = mesh_study.provenance_fields(spec_path, family=family, geo_id=args.geo_id)
    suffix, geometry_root = mesh_study.resolve_geometry_request(args.geometry_suffix, args.geometry_root)
    overrides = mesh_study.apply_study_overrides(template, changes)
    overrides.update(mesh_study.geometry_meshing_overrides(suffix, geometry_root))
    overrides.update(provenance)
    if args.max_prism_aspect_ratio is not None:
        overrides["max_prism_aspect_ratio_threshold"] = float(args.max_prism_aspect_ratio)
    study_id = overrides["mesh_id"]
    if study_id != job["mesh"] or family != job["family"]:
        raise ValueError(f"{job['id']}: campaign_v3 resolves {family}/{study_id}, the plan says "
                         f"{job['family']}/{job['mesh']}")
    if mesh_manifest is not None:
        provenance = mesh_study.run_spec_provenance(provenance, mesh_manifest)
    entry, solver_template, _, _ = mesh_study.load_solver_template(args.geo_id, case["mesh_id"], args.case)
    solver = mesh_study.solver_overrides_for_study(solver_template, study_id)
    solver.update(provenance)
    solver["checkpoint_every"] = mesh_study.require_checkpoint_every(args.checkpoint_every)
    solver["run_id"] = args.case
    solver["case_name"] = args.case
    solver.update(mesh_study.convergence_profile_overrides(args.convergence_profile))
    if args.max_iterations is not None:
        solver["max_iterations"] = int(args.max_iterations)
    solver["enable_cp_live_monitor"] = bool(args.cp_live)
    return dict(mesh=overrides, solver=solver, spec_effective=spec_effective, production_mesh_id=case["mesh_id"],
                geometry_root=None if geometry_root is None else Path(geometry_root).as_posix(),
                template_entry=entry)


@functools.lru_cache(maxsize=None)
def _solver_template(geo, run):
    mesh_study, _ = drivers()
    production = mesh_study.load_mesh_template(geo)[0]["mesh_id"]
    return mesh_study.load_solver_template(geo, production, run)[1]


def template_difference(job, reference_run):
    """Solver template keys that differ between this key and an existing run of the same geometry."""
    new, old = copy.deepcopy(_solver_template(job["geo"], job["run"])), _solver_template(job["geo"], reference_run)
    return sorted(k for k in set(new) | set(old) if new.get(k) != old.get(k))


# -- campaign_v3 inventory ---------------------------------------------------------
def _plain_dir(path):
    info = os.lstat(path)
    return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & 0x400)


def _children(path):
    try:
        return sorted(os.scandir(path), key=lambda e: e.name)
    except OSError:
        return []


def classify_leaf(leaf, *, verify_hashes=False):
    """Status of one existing run leaf: complete, partial, failed or empty (read-only)."""
    from ro.report_binding import report_binding_status

    family, geo, mesh, run = leaf.parts[-4:]
    problems = []
    try:
        m = read_object(leaf / "manifest.json")
    except (OSError, ValueError) as exc:
        m, problems = {}, [f"manifest unreadable: {exc}"]
    finals = [leaf / f"{geo}_{run}_final.{ext}.h5" for ext in ("cas", "dat")]
    have_pair = all(p.is_file() and p.stat().st_size > 0 for p in finals)
    hashes = [m.get("final_case_sha256"), m.get("final_data_sha256")]
    hashed = all(isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes)
    if verify_hashes and have_pair and hashed and [sha256_file(p) for p in finals] != hashes:
        problems.append("final pair SHA-256 differs from the manifest")
    binding = report_binding_status(leaf) if m else "no manifest"
    if not m and not any(leaf.iterdir()):
        status = "empty"
    elif (leaf / "BROKEN").exists() or (m.get("stop_reason") in FAILED_STOPS and not have_pair):
        status = "failed"
    elif have_pair and hashed and binding == "bound":
        status = "complete"
    elif have_pair or m.get("stop_reason") == "RUNNING":
        status = "partial"
    else:
        status = "failed"
    for key, want in (("family", family), ("geo_id", geo), ("mesh_id", mesh), ("run_id", run)):
        if m and m.get(key) != want:
            problems.append(f"manifest {key}={m.get(key)!r}, path says {want!r}")
    velocity = number(m.get("u_target_ms"))
    if m and (velocity is None or run_id(velocity) != run):
        problems.append(f"u_target_ms {m.get('u_target_ms')!r} does not give run id {run}")
    if m and number(m.get("p_gauge_pa")) != PRESSURE:
        problems.append(f"p_gauge_pa {m.get('p_gauge_pa')!r} is not {PRESSURE}")
    return dict(family=family, geo=geo, mesh=mesh, run=run, status=status, velocity=velocity,
                gate=m.get("convergence_quality"), stop_reason=m.get("stop_reason"), git_head=m.get("git_head"),
                mesh_sha256=m.get("mesh_sha256"), final_sha256=hashes if hashed else None, binding=binding,
                iterations=m.get("iterations_run"), init_from=bool(m.get("init_from")),
                init_from_source=(m.get("init_from") or {}).get("leaf") if isinstance(m.get("init_from"), dict)
                else m.get("init_from"),
                reconstructed_class=_reconstructed_class(m) if m else None,
                execution=execution_record(m) if m else None,
                manifest_sha256=sha256_file(leaf / "manifest.json") if (leaf / "manifest.json").is_file() else None,
                problems=problems)


def _reconstructed_class(manifest):
    from ro.convergence_quality import convergence_class

    try:
        return convergence_class(manifest)
    except Exception as exc:  # noqa: BLE001 - recorded, never substituted
        return f"unavailable: {type(exc).__name__}"


def scan_campaign(source, *, verify_hashes=False):
    """Every run leaf under ``campaign_v3/runs`` (links and reparse points are never followed)."""
    root = source / "campaign_v3"
    runs = root / "runs"
    leaves, aside, ignored, problems = [], [], [], []
    if not runs.is_dir():
        return dict(leaves=leaves, aside=aside, ignored=ignored, problems=[f"missing {runs}"])
    for f in _children(runs):
        for g in _children(f.path):
            for m in _children(g.path):
                for r in _children(m.path):
                    path = Path(r.path)
                    rel = path.relative_to(source).as_posix()
                    if not _plain_dir(path):
                        if r.is_symlink() or getattr(r.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
                            problems.append(f"linked run directory: {rel}")
                        continue
                    if any(marker in r.name for marker in ASIDE_MARKERS) or "." in r.name:
                        aside.append(dict(source_id=rel, geo=g.name, mesh=m.name, run=r.name.split(".")[0]))
                        continue
                    if m.name not in BENCHMARK_MESHES or re.fullmatch(r"u\d+p\d+_p6M", r.name) is None:
                        ignored.append(rel)
                        continue
                    historical_path(source, path)
                    record = classify_leaf(path, verify_hashes=verify_hashes)
                    leaves.append(dict(record, source_id=rel))
    return dict(leaves=leaves, aside=aside, ignored=ignored, problems=problems)


def inventory_check(scan, *, include_sin):
    """95 existing keys, 31 geometries, and the candidates as exactly the missing keys."""
    grid = grid_keys()
    selected = {(j["geo"], j["run"]) for j in candidate_jobs(include_sin=include_sin)}
    every_candidate = {(j["geo"], j["run"]) for j in candidate_jobs(include_sin=True)}
    by_key = {}
    for leaf in scan["leaves"]:
        by_key.setdefault((leaf["geo"], leaf["run"]), []).append(leaf)
    existing = set(by_key) & grid
    problems = list(scan["problems"])
    geometries = {geo for geo, _ in existing}
    if len(existing) != EXPECTED_EXISTING_KEYS:
        problems.append(f"{len(existing)} existing benchmark keys, expected {EXPECTED_EXISTING_KEYS}")
    if len(geometries) != EXPECTED_GEOMETRIES:
        problems.append(f"{len(geometries)} geometries with results, expected {EXPECTED_GEOMETRIES}")
    for key in sorted(every_candidate & existing):
        problems.append(f"candidate {key[0]} {key[1]} already has a campaign_v3 leaf: "
                        f"{[l['source_id'] for l in by_key[key]]}")
    aside_keys = {(a["geo"], a["run"]) for a in scan["aside"]}
    for key in sorted(every_candidate & aside_keys):
        problems.append(f"candidate {key[0]} {key[1]} has a moved-aside leaf; an earlier failure is a separate retry plan")
    for key in sorted(grid - existing - every_candidate):
        problems.append(f"missing key {key[0]} {key[1]} is not in the candidate table")
    for leaf in scan["leaves"]:
        for text in leaf["problems"]:
            problems.append(f"{leaf['source_id']}: {text}")
    status = Counter(l["status"] for key in existing for l in by_key[key])
    key_status = {}
    for key in existing:
        states = {l["status"] for l in by_key[key]}
        key_status[f"{key[0]}/{key[1]}"] = ("complete" if "complete" in states else
                                            "partial" if "partial" in states else "failed")
    duplicates = {f"{k[0]}/{k[1]}": [l["source_id"] for l in v] for k, v in by_key.items() if len(v) > 1}
    missing = sorted(f"{g}/{r}" for g, r in grid - existing)
    return dict(existing_keys=len(existing), geometries=len(geometries), grid=len(grid), leaves=len(scan["leaves"]),
                leaf_status=dict(status), key_status=dict(Counter(key_status.values())),
                partial_or_failed_keys=sorted(k for k, v in key_status.items() if v != "complete"),
                quality=dict(Counter(str(l["gate"]) for key in existing for l in by_key[key])),
                # The raw manifest gate and today's reconstruction are kept apart; neither overwrites the other.
                reconstructed_quality=dict(Counter(str(l["reconstructed_class"]) for key in existing
                                                   for l in by_key[key])),
                gate_vs_reconstruction=sorted(f"{l['source_id']}: raw {l['gate']} / reconstructed "
                                              f"{l['reconstructed_class']}" for key in existing for l in by_key[key]
                                              if (l["gate"] == "PASS") != (l["reconstructed_class"] == "pass")),
                initialized_from=sorted(f"{l['source_id']} <- {l['init_from_source']}" for l in scan["leaves"]
                                        if l["init_from"]),
                stop_reasons=dict(Counter(str(l["stop_reason"]) for key in existing for l in by_key[key])),
                duplicate_keys=duplicates, missing_keys=missing, selected=sorted(f"{g}/{r}" for g, r in selected),
                outside_grid=sorted(f"{k[0]}/{k[1]}" for k in set(by_key) - grid),
                aside=[a["source_id"] for a in scan["aside"]], ignored=scan["ignored"],
                git_heads=dict(Counter(str(l["git_head"]) for key in existing for l in by_key[key])),
                fingerprint=hashlib.sha256(json.dumps(sorted(
                    (l["source_id"], l["manifest_sha256"], l["status"]) for l in scan["leaves"])).encode()).hexdigest(),
                problems=problems)


def references(scan, job):
    """Existing complete leaves of the same geometry and mesh, the template run first.

    A leaf initialised from another leaf (``init_from``) is a reference for settings,
    mesh and layout like any other; its initial field is never compared with or
    copied to the new fresh solve.
    """
    rows = [l for l in scan["leaves"] if l["geo"] == job["geo"] and l["mesh"] == job["mesh"]
            and l["status"] == "complete"]
    return sorted(rows, key=lambda l: (l["run"] != "u0p2_p6M", l["run"]))


# -- mesh, CAD -------------------------------------------------------------------------
def mesh_evidence(source, job, *, hash_file=True, sealed_sha=None):
    """The original campaign_v3 benchmark mesh of this key, verified in place (read-only)."""
    family, geo, mesh = job["family"], job["geo"], job["mesh"]
    if mesh not in BENCHMARK_MESHES:
        raise ValueError(f"{job['id']}: {mesh} is not a benchmark mesh")
    directory = historical_path(source, source / "campaign_v3" / "meshes" / family / geo / mesh)
    for path in (directory, *list(directory.parents)[:3]):
        if not path.is_dir() or not _plain_dir(path):
            raise ValueError(f"Missing or linked mesh directory: {path}")
    manifest = read_object(directory / "manifest.json")
    record = read_object(directory / "mesh_run_record.json")
    file = directory / f"{geo}_{mesh}.msh.h5"
    if not file.is_file() or file.is_symlink() or file.resolve() != file:
        raise ValueError(f"Missing or linked mesh file: {file}")
    if manifest.get("geo_id") != geo or manifest.get("mesh_id") != mesh:
        raise ValueError(f"Mesh manifest identity differs: {directory}")
    expected = manifest.get("mesh_sha256")
    if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        raise ValueError(f"Mesh manifest has no SHA-256: {directory}")
    if record.get("status") != "SUCCESS":
        raise ValueError(f"Mesh run record is not SUCCESS: {directory}")
    digest = sha256_file(file) if hash_file else sealed_sha
    if digest != expected:
        raise ValueError(f"Mesh file SHA-256 differs from its manifest: {file}")
    log = directory / f"mesh_log_{mesh}.txt"
    return dict(directory=directory.relative_to(source).as_posix(), mesh_sha256=expected, bytes=file.stat().st_size,
                manifest_sha256=sha256_file(directory / "manifest.json"),
                record_sha256=sha256_file(directory / "mesh_run_record.json"),
                log_sha256=sha256_file(log) if log.is_file() and not log.is_symlink() else None,
                geometry_sha256=manifest.get("geometry_sha256"), mesh_spec_sha256=manifest.get("mesh_spec_sha256"),
                mesh_spec_effective_sha256=manifest.get("mesh_spec_effective_sha256"),
                max_aspect_ratio_threshold=manifest.get("max_aspect_ratio_threshold"),
                aspect_ratio_gate=manifest.get("aspect_ratio_gate"), AR_max=manifest.get("AR_max"),
                cell_count=manifest.get("cell_count"), n_buffer_in=manifest.get("n_buffer_in"),
                n_active_cells=manifest.get("n_active_cells"))


def cad_evidence(source, job, plan, mesh_dir):
    """Converted PMDB, its parity record, and the campaign_v3 reuse check of the mesh against it."""
    mesh_study, _ = drivers()
    cad_root = historical_path(source, source / "geometries_pmdb")
    pmdb = mesh_study.require_converted_pmdb(cad_root, job["family"], job["geo"])
    parity = mesh_study.require_passed_parity(cad_root, job["geo"])
    digest = sha256_file(pmdb)
    manifest = mesh_study.require_reusable_mesh(mesh_dir, plan["mesh"], pmdb, digest,
                                                spec_effective=plan["spec_effective"])
    if manifest.get("geometry_sha256") not in (None, digest):
        raise ValueError(f"Mesh geometry SHA-256 differs from the PMDB: {mesh_dir}")
    return dict(pmdb=pmdb.relative_to(source).as_posix(), pmdb_sha256=digest,
                parity=parity.relative_to(source).as_posix(), parity_sha256=sha256_file(parity))


# -- settings comparison -----------------------------------------------------------------
def effective_spec_evidence(plan, mesh_manifest):
    """The effective mesh-spec fingerprint a solve on this mesh records, and what it rests on.

    Three different hashes: ``mesh_sha256`` is the mesh file; ``mesh_spec_sha256`` the bytes of
    the whole spec file; ``mesh_spec_effective_sha256`` the settings that spec resolves to for
    one geometry. The solver writes the mesh manifest's effective hash, else the requested one
    (``_stamp_campaign_provenance``: ``recorded or requested``). A mesh older than the field has
    none, so the requested fingerprint is computed here from the resolved settings and accepted
    only when the mesh manifest's own recorded parameters equal those settings. No value is
    taken from a run manifest. The aspect ceiling of ``_ar250`` is not a spec field: that mesh
    is told apart by its mesh id, threshold and file hash, not by this fingerprint.
    """
    requested = effective_settings_sha256(plan["spec_effective"])
    if plan["solver"].get("mesh_spec_effective_sha256") != requested:
        raise ValueError(f"the planned solve requests effective spec "
                         f"{plan['solver'].get('mesh_spec_effective_sha256')}, its settings give {requested}")
    recorded = mesh_manifest.get("mesh_spec_effective_sha256")
    if recorded not in (None, ""):
        if recorded != requested:
            raise ValueError(f"mesh_spec_effective_sha256: mesh manifest {recorded}, planned settings {requested}")
        basis = "recorded on the mesh manifest and equal to the planned settings"
    else:
        differences = legacy_manifest_mismatches(mesh_manifest, plan["spec_effective"])
        if differences:
            raise ValueError("the mesh manifest records no mesh_spec_effective_sha256 and its parameters differ "
                             "from the planned settings: " + "; ".join(differences))
        basis = "not recorded on the mesh manifest; computed from the planned settings, which equal its parameters"
    return dict(value=requested, recorded_on_mesh=recorded or None, basis=basis, settings=plan["spec_effective"])


def expected_run_fields(plan, mesh_manifest):
    from configs import run_config
    from ro.fluent_launch import resolve_fluent_mpi
    from ro.udm_layout import parse_ro_analytic_cwall_from_udf_path

    solver = plan["solver"]
    fields = dict(
        p_gauge_pa=solver.get("outlet_gauge_pressure"),
        inlet_bc_type="parabolic" if solver.get("use_inlet_velocity_profile",
                                                 run_config.use_inlet_velocity_profile) else "plug",
        udf_version=solver.get("udf_source_file_name", run_config.udf_source_file_name),
        analytic_cwall=parse_ro_analytic_cwall_from_udf_path(REPO / "udfs" / UDF),
        checkpoint_every=solver.get("checkpoint_every"),
        mesh_sha256=mesh_manifest.get("mesh_sha256"),
        mesh_spec_sha256=solver.get("mesh_spec_sha256", mesh_manifest.get("mesh_spec_sha256")),
        mesh_spec_effective_sha256=effective_spec_evidence(plan, mesh_manifest)["value"],
        fluent_mpi=resolve_fluent_mpi(solver.get("fluent_mpi", run_config.fluent_mpi)),
        processor_count=solver.get("processor_count", run_config.processor_count),
        **{k: solver.get(k) for k in ("qoi_stop_criterion", "qoi_previous_values_to_consider",
                                      "qoi_initial_values_to_ignore", "qoi_stop_include_cp", "qoi_window_after_ramp")},
    )
    settings = {k: solver.get(k, getattr(run_config, k, None)) for k in SOLVER_SETTING_FIELDS}
    return fields, settings


def expected_stop_record(plan):
    """The stop fields the solver writes for the planned solve, known before it runs."""
    from configs import run_config

    solver = plan["solver"]
    if solver.get("enable_cp_live_monitor"):
        raise ValueError("cp_live is not part of the benchmark policy (Fluent 25.1 cannot evaluate it)")
    return dict(ramp_full_iteration=solver.get("ramp_full_iteration", run_config.ramp_full_iteration),
                qoi_stop_reports=[*STOP_REPORTS, *([CP_MONITOR_WINDOW] if solver.get("qoi_stop_include_cp") else [])],
                cp_monitor_name=CP_MONITOR_WINDOW, cp_monitor_scope=CP_MONITOR_SCOPE)


def _same(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) \
            and not isinstance(b, bool):
        return math.isclose(float(a), float(b), rel_tol=1e-12, abs_tol=0.0)
    return a == b


def window_provenance(geo, manifest, table=None):
    """The window a leaf recorded against the geometry's row of the evaluation-window table.

    The table rows were decided on the production meshes (``max085``/``max060``); a
    benchmark leaf on another mesh inherits the row (``geo_row_production_mesh``,
    ``evaluation_window_table._require_exact_window_mesh`` is False off ``C:/ro_data``),
    so a table mesh id different from the run mesh is expected, not a failure.
    """
    table = table or json.loads((REPO / "configs/evaluation_window_table.json").read_text(encoding="utf-8"))
    row = table.get(geo) or {}
    if not row:
        return [f"no evaluation-window row for {geo}"]
    problems = []
    for field, key in (("n_lead_excluded", "n_lead_excluded"), ("excluded_length_m", "excluded_length_m"),
                       ("window_length_m", "window_length_m"), ("window_table_version", "date"),
                       ("window_table_mesh_id", "mesh_id")):
        recorded, wanted = manifest.get(field), row.get(key)
        if recorded is None:
            problems.append(f"{field} not recorded")
        elif isinstance(wanted, float) and isinstance(recorded, (int, float)):
            if not math.isclose(float(recorded), wanted, rel_tol=1e-12, abs_tol=1e-12):
                problems.append(f"{field} {recorded!r} != table {wanted!r}")
        elif recorded != wanted:
            problems.append(f"{field} {recorded!r} != table {wanted!r}")
    expected_source = "geo_row_production_mesh" if row.get("mesh_id") != manifest.get("mesh_id") else "geo_id"
    if manifest.get("window_source") != expected_source:
        problems.append(f"window_source {manifest.get('window_source')!r}, expected {expected_source!r}")
    return problems


def planned_values(settings):
    """Every value known before the solve, by manifest key (``solver_settings.<key>`` for nested ones)."""
    return {**settings["planned_fields"], **settings["planned_stop_record"],
            **{f"solver_settings.{k}": v for k, v in settings["planned_solver_settings"].items()}}


def recorded_value(manifest, key):
    section, _, name = key.rpartition(".")
    return (manifest.get(section) or {} if section else manifest).get(name)


def setting_differences(settings, manifest):
    """``({key: (recorded, planned)}, [keys not recorded])`` of one manifest against the plan."""
    differences, missing = {}, []
    for key, want in planned_values(settings).items():
        value = recorded_value(manifest, key)
        if value is None:
            if want is not None:
                missing.append(key)
        elif not _same(value, want):
            differences[key] = (value, want)
    return differences, missing


def new_run_problems(settings, manifest, *, complete=True):
    """The new run against its own plan: nothing may differ, and (``complete``) the mesh and policy are recorded.

    Used on a saved final pair before it is only extracted, on a checkpoint before it is
    resumed (``complete=False``: an interrupted setup rewrites the manifest before the stop
    fields) and on the finished key. Historical variations never apply here.
    """
    differences, missing = setting_differences(settings, manifest)
    problems = [f"{k}: new {a!r}, planned {b!r}" for k, (a, b) in differences.items()]
    if complete:
        problems += [f"{k}: not recorded by the new run" for k in REQUIRED_NEW_KEYS if k in missing]
    return problems


def execution_record(manifest):
    """How a leaf was run and ended. The cap, the iterations reached and the gate are separate facts."""
    from ro.init_from import INIT_FROM_FIELD

    init = manifest.get(INIT_FROM_FIELD)
    return dict({k: recorded_value(manifest, k) for k in POLICY_KEYS}, git_head=manifest.get("git_head"),
                iterations_run=manifest.get("iterations_run"), stop_reason=manifest.get("stop_reason"),
                convergence_quality=manifest.get("convergence_quality"), **{"continue": manifest.get("continue")},
                archived_caps=_archived_caps(manifest), final_provenance=manifest.get("final_provenance"),
                init_from=init.get("leaf") if isinstance(init, dict) else init)


def _archived_caps(manifest):
    """Iteration caps of the earlier attempts of a leaf, oldest first."""
    return [(a.get("solver_settings") or {}).get("max_iterations")
            for a in manifest.get("solver_settings_attempts") or [] if isinstance(a, dict)]


def _continue_record(manifest):
    record = manifest.get("continue")
    if not isinstance(record, dict) or not all(
            type(record.get(k)) is int and record[k] > 0 for k in ("start", "target", "continue_every")):
        return None
    return record


@functools.lru_cache(maxsize=None)
def revision_stop_rule(head):
    """What the code at ``head`` did with CP in the campaign_v3 stop, read from that revision."""
    unknown = dict(cp_always_in_stop=None, continue_inherits_rule=None)
    if not isinstance(head, str) or re.fullmatch(r"[0-9a-f]{40}", head) is None:
        return unknown
    stop = git("show", f"{head}:src/ro/convergence_stop.py")
    driver = git("show", f"{head}:scripts/mfbo/mesh_study_case.py")
    if stop is None or driver is None:
        return unknown
    values = [value for function in ast.parse(stop).body
              if isinstance(function, ast.FunctionDef) and function.name == "campaign_v3_stop_overrides"
              for node in ast.walk(function) if isinstance(node, ast.Dict)
              for key, value in zip(node.keys, node.values)
              if isinstance(key, ast.Constant) and key.value == "qoi_stop_include_cp"]
    return dict(cp_always_in_stop=len(values) == 1 and isinstance(values[0], ast.Constant) and values[0].value is True,
                continue_inherits_rule="def inherit_recorded_stop_rule(" in driver)


def _cp_stop_variation(planned, manifest):
    """0.20 m/s leaves solved before 430bf9b: cp_window was one more condition of the stop."""
    reasons = []
    if manifest.get("qoi_stop_include_cp") is not True or planned["qoi_stop_include_cp"] is not False:
        reasons.append("only a recorded CP stop against a plan without it is known")
    wanted = [*STOP_REPORTS, CP_MONITOR_WINDOW]
    if manifest.get("qoi_stop_reports") != wanted:
        reasons.append(f"qoi_stop_reports {manifest.get('qoi_stop_reports')!r} is not {wanted}")
    if (manifest.get("cp_monitor_name"), manifest.get("cp_monitor_scope")) != (CP_MONITOR_WINDOW, CP_MONITOR_SCOPE):
        reasons.append(f"CP monitor {manifest.get('cp_monitor_name')!r}/{manifest.get('cp_monitor_scope')!r} is not "
                       f"{CP_MONITOR_WINDOW}/{CP_MONITOR_SCOPE}")
    head = manifest.get("git_head")
    rule, continued = revision_stop_rule(head), _continue_record(manifest)
    basis = None
    if rule["cp_always_in_stop"]:
        basis = f"the campaign_v3 stop at {str(head)[:12]} always contained the CP monitor"
    elif rule["continue_inherits_rule"] and continued:
        basis = f"continued at {str(head)[:12]}, which keeps the stop rule the leaf was first solved with"
    else:
        reasons.append(f"the code at {str(head)[:12]} does not explain CP in the stop")
    return basis, reasons


def _cap_variation(planned, manifest):
    """Leaves first continued before 2728bc0: a continue chunk target replaced the recorded cap.

    ``571b3c2`` wrote each chunk's absolute target into ``solver_settings.max_iterations``;
    ``2728bc0`` moved it to the ``continue`` record but restored whatever cap it found. The
    original solve's cap is still on the archived attempts.
    """
    cap, original = recorded_value(manifest, CAP_KEY), planned[CAP_KEY]
    record, archived = _continue_record(manifest), _archived_caps(manifest)
    reasons = []
    if record is None:
        reasons.append("no continue record")
    elif not (type(cap) is int and original < cap <= record["target"] and original <= record["start"] <= cap
              and (cap - original) % record["continue_every"] == 0):
        reasons.append(f"{cap!r} is not a chunk target of the continue {record}")
    if not archived or archived[0] != original:
        reasons.append(f"the first archived attempt has cap {archived[0] if archived else None!r}, not {original}")
    return (f"continue chunk target written over the original cap {original}, which the first archived attempt "
            "still records"), reasons


def historical_variations(settings, manifest, differences):
    """Accepted differences of one existing leaf, and why the other policy differences are refused.

    Two rules, both limited to ``HISTORICAL_VARIATION_RUNS`` and both proven from the leaf's
    manifest and the repository history; every accepted one is returned for the report, the
    sealed queue and the receipts. Physics, mesh, discretisation and window fields have no rule.
    """
    planned = planned_values(settings)
    accepted, refused = [], {}
    for rule, keys, check in (("cp_window_in_stop_before_430bf9b", STOP_POLICY_KEYS, _cp_stop_variation),
                              ("continue_target_recorded_as_cap_before_2728bc0", (CAP_KEY,), _cap_variation)):
        found = [k for k in keys if k in differences]
        if not found:
            continue
        basis, reasons = check(planned, manifest)
        if manifest.get("run_id") not in HISTORICAL_VARIATION_RUNS:
            reasons = [f"no historical variation is known for {manifest.get('run_id')}", *reasons]
        if reasons:
            refused.update({k: "; ".join(reasons) for k in found})
        else:
            accepted.append(dict(rule=rule, keys=found, existing={k: differences[k][0] for k in found},
                                 planned={k: differences[k][1] for k in found}, basis=basis,
                                 ended_at_iteration_cap=manifest.get("stop_reason") == "max_iter_reached"))
    return accepted, refused


def compare_reference(settings, manifest, *, new=None):
    """One existing leaf against the plan and, after the solve, against the new run manifest.

    The only comparison with an existing leaf: preflight, the run-time evidence check and the
    check of a finished key all call it, so a difference cannot pass one and fail another.
    """
    differences, missing = setting_differences(settings, manifest)
    accepted, refused = historical_variations(settings, manifest, differences)
    covered = {k for v in accepted for k in v["keys"]}
    mismatches = [f"{k}: existing {a!r}, planned {b!r}" + (f" ({refused[k]})" if k in refused else "")
                  for k, (a, b) in differences.items() if k not in covered]
    if new is not None:
        for key in (*POST_RUN_FIELDS, *(f"solver_settings.{k}" for k in POST_RUN_SOLVER_FIELDS)):
            a, b = recorded_value(manifest, key), recorded_value(new, key)
            if a is None or b is None:
                missing.append(key)
            elif not _same(a, b):
                mismatches.append(f"{key}: existing {a!r}, new {b!r}")
    return dict(mismatches=mismatches, unverifiable=sorted(set(missing)), variations=accepted)


def field_coverage(job_id, settings, compared):
    """Each planned value must be recorded and equal on at least one existing leaf of the geometry.

    A field a leaf did not record is listed as missing (never filled with a current default)
    and an accepted historical variation is not a precedent; a key without any leaf that
    records the planned value, or reconstructs it from independent evidence, blocks.
    """
    def shown(key, c):
        return key in c["reconstructed"] or (key not in c["unverifiable"]
                                             and not any(key in v["keys"] for v in c["variations"]))

    return [f"{job_id}: no existing leaf of this geometry records {key} as planned; equivalence of that setting "
            "cannot be shown"
            for key, want in planned_values(settings).items()
            if want is not None and not any(shown(key, c) for c in compared)]


def policy_by_velocity(scan):
    """Execution policies recorded by the complete benchmark leaves at each velocity (nothing assumed equal)."""
    table = {}
    for leaf in scan["leaves"]:
        if leaf["status"] != "complete":
            continue
        policy = {k: leaf["execution"][k] for k in POLICY_KEYS}
        rows = table.setdefault(leaf["run"], [])
        row = next((r for r in rows if r["policy"] == policy), None)
        if row is None:
            row = dict(policy=policy, leaves=[], git_heads=[])
            rows.append(row)
        row["leaves"].append(leaf["source_id"])
        row["git_heads"] = sorted({*row["git_heads"], str(leaf["git_head"])})
    return dict(sorted(table.items()))


def velocity_policy_problems(run, settings, table):
    """The planned policy must be the one every existing leaf at this velocity records."""
    planned = {k: planned_values(settings)[k] for k in POLICY_KEYS}
    rows = table.get(run, [])
    problems = [f"{run}: {len(r['leaves'])} existing leaves at this velocity record {k}={r['policy'][k]!r}, "
                f"planned {planned[k]!r} (first: {r['leaves'][0]})"
                for r in rows for k in POLICY_KEYS
                if r["policy"][k] is not None and not _same(r["policy"][k], planned[k])]
    if not any(r["policy"] == planned for r in rows):
        problems.append(f"{run}: no existing leaf at this velocity records the planned policy {planned}")
    return problems


def same_layout(a, b, tolerance=1e-9):
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same_layout(x, y, tolerance) for x, y in zip(a, b))
    if isinstance(a, float) or isinstance(b, float):
        return abs(a - b) <= tolerance
    return a == b


def post_run_basis(source, refs, *, trial):
    """What the checks after a solve compare with, tested before any solve.

    A finished key is compared with every existing leaf on values nobody can plan (viscous
    state, schemes, window layout, inlet flow) and on the material readbacks of the first leaf
    that has them. Leaves that disagree with each other would refuse any result, and a trial
    without a material readback to compare with could never pass: both are found here.
    """
    drivers()
    from mfbo.validation_worker import source_material_states

    problems, materials, first, flow = [], {}, {}, {}
    for ref in refs:
        leaf, name = source / ref["source_id"], ref["source_id"]
        manifest = read_object(leaf / "manifest.json")
        raw = read_object(leaf / "post/reports/raw_report_values.json").get("derived_values", {})
        values = {**{k: recorded_value(manifest, k) for k in (
            *POST_RUN_FIELDS, *(f"solver_settings.{k}" for k in POST_RUN_SOLVER_FIELDS))},
            **{f"raw.{k}": raw.get(k) for k in RAW_LAYOUT_FIELDS}}
        try:
            values["material_readbacks"] = source_material_states(leaf)[0]
            materials[name] = "available"
        except (Blocked, OSError, ValueError) as exc:
            materials[name] = f"unavailable: {type(exc).__name__}: {exc}"
        for key, value in values.items():
            if value is None:
                continue
            other, wanted = first.setdefault(key, (name, value))
            if not (same_layout(value, wanted) if key.startswith("raw.") else _same(value, wanted)):
                problems.append(f"existing leaves disagree on {key}, no new solve can match both: {other} {wanted!r}, "
                                f"{name} {value!r}")
        inflow = number(raw.get("m_in_with_sources"))
        if inflow and ref["velocity"]:
            flow[name] = abs(inflow) / ref["velocity"]
    if not flow:
        problems.append("no existing leaf records the inlet mass flow the finished key is compared with")
    elif max(flow.values()) / min(flow.values()) > (1 + FLOW_SCALING_TOLERANCE) / (1 - FLOW_SCALING_TOLERANCE):
        problems.append(f"inlet mass flow does not scale with velocity among the existing leaves: {flow}")
    if trial and "material_readbacks" not in first:
        problems.append(f"no existing leaf has material readbacks to compare the trial with: {materials}")
    return dict(materials=materials, inlet_flow_per_velocity=flow, problems=problems)


# -- UDF and revisions --------------------------------------------------------------------
def git(*args, binary=False):
    result = subprocess.run(["git", *args], cwd=REPO, capture_output=True, check=False)
    if result.returncode:
        return None
    return result.stdout if binary else result.stdout.decode("utf-8", "replace")


def literal_assignments(text):
    values = {}
    for node in ast.parse(text).body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(
            node, ast.AnnAssign) and node.value is not None else []
        for target in targets:
            if isinstance(target, ast.Name):
                try:
                    values[target.id] = ast.literal_eval(node.value)
                except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
                    values.pop(target.id, None)
    return values


def head_evidence(head, geos):
    """UDF bytes, physics constants and window rows at one original solve revision against this checkout."""
    if not isinstance(head, str) or re.fullmatch(r"[0-9a-f]{40}", head) is None:
        return dict(head=head, present=False, problems=[f"git_head {head!r} is not a revision"])
    if git("cat-file", "-e", f"{head}^{{commit}}") is None:
        return dict(head=head, present=False, problems=[f"revision {head} is not in this repository"])
    problems, info = [], []
    udf = git("show", f"{head}:udfs/{UDF}", binary=True)
    udf_sha = None if udf is None else hashlib.sha256(udf).hexdigest()
    if udf_sha != UDF_SHA:
        problems.append(f"{UDF} at {head[:12]} has SHA-256 {udf_sha}")
    for name, critical in (("configs/run_config.py", CRITICAL_RUN_CONFIG),
                           ("configs/batch_config.py", CRITICAL_BATCH_CONFIG)):
        old_text, new_text = git("show", f"{head}:{name}"), (REPO / name).read_text(encoding="utf-8")
        if old_text is None:
            problems.append(f"{name} missing at {head[:12]}")
            continue
        old, new = literal_assignments(old_text), literal_assignments(new_text)
        for key in sorted(set(old) | set(new)):
            if old.get(key) != new.get(key):
                (problems if key in critical else info).append(
                    f"{name}:{key} {old.get(key, '<absent>')!r} -> {new.get(key, '<absent>')!r}")
    table_old = git("show", f"{head}:configs/evaluation_window_table.json")
    table_new = json.loads((REPO / "configs/evaluation_window_table.json").read_text(encoding="utf-8"))
    if table_old is None:
        problems.append(f"evaluation window table missing at {head[:12]}")
    else:
        old_table = json.loads(table_old)
        for geo in geos:
            a, b = _window_row(old_table, geo), _window_row(table_new, geo)
            if a != b:
                problems.append(f"evaluation window of {geo} changed since {head[:12]}: {a} -> {b}")
    changed = git("diff", "--name-only", head, "--", *SOLVER_FILES, *POST_FILES) or ""
    files = [line for line in changed.splitlines() if line]
    return dict(head=head, present=True, udf_sha256=udf_sha, stop_rule=revision_stop_rule(head), problems=problems,
                literal_changes=info,
                changed_solver_files=[f for f in files if f in SOLVER_FILES],
                changed_postprocessing_files=[f for f in files if f in POST_FILES])


def _window_row(table, geo):
    for key in ("geometries", "geo_ids", "records"):
        if isinstance(table.get(key), dict) and geo in table[key]:
            return table[key][geo]
    return table.get(geo)


def case_udf_evidence(source, leaf, velocity):
    """The case-local UDF of an existing leaf against the solver's patch of the master, byte for byte."""
    from ro.udf_patch import patch_case_udf

    master = (REPO / "udfs" / UDF).read_bytes()
    path = source / leaf / UDF
    if not path.is_file() or path.is_symlink():
        return dict(leaf=leaf, ok=False, reason="missing")
    observed = path.read_bytes()
    expected = patch_case_udf(master, 0, float(velocity))
    return dict(leaf=leaf, ok=observed == expected, case_sha256=hashlib.sha256(observed).hexdigest(),
                expected_sha256=hashlib.sha256(expected).hexdigest(),
                reason=None if observed == expected else "bytes differ from the independent patch of the master UDF")


def historical_case_udfs(source, scan):
    """Case-local UDF digests of every complete existing leaf, grouped by target velocity.

    The solver patches two macros of the master UDF per case (``ro.udf_patch``):
    ``SALT_YI_INDEX`` (0, NaCl) and ``U_TARGET`` (the target velocity, ``.10g``), and
    writes LF line ends. The master holds ``U_TARGET 0.2`` and ``SALT_YI_INDEX 0`` with
    LF ends, so the 0.20 m/s case file is byte-identical to the master and every other
    velocity has exactly one digest of its own. Exactly that digest is required.
    """
    groups, problems = {}, []
    for leaf in scan["leaves"]:
        if leaf["status"] != "complete" or leaf["velocity"] is None:
            continue
        path = source / leaf["source_id"] / UDF
        digest = sha256_file(path) if path.is_file() and not path.is_symlink() else "missing"
        groups.setdefault(format(leaf["velocity"], ".10g"), Counter())[digest] += 1
    by_velocity = {}
    for velocity, digests in sorted(groups.items()):
        expected = planned_udf(velocity)
        by_velocity[velocity] = dict(digests=dict(digests), reproduced=expected)
        if set(digests) != {expected}:
            problems.append(f"case-local UDFs at {velocity} m/s are {dict(digests)}, the independent patch is {expected}")
    return dict(by_velocity=by_velocity, problems=problems)


def planned_udf(velocity):
    from ro.udf_patch import patch_case_udf

    return hashlib.sha256(patch_case_udf((REPO / "udfs" / UDF).read_bytes(), 0, float(velocity))).hexdigest()


# -- validation roots ----------------------------------------------------------------------
def validation_overlap(source, jobs, *, verify_receipt=None):
    """Validation solves at a candidate condition. Historical extracts are not solves."""
    rows = []
    for name in ALL_CAMPAIGNS:
        if name == CAMPAIGN:
            continue
        root = source / name
        if not root.is_dir():
            continue
        try:
            queue = read_object(root / "validation.queue.json")
            state = read_object(root / "validation.state.json")
        except (OSError, ValueError) as exc:
            rows.append(dict(campaign=name, problem=f"unreadable queue/state: {exc}"))
            continue
        for job in queue.get("jobs", []):
            if job.get("kind") in ("solve", "travel_reference") and job.get("geo"):
                entry = state.get("jobs", {}).get(job["id"], {})
                rows.append(dict(campaign=name, id=job["id"], origin="queue", kind=job.get("kind"), geo=job["geo"],
                                 velocity=number(job.get("velocity")), pressure=job.get("pressure_pa", PRESSURE),
                                 mesh=job.get("mesh"), init=job.get("init_source"), status=entry.get("status"),
                                 result=entry.get("result"), root=str(root)))
        summary = root / "validation_summary.csv"
        if summary.is_file():
            import csv

            with summary.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    if row.get("record_type") == "bo_evaluation" or row.get("group") in ("R", "Q6"):
                        continue
                    if row.get("geo") and number(row.get("u_m_s")) is not None:
                        rows.append(dict(campaign=name, id=row.get("job_id"), origin="summary", geo=row["geo"],
                                         velocity=number(row["u_m_s"]), pressure=PRESSURE, mesh=row.get("mesh"),
                                         status=row.get("status")))
    duplicates, related, problems = [], [], [r["problem"] for r in rows if "problem" in r]
    for job in jobs:
        for row in rows:
            if "problem" in row or row["geo"] != job["geo"] or row["velocity"] is None \
                    or abs(row["velocity"] - float(job["velocity"])) > 1e-9:
                continue
            same = row["mesh"] == job["mesh"] and number(row["pressure"]) == PRESSURE and not row.get("init")
            item = dict(row, candidate=job["id"])
            if same:
                if row.get("result") and verify_receipt is not None:
                    try:
                        verify_receipt(Path(row["root"]), read_object(Path(row["root"]) / row["result"]))
                        item["receipt"] = "verified"
                    except Exception as exc:  # noqa: BLE001 - reported, and the duplicate still blocks
                        item["receipt"] = f"unverified: {exc}"
                duplicates.append(item)
                problems.append(f"{job['id']} {job['geo']} {job['velocity']} m/s was already solved in "
                                f"{row['campaign']} job {row['id']} ({row['origin']}, receipt {item.get('receipt')})")
            else:
                related.append(item)
    return dict(scanned=len(rows), duplicates=duplicates, related=related, problems=problems)


# -- paths and disk ------------------------------------------------------------------------
def _relative_files(directory):
    out = []

    def walk(path, prefix):
        for entry in _children(path):
            info = entry.stat(follow_symlinks=False)
            if entry.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                continue
            rel = f"{prefix}{entry.name}"
            out.append(rel)
            if stat.S_ISDIR(info.st_mode):
                walk(entry.path, rel + "/")

    walk(directory, "")
    return out


def attempt_leaf(root, job, attempt="a01"):
    return Path(root) / "jobs" / job["id"] / attempt / "d" / "runs" / job["family"] / job["geo"] / job["mesh"] / job["run"]


def path_budget(source, root, jobs, refs):
    """Longest predicted path per job: the new leaf plus every relative path of the existing leaves."""
    checks = []
    for job in jobs:
        leaf = attempt_leaf(root, job, "a99")
        mesh_files = [Path(root) / "jobs" / job["id"] / "a99" / "d" / "meshes" / job["family"] / job["geo"]
                      / job["mesh"] / f"{job['geo']}_{job['mesh']}.msh.h5",
                      Path(root) / "models" / "meshes" / job["family"] / job["geo"] / job["mesh"]
                      / f"{job['geo']}_{job['mesh']}.msh.h5"]
        longest = max(len(str(p)) for p in mesh_files)
        worst = None
        for ref in refs.get(job["id"], []):
            for rel in _relative_files(source / ref["source_id"]):
                rel = rel.replace(ref["run"], job["run"])
                if rel.startswith("post/reports/"):
                    rel = "post/reports.tmp_20261231T235959Z_99999999/" + rel[len("post/reports/"):]
                n = len(str(leaf)) + 1 + len(rel)
                if n > longest:
                    longest, worst = n, rel
        for name in ("validation_membrane.npz", "validation_membrane.json"):
            longest = max(longest, len(str(leaf / "post" / "reports.tmp_20261231T235959Z_99999999" / name)))
        checks.append(dict(job=job["id"], predicted=longest, worst=worst, ok=longest <= MAX_PATH))
    return dict(limit=MAX_PATH, checks=checks, passed=all(c["ok"] for c in checks))


def final_pair_bytes(source, ref):
    total = 0
    for ext in ("cas", "dat"):
        path = source / ref["source_id"] / f"{ref['geo']}_{ref['run']}_final.{ext}.h5"
        total += path.stat().st_size if path.is_file() else 0
    return total


def disk_estimate(source, jobs, refs, meshes, *, reserve_gib):
    """Staged meshes, retained finals and reports, the largest transient solve and one failed retry."""
    rows, unique_mesh = [], {}
    for job in jobs:
        measured = max((final_pair_bytes(source, r) for r in refs.get(job["id"], [])), default=0) / GIB
        pair = max(measured, job["audit_pair_gib"])
        transient = 2 * pair + TEMP_ALLOWANCE_GIB
        rows.append(dict(job=job["id"], pair_gib=pair, measured_pair_gib=measured, retained_gib=pair + REPORT_ALLOWANCE_GIB,
                         transient_gib=transient, stage_need_gib=transient + pair + REPORT_ALLOWANCE_GIB))
        mesh = meshes.get(job["id"]) or {}
        unique_mesh[(job["geo"], job["mesh"])] = mesh.get("bytes", 0) / GIB
    retained = sum(r["retained_gib"] for r in rows)
    peak = max((r["transient_gib"] for r in rows), default=0.0)
    retry = max((r["pair_gib"] for r in rows), default=0.0)
    staged = sum(unique_mesh.values())
    return dict(per_job=rows, retained_gib=retained, staged_mesh_gib=staged, peak_transient_gib=peak,
                failed_retry_gib=retry, reserve_gib=reserve_gib, need_gib=reserve_gib + retained + staged + peak + retry,
                estimated_hours=sum(j["audit_hours"] for j in jobs))


def job_stage_need_gib(disk, job_id):
    row = next((r for r in disk["per_job"] if r["job"] == job_id), None)
    return 0.0 if row is None else row["stage_need_gib"]


def template_path():
    """The Fluent template case the solver of this checkout reads (``templates/``, not in git)."""
    from configs import run_config

    return REPO / "templates" / run_config.template_case_file_name


# -- analysis --------------------------------------------------------------------------------
def interpolation_brackets(existing, new, target_pa_per_m=25000.0):
    """Per geometry, whether PASS points measured below and above the target gradient exist.

    Nothing is called interpolable from velocities alone: only measured gradients of
    accepted (PASS) solves count, existing or new.
    """
    points = {}
    for row in [*existing, *new]:
        dp = number(row.get("dp"))
        if dp is None:
            continue
        points.setdefault(row["geo"], []).append(dict(run=row["run"], dp=dp, gate=row.get("gate"),
                                                      origin=row.get("origin")))
    result = {}
    for geo, rows in sorted(points.items()):
        accepted = [r for r in rows if r["gate"] == "PASS"]
        below = [r for r in accepted if r["dp"] <= target_pa_per_m]
        above = [r for r in accepted if r["dp"] >= target_pa_per_m]
        result[geo] = dict(points=sorted(rows, key=lambda r: r["dp"]), brackets_target=bool(below and above),
                           target_pa_per_m=target_pa_per_m)
    return result


def preflight_inputs(source, root, *, include_sin, reserve_gib, hash_meshes=True, verify_final_hashes=False,
                     verify_receipt=None, sealed_meshes=None):
    """Everything ``prepare`` seals, plus the problems that refuse it. Read-only."""
    jobs = candidate_jobs(include_sin=include_sin)
    problems = []
    if sha256_file(REPO / "udfs" / UDF) != UDF_SHA:
        problems.append(f"udfs/{UDF} SHA-256 is not {UDF_SHA}")
    scan = scan_campaign(source, verify_hashes=verify_final_hashes)
    inventory = inventory_check(scan, include_sin=include_sin)
    problems += inventory["problems"]
    refs, meshes, cads, settings, case_udfs, basis = {}, {}, {}, {}, {}, {}
    policies, policy_problems = policy_by_velocity(scan), []
    for job in jobs:
        refs[job["id"]] = references(scan, job)
        if not refs[job["id"]]:
            problems.append(f"{job['id']}: no complete existing leaf of {job['geo']} on {job['mesh']} to compare with")
        try:
            sealed = (sealed_meshes or {}).get(job["id"], {}).get("mesh_sha256")
            meshes[job["id"]] = mesh_evidence(source, job, hash_file=hash_meshes, sealed_sha=sealed)
            directory = source / meshes[job["id"]]["directory"]
            plan = planned_study(job, root / "jobs" / job["id"] / "a01" / "d", read_object(directory / "manifest.json"))
            if plan["geometry_root"] != (source / "geometries_pmdb").as_posix():
                raise ValueError(f"the solve reads CAD from {plan['geometry_root']}, not {source / 'geometries_pmdb'}")
            cads[job["id"]] = cad_evidence(source, job, plan, directory)
            mesh_manifest = read_object(directory / "manifest.json")
            effective_spec = effective_spec_evidence(plan, mesh_manifest)
            fields, solver_settings = expected_run_fields(plan, mesh_manifest)
            planned = dict(planned_fields=fields, planned_solver_settings=solver_settings,
                           planned_stop_record=expected_stop_record(plan))
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            problems.append(f"{job['id']} {job['geo']}: {exc}")
            continue
        compared = []
        for ref in refs[job["id"]]:
            manifest = read_object(source / ref["source_id"] / "manifest.json")
            found = compare_reference(planned, manifest)
            mismatch, unverifiable = found["mismatches"], found["unverifiable"]
            same_mesh = ref["mesh_sha256"] == meshes[job["id"]]["mesh_sha256"]
            if not same_mesh:
                mismatch.append(f"run mesh_sha256 {ref['mesh_sha256']} differs from the mesh file")
            reconstructed = {}
            if same_mesh and "mesh_spec_sha256" in unverifiable \
                    and meshes[job["id"]]["mesh_spec_sha256"] == fields["mesh_spec_sha256"]:
                reconstructed["mesh_spec_sha256"] = (
                    f"not recorded on the run; its mesh_sha256 {ref['mesh_sha256'][:12]} is the sealed mesh whose "
                    f"manifest records {str(fields['mesh_spec_sha256'])[:12]}")
            if same_mesh and "mesh_spec_effective_sha256" in unverifiable:
                reconstructed["mesh_spec_effective_sha256"] = (
                    f"not recorded on the run; its mesh_sha256 {ref['mesh_sha256'][:12]} is the sealed mesh, whose "
                    f"effective fingerprint is {effective_spec['value'][:12]}: {effective_spec['basis']}")
            mismatch += [f"window: {w}" for w in window_provenance(job["geo"], manifest)]
            difference = template_difference(job, ref["run"])
            if set(difference) - {"run_id", "case_name", "inlet_velocity_value"}:
                mismatch.append(f"solver template differs beyond velocity and identity: {difference}")
            compared.append(dict(source_id=ref["source_id"], mismatches=mismatch, unverifiable=unverifiable,
                                 variations=found["variations"], execution=execution_record(manifest),
                                 reconstructed=reconstructed, template_difference=difference,
                                 initialization="init_from " + str(ref["init_from_source"]) if ref["init_from"]
                                 else "no init_from recorded"))
            problems += [f"{job['id']} vs {ref['source_id']}: {m}" for m in mismatch]
            case_udfs.setdefault(ref["source_id"], case_udf_evidence(source, ref["source_id"], ref["velocity"]))
        problems += field_coverage(job["id"], planned, compared)
        policy_problems += [p for p in velocity_policy_problems(job["run"], planned, policies)
                            if p not in policy_problems]
        key = f"{job['geo']}/{job['mesh']}"
        if key not in basis or job["trial"]:
            basis[key] = post_run_basis(source, refs[job["id"]], trial=job["trial"])
            problems += [f"{key}: {p}" for p in basis[key]["problems"]]
        settings[job["id"]] = dict(planned, effective_spec=effective_spec,
                                   velocity=float(job["velocity"]), planned_case_udf_sha256=planned_udf(job["velocity"]),
                                   argv=study_argv(job, root / "jobs" / job["id"] / "a01" / "d", python="{python}"),
                                   references=compared)
    problems += policy_problems
    problems += [f"{e['leaf']}: case-local UDF {e['reason']}" for e in case_udfs.values() if not e["ok"]]
    udf_by_velocity = historical_case_udfs(source, scan)
    problems += udf_by_velocity["problems"]
    heads = sorted({l["git_head"] for l in scan["leaves"] if l["status"] == "complete"} | {
        r["git_head"] for rows in refs.values() for r in rows}, key=str)
    revisions = [head_evidence(h, sorted({j["geo"] for j in jobs})) for h in heads]
    problems += [p for r in revisions for p in r["problems"]]
    overlap = validation_overlap(source, jobs, verify_receipt=verify_receipt)
    problems += overlap["problems"]
    budget = path_budget(source, root, jobs, refs)
    problems += [f"path too long ({c['predicted']} > {MAX_PATH}): {c['job']} {c['worst']}"
                 for c in budget["checks"] if not c["ok"]]
    disk = disk_estimate(source, jobs, refs, meshes, reserve_gib=reserve_gib)
    template = template_path()
    template_sha = sha256_file(template) if template.is_file() else None
    if template_sha != TEMPLATE_SHA:
        problems.append(f"template case {template} SHA-256 {template_sha} is not the checked-out template {TEMPLATE_SHA}")
    return dict(
        campaign=CAMPAIGN, include_sin=include_sin, trial=TRIAL_ID, jobs=[j["id"] for j in jobs],
        inventory=inventory, references={k: [dict(source_id=r["source_id"], run=r["run"], gate=r["gate"],
                                                  reconstructed_class=r["reconstructed_class"],
                                                  init_from=r["init_from_source"],
                                                  velocity=r["velocity"], git_head=r["git_head"]) for r in v]
                                         for k, v in refs.items()},
        meshes=meshes, cad=cads, settings=settings, case_udfs=case_udfs, case_udf_by_velocity=udf_by_velocity,
        udf=dict(master=f"udfs/{UDF}", sha256=sha256_file(REPO / "udfs" / UDF), expected=UDF_SHA),
        revisions=revisions, validation_overlap=overlap, path_budget=budget, disk=disk,
        template_case=dict(path=str(template), sha256=template_sha, expected=TEMPLATE_SHA,
                           note="not in git and not recorded by the original runs; equivalence is checked "
                                "on the trial through Fluent's material readbacks and recorded solver state"),
        execution_policy=dict(
            planned={j["run"]: {k: planned_values(settings[j["id"]])[k] for k in POLICY_KEYS} for j in jobs
                     if j["id"] in settings},
            existing_by_velocity=policies),
        historical_variations={c["source_id"]: dict(variations=c["variations"], execution=c["execution"])
                               for s in settings.values() for c in s["references"] if c["variations"]},
        post_run_basis=basis,
        unverifiable=sorted({u for s in settings.values() for c in s["references"] for u in c["unverifiable"]}),
        problems=problems)


# Keys compared between the sealed preparation and the evidence at run time.
RUN_TIME_KEYS = ("include_sin", "jobs", "references", "meshes", "cad", "settings", "case_udfs", "case_udf_by_velocity",
                 "udf", "revisions", "template_case", "execution_policy", "historical_variations", "post_run_basis")


def stable(inputs):
    """The preparation evidence that must not change before or during the run."""
    out = {k: inputs.get(k) for k in RUN_TIME_KEYS}
    out["inventory_fingerprint"] = (inputs.get("inventory") or {}).get("fingerprint")
    out["validation_duplicates"] = (inputs.get("validation_overlap") or {}).get("duplicates")
    return json.loads(json.dumps(out, sort_keys=True, default=str))
