# ==========================================================
# ##### [0] Import Required Packages #####
# ==========================================================
import ansys.fluent.core as pyfluent
import argparse
import hashlib
import os
import re
import json
import importlib.util
import time
from pathlib import Path

from ro.bulk_size import (
    POLYHEDRA_GROWTH_RATE,
    volume_fill_arguments,
    volume_fill_summary_lines,
)
from ro.domain_layout import DomainLayout, require_layout_matches_measured_x_extent
from ro.local_sizing import (
    extra_local_sizing_arguments,
    parse_local_face_size,
    parse_local_proximity,
)
from ro.membrane_bl import (
    membrane_bl_controls,
    membrane_bl_summary_lines,
    resolve_membrane_bl,
)
from ro.fluent_launch import fluent_mpi_argument, resolve_fluent_mpi
from ro.geometry_registry import require_mfp_geometry_sha256
from ro.manifest import (
    MESH_PHASE_NAMES,
    assert_mesh_file_overwrite_allowed,
    write_mesh_manifest,
)
from ro.mesh_manifest_payload import (
    build_mesh_manifest_payload as _build_mesh_manifest_payload,
)
from ro.mesh_common import (
    MESH_METRIC_NAMES,
    _parse_surface_skewness_table,
    boundary_layers_are_split,
    build_mesh_ledger_record,
    mesh_parameters_from_mapping,
    parse_last_float as _parse_last_float,
    parse_mesh_metrics_from_log,
    write_mesh_run_record,
)
from ro.prism_aspect import (
    aspect_ratio_failure_message,
    diagnose_aspect_split,
    format_aspect_split,
    split_is_usable,
)
from ro.paths import geometry_dir, mesh_dir, project_root, refuse_production_root
from ro.q5_transcript import MeshTranscript, RECOVERY_ENV, workflow_paths


def _sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_mesh_manifest_payload(cfg, mesh_metrics, mesh_sha256, *, created_utc=None):
    return _build_mesh_manifest_payload(
        cfg,
        mesh_metrics,
        mesh_sha256,
        created_utc=created_utc,
        generator_version=Path(__file__).name,
    )


def write_worker_mesh_manifest(
    cfg,
    mesh_directory,
    mesh_file,
    mesh_metrics,
    *,
    created_utc=None,
    timing=None,
):
    payload = build_mesh_manifest_payload(
        cfg,
        mesh_metrics,
        _sha256_file(mesh_file),
        created_utc=created_utc,
    )
    if timing:
        payload.update(timing)
    layout = DomainLayout(
        n_buffer_in=int(payload["n_buffer_in"]),
        n_active=int(payload["n_active_cells"]),
        n_buffer_out=int(payload["n_buffer_out"]),
        cell_length_x_m=float(payload["cell_length_x_m"]),
        buffer_length_in_m=float(payload["buffer_length_in_m"]),
        buffer_length_out_m=float(payload["buffer_length_out_m"]),
    )
    require_layout_matches_measured_x_extent(
        layout, payload.get("domain_extent_x_m")
    )
    return write_mesh_manifest(mesh_directory, payload)


def resolve_meshing_paths(cfg):
    root = getattr(cfg, "geometry_root", "") or ""
    if isinstance(root, str):
        root = root.strip()
    if root:
        directory = Path(root) / cfg.family / cfg.geo_id
    else:
        directory = geometry_dir(cfg.family, cfg.geo_id)
    geometry_file = directory / f"{cfg.geo_id}{cfg.geometry_suffix}"
    mesh_directory = mesh_dir(cfg.family, cfg.geo_id, cfg.mesh_id)
    return {
        "geometry_file": geometry_file,
        "mesh_directory": mesh_directory,
        "mesh_log": mesh_directory / f"mesh_log_{cfg.mesh_id}.txt",
        "mesh_file": mesh_directory / f"{cfg.geo_id}_{cfg.mesh_id}.msh.h5",
        "mesh_run_record": mesh_directory / "mesh_run_record.json",
        "surface_mesh_checkpoint": (
            mesh_directory
            / f"{cfg.geo_id}_{cfg.mesh_id}_surface_checkpoint.msh.h5"
        ),
    }


def parse_meshing_cli(argv=None):
    parser = argparse.ArgumentParser(description="Fluent meshing worker.")
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Replace an existing hashed .msh.h5 that has no dependent run "
            "manifests. Refused if any run still references this mesh_sha256."
        ),
    )
    return parser.parse_args(argv)


def read_pyfluent_watchdog_err(mesh_directory):
    """Return non-empty pyfluent_watchdog.err text from a mesh leaf, else ''."""
    path = Path(mesh_directory) / "pyfluent_watchdog.err"
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""
    return text


def teardown_meshing_session(meshing, *, exit_timeout_s=60.0):
    """Graceful exit(wait=True) with bounded timeout; force_exit only as fallback.

    Returns the exit path label: 'graceful', 'force_exit', or 'unresolved'.
    """
    if meshing is None:
        return "skipped"

    exit_timeout_s = float(exit_timeout_s)
    connection = getattr(meshing, "_fluent_connection", None)

    try:
        print(
            f"Attempting graceful Fluent exit "
            f"(timeout={exit_timeout_s:g}s, timeout_force=False, wait=True)..."
        )
        # timeout bounds the soft-exit RPC. timeout_force=False keeps force
        # under our control so we can log which path ran. wait=True waits for
        # host/cortex PIDs (up to 60s) after a successful soft exit.
        meshing.exit(
            timeout=exit_timeout_s,
            timeout_force=False,
            wait=True,
        )
        print("Fluent meshing session exit path: graceful")
    except Exception as exit_error:
        print(f"Warning: graceful meshing.exit failed: {exit_error}")
        force_target = getattr(meshing, "_fluent_connection", None) or connection
        try:
            if force_target is None:
                raise RuntimeError("no Fluent connection available for force_exit")
            force_target.force_exit()
            print("Fluent meshing session exit path: force_exit (after graceful failure)")
            return "force_exit"
        except Exception as force_error:
            print(f"Warning: force_exit failed: {force_error}")
            return "unresolved"

    # Soft exit may have timed out without killing PIDs (timeout_force=False).
    if connection is not None:
        try:
            finished = connection.wait_process_finished(wait=1.0)
        except Exception as wait_error:
            print(
                f"Warning: could not verify Fluent process exit after graceful "
                f"path: {wait_error}"
            )
            finished = None
        if finished is False:
            try:
                connection.force_exit()
                print(
                    "Fluent meshing session exit path: force_exit "
                    "(PIDs alive after graceful timeout)"
                )
                return "force_exit"
            except Exception as force_error:
                print(f"Warning: force_exit after graceful timeout failed: {force_error}")
                return "unresolved"
    return "graceful"

def single_boundary_layer_arguments(
    boundary_layer_labels,
    bl_height,
    bl_layers,
    bl_offset_method,
    bl_growth_rate,
):
    """Arguments for the one-control Add Boundary Layers task."""
    return {
        "BLControlName": "smooth_transition_1",
        "BlLabelList": boundary_layer_labels,
        "FaceScope": {
            "GrowOn": "selected-labels",
        },
        "FirstHeight": bl_height,
        "NumberOfLayers": bl_layers,
        "OffsetMethodType": bl_offset_method,
        "Rate": bl_growth_rate,
    }


def split_boundary_layer_arguments(
    membrane_and_buffer_labels,
    wall_spacer_labels,
    bl_height,
    bl_layers,
    spacer_bl_layers,
    bl_offset_method,
    bl_growth_rate,
):
    """Membrane/buffer control, then spacer control. Both set AddChild."""
    shared = {
        "AddChild": "yes",
        "FaceScope": {
            "GrowOn": "selected-labels",
        },
        "FirstHeight": bl_height,
        "OffsetMethodType": bl_offset_method,
        "Rate": bl_growth_rate,
    }
    membrane = {
        **shared,
        "BLControlName": "smooth_transition_mem",
        "BlLabelList": list(membrane_and_buffer_labels),
        "NumberOfLayers": bl_layers,
    }
    spacer = {
        **shared,
        "BLControlName": "smooth_transition_spacer",
        "BlLabelList": list(wall_spacer_labels),
        "NumberOfLayers": spacer_bl_layers,
    }
    return membrane, spacer


