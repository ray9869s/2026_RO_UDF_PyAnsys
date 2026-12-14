"""Export membrane face arrays from seminar and MFBO leaves.

For each leaf, copy the final case, final data, ``libudf``, and the UDF
source into ``C:/ro_data_mfbo/seminar_figs/work/<geo>/``. The leaf is only
read. Fluent is launched at 4 processes with no GUI, in meshing mode, then
switched to the solver (direct solver launch fails on this host). The copy
is read. There is no iteration and no case/data write.

Per-face arrays on ``wall_bottom_mem`` and ``wall_top_mem`` come from
``read_membrane_clip_faces``: centroid, polygon area, UDM_CM (``udm-7``,
``boundary_value=False``), and the adjacent-cell salt mass fraction
(``nacl``) converted with ``mass_fraction_to_molar_concentration``.
``c_b_window_mol_m3`` is copied from the leaf summary.

Free RAM is printed before every launch. Below 16 GB the launch is refused.
On failure only the PID captured for that session is terminated.

Importing this module does not launch Fluent.
"""

from __future__ import annotations

import argparse
import csv
import ctypes
import json
import math
import os
import shutil
import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _SCRIPTS_DIR.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from ro.campaign_matrix import PRODUCTION_MESH_ID_DEFAULT  # noqa: E402
from ro.cp_concentration_stats import window_x_bounds  # noqa: E402
from ro.domain_layout import DomainLayout, EvaluationWindow  # noqa: E402
from ro.evaluation_window_table import select_evaluation_window  # noqa: E402
from ro.fluent_launch import fluent_mpi_argument  # noqa: E402
from ro.fluent_report_helpers import (  # noqa: E402
    mass_fraction_to_molar_concentration,
)
from ro.paths import leaf_data_root, mesh_dir, refuse_production_root  # noqa: E402
from ro.solver_common import path_to_fluent_str  # noqa: E402

import numpy as np  # noqa: E402

FIG_DIR = Path("C:/ro_data_mfbo/seminar_figs")
WORK_ROOT = FIG_DIR / "work"
MESH_ID = PRODUCTION_MESH_ID_DEFAULT
RUN_ID = "u0p2_p6M"
_LEAF_ROOT = "C:/ro_data_mfbo/campaign_reextract_v2/runs"
LEAF_PATHS = (
    f"{_LEAF_ROOT}/empty/REF_empty/{MESH_ID}/{RUN_ID}",
    f"{_LEAF_ROOT}/diamond/D2450_a45/{MESH_ID}/{RUN_ID}",
    f"{_LEAF_ROOT}/ml/M_c267/{MESH_ID}/{RUN_ID}",
    f"{_LEAF_ROOT}/pillar/P_p80_h15/{MESH_ID}/{RUN_ID}",
    f"{_LEAF_ROOT}/sin/S_a144_l3465/{MESH_ID}/{RUN_ID}",
)
SEMINAR_GEO_IDS = tuple(Path(leaf).parent.parent.name for leaf in LEAF_PATHS)
SUMMARY_PATH = Path("post") / "reports" / "summary_metrics_wide.csv"
WALLS = ("wall_bottom_mem", "wall_top_mem")
PROCESSOR_COUNT = 4
MIN_FREE_RAM_BYTES = 16 * 1024**3
# configs/post_config.py: the extract's molar conversion.
RHO_KG_PER_M3 = 998.2
SALT_MW_KG_PER_MOL = 0.05844
PRODUCT_VERSION = "25.1.0"
START_TIMEOUT_S = 600
CLIP_PAD_M = 1.0e-6


def available_ram_bytes():
    """Free physical RAM. Windows uses ``GlobalMemoryStatusEx``."""
    if os.name == "nt":
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = (
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            )

        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise OSError("GlobalMemoryStatusEx failed.")
        return int(status.ullAvailPhys)
    text = Path("/proc/meminfo").read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise OSError("MemAvailable is missing from /proc/meminfo.")


def require_free_ram(available_bytes=None):
    """Print free RAM and refuse to launch below 16 GB."""
    available = available_ram_bytes() if available_bytes is None else int(available_bytes)
    gib = available / 1024**3
    print(f"free RAM {gib:.2f} GiB", flush=True)
    if available < MIN_FREE_RAM_BYTES:
        raise RuntimeError(
            f"free RAM is {gib:.2f} GiB, below 16 GB. Not launching Fluent."
        )
    return available


