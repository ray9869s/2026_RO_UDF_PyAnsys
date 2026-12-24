"""Shared helpers for pure-Python characterization tests."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from types import ModuleType

from ro import solver_common

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
POST_DIR = SCRIPTS_DIR  # flatten alias; post_processing/ merged into scripts/
CONFIGS_DIR = REPO_ROOT / "configs"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"


def production_refusal(value, message="production data root") -> str:
    """Regex for the refusal of a production path ``value`` on this OS.

    Windows forms (``C:/ro_data``, ``C:\\ro_data``) reach the production
    check on every OS. A POSIX ``/mnt/c/ro_data`` path is not absolute on
    Windows, so there it is refused one step earlier ("must be absolute").
    """
    import os

    if os.name == "nt" and str(value).startswith("/"):
        return rf"{message}|must be absolute"
    return message


def load_module(name: str, path: Path) -> ModuleType:
    """Load a Python module from an absolute file path."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_run_config() -> ModuleType:
    return load_module("run_config_under_test", CONFIGS_DIR / "run_config.py")


def load_batch_solver_sweep() -> ModuleType:
    return load_module("batch_solver_sweep_under_test", SCRIPTS_DIR / "batch_solver_sweep.py")


def load_solver_common() -> ModuleType:
    return solver_common


def load_solver_code(module_name: str = "solver_code_under_test") -> ModuleType:
    """Load the fresh-solve worker without requiring PyFluent in the test host."""
    stubs = {
        "ansys": types.ModuleType("ansys"),
        "ansys.fluent": types.ModuleType("ansys.fluent"),
        "ansys.fluent.core": types.ModuleType("ansys.fluent.core"),
    }
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        return load_module(
            module_name,
            SCRIPTS_DIR / "solver_code_260616.py",
        )
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


def load_batch_report_extract() -> ModuleType:
    return load_module("batch_report_extract_under_test", POST_DIR / "batch_report_extract.py")


def load_batch_postprocess() -> ModuleType:
    return load_module("batch_postprocess_under_test", POST_DIR / "batch_postprocess_all_cases.py")


def load_case_inventory() -> ModuleType:
    return load_module("case_inventory_under_test", POST_DIR / "case_inventory.py")


def load_post_config() -> ModuleType:
    return load_module("post_config_under_test", CONFIGS_DIR / "post_config.py")


def apply_json_overrides(cfg: ModuleType, overrides: dict) -> None:
    """Mirror meshing/solver workers: restricted run_config override application."""
    cfg.apply_run_config_overrides(cfg, overrides)


def apply_post_json_overrides(cfg: ModuleType, overrides: dict) -> None:
    """Mirror report worker: restricted post_config override application."""
    cfg.apply_post_config_overrides(cfg, overrides)


def populate_valid_common_config(cfg: ModuleType) -> None:
    """Set placeholder fields so validate_common() can run in isolation."""
    cfg.project_root = str(REPO_ROOT / "My_CFD_Project")
    cfg.family = "diamond"
    cfg.geo_id = "D2450_a45"
    cfg.mesh_id = "max100_min006_cpg3_bl3_peel2"
    cfg.run_id = "u0p1_p4M"
    cfg.geo_name = "Sin_ST"
    cfg.case_name = "u0p1_p4M__mesh_max100_min006_cpg3_bl3"