def boundary_layer_count_summary_lines(bl_layers, spacer_bl_layers):
    """Input-summary lines. The spacer count is printed only for a real split."""
    lines = [f"Boundary layer number of layers [-]: {bl_layers}"]
    if boundary_layers_are_split(bl_layers, spacer_bl_layers):
        lines.append(
            f"Spacer boundary layer number of layers [-]: {spacer_bl_layers}"
        )
    return lines


def _boundary_layer_task_names(task_list_state):
    if isinstance(task_list_state, (list, tuple)):
        return list(task_list_state)
    raise RuntimeError(
        "Add Boundary Layers TaskList.get_state() must be a list of child "
        f"task names, got {task_list_state!r}."
    )


def _print_boundary_layer_task_state(task, control_name):
    state = task.Arguments.get_state()
    task_list = task.TaskList.get_state()
    print(
        f"Add Boundary Layers Arguments.get_state() after {control_name}: "
        f"{state}"
    )
    print(f"Add Boundary Layers TaskList after {control_name}: {task_list}")
    return _boundary_layer_task_names(task_list)


def _task_object_keys(task_container):
    """Keys accepted by ``workflow.TaskObject[...]`` (display names)."""
    try:
        names = task_container.get_object_names()
    except Exception as exc:
        raise RuntimeError(
            "Could not list workflow.TaskObject keys via get_object_names()."
        ) from exc
    if isinstance(names, (str, bytes)):
        raise RuntimeError(
            "workflow.TaskObject.get_object_names() must be a list of "
            f"keys, got {names!r}."
        )
    if not isinstance(names, (list, tuple)):
        try:
            names = list(names)
        except TypeError as exc:
            raise RuntimeError(
                "workflow.TaskObject.get_object_names() must be a list of "
                f"keys, got {names!r}."
            ) from exc
    return list(names)


def _require_boundary_layer_control(state, display_name, *, control_name, layers, labels):
    got_layers = state.get("NumberOfLayers")
    if isinstance(got_layers, bool) or got_layers != layers:
        raise RuntimeError(
            f"{control_name} NumberOfLayers is {got_layers!r}; expected {layers!r}. "
            f"Child {display_name!r} state: {state!r}."
        )
    got_labels = state.get("BlLabelList")
    if not isinstance(got_labels, (list, tuple)) or list(got_labels) != list(labels):
        raise RuntimeError(
            f"{control_name} BlLabelList is {got_labels!r}; expected {list(labels)!r}. "
            f"Child {display_name!r} state: {state!r}."
        )


_SPLIT_BL_CONTROL_NAMES = (
    "smooth_transition_mem",
    "smooth_transition_spacer",
)


def _assert_membrane_control_layer_count(
    workflow,
    bl_layers,
    spacer_bl_layers,
    membrane_and_buffer_labels,
    wall_spacer_labels,
):
    """Open both split controls by name and check layers and labels."""
    task_container = workflow.TaskObject
    keys = _task_object_keys(task_container)
    missing = [name for name in _SPLIT_BL_CONTROL_NAMES if name not in keys]
    if missing:
        raise RuntimeError(
            f"Missing boundary-layer controls {missing!r}. "
            f"TaskObject keys: {keys!r}."
        )
    task_list_ids = task_container["Add Boundary Layers"].TaskList.get_state()
    if (
        not isinstance(task_list_ids, (list, tuple))
        or len(list(task_list_ids)) != 2
    ):
        raise RuntimeError(
            "Add Boundary Layers TaskList must have exactly two entries "
            f"after the split controls, got {task_list_ids!r}. "
            f"TaskObject keys: {keys!r}."
        )
    expected = {
        "smooth_transition_mem": (bl_layers, membrane_and_buffer_labels),
        "smooth_transition_spacer": (spacer_bl_layers, wall_spacer_labels),
    }
    for control_name, (layers, labels) in expected.items():
        try:
            child = task_container[control_name]
        except LookupError as exc:
            raise RuntimeError(
                f"TaskObject[{control_name!r}] failed. "
                f"TaskObject keys: {keys!r}. "
                f"TaskList ids: {list(task_list_ids)!r}."
            ) from exc
        state = child.Arguments.get_state()
        if not isinstance(state, dict):
            raise RuntimeError(
                f"Child {control_name!r} Arguments.get_state() is not a dict: "
                f"{state!r}. TaskObject keys: {keys!r}. "
                f"TaskList ids: {list(task_list_ids)!r}."
            )
        print(
            f"Boundary layer child {control_name!r} "
            f"Arguments.get_state(): {state}"
        )
        got_name = state.get("BLControlName")
        if got_name != control_name:
            raise RuntimeError(
                f"Child {control_name!r} BLControlName is {got_name!r}; "
                f"expected {control_name!r}. "
                f"TaskObject keys: {keys!r}. "
                f"TaskList ids: {list(task_list_ids)!r}. State: {state!r}."
            )
        _require_boundary_layer_control(
            state,
            control_name,
            control_name=control_name,
            layers=layers,
            labels=labels,
        )


def _assert_boundary_layer_arguments(state, arguments):
    """The child Fluent stored must still carry the control we set."""
    control_name = arguments["BLControlName"]
    for key in (
        "NumberOfLayers",
        "OffsetMethodType",
        "Rate",
        "FirstHeight",
        "BLControlName",
    ):
        got = state.get(key)
        expected = arguments[key]
        if isinstance(expected, float) or isinstance(got, float):
            if not isinstance(got, (int, float)) or isinstance(got, bool):
                raise RuntimeError(
                    f"{control_name} {key} is {got!r}; expected {expected!r}. "
                    f"State: {state!r}."
                )
            if abs(float(got) - float(expected)) > 1.0e-9 * max(1.0, abs(float(expected))):
                raise RuntimeError(
                    f"{control_name} {key} is {got!r}; expected {expected!r}. "
                    f"State: {state!r}."
                )
            continue
        if got != expected:
            raise RuntimeError(
                f"{control_name} {key} is {got!r}; expected {expected!r}. "
                f"State: {state!r}."
            )
    got_labels = state.get("BlLabelList")
    expected_labels = list(arguments["BlLabelList"])
    if not isinstance(got_labels, (list, tuple)) or list(got_labels) != expected_labels:
        raise RuntimeError(
            f"{control_name} BlLabelList is {got_labels!r}; "
            f"expected {expected_labels!r}. State: {state!r}."
        )


def _assert_membrane_bl_override(workflow, controls):
    """Open each override control by name and check the arguments stuck."""
    task_container = workflow.TaskObject
    keys = _task_object_keys(task_container)
    missing = [
        arguments["BLControlName"]
        for arguments in controls
        if arguments["BLControlName"] not in keys
    ]
    if missing:
        raise RuntimeError(
            f"Missing boundary-layer controls {missing!r}. "
            f"TaskObject keys: {keys!r}."
        )
    for arguments in controls:
        control_name = arguments["BLControlName"]
        try:
            child = task_container[control_name]
        except LookupError as exc:
            raise RuntimeError(
                f"TaskObject[{control_name!r}] failed. "
                f"TaskObject keys: {keys!r}."
            ) from exc
        state = child.Arguments.get_state()
        if not isinstance(state, dict):
            raise RuntimeError(
                f"Child {control_name!r} Arguments.get_state() is not a dict: "
                f"{state!r}."
            )
        print(
            f"Boundary layer child {control_name!r} "
            f"Arguments.get_state(): {state}"
        )
        _assert_boundary_layer_arguments(state, arguments)