def leaf_identity(leaf, *, allow_any_geo=False, require_udf=True):
    """Family, geo, mesh, and run from the leaf path, checked against its manifest."""
    directory = Path(leaf)
    identity = {
        "run_id": directory.name,
        "mesh_id": directory.parent.name,
        "geo_id": directory.parent.parent.name,
        "family": directory.parent.parent.parent.name,
    }
    manifest_path = directory / "manifest.json"
    payload = {}
    if manifest_path.is_file():
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"{manifest_path} is not a JSON object.")
        for key, expected in identity.items():
            recorded = payload.get(key)
            if recorded is not None and recorded != expected:
                raise ValueError(
                    f"{manifest_path} {key}={recorded!r} does not match "
                    f"the directory {expected!r}."
                )
    udf_name = payload.get("udf_version")
    if not isinstance(udf_name, str) or not udf_name.strip():
        matches = sorted(path.name for path in directory.glob("*_RO_UDF.c"))
        if len(matches) == 1:
            udf_name = matches[0]
        elif require_udf or matches:
            raise FileNotFoundError(
                f"{directory} has no udf_version and {len(matches)} *_RO_UDF.c files."
            )
        else:
            udf_name = None
    identity["udf_version"] = udf_name
    if not allow_any_geo and identity["geo_id"] not in SEMINAR_GEO_IDS:
        raise ValueError(f"unexpected seminar geo_id {identity['geo_id']!r}.")
    return identity


def _artifact_paths(leaf, identity):
    directory = Path(leaf)
    stem = f"{identity['geo_id']}_{identity['run_id']}_final"
    udf_name = identity["udf_version"]
    return (
        directory / f"{stem}.cas.h5",
        directory / f"{stem}.dat.h5",
        directory / "libudf",
        directory / udf_name if udf_name else None,
    )


def leaf_artifacts(leaf, identity):
    paths = _artifact_paths(leaf, identity)
    missing = [
        str(path) if path is not None else "UDF source"
        for path in paths
        if path is None or not path.exists()
    ]
    if missing:
        raise FileNotFoundError(
            "leaf is missing case, data, libudf, or UDF source: "
            + ", ".join(missing)
        )
    return paths


def _assert_scratch_outside_leaf(leaf, scratch):
    leaf_path = Path(leaf).resolve()
    scratch_path = Path(scratch).resolve()
    if (
        scratch_path == leaf_path
        or leaf_path in scratch_path.parents
        or scratch_path in leaf_path.parents
    ):
        raise ValueError(
            f"scratch {scratch_path} overlaps the leaf {leaf_path}."
        )
    return leaf_path, scratch_path


def copy_leaf_to_scratch(leaf, scratch, *, allow_any_geo=False):
    """Copy the four artifacts. Does not write inside the leaf."""
    leaf_path, scratch_path = _assert_scratch_outside_leaf(leaf, scratch)
    refuse_production_root(scratch_path)
    identity = leaf_identity(leaf_path, allow_any_geo=allow_any_geo)
    if scratch_path.name != identity["geo_id"]:
        raise ValueError(
            f"scratch directory must be named {identity['geo_id']}, "
            f"got {scratch_path.name!r}."
        )
    cas, dat, libudf, udf = leaf_artifacts(leaf_path, identity)
    before = {
        path: path.stat().st_mtime_ns
        for path in (cas, dat, udf)
    }
    if scratch_path.exists():
        shutil.rmtree(scratch_path)
    scratch_path.mkdir(parents=True)
    copied = []
    for source in (cas, dat, udf):
        destination = scratch_path / source.name
        shutil.copy2(source, destination)
        if destination.resolve() == source.resolve():
            raise RuntimeError(f"copy landed on the leaf file {source}.")
        copied.append(destination)
    shutil.copytree(libudf, scratch_path / "libudf")
    for path, mtime in before.items():
        if path.stat().st_mtime_ns != mtime:
            raise RuntimeError(f"leaf file was modified: {path}.")
    return identity, copied[0]


def read_c_b_window(leaf):
    """``c_b_window_mol_m3`` from the leaf summary. The leaf is not written."""
    path = Path(leaf) / SUMMARY_PATH
    value = _summary_number(path, _summary_row(path), "c_b_window_mol_m3")
    if not value > 0.0:
        raise ValueError(f"{path} c_b_window_mol_m3 must be positive, got {value!r}.")
    return value


def _summary_row(path):
    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    if len(rows) != 1:
        raise ValueError(f"{path} should have one data row, got {len(rows)}.")
    return rows[0]