def populate_valid_meshing_config(cfg: ModuleType) -> None:
    populate_valid_common_config(cfg)
    cfg.mesh_id = "max085_min005_cpg5_bl4_peel2"
    cfg.case_name = "mesh_max085_min005_cpg5_bl4"
    cfg.spacing_code = "D2450"
    cfg.attack_angle_deg = 45
    cfg.filament_d_m = 4.0e-4
    cfg.bridge_radius_m = 1.10e-4
    cfg.overlap_m = 0.0
    cfg.n_active_cells = 7
    cfg.n_buffer_in = 1
    cfg.n_buffer_out = 2
    cfg.cell_length_x_m = 0.003465
    cfg.buffer_length_in_m = 0.003465
    cfg.buffer_length_out_m = 0.00693
    cfg.n_lead_excluded = 3
    cfg.n_trail_excluded = 0
    cfg.m_max = 0.085
    cfg.m_min = 0.005
    cfg.m_cpg = 5
    cfg.bl_layers = 4
    cfg.peel_layers = 2
    cfg.wall_spacer_labels = ["wall_spacer"]
    cfg.active_membrane_wall_labels = ["wall_top_mem", "wall_bottom_mem"]
    cfg.buffer_wall_labels = ["wall_top_buffer", "wall_bottom_buffer"]
    cfg.periodic_labels = ["periodic_l", "periodic_r"]
    cfg.periodic_reference_label = "periodic_r"
    cfg.periodic_shift_x = 0.0
    cfg.periodic_shift_y = 3.465
    cfg.periodic_shift_z = 0.0


def populate_valid_solver_config(cfg: ModuleType) -> None:
    populate_valid_common_config(cfg)
    cfg.inlet_velocity_value = 0.1
    cfg.operating_pressure = 101325.0
    cfg.outlet_gauge_pressure = 4.0e6
    cfg.template_case_file_name = "template_RO_setup.cas.h5"
    cfg.udf_source_file_name = "260813_RO_UDF.c"
    cfg.udf_library_name = "libudf"
    cfg.use_inlet_velocity_profile = False
    cfg.run_inlet_profile_probe = False
    cfg.debug_inlet_bc_api = False
    cfg.membrane_wall_base_names = ["wall_top_mem", "wall_bottom_mem"]
    cfg.buffer_wall_base_names = ["wall_top_buffer", "wall_bottom_buffer"]
    cfg.target_species_name = "nacl"
    cfg.salt_density = 998.2
    cfg.salt_viscosity = 8.93e-4
    cfg.salt_molecular_weight = 58.44
    cfg.mixture_density = 998.2
    cfg.mixture_viscosity = 8.93e-4
    cfg.mass_diffusivity = 2.0e-9
    cfg.udm_count = 13
    cfg.residual_target = 1e-7
    cfg.max_iterations = 1000


def cup_columns(cp_live=None, cp_all=None, *, cup=600.0, midplane=600.0, cell=7, c_0=597.8):
    """Old-extract (mid-plane) summary columns from which ``ro.bulk_cup``
    rebuilds the cup-based mean-first CP. ``cup == midplane`` gives a cup CP
    equal to the saved one. One evaluation cell (``cell``)."""
    cp_ref = 10.0
    row = {
        "c_b_window_mol_m3": midplane,
        f"pp_c_b_midplane_cell_{cell}_mol_m3": midplane,
        f"pp_salt_molar_concentration_unit_cell_boundary_{cell - 1}_massavg_mol_m3": cup,
        f"pp_salt_molar_concentration_unit_cell_boundary_{cell}_massavg_mol_m3": cup,
        "c_inlet_ref_mol_m3": c_0,
    }
    if cp_live not in (None, ""):
        row.update({
            "cp_meanfirst_live_window_avg": cp_live,
            "cp_ref_area_live": cp_ref,
            "cm_area_mean_window_live": cp_ref + float(cp_live) * (midplane - cp_ref),
        })
    if cp_all not in (None, ""):
        row.update({
            "cpc_window_avg_area": cp_all,
            "cp_meanfirst_window_avg": cp_all,
            "cp_ref_area": cp_ref,
            "cm_area_mean_window": cp_ref + float(cp_all) * (midplane - cp_ref),
        })
    return row