def _configure_membrane_bl_override(
    workflow,
    *,
    membrane_bl,
    buffer_wall_labels,
    wall_spacer_labels,
    bl_height,
    bl_layers,
    spacer_bl_layers,
    bl_offset_method,
    bl_growth_rate,
    include_spacer_in_boundary_layers,
):
    """Membrane last-ratio control. Spacer and buffer stay smooth-transition."""
    controls = membrane_bl_controls(
        membrane_bl,
        buffer_labels=buffer_wall_labels,
        wall_spacer_labels=wall_spacer_labels,
        bl_height=bl_height,
        bl_layers=bl_layers,
        spacer_bl_layers=spacer_bl_layers,
        bl_offset_method=bl_offset_method,
        bl_growth_rate=bl_growth_rate,
        include_spacer_in_boundary_layers=include_spacer_in_boundary_layers,
    )
    task = workflow.TaskObject["Add Boundary Layers"]
    for arguments in controls:
        task.Arguments.set_state(arguments)
        task.AddChildAndUpdate(DeferUpdate=False)
        _print_boundary_layer_task_state(task, arguments["BLControlName"])
    _assert_membrane_bl_override(workflow, controls)


def configure_boundary_layers(
    workflow,
    *,
    boundary_layer_labels,
    membrane_and_buffer_labels,
    wall_spacer_labels,
    bl_height,
    bl_layers,
    spacer_bl_layers,
    bl_offset_method,
    bl_growth_rate,
    include_spacer_in_boundary_layers,
    membrane_bl=None,
    buffer_wall_labels=None,
):
    """One control when spacer layers are unset or equal; two controls otherwise.

    ``membrane_bl`` replaces that path with a last-ratio control on the
    membrane labels. ``None`` is the historical single- or split-control path.
    """
    if membrane_bl is not None:
        _configure_membrane_bl_override(
            workflow,
            membrane_bl=membrane_bl,
            buffer_wall_labels=buffer_wall_labels,
            wall_spacer_labels=wall_spacer_labels,
            bl_height=bl_height,
            bl_layers=bl_layers,
            spacer_bl_layers=spacer_bl_layers,
            bl_offset_method=bl_offset_method,
            bl_growth_rate=bl_growth_rate,
            include_spacer_in_boundary_layers=include_spacer_in_boundary_layers,
        )
        return
    task = workflow.TaskObject["Add Boundary Layers"]
    if not boundary_layers_are_split(bl_layers, spacer_bl_layers):
        task.Arguments.set_state(
            single_boundary_layer_arguments(
                boundary_layer_labels,
                bl_height,
                bl_layers,
                bl_offset_method,
                bl_growth_rate,
            )
        )
        task.AddChildAndUpdate(DeferUpdate=False)
        return

    if include_spacer_in_boundary_layers is not True:
        raise ValueError(
            "spacer_bl_layers differs from bl_layers, so "
            "include_spacer_in_boundary_layers must be True. "
            f"bl_layers={bl_layers!r}, spacer_bl_layers={spacer_bl_layers!r}, "
            "include_spacer_in_boundary_layers="
            f"{include_spacer_in_boundary_layers!r}."
        )
    if not membrane_and_buffer_labels:
        raise ValueError(
            "Split boundary layers require membrane and buffer labels."
        )
    if not wall_spacer_labels:
        raise ValueError(
            "Split boundary layers require wall_spacer_labels."
        )

    membrane_args, spacer_args = split_boundary_layer_arguments(
        membrane_and_buffer_labels,
        wall_spacer_labels,
        bl_height,
        bl_layers,
        spacer_bl_layers,
        bl_offset_method,
        bl_growth_rate,
    )
    for arguments in (membrane_args, spacer_args):
        task.Arguments.set_state(arguments)
        task.AddChildAndUpdate(DeferUpdate=False)
        _print_boundary_layer_task_state(task, arguments["BLControlName"])
    _assert_membrane_control_layer_count(
        workflow,
        bl_layers,
        spacer_bl_layers,
        membrane_and_buffer_labels,
        wall_spacer_labels,
    )


class MeshPhaseClock:
    """Wall time for each meshing phase that actually starts.

    A phase that is not entered is omitted. If the body raises, that phase
    is still stored. ``mesh_wall_time_s`` is the sum of the stored phases.
    """

    def __init__(self, monotonic=None):
        self._monotonic = time.monotonic if monotonic is None else monotonic
        self.phases = {}
        self._active = None
        self._started = None

    def phase(self, name):
        if name not in MESH_PHASE_NAMES:
            raise ValueError(
                f"Unknown mesh phase {name!r}. Expected one of {MESH_PHASE_NAMES}."
            )
        return _MeshPhase(self, name)

    def timing_fields(self, processor_count):
        """Manifest fields, or None when no phase has started."""
        if self._active is not None:
            self._finish()
        if not self.phases:
            return None
        if isinstance(processor_count, bool) or not isinstance(processor_count, int):
            raise TypeError(
                f"processor_count must be an int, got {processor_count!r}."
            )
        if processor_count < 1:
            raise ValueError(
                f"processor_count must be >= 1, got {processor_count!r}."
            )
        phases = dict(self.phases)
        return {
            "mesh_wall_time_s": float(sum(phases.values())),
            "mesh_phase_wall_time_s": phases,
            "processor_count": processor_count,
        }

    def _begin(self, name):
        if self._active is not None:
            raise RuntimeError(f"Mesh phase {self._active!r} is still open.")
        if name in self.phases:
            raise RuntimeError(f"Mesh phase {name!r} was already recorded.")
        self._active = name
        self._started = self._monotonic()

    def _finish(self):
        if self._active is None:
            return
        elapsed = float(self._monotonic() - self._started)
        if elapsed < 0.0:
            raise RuntimeError(f"Mesh phase {self._active!r} clock went backwards.")
        self.phases[self._active] = elapsed
        self._active = None
        self._started = None


class _MeshPhase:
    def __init__(self, clock, name):
        self._clock = clock
        self._name = name

    def __enter__(self):
        self._clock._begin(self._name)
        return self

    def __exit__(self, exc_type, exc, tb):
        self._clock._finish()
        return False


# ==========================================================
# ##### [1] Load Run Configuration #####
# ==========================================================