def _summary_number(path, row, field):
    raw = (row.get(field) or "").strip()
    if not raw:
        raise ValueError(f"{path} is missing required field {field!r}.")
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{path} {field} is not numeric: {raw!r}.") from exc
    if not math.isfinite(value):
        raise ValueError(f"{path} {field} is not finite: {raw!r}.")
    return value


def boundaries_from_summary(leaf, n_planes):
    """Read all boundary x coordinates in streamwise order from the wide summary."""
    path = Path(leaf) / SUMMARY_PATH
    row = _summary_row(path)
    values = [
        _summary_number(path, row, f"pp_unit_cell_boundary_{index}_x_m")
        for index in range(n_planes)
    ]
    if any(left >= right for left, right in zip(values, values[1:])):
        raise ValueError(f"{path} unit-cell boundary coordinates must increase.")
    return values


def _layout_from_manifest(path, mesh_identity):
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path} is not a JSON object.")
    for key, expected in zip(("family", "geo_id", "mesh_id"), mesh_identity):
        if key in payload and payload[key] != expected:
            raise ValueError(f"{path} {key}={payload[key]!r} does not match {expected!r}.")

    counts = ("n_buffer_in", "n_active_cells", "n_buffer_out")
    lengths = (
        "cell_length_x_m",
        "buffer_length_in_m",
        "buffer_length_out_m",
        "periodic_shift_y_m",
    )
    values = {}
    for field in counts + lengths:
        raw = payload.get(field)
        if raw is None or raw == "":
            raise ValueError(f"{path} is missing required layout field {field!r}.")
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{path} has invalid layout field {field}={raw!r}.") from exc
        if (
            isinstance(raw, bool)
            or not math.isfinite(value)
            or value <= 0
            or (field in counts and not value.is_integer())
        ):
            raise ValueError(f"{path} has invalid layout field {field}={raw!r}.")
        values[field] = int(value) if field in counts else value
    shift = values.pop("periodic_shift_y_m")
    values["n_active"] = values.pop("n_active_cells")
    return DomainLayout(**values), shift


def resolve_layout(leaf, identity):
    """Use the leaf's sibling mesh manifest, then the configured mesh root."""
    mesh_identity = (identity["family"], identity["geo_id"], identity["mesh_id"])
    root = leaf_data_root(leaf)
    sibling = None
    if root is not None:
        sibling = root.joinpath("meshes", *mesh_identity, "manifest.json")
        if sibling.is_file():
            return _layout_from_manifest(sibling, mesh_identity)
    try:
        configured = mesh_dir(*mesh_identity) / "manifest.json"
    except ValueError:
        configured = None
    if configured is not None and configured.is_file():
        return _layout_from_manifest(configured, mesh_identity)
    candidates = ", ".join(str(path) for path in (sibling, configured) if path)
    raise FileNotFoundError(
        f"{leaf} has no mesh manifest for its layout. "
        f"Looked for {candidates or 'a mesh manifest under RO_DATA_ROOT'}."
    )


def _export_crop(leaf, identity, layout, shift, boundaries):
    geo_id = identity["geo_id"]
    mesh_id = identity["mesh_id"]
    if geo_id in SEMINAR_GEO_IDS and mesh_id == MESH_ID:
        selection = select_evaluation_window(
            geo_id=geo_id,
            mesh_id=mesh_id,
            n_active=layout.n_active,
            cell_length_x_m=layout.cell_length_x_m,
            legacy_3_cell_window=False,
        )
        lead = selection.n_lead_excluded
    else:
        path = Path(leaf) / SUMMARY_PATH
        lead = _summary_number(path, _summary_row(path), "n_lead_excluded")
        if not lead.is_integer() or not 0 <= lead < layout.n_active:
            raise ValueError(f"{path} has invalid n_lead_excluded={lead!r} for {layout}.")
        lead = int(lead)
    # Report extraction applies the selected lead and sets trail to zero.
    cells = EvaluationWindow(lead, 0).evaluation_cell_numbers(layout)[:2]
    if len(cells) < 2:
        raise ValueError(f"{leaf} evaluation window must contain at least two cells.")
    x_min, x_max = window_x_bounds(boundaries, cells)
    return {
        "cells": cells,
        "x_min_m": x_min,
        "x_max_m": x_max,
        "y_min_m": -shift / 2,
        "y_max_m": shift / 2,
        "cell_length_x_m": layout.cell_length_x_m,
        "periodic_shift_y_m": shift,
    }