def generator_pillar_meta(*, geo_id, d_p_mm, d_h_mm, d_f_mm, n_active, pmdb_sha256, backend_version="25.1"):
    """Pillar CAD meta exactly as ``generate_pillar_cad.py`` writes it.

    The face counts come from the generator's own ``_classify_and_name`` over
    stand-in faces (one per label, three per membrane side), so a solid pillar
    records ``wall_spacer_hole: 0`` the way the real Discovery run does. Only
    the Discovery geometry queries are replaced; the counting logic is not.
    """
    from unittest import mock

    from ro import pillar_cad as cad
    from ro.geometry_registry import pillar_registry_entry

    mm = cad.MM_TO_M
    layout = cad._layout_from_config(d_f_mm * mm, n_active=n_active)
    nodes = cad._nodes(layout)
    plane, cylinder = object(), object()
    a2 = layout["a_m"] ** 2
    areas = (layout["n_buffer_in"] * a2, layout["n_buffer_out"] * a2, 0.5 * layout["n_active"] * a2)
    labels = [(label, plane) for label in cad._BASE_LABELS
              if not label.startswith(("wall_top_", "wall_bottom_"))
              and label not in ("wall_spacer_pillar", "wall_spacer_filament")]
    labels += [("wall_spacer_pillar", cylinder), ("wall_spacer_filament", cylinder)]
    if d_h_mm > 0.0:
        labels.append((cad._HOLE_LABEL, cylinder))
    faces = [types.SimpleNamespace(id=f"f{i}", label=label, surface_type=kind, area=None)
             for i, (label, kind) in enumerate(labels)]
    for side in ("top", "bottom"):
        faces += [types.SimpleNamespace(id=f"{side}{i}", label=f"membrane_{side}", surface_type=plane, area=area)
                  for i, area in enumerate(areas)]
    design = types.SimpleNamespace(create_named_selection=lambda label, faces: None)
    with mock.patch.multiple(
            cad, SurfaceType=types.SimpleNamespace(SURFACETYPE_PLANE=plane, SURFACETYPE_CYLINDER=cylinder),
            _plane_label=lambda face, layout: face.label, _cylinder_label=lambda face, *a: face.label,
            _require_axis_near_node=lambda face, nodes: None, create=True), \
            mock.patch.object(cad, "pyansys_geometry", types.SimpleNamespace(__version__="fixture"), create=True):
        counts = cad._classify_and_name(design, types.SimpleNamespace(faces=faces), layout, nodes,
                                        d_p_mm * mm, d_h_mm * mm)
        return cad._meta_payload(
            geo_id=geo_id, d_p_mm=d_p_mm, d_h_mm=d_h_mm, d_f_mm=d_f_mm, layout=layout,
            d_p_m=d_p_mm * mm, d_h_m=d_h_mm * mm, nodes=nodes,
            line_count=len(cad._filament_lines(nodes, layout)), counts=counts,
            backend_version=backend_version,
            registry=pillar_registry_entry(geo_id, d_p_mm * mm, d_h_mm * mm, d_f_mm * mm, n_active),
            pmdb_sha256=pmdb_sha256)


WINDOWS_MAX_PATH = 260


def require_path_room(tmp_path, relative_longest):
    """Fail early, with the cause, when ``tmp_path`` cannot hold the test's tree on Windows.

    Without long-path support Windows refuses any path of 260 characters or
    more (WinError 3), deep inside a synthetic worker where the cause is easy
    to lose. ``relative_longest`` is the longest path the test writes below
    ``tmp_path``; ``check_path_room`` keeps that number honest on every OS.
    """
    import os

    import pytest

    need = len(str(tmp_path)) + 1 + relative_longest
    if os.name == "nt" and need >= WINDOWS_MAX_PATH:
        pytest.fail(f"tmp_path is {len(str(tmp_path))} characters and this test writes paths up to {need} "
                    f">= Windows MAX_PATH {WINDOWS_MAX_PATH}. Rerun with a short new --basetemp "
                    f"(for example C:/pt/<new>): {tmp_path}", pytrace=False)


def check_path_room(tmp_path, relative_longest):
    longest = max((len(str(p)) - len(str(tmp_path)) - 1 for p in Path(tmp_path).rglob("*")), default=0)
    assert longest <= relative_longest, f"declared path room {relative_longest} < written {longest}"