# The script body below runs only when this file is executed directly.
# Importing this module must not launch Fluent or write any files.
if __name__ == "__main__":
    from ro.child_output import install_child_output_decoding

    install_child_output_decoding()
    meshing_cli = parse_meshing_cli()
    SCRIPT_DIR = Path(__file__).resolve().parent if "__file__" in globals() else Path.cwd()
    _default_config = project_root() / "configs" / "run_config.py"
    _env = os.environ.get("PYFLUENT_RUN_CONFIG")
    CONFIG_PATH = Path(_env or str(_default_config)).resolve()

    if not CONFIG_PATH.is_file():
        raise FileNotFoundError(
            f"Run config file not found: {CONFIG_PATH}. "
            "Set PYFLUENT_RUN_CONFIG or place run_config.py under <project>/configs/."
        )

    config_spec = importlib.util.spec_from_file_location("active_run_config", CONFIG_PATH)
    cfg = importlib.util.module_from_spec(config_spec)
    config_spec.loader.exec_module(cfg)

    print(f"Loaded run config: {CONFIG_PATH}")

    # Per-case overrides from the batch drivers (JSON dict). Applied to the
    # config module before validation and parameter binding below.
    # PYFLUENT_RUN_CONFIG selects the base module; PYFLUENT_SKIP_VALIDATION=1
    # opts out of validate_for_meshing() after overrides are applied.
    _overrides_env = os.environ.get("PYFLUENT_RUN_OVERRIDES")
    if _overrides_env:
        try:
            _overrides = json.loads(_overrides_env)
        except json.JSONDecodeError as e:
            raise ValueError(f"PYFLUENT_RUN_OVERRIDES is not valid JSON: {e}")
        if not isinstance(_overrides, dict):
            raise ValueError("PYFLUENT_RUN_OVERRIDES must be a JSON object.")
        cfg.apply_run_config_overrides(cfg, _overrides)
        print(f"Applied config overrides: {sorted(_overrides)}")

    if cfg.run_config_validation_skipped():
        print("WARNING: Skipping run_config validation (PYFLUENT_SKIP_VALIDATION is set).")
    else:
        cfg.validate_for_meshing()

    # [Common project/case settings]
    geo_name = cfg.geo_id
    case_name = cfg.mesh_id

    # [Fluent launch settings]
    product_version = cfg.product_version
    processor_count = cfg.processor_count
    graphics_driver = cfg.graphics_driver
    fluent_mpi = resolve_fluent_mpi(getattr(cfg, "fluent_mpi", None))

    # [Mesh size]
    m_max = cfg.m_max
    m_min = cfg.m_min
    m_cpg = cfg.m_cpg

    # [Face labels]
    wall_spacer_labels = list(cfg.wall_spacer_labels)

    # Active RO membrane wall named selections.
    active_membrane_wall_labels = list(cfg.active_membrane_wall_labels)

    # Buffer no-slip wall named selections.
    buffer_wall_labels = list(cfg.buffer_wall_labels)

    # membrane_wall_labels refers to active RO membrane walls only.
    membrane_wall_labels = active_membrane_wall_labels

    periodic_labels = list(cfg.periodic_labels)
    periodic_reference_label = cfg.periodic_reference_label

    include_spacer_in_boundary_layers = bool(
        cfg.include_spacer_in_boundary_layers
    )

    # Boundary layers: membrane + buffer always; spacer optional (local sizing
    # still uses wall_spacer_labels independently).
    boundary_layer_labels = (
        active_membrane_wall_labels
        + buffer_wall_labels
        + (wall_spacer_labels if include_spacer_in_boundary_layers else [])
    )

    # [Periodic condition]
    periodic_shift_x = cfg.periodic_shift_x
    periodic_shift_y = cfg.periodic_shift_y
    periodic_shift_z = cfg.periodic_shift_z

    # [Local sizing controls]
    boi_curvature_normal_angle = cfg.boi_curvature_normal_angle
    boi_growth_rate = cfg.boi_growth_rate
    # None keeps the single proximity child below byte-for-byte.
    local_proximity = parse_local_proximity(getattr(cfg, "local_proximity", None))
    local_face_size = parse_local_face_size(getattr(cfg, "local_face_size", None))

    # [Boundary layer]
    bl_height_factor = cfg.bl_height_factor
    bl_height = m_min * bl_height_factor
    bl_layers = cfg.bl_layers
    spacer_bl_layers = cfg.spacer_bl_layers
    bl_offset_method = cfg.bl_offset_method
    bl_growth_rate = cfg.bl_growth_rate
    membrane_bl = resolve_membrane_bl(
        getattr(cfg, "membrane_bl_y1", None),
        size_mm=m_max,
        bl_layers=bl_layers,
        growth_rate=bl_growth_rate,
        labels=active_membrane_wall_labels,
    )

    # [Volume mesh]
    vol_hex_max_factor = cfg.vol_hex_max_factor
    vol_hex_max = m_max * vol_hex_max_factor
    peel_layers = cfg.peel_layers
    # None keeps the poly-hexcore call. A length switches to polyhedra.
    bulk_max_size_mm = getattr(cfg, "bulk_max_size_mm", None)

    # [Mesh quality gate]
    min_orthogonal_quality_threshold = cfg.min_orthogonal_quality_threshold
    max_aspect_ratio_threshold = cfg.max_aspect_ratio_threshold
    max_prism_aspect_ratio_threshold = getattr(
        cfg, "max_prism_aspect_ratio_threshold", None
    )
    max_skewness_threshold = cfg.max_skewness_threshold
    skewed_face_fraction_threshold = cfg.skewed_face_fraction_threshold
    fail_if_quality_not_parsed = cfg.fail_if_quality_not_parsed

    # [Checkpoint options]
    save_surface_mesh_checkpoint = cfg.save_surface_mesh_checkpoint
    periodic_after_surface_mesh = bool(cfg.periodic_after_surface_mesh)

    # ==========================================================
    # ##### [2] Basic Parameter Checks #####
    # ==========================================================

    is_empty_channel = cfg.family == "empty"

    if not wall_spacer_labels:
        if is_empty_channel:
            print(
                "No wall spacer labels were provided. "
                "Running as an empty-channel reference case."
            )
        else:
            raise ValueError(
                "wall_spacer_labels must contain at least one face label "
                "for non-empty spacer geometries. "
                f"geo_name={geo_name}, wall_spacer_labels={wall_spacer_labels}"
            )

    if not membrane_wall_labels:
        raise ValueError("active_membrane_wall_labels must contain at least one face label.")

    if not buffer_wall_labels:
        raise ValueError("buffer_wall_labels must contain at least one face label.")

    if not periodic_labels:
        raise ValueError("periodic_labels must contain at least one face label.")

    if periodic_reference_label not in periodic_labels:
        raise ValueError(
            f"periodic_reference_label must be included in periodic_labels. "
            f"periodic_reference_label={periodic_reference_label}, "
            f"periodic_labels={periodic_labels}"
        )

    if not boundary_layer_labels:
        raise ValueError("boundary_layer_labels must contain at least one face label.")

    if min_orthogonal_quality_threshold <= 0.0:
        raise ValueError("min_orthogonal_quality_threshold must be greater than 0.")

    if max_aspect_ratio_threshold is not None and max_aspect_ratio_threshold <= 0.0:
        raise ValueError("max_aspect_ratio_threshold must be positive or None.")

    if (
        max_prism_aspect_ratio_threshold is not None
        and max_prism_aspect_ratio_threshold <= 0.0
    ):
        raise ValueError(
            "max_prism_aspect_ratio_threshold must be positive or None."
        )

    if max_skewness_threshold is not None and max_skewness_threshold <= 0.0:
        raise ValueError("max_skewness_threshold must be positive or None.")

    if (
        skewed_face_fraction_threshold is not None
        and not (0.0 < skewed_face_fraction_threshold <= 1.0)
    ):
        raise ValueError(
            "skewed_face_fraction_threshold must be in (0, 1] or None."
        )

    wall_spacer_boundary_layer_overlap = (
        set(wall_spacer_labels) & set(boundary_layer_labels)
    )

    if wall_spacer_boundary_layer_overlap:
        print(
            "Note: Some labels appear in both wall_spacer_labels and "
            "boundary_layer_labels. This is intentional when applying both "
            "local sizing and boundary layers to spacer walls. "
            f"Overlap: {sorted(wall_spacer_boundary_layer_overlap)}"
        )

    periodic_wall_spacer_overlap = set(periodic_labels) & set(wall_spacer_labels)
    if periodic_wall_spacer_overlap:
        raise ValueError(
            f"Labels appear in both periodic_labels and wall_spacer_labels: "
            f"{sorted(periodic_wall_spacer_overlap)}"
        )

    periodic_boundary_layer_overlap = set(periodic_labels) & set(boundary_layer_labels)
    if periodic_boundary_layer_overlap:
        raise ValueError(
            f"Labels appear in both periodic_labels and boundary_layer_labels: "
            f"{sorted(periodic_boundary_layer_overlap)}"
        )

    membrane_wall_periodic_overlap = set(membrane_wall_labels) & set(periodic_labels)
    if membrane_wall_periodic_overlap:
        raise ValueError(
            f"Labels appear in both active_membrane_wall_labels and periodic_labels: "
            f"{sorted(membrane_wall_periodic_overlap)}"
        )

    membrane_wall_spacer_overlap = set(membrane_wall_labels) & set(wall_spacer_labels)
    if membrane_wall_spacer_overlap:
        raise ValueError(
            f"Labels appear in both active_membrane_wall_labels and wall_spacer_labels: "
            f"{sorted(membrane_wall_spacer_overlap)}"
        )

    active_buffer_overlap = set(active_membrane_wall_labels) & set(buffer_wall_labels)
    if active_buffer_overlap:
        raise ValueError(
            f"Labels appear in both active_membrane_wall_labels and buffer_wall_labels: "
            f"{sorted(active_buffer_overlap)}"
        )

    buffer_spacer_overlap = set(buffer_wall_labels) & set(wall_spacer_labels)
    if buffer_spacer_overlap:
        raise ValueError(
            f"Labels appear in both buffer_wall_labels and wall_spacer_labels: "
            f"{sorted(buffer_spacer_overlap)}"
        )

    buffer_periodic_overlap = set(buffer_wall_labels) & set(periodic_labels)
    if buffer_periodic_overlap:
        raise ValueError(
            f"Labels appear in both buffer_wall_labels and periodic_labels: "
            f"{sorted(buffer_periodic_overlap)}"
        )


    # ==========================================================
    # ##### [3] Path and File Name Settings #####
    # ==========================================================

    resolved_paths = resolve_meshing_paths(cfg)
    geo_full_path = resolved_paths["geometry_file"]
    case_path = resolved_paths["mesh_directory"]
    # The meshing worker writes the mesh leaf; never in C:/ro_data.
    refuse_production_root(case_path)
    mesh_log_path = resolved_paths["mesh_log"]
    mesh_file_path = resolved_paths["mesh_file"]
    mesh_run_record_path = resolved_paths["mesh_run_record"]
    surface_mesh_checkpoint_path = resolved_paths["surface_mesh_checkpoint"]
    recovery_mesh = os.environ.get(RECOVERY_ENV)
    if recovery_mesh:
        from ro.validation_campaign import HF_MESH, Q5_RECOVERY_CAMPAIGN
        expected = (Q5_RECOVERY_CAMPAIGN, "m", "meshes", "pillar", "MFP_d0750_h0056_f0400_n3", HF_MESH)
        if (Path(recovery_mesh) != case_path or case_path.resolve() != case_path
                or case_path.parts[-len(expected):] != expected):
            raise ValueError("Q5 recovery mesh directory differs from the approved leaf.")
        workflow_paths(case_path)
        surface_mesh_checkpoint_path = case_path / "s.msh.h5"

    if not os.path.isfile(geo_full_path):
        raise FileNotFoundError(f"Geometry file not found: {geo_full_path}")
    require_mfp_geometry_sha256(cfg.geo_id, geo_full_path)

    if not os.path.exists(case_path):
        os.makedirs(case_path)

    assert_mesh_file_overwrite_allowed(
        mesh_file_path,
        case_path,
        force=meshing_cli.force,
    )