def _session_pid(session):
    process = getattr(session, "_process", None)
    pid = getattr(process, "pid", None) if process is not None else None
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    return pid


def _kill_only(pid):
    from ro.session_retry import _kill_recorded_fluent_pid

    if pid is None:
        raise RuntimeError(
            "Fluent failed and its PID was not captured. "
            "Refusing to terminate any process by name."
        )
    print(_kill_recorded_fluent_pid(pid), flush=True)


def _load_extract():
    import ansys.fluent.core as pyfluent
    import pyfluent_report_extract as extract

    return pyfluent, extract


def _wall_zones(extract, setup, base_name):
    zones = extract.collect_boundary_zones(setup)
    names = [name for group in zones.values() for name in group]
    matched = extract.find_zones_by_base_name(names, base_name)
    if not matched:
        raise RuntimeError(
            f"{base_name} is not in the solver boundary zones: {names}."
        )
    return matched


def _export_wall(extract, solver, zones, x_min, x_max, clip_name):
    faces = extract.read_membrane_clip_faces(
        solver,
        zones,
        x_min,
        x_max,
        clip_name,
        extra_fields=("nacl",),
        include_centroids=True,
    )
    if not faces:
        raise RuntimeError(f"{clip_name} returned no faces.")
    for face in faces:
        for key in ("x", "y", "z", "area", "cm", "yi"):
            if key not in face:
                raise RuntimeError(f"{clip_name} face is missing {key}.")
    return {
        "x": np.asarray([face["x"] for face in faces], dtype=np.float64),
        "y": np.asarray([face["y"] for face in faces], dtype=np.float64),
        "z": np.asarray([face["z"] for face in faces], dtype=np.float64),
        "area": np.asarray([face["area"] for face in faces], dtype=np.float64),
        "udm_cm": np.asarray([face["cm"] for face in faces], dtype=np.float64),
        "salt_mol_m3": np.asarray(
            [
                mass_fraction_to_molar_concentration(
                    face["yi"],
                    RHO_KG_PER_M3,
                    SALT_MW_KG_PER_MOL,
                )
                for face in faces
            ],
            dtype=np.float64,
        ),
    }


def export_open_session(extract, solver, identity, case_file, boundaries, crop, c_b):
    """Read the copy and return the npz payload. Does not iterate or write."""
    solver.settings.file.read_case_data(file_name=path_to_fluent_str(case_file))
    x_min = float(boundaries[0]) - CLIP_PAD_M
    x_max = float(boundaries[-1]) + CLIP_PAD_M
    walls = {}
    for base_name in WALLS:
        zones = _wall_zones(extract, solver.settings.setup, base_name)
        prefix = "bottom" if base_name.endswith("bottom_mem") else "top"
        walls[prefix] = _export_wall(
            extract,
            solver,
            zones,
            x_min,
            x_max,
            f"seminar_cm_{prefix}",
        )
        print(
            f"{identity['geo_id']} {base_name}: {walls[prefix]['x'].size} faces",
            flush=True,
        )
    payload = {
        "geo_id": np.asarray(identity["geo_id"]),
        "family": np.asarray(identity["family"]),
        "mesh_id": np.asarray(identity["mesh_id"]),
        "run_id": np.asarray(identity["run_id"]),
        "c_b_window_mol_m3": np.asarray(c_b),
        "cell_length_x_m": np.asarray(crop["cell_length_x_m"]),
        "periodic_shift_y_m": np.asarray(crop["periodic_shift_y_m"]),
        "crop_cell_first": np.asarray(crop["cells"][0]),
        "crop_cell_second": np.asarray(crop["cells"][1]),
        "crop_x_min_m": np.asarray(crop["x_min_m"]),
        "crop_x_max_m": np.asarray(crop["x_max_m"]),
        "crop_y_min_m": np.asarray(crop["y_min_m"]),
        "crop_y_max_m": np.asarray(crop["y_max_m"]),
    }
    for prefix, columns in walls.items():
        for name, values in columns.items():
            payload[f"{prefix}_{name}"] = values
    return payload