# ==========================================================
# ##### [4] Helper Functions #####
# ==========================================================

def as_fluent_path(path):
    """Convert an absolute file path to a Fluent-friendly path string."""
    return os.path.abspath(path).replace("\\", "/")


def remove_existing_file(path):
    """Remove an existing output file before writing a new one."""
    try:
        if os.path.isfile(path):
            os.remove(path)
            print(f"Removed existing file: {path}")
    except OSError as e:
        raise OSError(f"Could not remove existing file: {path}. Error: {e}")


def write_mesh_file(meshing_session, output_path, description):
    """Write a mesh file and verify that the file was created."""
    remove_existing_file(output_path)

    fluent_output_path = as_fluent_path(output_path)
    print(f"Writing {description} to: {fluent_output_path}")

    meshing_session.tui.file.write_mesh(fluent_output_path)

    if os.path.isfile(output_path):
        print(f"{description} saved: {output_path}")
    else:
        raise FileNotFoundError(f"{description} was not created: {output_path}")


def print_meshing_input_summary():
    """Print all user-specified meshing controls to the run log/output."""
    lines = [
        "",
        "=" * 72,
        "MESHING INPUT SUMMARY",
        "=" * 72,
        f"Geometry name: {geo_name}",
        f"Case name: {case_name}",
        f"Geometry file: {geo_full_path}",
        f"Maximum size, m_max [mm]: {m_max}",
        f"Minimum size, m_min [mm]: {m_min}",
        f"Cells per gap, m_cpg [-]: {m_cpg}",
        f"Active membrane wall labels: {active_membrane_wall_labels}",
        f"Buffer wall labels: {buffer_wall_labels}",
        f"Wall spacer labels for local sizing: {wall_spacer_labels}",
        f"Periodic labels: {periodic_labels}",
        f"Periodic reference label: {periodic_reference_label}",
        (
            "Periodic translation [mm]: "
            f"dx={periodic_shift_x}, dy={periodic_shift_y}, dz={periodic_shift_z}"
        ),
        f"BOI curvature normal angle [deg]: {boi_curvature_normal_angle}",
        f"BOI growth rate [-]: {boi_growth_rate}",
        *local_sizing_summary_lines(local_proximity, local_face_size),
        *membrane_bl_summary_lines(membrane_bl),
        f"Boundary layer labels: {boundary_layer_labels}",
        f"Boundary layer offset method: {bl_offset_method}",
        f"Boundary layer first height factor [-]: {bl_height_factor}",
        f"Boundary layer first height [mm]: {bl_height}",
        *boundary_layer_count_summary_lines(bl_layers, spacer_bl_layers),
        f"Boundary layer growth rate [-]: {bl_growth_rate}",
        *volume_fill_summary_lines(
            bulk_max_size_mm=bulk_max_size_mm,
            vol_hex_max_factor=vol_hex_max_factor,
            vol_hex_max=vol_hex_max,
            peel_layers=peel_layers,
            growth_rate=POLYHEDRA_GROWTH_RATE,
        ),
        f"Minimum orthogonal quality threshold [-]: {min_orthogonal_quality_threshold}",
        f"Maximum aspect ratio threshold [-]: {max_aspect_ratio_threshold}",
        (
            "Maximum prism aspect ratio threshold [-]: "
            f"{max_prism_aspect_ratio_threshold}"
        ),
        f"Maximum skewness threshold [-]: {max_skewness_threshold}",
        f"Skewed face fraction threshold [-]: {skewed_face_fraction_threshold}",
        "=" * 72,
        "",
    ]
    text = "\n".join(lines)
    print(text)
    with open(mesh_log_path, "a", encoding="utf-8") as log_handle:
        log_handle.write(text)
        if not text.endswith("\n"):
            log_handle.write("\n")


def local_sizing_summary_lines(local_proximity, local_face_size):
    """Input-summary lines. Omitted when no extra local sizing is set."""
    lines = []
    if local_proximity is not None:
        lines.append(
            "Local proximity: "
            + json.dumps(local_proximity, sort_keys=True, separators=(",", ":"))
        )
    if local_face_size is not None:
        lines.append(
            "Local face size: "
            + json.dumps(local_face_size, sort_keys=True, separators=(",", ":"))
        )
    return lines


def get_available_labels(task, complete_label_key):
    """Read available face labels from the current workflow task."""
    try:
        state = task.Arguments.get_state()
    except Exception as e:
        print(
            f"Warning: could not read available labels from task arguments. "
            f"Key={complete_label_key}. Error: {e}"
        )
        return []

    labels = state.get(complete_label_key, [])
    return [label for label in labels if isinstance(label, str)]


def validate_requested_labels(task, complete_label_key, requested_labels, label_usage):
    """Validate manually specified labels when the label list is available."""
    available_labels = get_available_labels(task, complete_label_key)

    if not available_labels:
        print(f"Could not read available labels for {label_usage}; skipping pre-check.")
        return

    missing_labels = sorted(set(requested_labels) - set(available_labels))

    if missing_labels:
        raise ValueError(
            f"Invalid {label_usage}: {missing_labels}. "
            f"Available labels: {available_labels}"
        )

    print(f"Validated {label_usage}: {requested_labels}")


def workflow_task_exists(workflow_object, task_name):
    """Check whether a workflow task exists."""
    try:
        workflow_object.TaskObject[task_name]
        return True
    except Exception as e:
        print(
            f"Warning: task existence check raised an exception for "
            f"'{task_name}'. Error: {e}"
        )
        return False


def ensure_periodic_boundary_task(workflow_object):
    """Insert the periodic boundary task only when it is not already present."""
    ensure_periodic_boundary_task_after(workflow_object, "Add Local Sizing")


def ensure_periodic_boundary_task_after(workflow_object, insert_after_task_name):
    """Insert Set Up Periodic Boundaries after a chosen existing task."""
    periodic_task_name = "Set Up Periodic Boundaries"

    if workflow_task_exists(workflow_object, periodic_task_name):
        print(f"Workflow task already exists: {periodic_task_name}")
        return

    workflow_object.TaskObject[insert_after_task_name].InsertNextTask(
        CommandName=r"SetUpPeriodicBoundaries"
    )

    if not workflow_task_exists(workflow_object, periodic_task_name):
        raise RuntimeError(f"Failed to insert workflow task: {periodic_task_name}")

    print(
        f"Inserted workflow task: {periodic_task_name} "
        f"(after {insert_after_task_name})"
    )