def write_npz(payload, destination):
    path = Path(destination)
    refuse_production_root(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(path, **payload)
    return path


def _npz_path(fig_dir, identity):
    return Path(fig_dir) / f"{identity['geo_id']}_{identity['run_id']}_membrane_cm.npz"


def _describe_leaf(leaf, fig_dir, *, allow_any_geo=False):
    identity = leaf_identity(leaf, allow_any_geo=allow_any_geo, require_udf=False)
    directory = Path(leaf)
    cas, dat, libudf, udf = _artifact_paths(directory, identity)
    summary = directory / SUMMARY_PATH
    has_summary = summary.is_file()
    print(f"leaf {directory}")
    print("  identity " + " ".join(f"{key}={value}" for key, value in identity.items()))
    for label, exists in (
        ("case", cas.is_file()),
        ("data", dat.is_file()),
        ("libudf", libudf.is_dir()),
        ("UDF source", udf is not None and udf.is_file()),
        ("manifest", (directory / "manifest.json").is_file()),
        ("summary", has_summary),
    ):
        print(f"  {label} {'exists' if exists else 'missing'}")
    print(f"  output npz {_npz_path(fig_dir, identity)}")
    layout, shift = resolve_layout(leaf, identity)
    print(f"  layout {layout} periodic_shift_y_m={shift}")
    if has_summary:
        boundaries = boundaries_from_summary(leaf, layout.n_total + 1)
        print(f"  boundary x (m) {boundaries}")


def export_leaf(leaf, work_root, fig_dir, *, allow_any_geo=False):
    """Copy, launch, export, and close one leaf."""
    identity = leaf_identity(leaf, allow_any_geo=allow_any_geo)
    layout, shift = resolve_layout(leaf, identity)
    boundaries = boundaries_from_summary(leaf, layout.n_total + 1)
    crop = _export_crop(leaf, identity, layout, shift, boundaries)
    c_b = read_c_b_window(leaf)
    destination = _npz_path(fig_dir, identity)
    refuse_production_root(destination)
    scratch = Path(work_root) / identity["geo_id"]
    _identity, case_file = copy_leaf_to_scratch(leaf, scratch, allow_any_geo=allow_any_geo)
    require_free_ram()
    pyfluent, extract = _load_extract()
    pyfluent.config.check_health_timeout = START_TIMEOUT_S
    session = None
    pid = None
    try:
        print(
            f"launching Fluent for {identity['geo_id']} "
            f"processor_count={PROCESSOR_COUNT} ui_mode=no_gui",
            flush=True,
        )
        session = pyfluent.launch_fluent(
            product_version=PRODUCT_VERSION,
            mode="meshing",
            dimension=3,
            precision="double",
            processor_count=PROCESSOR_COUNT,
            ui_mode="no_gui",
            start_timeout=START_TIMEOUT_S,
            additional_arguments=fluent_mpi_argument(),
            cwd=path_to_fluent_str(scratch),
        )
        from ro.session_retry import print_fluent_launch_identity

        print_fluent_launch_identity(session)
        pid = _session_pid(session)
        solver = session.switch_to_solver()
        session = solver
        solver_pid = _session_pid(solver)
        if solver_pid is not None:
            pid = solver_pid
        payload = export_open_session(
            extract,
            solver,
            identity,
            case_file,
            boundaries,
            crop,
            c_b,
        )
        written = write_npz(payload, destination)
        solver.exit()
        session = None
        print(f"wrote {written}", flush=True)
        return written
    except Exception:
        if session is not None:
            try:
                session.exit()
            except Exception as exc:
                print(
                    f"Fluent exit failed: {type(exc).__name__}: {exc}",
                    flush=True,
                )
        if pid is None:
            print(
                "Fluent PID was not captured. Not terminating any process.",
                flush=True,
            )
        else:
            _kill_only(pid)
        raise


def build_parser():
    parser = argparse.ArgumentParser(
        description=(
            "Export seminar membrane face arrays with a 4-process Fluent "
            "session. Does not modify the source leaves."
        )
    )
    parser.add_argument(
        "--leaf",
        action="append",
        default=None,
        help="Leaf directory. Repeatable. Default is the five u0p2 leaves.",
    )
    parser.add_argument("--work-root", default=str(WORK_ROOT))
    parser.add_argument("--fig-dir", default=str(FIG_DIR))
    parser.add_argument(
        "--allow-any-geo", action="store_true", help="Accept geos outside the seminar set."
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Show leaf inputs, layout, and output path."
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    leaves = LEAF_PATHS if not args.leaf else tuple(args.leaf)
    if args.dry_run:
        for leaf in leaves:
            _describe_leaf(leaf, args.fig_dir, allow_any_geo=args.allow_any_geo)
        return 0
    for leaf in leaves:
        export_leaf(leaf, args.work_root, args.fig_dir, allow_any_geo=args.allow_any_geo)
    print(f"exported {len(leaves)} leaves")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