def parse_last_float(pattern, text):
    """Parse the last floating-point value matching a regular expression."""
    return _parse_last_float(pattern, text, flags=re.IGNORECASE)


def parse_mesh_quality_from_log(log_path):
    """Parse mesh quality values from the Fluent transcript."""
    metrics = parse_mesh_metrics_from_log(log_path)
    if not os.path.isfile(log_path):
        print(f"Quality log file not found: {log_path}")
    return (
        metrics["min_orthogonal_quality"],
        metrics["max_aspect_ratio"],
    )


def surface_mesh_continuation_log_path(mesh_log_path):
    """Return the sidecar transcript used after the surface-mesh quality flush."""
    mesh_log_path = Path(mesh_log_path)
    return mesh_log_path.with_name(
        f"{mesh_log_path.stem}_after_surface{mesh_log_path.suffix}"
    )


def append_transcript_continuation(log_path, continuation_path):
    """Append a continuation transcript onto the flushed log, then delete it.

    PyFluent's ``transcript.start(file_name=)`` deletes the target file, so the
    volume-mesh portion cannot be restarted onto the original log. The worker
    writes that portion to *continuation_path* and merges it here.
    """
    log_path = Path(log_path)
    continuation_path = Path(continuation_path)
    if not continuation_path.is_file():
        return
    extra = continuation_path.read_text(encoding="utf-8", errors="ignore")
    if extra:
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(extra)
    continuation_path.unlink()


def apply_surface_mesh_quality_gate(
    log_path,
    max_skewness_limit,
    skewed_face_fraction_limit,
):
    """Refuse a bad or unreadable surface mesh before prism/volume generation.

    Uses only the Fluent surface-skewness table. An unparseable table is always
    a failure: ``fail_if_quality_not_parsed`` applies to the post-volume gate,
    where missing ortho/AR used to mean a formatting change. Here, continuing
    without a table is the MPI crash this check exists to stop.
    """
    log_path = Path(log_path)
    if log_path.is_file():
        text = log_path.read_text(encoding="utf-8", errors="ignore")
    else:
        text = ""
        print(f"Surface quality log file not found: {log_path}")

    surface_table = _parse_surface_skewness_table(text)
    if surface_table is None:
        raise RuntimeError(
            "Could not parse the surface-mesh skewness table from the "
            "transcript. The surface mesh quality gate cannot be applied."
        )

    max_skewness = surface_table["max_skewness"]
    skewed_face_fraction = surface_table["skewed_face_fraction"]
    skewed_faces_over_080 = surface_table["skewed_faces_over_080"]
    surface_face_count = surface_table["surface_face_count"]

    print(f"Parsed surface maximum skewness: {max_skewness}")
    print(
        f"Parsed surface averaged skewness: {surface_table['averaged_skewness']}"
    )
    print(f"Parsed skewed faces over 0.80: {skewed_faces_over_080}")
    print(f"Parsed surface face count: {surface_face_count}")
    print(f"Parsed skewed face fraction: {skewed_face_fraction}")

    if max_skewness_limit is not None and max_skewness > max_skewness_limit:
        raise RuntimeError(
            "Surface mesh quality failed: maximum skewness "
            f"{max_skewness} is above the threshold {max_skewness_limit}."
        )

    if (
        skewed_face_fraction_limit is not None
        and skewed_face_fraction > skewed_face_fraction_limit
    ):
        raise RuntimeError(
            "Surface mesh quality failed: skewed face fraction "
            f"{skewed_face_fraction} "
            f"({skewed_faces_over_080} / {surface_face_count}) "
            f"is above the threshold {skewed_face_fraction_limit}."
        )

    print("Surface mesh quality gate passed (skewness only).")
    return surface_table


def apply_mesh_quality_gate(
    log_path,
    min_orthogonal_quality_limit,
    max_aspect_ratio_limit,
    max_skewness_limit,
    skewed_face_fraction_limit,
    fail_if_not_parsed,
    prism_aspect_ratio_limit=None,
    aspect_split=None,
):
    """Apply mesh quality pass/fail criteria using the Fluent transcript."""
    metrics = parse_mesh_metrics_from_log(log_path)
    min_orthogonal_quality = metrics["min_orthogonal_quality"]
    max_aspect_ratio = metrics["max_aspect_ratio"]
    max_skewness = metrics["max_skewness"]
    skewed_face_fraction = metrics["skewed_face_fraction"]
    skewed_faces_over_080 = metrics["skewed_faces_over_080"]
    surface_face_count = metrics["surface_face_count"]

    print(f"Parsed minimum orthogonal quality: {min_orthogonal_quality}")
    print(f"Parsed maximum aspect ratio: {max_aspect_ratio}")
    print(f"Parsed maximum skewness: {max_skewness}")
    print(f"Parsed averaged skewness: {metrics['averaged_skewness']}")
    print(f"Parsed skewed faces over 0.80: {skewed_faces_over_080}")
    print(f"Parsed surface face count: {surface_face_count}")
    print(f"Parsed skewed face fraction: {skewed_face_fraction}")
    print(
        "Parsed cells below min ortho quality: "
        f"{metrics['cells_below_min_ortho_quality']}"
    )
    print(f"Parsed cell count: {metrics['cell_count']}")

    if min_orthogonal_quality is None:
        message = (
            "Could not parse minimum orthogonal quality from the transcript. "
            "The mesh quality gate could not be fully applied."
        )

        if fail_if_not_parsed:
            raise RuntimeError(message)

        print(f"Warning: {message}")
    else:
        if min_orthogonal_quality < min_orthogonal_quality_limit:
            raise RuntimeError(
                f"Mesh quality failed: minimum orthogonal quality "
                f"{min_orthogonal_quality} is below the threshold "
                f"{min_orthogonal_quality_limit}."
            )

    if max_aspect_ratio_limit is not None:
        failure = aspect_ratio_failure_message(
            max_aspect_ratio,
            bulk_limit=max_aspect_ratio_limit,
            prism_limit=prism_aspect_ratio_limit,
            aspect_split=aspect_split,
        )
        if failure is not None:
            raise RuntimeError(failure)
        if (
            max_aspect_ratio is None
            and not split_is_usable(prism_aspect_ratio_limit, aspect_split)
        ):
            message = (
                "Could not parse maximum aspect ratio from the transcript. "
                "The aspect ratio gate could not be applied."
            )

            if fail_if_not_parsed:
                raise RuntimeError(message)

            print(f"Warning: {message}")

    if max_skewness_limit is not None:
        if max_skewness is None:
            message = (
                "Could not parse maximum skewness from the transcript. "
                "The skewness gate could not be applied."
            )

            if fail_if_not_parsed:
                raise RuntimeError(message)

            print(f"Warning: {message}")
        else:
            if max_skewness > max_skewness_limit:
                raise RuntimeError(
                    f"Mesh quality failed: maximum skewness "
                    f"{max_skewness} is above the threshold "
                    f"{max_skewness_limit}."
                )

    if skewed_face_fraction_limit is not None:
        if skewed_face_fraction is None:
            message = (
                "Could not parse skewed face fraction from the transcript. "
                "The skewed-face-count gate could not be applied."
            )

            if fail_if_not_parsed:
                raise RuntimeError(message)

            print(f"Warning: {message}")
        else:
            if skewed_face_fraction > skewed_face_fraction_limit:
                raise RuntimeError(
                    f"Mesh quality failed: skewed face fraction "
                    f"{skewed_face_fraction} "
                    f"({skewed_faces_over_080} / {surface_face_count}) "
                    f"is above the threshold {skewed_face_fraction_limit}."
                )

    print("Mesh quality gate passed.")
    return metrics


# ==========================================================
# ##### [5] Launch Fluent Meshing and Run Workflow #####
# ==========================================================

if __name__ == "__main__":
    meshing = None
    workflow = None
    transcript_is_running = False
    continuation_log_path = None
    original_working_directory = os.getcwd()
    run_started = time.monotonic()
    phase_clock = MeshPhaseClock()
    run_status = "FAILED"
    run_error = ""
    mesh_metrics = {name: None for name in MESH_METRIC_NAMES}
    aspect_split = None
    capture = None
    quality_path = mesh_log_path

    try:
        os.chdir(case_path)

        if recovery_mesh:
            capture = MeshTranscript(mesh_log_path, geo_full_path, cfg.mesh_id)
            if any((case_path / name).exists() for name in ("s.msh.h5", "v.msh.h5")):
                raise RuntimeError("Existing recovery mesh files require review.")
        with phase_clock.phase("launch"):
            meshing = pyfluent.launch_fluent(
                product_version=product_version,
                mode="meshing",
                dimension=3,
                precision="double",
                processor_count=processor_count,
                ui_mode="gui",
                graphics_driver=graphics_driver,
                additional_arguments=fluent_mpi_argument(fluent_mpi),
                **({"start_transcript": False} if capture else {}),
            )

        workflow = meshing.workflow

        meshing.transcript.start(file_name=as_fluent_path(mesh_log_path))
        transcript_is_running = True

        print(f"Meshing log will be saved to: {mesh_log_path}")
        print(f"Mesh file will be saved to: {mesh_file_path}")
        print(f"Surface mesh checkpoint will be saved to: {surface_mesh_checkpoint_path}")

        print_meshing_input_summary()
        if capture:
            capture.emit(meshing, "BEGIN")

        # ======================================================
        # ##### [6] Start Workflow and Load Geometry #####
        # ======================================================

        with phase_clock.phase("geometry_import"):
            workflow.InitializeWorkflow(WorkflowType=r"Watertight Geometry")

            workflow.TaskObject["Import Geometry"].Arguments.set_state({
                r"FileName": as_fluent_path(geo_full_path),
                r"ImportCadPreferences": {
                    r"MaxFacetLength": 0,
                },
                r"LengthUnit": r"mm",
            })

            workflow.TaskObject["Import Geometry"].Execute()

        print("Active membrane wall labels:", active_membrane_wall_labels)
        print("Buffer wall labels:", buffer_wall_labels)
        print("Wall spacer face labels:", wall_spacer_labels)
        print("Boundary layer labels:", boundary_layer_labels)
        print("Periodic face labels:", periodic_labels)
        print("Periodic reference label:", periodic_reference_label)

        local_sizing_labels = [
            *periodic_labels,
            *wall_spacer_labels,
        ]

        # ======================================================
        # ##### [7] Local Sizing #####
        # ======================================================

        with phase_clock.phase("local_sizing"):
            validate_requested_labels(
                workflow.TaskObject["Add Local Sizing"],
                r"CompleteFaceLabelList",
                local_sizing_labels,
                "local sizing face labels",
            )

            workflow.TaskObject["Add Local Sizing"].Arguments.set_state({
                r"AddChild": r"yes",
                r"BOICellsPerGap": m_cpg,
                r"BOIControlName": r"proximity_1",
                r"BOICurvatureNormalAngle": boi_curvature_normal_angle,
                r"BOIExecution": r"Proximity",
                r"BOIFaceLabelList": local_sizing_labels,
                r"BOIGrowthRate": boi_growth_rate,
                r"BOIMaxSize": m_max,
                r"BOIMinSize": m_min,
                r"BOIZoneorLabel": r"label",
            })

            workflow.TaskObject["Add Local Sizing"].AddChildAndUpdate(
                DeferUpdate=False
            )

            extra_local_sizing = extra_local_sizing_arguments(
                local_proximity,
                local_face_size,
                max_size_mm=m_max,
                growth_rate=boi_growth_rate,
                curvature_normal_angle=boi_curvature_normal_angle,
            )
            if extra_local_sizing:
                extra_labels = [
                    label
                    for arguments in extra_local_sizing
                    for label in arguments["BOIFaceLabelList"]
                ]
                validate_requested_labels(
                    workflow.TaskObject["Add Local Sizing"],
                    r"CompleteFaceLabelList",
                    extra_labels,
                    "extra local sizing face labels",
                )
                for arguments in extra_local_sizing:
                    workflow.TaskObject["Add Local Sizing"].Arguments.set_state(
                        arguments
                    )
                    workflow.TaskObject["Add Local Sizing"].AddChildAndUpdate(
                        DeferUpdate=False
                    )

        # ======================================================
        # ##### [8] Setup Periodic Boundaries (default: before surface mesh) #####
        # ======================================================

        if not periodic_after_surface_mesh:
            with phase_clock.phase("periodic_setup"):
                ensure_periodic_boundary_task(workflow)

                workflow.TaskObject["Set Up Periodic Boundaries"].Arguments.set_state({
                    r"LabelList": [periodic_reference_label],
                    r"Method": r"Manual - pick reference side",
                    r"TransShift": {
                        r"ShiftX": periodic_shift_x,
                        r"ShiftY": periodic_shift_y,
                        r"ShiftZ": periodic_shift_z,
                    },
                    r"Type": r"Translational",
                })

                workflow.TaskObject["Set Up Periodic Boundaries"].Execute()

        # ======================================================
        # ##### [9] Generate Surface Mesh #####
        # ======================================================

        with phase_clock.phase("surface_mesh"):
            workflow.TaskObject["Generate the Surface Mesh"].Arguments.set_state({
                r"CFDSurfaceMeshControls": {
                    r"CellsPerGap": m_cpg,
                    r"MaxSize": m_max,
                    r"MinSize": m_min,
                    r"ScopeProximityTo": r"faces",
                },
            })

            workflow.TaskObject["Generate the Surface Mesh"].Execute()

            if save_surface_mesh_checkpoint:
                write_mesh_file(
                    meshing_session=meshing,
                    output_path=surface_mesh_checkpoint_path,
                    description="Surface mesh checkpoint",
                )

            # Recovery keeps one stream open across both gates. The original
            # workflow restarts on a sidecar because start() deletes its target.
            if capture:
                capture.emit(meshing, "SURFACE")
                quality_path = capture.capture("surface")
            else:
                meshing.transcript.stop()
                transcript_is_running = False
            apply_surface_mesh_quality_gate(
                log_path=quality_path,
                max_skewness_limit=max_skewness_threshold,
                skewed_face_fraction_limit=skewed_face_fraction_threshold,
            )
            if not capture:
                continuation_log_path = surface_mesh_continuation_log_path(mesh_log_path)
                meshing.transcript.start(
                    file_name=as_fluent_path(continuation_log_path)
                )
                transcript_is_running = True

        # ======================================================
        # ##### [9b] Setup Periodic Boundaries (optional: after surface mesh) #####
        # ======================================================

        if periodic_after_surface_mesh:
            with phase_clock.phase("periodic_setup"):
                ensure_periodic_boundary_task_after(
                    workflow, "Generate the Surface Mesh"
                )

                # Probe showed dangerous defaults after insert (Rotational, null
                # LabelList, TransShift z=1). Override Type/TransShift/LabelList
                # explicitly; RemeshBoundariesOption default is "auto".
                after_surface_periodic_labels = [periodic_reference_label] + [
                    label
                    for label in periodic_labels
                    if label != periodic_reference_label
                ]

                workflow.TaskObject["Set Up Periodic Boundaries"].Arguments.set_state({
                    r"LabelList": after_surface_periodic_labels,
                    r"Method": r"Automatic - pick both sides",
                    r"RemeshBoundariesOption": r"auto",
                    r"TransShift": {
                        r"ShiftX": periodic_shift_x,
                        r"ShiftY": periodic_shift_y,
                        r"ShiftZ": periodic_shift_z,
                    },
                    r"Type": r"Translational",
                })

                workflow.TaskObject["Set Up Periodic Boundaries"].Execute()

        # ======================================================
        # ##### [10] Describe Geometry, Boundaries, and Regions #####
        # ======================================================

        with phase_clock.phase("describe_geometry"):
            workflow.TaskObject["Describe Geometry"].UpdateChildTasks(
                Arguments={
                    r"v1": True,
                },
                SetupTypeChanged=False,
            )

            workflow.TaskObject["Describe Geometry"].Arguments.set_state({
                r"NonConformal": r"No",
                r"SetupType": r"The geometry consists of only fluid regions with no voids",
            })

            workflow.TaskObject["Describe Geometry"].UpdateChildTasks(
                Arguments={
                    r"v1": True,
                },
                SetupTypeChanged=True,
            )

            workflow.TaskObject["Describe Geometry"].Execute()
            workflow.TaskObject["Update Boundaries"].Execute()
            workflow.TaskObject["Update Regions"].Execute()

        # ======================================================
        # ##### [11] Boundary Layers and Volume Mesh #####
        # ======================================================

        with phase_clock.phase("boundary_layers_volume_mesh"):
            validate_requested_labels(
                workflow.TaskObject["Add Boundary Layers"],
                r"CompleteFaceLabelList",
                boundary_layer_labels,
                "boundary layer face labels",
            )

            configure_boundary_layers(
                workflow,
                boundary_layer_labels=boundary_layer_labels,
                membrane_and_buffer_labels=(
                    active_membrane_wall_labels + buffer_wall_labels
                ),
                wall_spacer_labels=wall_spacer_labels,
                bl_height=bl_height,
                bl_layers=bl_layers,
                spacer_bl_layers=spacer_bl_layers,
                bl_offset_method=bl_offset_method,
                bl_growth_rate=bl_growth_rate,
                include_spacer_in_boundary_layers=(
                    cfg.include_spacer_in_boundary_layers
                ),
                membrane_bl=membrane_bl,
                buffer_wall_labels=buffer_wall_labels,
            )

            workflow.TaskObject["Generate the Volume Mesh"].Arguments.set_state(
                volume_fill_arguments(
                    bulk_max_size_mm,
                    vol_hex_max=vol_hex_max,
                    peel_layers=peel_layers,
                    growth_rate=POLYHEDRA_GROWTH_RATE,
                )
            )

            workflow.TaskObject["Generate the Volume Mesh"].Execute()

        # ======================================================
        # ##### [13] Quality Check and Save Final Mesh #####
        # ======================================================
    
        with phase_clock.phase("quality_checks"):
            meshing.execute_tui(r"/mesh/check")
            meshing.execute_tui(r"/mesh/check-quality")

            print("\n" + "=" * 72)
            print("MESHING OUTPUT SUMMARY MARKER")
            print("=" * 72)
            print("Surface mesh face count and skewness are printed above by Fluent Meshing.")
            print("Volume mesh cell count, minimum orthogonal quality, and aspect ratio are printed above by Fluent Meshing.")
            print("Input controls repeated for traceability:")
            print(f"  Max size [mm] = {m_max}")
            print(f"  Min size [mm] = {m_min}")
            print(f"  Cells per gap = {m_cpg}")
            print(f"  Boundary layer labels = {boundary_layer_labels}")
            print(f"  Boundary layer offset method = {bl_offset_method}")
            print(f"  Boundary layer first height [mm] = {bl_height}")
            print(f"  Boundary layer number of layers = {bl_layers}")
            print(f"  Boundary layer growth rate = {bl_growth_rate}")
            for line in membrane_bl_summary_lines(membrane_bl):
                print(f"  {line}")
            print("=" * 72 + "\n")

            if max_prism_aspect_ratio_threshold is not None:
                try:
                    aspect_split = diagnose_aspect_split(
                        meshing,
                        bulk_ar_limit=max_aspect_ratio_threshold,
                        prism_ar_limit=max_prism_aspect_ratio_threshold,
                    )
                except Exception as exc:
                    aspect_split = {
                        "status": "unavailable",
                        "prism_limit": float(max_prism_aspect_ratio_threshold),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                print(format_aspect_split(aspect_split))

            # Stop the transcript to flush mesh quality output before parsing the log file.
            if capture:
                capture.emit(meshing, "END")
                capture.capture("volume")
            meshing.transcript.stop()
            transcript_is_running = False
            if continuation_log_path is not None:
                append_transcript_continuation(mesh_log_path, continuation_log_path)
                continuation_log_path = None
            if aspect_split is not None:
                with open(mesh_log_path, "a", encoding="utf-8") as log_handle:
                    log_handle.write("\n")
                    log_handle.write(format_aspect_split(aspect_split))
                    log_handle.write("\n")

            mesh_metrics = apply_mesh_quality_gate(
                log_path=quality_path,
                min_orthogonal_quality_limit=min_orthogonal_quality_threshold,
                max_aspect_ratio_limit=max_aspect_ratio_threshold,
                max_skewness_limit=max_skewness_threshold,
                skewed_face_fraction_limit=skewed_face_fraction_threshold,
                fail_if_not_parsed=fail_if_quality_not_parsed,
                prism_aspect_ratio_limit=max_prism_aspect_ratio_threshold,
                aspect_split=aspect_split,
            )
            if aspect_split is not None:
                mesh_metrics = dict(mesh_metrics)
                mesh_metrics["aspect_split"] = aspect_split

        print(
            f"Writing final mesh to: {mesh_file_path} "
            f"(transcript is already closed after quality parsing)."
        )

        with phase_clock.phase("write"):
            output = case_path / "v.msh.h5" if capture else mesh_file_path
            write_mesh_file(
                meshing_session=meshing,
                output_path=output,
                description="Final volume mesh",
            )
            if capture:
                # Fluent also derives nested workflow filenames from the output stem.
                # Publish the canonical volume name without a second data copy.
                if not output.stat().st_size:
                    raise RuntimeError("Empty recovery volume mesh.")
                os.link(output, mesh_file_path)
        mesh_manifest_path = write_worker_mesh_manifest(
            cfg,
            case_path,
            mesh_file_path,
            mesh_metrics,
            timing=phase_clock.timing_fields(processor_count),
        )
        print(f"Mesh manifest written: {mesh_manifest_path}")
        run_status = "SUCCESS"

    except Exception as exc:
        run_error = f"{type(exc).__name__}: {exc}"
        raise

    finally:
        if meshing is not None and transcript_is_running:
            try:
                # Flush and close the active transcript file.
                meshing.transcript.stop()
                transcript_is_running = False
            except Exception:
                pass

        if continuation_log_path is not None:
            try:
                append_transcript_continuation(
                    mesh_log_path, continuation_log_path
                )
            except Exception:
                pass
            continuation_log_path = None

        try:
            if not any(value is not None for value in mesh_metrics.values()):
                mesh_metrics = parse_mesh_metrics_from_log(mesh_log_path)
            if aspect_split is not None:
                mesh_metrics = dict(mesh_metrics)
                mesh_metrics["aspect_split"] = aspect_split
            mesh_parameters = mesh_parameters_from_mapping(globals())
            if max_prism_aspect_ratio_threshold is not None:
                mesh_parameters["max_prism_aspect_ratio_threshold"] = (
                    max_prism_aspect_ratio_threshold
                )
            record = build_mesh_ledger_record(
                geo_name=cfg.geo_id,
                mesh_case_name=cfg.mesh_id,
                mesh_parameters=mesh_parameters,
                status=run_status,
                exit_code=0 if run_status == "SUCCESS" else 1,
                wall_time_seconds=time.monotonic() - run_started,
                metrics=mesh_metrics,
                mesh_log_path=mesh_log_path,
                mesh_file_path=mesh_file_path,
                error_summary=run_error,
            )
            timing = phase_clock.timing_fields(processor_count)
            if timing is not None:
                record.update(timing)
            if capture:
                record["q5_transcript"] = capture.evidence
                record["workflow_states"] = [
                    str(p.relative_to(case_path)) for p in case_path.rglob("*.wft") if p.is_file()
                ]
            # Watchdog stderr is usually benign noise; keep it out of
            # error_summary so real failures stay readable.
            watchdog_stderr = read_pyfluent_watchdog_err(case_path)
            if watchdog_stderr:
                record["watchdog_stderr"] = watchdog_stderr
                print(
                    "Recorded non-empty pyfluent_watchdog.err under "
                    "watchdog_stderr (not error_summary)."
                )
            write_mesh_run_record(mesh_run_record_path, record)
            print(f"Mesh run record written: {mesh_run_record_path}")
        except Exception as record_error:
            print(f"Warning: could not write mesh run record: {record_error}")

        exit_timeout_s = float(getattr(cfg, "fluent_exit_timeout_s", 60.0))
        teardown_meshing_session(meshing, exit_timeout_s=exit_timeout_s)

        try:
            os.chdir(original_working_directory)
        except Exception:
            pass
