"""Read-only Fluent 25.1 investigation of zero membrane concentration.

Run with the Windows host venv. Only a fresh scratch copy is opened; this
module has no launch/import side effects. No solve, initialization, ADJUST,
source evaluation, compile, case write, or data write is requested.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback

import numpy as np

PROJECT = Path(__file__).resolve().parents[2]
for directory in (PROJECT / "src", PROJECT / "scripts", PROJECT):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

DEFAULT_ROOT = "C:/ro_data_mfbo/poster_data/udf_cm0_diag"
DEFAULT_LEAF = (
    "C:/ro_data_mfbo/campaign_v3/runs/sin/S_a144_l3465/"
    "max035_min006_cpg5_bl4_peel2_y1h020_bms034/u0p2_p6M"
)
BASES = ("wall_top_mem", "wall_bottom_mem")
CLASSES = ("cm0", "cmmax", "normal", "nonfinite")
PROBE = '/define/user-defined/execute-on-demand "probe_cp_reconstruction::libudf"'
CENTROID_TOL = 1e-10  # metres; no nearest-neighbour assignment across this limit
FLOW = """| Path | UDM data flow |
|---|---|
| on_loading | Prints settings; no UDM writes. |
| init | Resets static flags only; no UDM writes. |
| adjust reset | Zeros all 13 slots on begin_c_loop cells; writes strain rate to 5. |
| membrane loop | Only exact active base names and dot-suffixed splits. Nonpositive area/volume skips the face. |
| sources | 0 += salt flux*area/volume; 1 += (ramped Jw*rho + salt flux)*area/volume; 2–4 accumulate momentum coefficients. |
| cell diagnostics | 11 += area; 6–10 and 12 += area*(Jw, cm, LMH, CP, salt flux, y1), using unramped fluxes. |
| normalization | Divides 6–10 and 12 by positive slot 11; source slots are not divided. |
| DEFINE_SOURCE | mass returns -slot 1; salt returns -slot 0; momentum reads 2–4. No writes. |
| probes | Recompute from fields; no UDM writes. Face writes are compiled out when FACE=0. |

Multiple membrane faces share an area-weighted cell value; spacer/contact
faces do not contribute. Unvisited cells after reset retain zero diagnostics
and zero sources. Ordinary positive-area accumulation cannot create cm=0
from strictly positive face concentrations. No explicit UDM halo exchange is
present in this UDF; partition effects require measured evidence.
"""


def stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def json_write(path, payload):
    # IEEE values stay in CSV/NPZ. Metadata never rewrites those arrays.
    Path(path).write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")


def folded(path):
    return str(path).replace("\\", "/").rstrip("/").casefold()


def guard_destination(destination, leaf):
    from ro.paths import refuse_production_root

    refuse_production_root(destination)
    candidate = Path(destination).resolve()
    source = Path(leaf).resolve()
    for forbidden in (source, Path("C:/ro_data_mfbo/campaign_v3/runs").resolve()):
        a, b = folded(candidate), folded(forbidden)
        if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
            raise ValueError(f"Output/scratch overlaps protected input: {candidate}")
    return candidate


def prepare(leaf, work_root):
    """Same artifacts as seminar export, but never delete existing scratch."""
    leaf = Path(leaf).resolve(strict=True)
    manifest = json.loads((leaf / "manifest.json").read_text(encoding="utf-8"))
    run, mesh, geo, family = [parent.name for parent in (leaf, *list(leaf.parents)[:3])]
    for key, value in {"run_id": run, "mesh_id": mesh, "geo_id": geo, "family": family}.items():
        if manifest.get(key, value) != value:
            raise ValueError(f"Manifest/path disagree: {key}")
    udf_name = manifest.get("udf_version")
    if not udf_name:
        sources = list(leaf.glob("*_RO_UDF.c"))
        if len(sources) != 1:
            raise ValueError("Need exactly one case-local UDF source or manifest udf_version")
        udf_name = sources[0].name
    if Path(udf_name).name != udf_name:
        raise ValueError("udf_version must be a filename")
    sources = [leaf / f"{geo}_{run}_final.{kind}.h5" for kind in ("cas", "dat")]
    sources.append(leaf / udf_name)
    for path in (*sources, leaf / "libudf"):
        if not path.exists():
            raise FileNotFoundError(path)
    scratch = guard_destination(work_root, leaf) / f"work_{stamp()}_{os.getpid()}"
    scratch.mkdir(parents=True, exist_ok=False)
    provenance = []
    for index, source in enumerate(sources):
        print(f"Copying {source.name}", flush=True)
        before = source.stat()
        destination = scratch / source.name
        shutil.copy2(source, destination)
        sha = digest(destination)
        if digest(source) != sha or source.stat().st_mtime_ns != before.st_mtime_ns:
            raise RuntimeError(f"Input changed or copy hash mismatch: {source}")
        recorded = manifest.get(("final_case_sha256", "final_data_sha256")[index]) if index < 2 else None
        if recorded and recorded != sha:
            raise RuntimeError(f"Final hash differs from manifest: {source}")
        provenance.append({"source": str(source), "copy": str(destination), "sha256": sha})
    shutil.copytree(leaf / "libudf", scratch / "libudf")
    return scratch, sources[0].name, manifest, provenance


def read_constants(source):
    text = Path(source).read_text(encoding="utf-8-sig")
    constants = {}
    for name in ("A_perm", "B_perm", "kappa", "p_perm", "MW_SALT", "RHO_REF", "D_SALT", "MIN_SOURCE_DENOMINATOR"):
        pattern = rf"(?:static\s+real\s+{name}\s*=\s*|#define\s+{name}\s+)([+\-\d.eE]+)"
        match = re.search(pattern, text)
        if match is None:
            raise ValueError(f"Cannot read literal UDF constant {name}")
        constants[name] = float(match[1])
    # The reproduced physics must match the dated source, allowing the two
    # documented case-local patches and numeric parameter changes only.
    def normalize(value):
        value = re.sub(r"/\*.*?\*/|//[^\n]*", "", value, flags=re.S)
        value = re.sub(r"(#define\s+(?:U_TARGET|SALT_YI_INDEX)\s+)\S+", r"\1CASE_PATCH", value)
        for name in ("A_perm", "B_perm", "kappa", "p_perm"):
            value = re.sub(rf"(static\s+real\s+{name}\s*=\s*)[+\-\d.eE]+", r"\1PARAM", value)
        return re.sub(r"\s+", "", value)
    reference = PROJECT / "udfs" / "260822_RO_UDF.c"
    if normalize(text) != normalize(reference.read_text(encoding="utf-8-sig")):
        raise ValueError("Case-local UDF differs from the reproduced dated algorithm; inspect before using this diagnostic")
    return constants


def classify(cm):
    cm = np.asarray(cm)
    return np.where(~np.isfinite(cm), "nonfinite", np.where(cm == 0, "cm0", np.where(cm >= 17000, "cmmax", "normal")))


def stats(values):
    a = np.asarray(values, dtype=float)
    finite = a[np.isfinite(a)]
    return {"n": int(a.size), "finite": int(finite.size), "nan": int(np.isnan(a).sum()),
            "+inf": int(np.isposinf(a).sum()), "-inf": int(np.isneginf(a).sum()),
            "zero": int((a == 0).sum()), "min": float(finite.min()) if finite.size else None,
            "max": float(finite.max()) if finite.size else None}


DEFAULT_MACROS = {"MAX": (">", 0, 1), "MIN": ("<", 0, 1)}


def parse_macro(name, definition):
    """Recognize two-argument comparison/ternary macros without eval."""
    match = re.search(rf"#\s*define\s+{name}\s*\(\s*(\w+)\s*,\s*(\w+)\s*\)(.*)", definition, flags=re.S)
    if not match:
        return None
    a, b, body = match.groups()
    body = re.sub(r"/\*.*?\*/|//[^\n]*", "", body, flags=re.S)
    body = re.sub(r"[\s()\\]", "", body)
    condition = re.fullmatch(rf"{re.escape(a)}(>=|<=|>|<){re.escape(b)}\?({re.escape(a)}|{re.escape(b)}):({re.escape(a)}|{re.escape(b)})", body)
    if condition:
        op, yes, no = condition.groups()
        if yes != no:
            return op, int(yes == b), int(no == b)
    return None


def macro_model(headers):
    modes, confirmed = dict(DEFAULT_MACROS), {}
    for name in ("MIN", "MAX"):
        parsed = [parse_macro(name, item["definition"]) for item in headers.get(name, [])]
        unique = set(parsed)
        if len(unique) == 1 and None not in unique:
            modes[name] = parsed[0]
            confirmed[name] = True
        else:
            confirmed[name] = False
    return modes, confirmed


def macro_apply(a, b, mode):
    operation, yes, no = mode
    compare = {">": np.greater, "<": np.less, ">=": np.greater_equal, "<=": np.less_equal}[operation]
    pair = (a, b)
    return np.where(compare(a, b), pair[yes], pair[no])


def recompute(yi, pressure, y1, operating_pressure, constants, macros=None):
    """Literal UDF arithmetic, including ordered ternary MIN/MAX NaN behavior.

    MAX(a,b)=(a>b?a:b), MIN(a,b)=(a<b?a:b). This is explicit rather than
    Python min/max or numpy fmin/fmax. Header definitions are captured when
    installed headers are readable; otherwise this macro model is labelled.
    """
    q = constants
    macros = macros or DEFAULT_MACROS
    yi, pressure, y1 = np.broadcast_arrays(yi, pressure, y1)
    def maximum(a, b):
        return macro_apply(a, b, macros["MAX"])
    def quadratic(cm, dp):
        s = q["A_perm"] * (dp - q["kappa"] * cm)
        disc = (s + q["B_perm"]) * (s + q["B_perm"]) + 4.0 * q["A_perm"] * q["B_perm"] * q["kappa"] * cm
        jw = 0.5 * (s - q["B_perm"] + np.sqrt(maximum(disc, 0.0)))
        return maximum(jw, 0.0)
    with np.errstate(all="ignore"):
        yi_clamped = maximum(0.0, macro_apply(yi, 1.0, macros["MIN"]))
        c1 = q["RHO_REF"] * yi_clamped / q["MW_SALT"]
        dp = pressure + operating_pressure - q["p_perm"]
        jw1 = quadratic(c1, dp)
        cp = np.where(jw1 + q["B_perm"] > q["MIN_SOURCE_DENOMINATOR"], q["B_perm"] * c1 / (jw1 + q["B_perm"]), 0.0)
        exponent = jw1 * y1 / q["D_SALT"]
        raw_cwall = cp + (c1 - cp) * np.exp(exponent)
        cwall = np.where(raw_cwall < 0.0, 0.0, raw_cwall)
        jw2 = quadratic(cwall, dp)
    return dict(py_yi_clamped=yi_clamped, py_c1=c1, py_dp=dp, py_hydraulic_jwmax=q["A_perm"] * dp, py_jw_first=jw1,
                py_cp_perm=cp, py_exponent=exponent, py_cwall_raw=raw_cwall,
                py_cwall=cwall, py_jw_second=jw2)


def sink_identity(udm, volume, rho):
    with np.errstate(all="ignore"):
        lhs = (udm[:, 1] - udm[:, 0]) * volume
        rhs = rho * udm[:, 6] * udm[:, 11]  # final physical ramp = 1
        error = np.abs(lhs - rhs)
        relative = np.divide(error, np.maximum(np.abs(lhs), np.abs(rhs)), out=np.zeros_like(lhs), where=(lhs != 0) | (rhs != 0))
    valid = np.isfinite(lhs) & np.isfinite(rhs) & (volume > 0) & (udm[:, 11] > 0)
    return lhs, rhs, relative, valid


def array_csv(path, columns):
    lengths = {len(value) for value in columns.values()}
    if len(lengths) != 1:
        raise ValueError(f"CSV column length mismatch: {lengths}")
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows(zip(*columns.values()))


def combine(blocks):
    keys = sorted(set().union(*(block.keys() for block in blocks)))
    return {key: np.concatenate([block[key] if key in block else np.full(len(block["x"]), "", dtype=object) for block in blocks]) for key in keys}


def read_surface(solver, name, kind, fields, metadata):
    from ansys.fluent.core.field_data_interfaces import SurfaceDataType as SD

    raw = solver.fields.field_data.get_surface_data(
        data_types=[SD.Vertices, SD.FacesConnectivity, SD.FacesCentroid], surfaces=[name])
    ids = sorted(raw, key=str)
    if not ids:
        raise RuntimeError(f"No surface data: {name}")
    chunks = []
    counts = {}
    for surface_id in ids:
        block = raw[surface_id]
        centroids = np.asarray(block[SD.FacesCentroid], dtype=float).reshape(-1, 3)
        vertices = np.asarray(block[SD.Vertices], dtype=float).reshape(-1, 3)
        connectivity = block[SD.FacesConnectivity]
        if len(connectivity) != len(centroids):
            raise RuntimeError(f"Connectivity/centroid length mismatch: {name}")
        vectors = []
        for nodes in connectivity:
            points = vertices[np.asarray(nodes, dtype=int)]
            # Newell area vector; same polygon area definition as exporter.
            vectors.append(np.sum(np.cross(points, np.roll(points, -1, axis=0)), axis=0) * 0.5)
        vectors = np.asarray(vectors, dtype=float).reshape(-1, 3)
        count = len(centroids)
        counts[surface_id] = count
        chunks.append(dict(x=centroids[:, 0], y=centroids[:, 1], z=centroids[:, 2],
                           area=np.linalg.norm(vectors, axis=1), area_x=vectors[:, 0],
                           area_y=vectors[:, 1], area_z=vectors[:, 2],
                           source=np.full(count, kind), surface=np.full(count, name),
                           surface_id=np.full(count, surface_id), surface_row=np.arange(count)))
    result = combine(chunks)
    metadata.setdefault("geometry_reads", {})[name] = {key: stats(result[key]) for key in ("x", "y", "z", "area", "area_x", "area_y", "area_z")}
    for field in fields:
        for boundary in (False, True):
            key = ("bv_true_" if boundary else "bv_false_") + field.replace("-", "_")
            try:
                data = solver.fields.field_data.get_scalar_field_data(
                    field_name=field, surfaces=[name], node_value=False, boundary_value=boundary)
                if set(data) != set(ids):
                    raise RuntimeError(f"Surface IDs differ: geometry={ids}, scalar={list(data)}")
                arrays = [np.asarray(data[sid], dtype=float).reshape(-1) for sid in ids]
                if any(len(a) != counts[sid] for sid, a in zip(ids, arrays)):
                    raise RuntimeError("Face/scalar count mismatch")
                result[key] = np.concatenate(arrays)
                metadata["scalar_reads"].append({"surface": name, "kind": kind, "field": field,
                    "boundary_value": boundary, "counts": stats(result[key])})
            except Exception as exc:
                metadata["read_errors"].append(f"{name} {key}: {type(exc).__name__}: {exc}")
                if not boundary and field in ("nacl", "pressure", *(f"udm-{i}" for i in range(13))):
                    raise RuntimeError(f"Required adjacent-cell field failed: {name} {field}") from exc
    result["classification"] = classify(result["bv_false_udm_7"])
    return result


def centroid_matches(zone, clip, tolerance=CENTROID_TOL):
    """Unique within-tolerance matches; ambiguous matches remain unassigned."""
    lookup = defaultdict(list)
    zxyz = np.column_stack([zone[k] for k in ("x", "y", "z")])
    cxyz = np.column_stack([clip[k] for k in ("x", "y", "z")])
    for i, point in enumerate(zxyz):
        if np.isfinite(point).all():
            lookup[tuple(np.floor(point / tolerance).astype(np.int64))].append(i)
    matches = np.full(len(cxyz), -1, dtype=int)
    for i, point in enumerate(cxyz):
        if not np.isfinite(point).all():
            continue
        key = np.floor(point / tolerance).astype(np.int64)
        candidates = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    for j in lookup.get(tuple(key + (dx, dy, dz)), ()):
                        if np.linalg.norm(point - zxyz[j]) <= tolerance:
                            candidates.append(j)
        if len(candidates) == 1:
            matches[i] = candidates[0]
        elif candidates:
            matches[i] = -2
    assigned = Counter(matches[matches >= 0])
    for i, j in enumerate(matches):
        if j >= 0 and assigned[j] > 1:
            matches[i] = -2
    return matches


def compare_clip(zone, clip):
    matches = centroid_matches(zone, clip)
    clip["matched_zone_row"] = matches
    ok = matches >= 0
    report = {"zone_faces": len(zone["x"]), "clip_faces": len(matches), "matched": int(ok.sum()),
              "unmatched": int((matches == -1).sum()), "ambiguous": int((matches == -2).sum()), "fields": {}}
    for key in sorted(set(zone) & set(clip)):
        if not key.startswith("bv_"):
            continue
        a, b = np.asarray(zone[key])[matches[ok]], np.asarray(clip[key])[ok]
        if a.dtype.kind not in "fiu" or b.dtype.kind not in "fiu":
            report["fields"][key] = {"status": "optional field unavailable on some surfaces"}
            continue
        equal = (a == b) | (np.isnan(a) & np.isnan(b))
        finite = np.isfinite(a) & np.isfinite(b)
        report["fields"][key] = {"different": int((~equal).sum()),
            "max_abs_finite_difference": float(np.max(np.abs(a[finite] - b[finite]))) if finite.any() else None}
    cm = clip["bv_false_udm_7"]
    report["clip_cm0_matched"] = int(((cm == 0) & ok).sum())
    report["clip_cm0_zone_positive"] = int(((cm[ok] == 0) & (zone["bv_false_udm_7"][matches[ok]] > 0)).sum())
    return report


def cell_sink_read(solver, out, constants, metadata):
    """Independent raw cell SVAR read; row indices are NOT Fluent cell IDs."""
    groups = defaultdict(list)
    records = []
    zones = solver.settings.setup.cell_zone_conditions.fluid.get_object_names()
    for zone in zones:
        try:
            info = solver.fields.solution_variable_info.get_variables_info(zone_names=[zone])
            names = info.solution_variables
            metadata.setdefault("cell_svars", {})[zone] = {name: repr(info[name]) for name in names}
            udms = [name for name in names if "UDM" in name.upper() and info[name].dimension >= 13]
            volumes = [name for name in names if "VOLUME" in name.upper() and info[name].dimension == 1]
            if len(udms) != 1 or len(volumes) != 1:
                raise RuntimeError(f"Need unique UDM vector and volume SVAR; found {udms}, {volumes}")
            def get(name):
                return np.asarray(solver.fields.solution_variable_data.get_data(variable_name=name, zone_names=[zone])[zone])
            width = info[udms[0]].dimension
            udm = get(udms[0]).reshape(-1, width)[:, :13]
            volume = get(volumes[0]).reshape(-1)
            if len(volume) != len(udm):
                raise RuntimeError("UDM/volume cell count mismatch")
            membrane = (udm[:, 11] > 0) | (udm[:, 6] != 0) | (udm[:, 7] != 0) | (udm[:, 1] != 0)
            rows = np.flatnonzero(membrane)
            udm, volume = udm[membrane], volume[membrane]
            lhs, rhs, rel, valid = sink_identity(udm, volume, constants["RHO_REF"])
            labels = classify(udm[:, 7])
            block = {"x": np.zeros(len(rows)), "cell_zone": np.full(len(rows), zone),
                     "svar_row_index": rows, "volume": volume, "classification": labels,
                     "sink_water_kg_s": lhs, "sink_from_jw_kg_s": rhs,
                     "sink_rel_error": rel, "sink_valid": valid}
            for i in range(13):
                block[f"udm_{i}"] = udm[:, i]
            centroid_names = [name for name in names if "CENTROID" in name.upper() and info[name].dimension == 3]
            if len(centroid_names) == 1:
                centroid = get(centroid_names[0]).reshape(-1, 3)[membrane]
                for i, axis in enumerate(("x", "y", "z")):
                    block[axis] = centroid[:, i]
            block["centroid_available"] = np.full(len(rows), len(centroid_names) == 1)
            records.append(block)
            for label in CLASSES:
                mask = labels == label
                groups[label].append({"zone": zone, "cells": int(mask.sum()),
                    "valid": int((mask & valid).sum()), "invalid": int((mask & ~valid).sum()),
                    "stored_water_removal_kg_s_finite": float(lhs[mask & np.isfinite(lhs)].sum()),
                    "predicted_water_removal_kg_s_finite": float(rhs[mask & np.isfinite(rhs)].sum()),
                    "relative_error": stats(rel[mask & valid]),
                    "identity_failures_rtol_1e_8": int((mask & valid & (rel > 1e-8)).sum())})
        except Exception as exc:
            metadata["read_errors"].append(f"Raw cell SVARs {zone}: {type(exc).__name__}: {exc}")
    if records:
        array_csv(out / "cells.csv", combine(records))
    return dict(groups)


def evaluation_bounds(leaf, manifest):
    # No geometry-name fallback: use the actual mesh manifest and saved plane positions.
    from ro.domain_layout import DomainLayout, EvaluationWindow
    mesh_path = leaf.parents[4] / "meshes" / leaf.parents[2].name / leaf.parents[1].name / leaf.parent.name / "manifest.json"
    mesh = json.loads(mesh_path.read_text(encoding="utf-8"))
    layout = DomainLayout(n_buffer_in=int(mesh["n_buffer_in"]), n_active=int(mesh["n_active_cells"]),
        n_buffer_out=int(mesh["n_buffer_out"]), cell_length_x_m=float(mesh["cell_length_x_m"]),
        buffer_length_in_m=float(mesh["buffer_length_in_m"]), buffer_length_out_m=float(mesh["buffer_length_out_m"]))
    window = EvaluationWindow(int(mesh["n_lead_excluded"]), int(mesh["n_trail_excluded"]))
    numbers = window.evaluation_cell_numbers(layout)
    boundaries = layout.boundary_positions(0.0)
    origin_note = "mesh layout, origin x=0 (campaign convention)"
    summary = leaf / "post" / "reports" / "summary_metrics_wide.csv"
    if summary.is_file():
        with summary.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        if len(rows) == 1:
            keys = [f"pp_unit_cell_boundary_{i}_x_m" for i in range(layout.n_total + 1)]
            if all(rows[0].get(key, "").strip() for key in keys):
                boundaries = [float(rows[0][key]) for key in keys]
                origin_note = "saved summary unit-cell boundary coordinates"
    if not np.isfinite(boundaries).all() or not np.all(np.diff(boundaries) > 0):
        raise ValueError("Invalid unit-cell boundary coordinates")
    return {"mesh_manifest": str(mesh_path), "mesh_manifest_sha256": digest(mesh_path),
            "source": origin_note, "evaluation_x_min": boundaries[numbers[0] - 1],
            "evaluation_x_max": boundaries[numbers[-1]], "n_lead_excluded": mesh["n_lead_excluded"],
            "n_trail_excluded": mesh["n_trail_excluded"],
            "clip_x_min": boundaries[0] - 1e-6, "clip_x_max": boundaries[-1] + 1e-6}


def read_rp(solver, name):
    # Public Scheme eval returns typed values rather than printed text.
    return solver.scheme.eval(f"(rpgetvar '{name})")


def read_iteration(solver, metadata):
    try:
        value = read_rp(solver, "iteration")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"Not a finite numeric iteration counter: {value!r}")
        return value
    except Exception as exc:
        metadata["read_errors"].append(f"Optional iteration counter: {exc}")
        return None


def check_queue_idle():
    import psutil

    for process in psutil.process_iter(["name", "cmdline"]):
        if "python" not in (process.info["name"] or "").casefold():
            continue
        command = " ".join(process.info["cmdline"] or []).replace("\\", "/")
        if re.search(r"(?:job_queue\.py\s+run|/solver_code_\d+\.py|/meshing_code_\d+\.py|/pyfluent_report_extract\.py)", command):
            raise RuntimeError(f"Active queue/worker pid={process.pid}; wait for it to exit before this read session")


def record_session(session, baseline, metadata, out):
    import psutil
    from ro.session_retry import session_process_ids, format_fluent_launch_line

    print(format_fluent_launch_line(session), flush=True)
    for role, pid in session_process_ids(session).items():
        if not pid or pid in baseline:
            continue
        try:
            process = psutil.Process(pid)
            metadata["recorded_pids"][str(pid)] = {"role": role, "created": process.create_time(), "name": process.name()}
        except psutil.NoSuchProcess:
            pass
    # Capture descendants NOW, while parent links still exist. Never look for
    # unrelated processes by image name on failure or during shutdown.
    for pid in list(metadata["recorded_pids"]):
        try:
            for child in psutil.Process(int(pid)).children(recursive=True):
                if child.pid not in baseline:
                    metadata["recorded_pids"][str(child.pid)] = {"role": "recorded descendant", "created": child.create_time(), "name": child.name()}
        except psutil.NoSuchProcess:
            pass
    json_write(out / "session.json", metadata["recorded_pids"])
    if not metadata["recorded_pids"]:
        raise RuntimeError("No live session PID captured; refusing further work")


def bounded_exit(session, metadata):
    """Bound exit to 45 s. Kill only recorded, creation-time-verified trees."""
    import psutil

    outcome = []
    def exit_session():
        try:
            session.exit()
            outcome.append("solver.exit returned")
        except Exception as exc:
            outcome.append(f"solver.exit failed: {exc}")
    thread = threading.Thread(target=exit_session, daemon=True)
    thread.start()
    thread.join(45)
    metadata["shutdown"] = outcome or ["solver.exit timed out after 45 s"]
    # Even a returned exit may leave this session's children alive. Give them
    # a short grace, then verify identities again before any taskkill.
    deadline = time.monotonic() + 15
    def live_recorded():
        live = []
        for pid, recorded in metadata["recorded_pids"].items():
            try:
                process = psutil.Process(int(pid))
                if process.create_time() == recorded["created"]:
                    live.append(process)
            except psutil.NoSuchProcess:
                pass
        return live
    while live_recorded() and time.monotonic() < deadline:
        time.sleep(0.5)
    for process in live_recorded():
        try:
            if not process.is_running() or process.create_time() != metadata["recorded_pids"][str(process.pid)]["created"]:
                continue
            result = subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
            metadata["shutdown"].append(f"taskkill recorded PID {process.pid}: exit={result.returncode} {result.stdout} {result.stderr}")
        except psutil.NoSuchProcess:
            pass
    deadline = time.monotonic() + 5
    while live_recorded() and time.monotonic() < deadline:
        time.sleep(0.25)
    metadata["shutdown_survivors"] = [p.pid for p in live_recorded()]


def class_summary(data, bounds):
    window = (data["x"] >= bounds["evaluation_x_min"]) & (data["x"] <= bounds["evaluation_x_max"])
    area_total = float(data["area"][window].sum())
    summaries = {}
    for label in CLASSES:
        mask = window & (data["classification"] == label)
        area = float(data["area"][mask].sum())
        record = {"count": int(mask.sum()), "area_m2": area,
                  "area_fraction": area / area_total if area_total else None}
        for key in ("bv_false_nacl", "bv_false_udm_6", "bv_false_udm_12", "bv_false_udm_11", *[k for k in data if k.startswith("py_")]):
            if key in data:
                record[key] = stats(data[key][mask])
        for key in data:
            if "partition" in key or "node_id" in key:
                record[key] = dict(Counter(str(value) for value in data[key][mask]))
        summaries[label] = record
    return summaries


def numerical_evidence(blocks):
    result = {}
    for source in ("zone", "clip"):
        for label in CLASSES:
            selected = [block for block in blocks if len(block["x"]) and block["source"][0] == source and "py_cwall" in block]
            parts = []
            for block in selected:
                mask = block["in_evaluation_window"] & (block["classification"] == label)
                parts.append({key: block[key][mask] for key in ("py_cwall", "py_jw_second", "py_hydraulic_jwmax", "bv_false_udm_7", "bv_false_udm_6")})
            if not parts:
                continue
            arrays = {key: np.concatenate([part[key] for part in parts]) for key in parts[0]}
            cw, jw = arrays["py_cwall"], arrays["py_jw_second"]
            finite_positive = np.isfinite(cw) & (cw > 0)
            result[f"{source}/{label}"] = {"count": len(cw), "recomputed_cwall": stats(cw),
                "recomputed_positive": int(finite_positive.sum()),
                "recomputed_jw": stats(jw),
                "stored_jw_matches_A_dp": int(np.isclose(arrays["bv_false_udm_6"], arrays["py_hydraulic_jwmax"], rtol=1e-8, atol=1e-15).sum()),
                "reproduces_both_stored_cm_and_jw": int((np.isclose(cw, arrays["bv_false_udm_7"], rtol=1e-8, atol=1e-12) &
                    np.isclose(jw, arrays["bv_false_udm_6"], rtol=1e-8, atol=1e-15)).sum())}
    return result


def macro_headers(scratch):
    """Read installed macros if available, without changing include files."""
    found = {}
    roots = [Path(value) for key, value in os.environ.items() if key.startswith("AWP_ROOT") and value]
    candidates = list(scratch.rglob("*.h"))
    for root in roots:
        candidates.extend(root.glob("fluent/fluent*/src/*/*.h"))
    for path in candidates:
        text = path.read_text(encoding="utf-8", errors="replace")
        for name in ("MIN", "MAX"):
            match = re.search(rf"^\s*#\s*define\s+{name}\([^\n]+(?:\\\n[^\n]*)*", text, flags=re.M)
            if match:
                found.setdefault(name, []).append({"path": str(path), "definition": match[0].strip()})
    return found


def report(out, metadata, blocks):
    lines = ["# RO UDF cm=0 diagnosis", "", f"Status: {metadata.get('status', 'in progress')}", "", FLOW]
    lines += ["## Evaluation-window classes", "",
              "Ranges include finite samples only; separate NaN/inf counts are in metadata. "
              "Class 'normal' means finite cm outside the other two bins; it is not a physical-quality gate.", "",
              "| Read | Class | Faces | Area fraction | nacl range | Jw range (m/s) | y1 range (m) |",
              "|---|---|---:|---:|---|---|---|"]
    for source in ("ALL_ZONES", "ALL_CLIPS"):
        for label, values in metadata.get("class_summaries", {}).get(source, {}).items():
            ranges = []
            for key in ("bv_false_nacl", "bv_false_udm_6", "bv_false_udm_12"):
                record = values.get(key, {})
                ranges.append(f"{record.get('min')} .. {record.get('max')}")
            lines.append(f"| {source} | {label} | {values['count']} | {values['area_fraction']} | " + " | ".join(ranges) + " |")
    lines += ["", "## Run evidence", "", "```json", json.dumps(metadata, indent=2, default=str), "```", "",
             "## Hypothesis verdicts", ""]
    comparisons = metadata.get("clip_comparisons", {})
    matched = sum(item["clip_cm0_matched"] for item in comparisons.values())
    differing = sum(item["clip_cm0_zone_positive"] for item in comparisons.values())
    numerical = metadata.get("numerical_evidence", {}).get("zone/cm0", {})
    cell_records = metadata.get("cell_sink", {}).get("cm0", [])
    cell_count = sum(item["cells"] for item in cell_records)
    cell_failures = sum(item["identity_failures_rtol_1e_8"] for item in cell_records)
    cm0_sink = sum(item["stored_water_removal_kg_s_finite"] for item in cell_records)
    total_sink = sum(item["stored_water_removal_kg_s_finite"] for records in metadata.get("cell_sink", {}).values() for item in records)
    lines += [f"H1 (saved-input test): {numerical.get('count', 0)} direct-zone cm0 evaluation-window samples; "
              f"{numerical.get('recomputed_positive', 0)} reconstruct positive cm; "
              f"{numerical.get('reproduces_both_stored_cm_and_jw', 0)} reproduce both stored cm and Jw. "
              f"{numerical.get('stored_jw_matches_A_dp', 0)} stored fluxes equal the local A*dp within rtol=1e-8. "
              + ("REJECT the finite saved-input arithmetic as the generator of these zeros; historical non-finite inputs remain UNRESOLVED."
                 if numerical.get("count", 0) and numerical.get("recomputed_positive") == numerical["count"] else
                 "ACCEPT saved-input numerical reproduction for the matching samples; inspect the numeric stages and macro confirmation."
                 if numerical.get("reproduces_both_stored_cm_and_jw", 0) else
                 "UNRESOLVED; inspect the numeric-stage counts, input finiteness and macro evidence."), "",
              f"H2 (independent stored-source test): {cell_count} raw cell-SVAR cm0 cells across the whole active membrane; "
              f"{cell_failures} finite, positive-volume/area cells fail the sink identity at relative tolerance 1e-8. "
              "See per-class valid/invalid counts; missing reads do not count as passes.", "",
              f"Stored finite water removal in cm0 cells: {cm0_sink} kg/s; total across measured membrane cells: "
              f"{total_sink} kg/s; cm0 fraction: {cm0_sink / total_sink if total_sink else 'UNAVAILABLE'}. "
              "These totals cover the whole active membrane and exclude non-finite mass values; "
              "they are not a prediction of the corrected solution.", ""]
    lines += [f"H3: {differing} uniquely matched clip cm0 faces have positive direct-zone cm; "
              f"{matched} clip cm0 faces have unique direct-zone matches. "
              + ("ACCEPT a clip discrepancy for the differing faces; its origin still needs inspection." if differing else
                 "REJECT clip-only zeros on the matched cm0 faces." if matched else
                 "UNRESOLVED: no uniquely matched cm0 sample."), "",
              "H1: use the per-class py_* counts below/above. A reconstructed zero with the observed "
              "maximum flux supports a reproducible numerical path. Finite positive reconstructions "
              "reject that path for the saved inputs only. ADJUST preceded the final equation updates; "
              "saved inputs cannot exclude transient NaN/inf during the solve. Under the default "
              "a>b?a:b MAX and a<b?a:b MIN model, NaN species maps to Yi=1 and predicts cm "
              "near/above 17080, not zero. Captured recognized header definitions override this "
              "default in Python; unrecognized/missing definitions are explicitly UNCONFIRMED. "
              "Installed headers still cannot prove the flags/headers used to build an old DLL.", "",
              "H2: REJECT ordinary positive-area averaging and skipped faces as an explanation for "
              "cm0 with positive Jw. Raw cell SVAR class counts and sink errors quantify whether the "
              "stored sink agrees with the flux. A passing identity confirms stored source consistency, "
              "not correctness of cm or the history of the solved continuity equation. Partition/halo "
              "effects remain UNRESOLVED unless independent node/cell evidence supports them.", "",
              "## API interpretation and limits", "",
              "get_surface_data returns surface polygon vertices/connectivity/centroids. Areas and "
              "area vectors use Newell's polygon formula, as in the exporter. get_scalar_field_data "
              "uses node_value=False for both reads: boundary_value=False requests adjacent-cell "
              "values; True requests boundary values, which are not raw F_UDMI. On iso-clips these "
              "are surface samples and must be checked against the zones. All returned surface IDs "
              "are retained. CSV nan/inf values are preserved; absent optional fields are blank.", "",
              "Raw cell get_data on solution_variable_data is independent of surface sampling. "
              "cells.csv uses (cell_zone, svar_row_index), an index in the returned array, NOT an "
              "invented Fluent/global cell ID. Cell volume and UDM layout dimensions are validated. "
              "Per-face geometry is face-centred; y1 is a cell area-weighted diagnostic. Unless a "
              "real adjacent-cell centroid field is exposed, geometric y1 and membrane/contact "
              "face counts per cell are unavailable. They are never inferred from face centroids.", "",
              "Partition fields are requested only when advertised. No process/node assignment "
              "is inferred from array order; the 4-way read session repartitions the saved case, "
              "so any returned partition IDs describe this diagnostic session, not the original solve. "
              "partition-neighbors, if present, is recorded as a diagnostic field, not treated as a verified owner node ID.", "",
              "Python reconstruction uses saved cell species/pressure and cell-averaged udm-12. "
              "For a cell touching multiple membrane faces, this is not the original per-face y1; "
              "nonlinear averaging and the final ADJUST/update lag can explain finite differences.", ""]
    for block in blocks:
        lines += [f"## Examples: {block['source'][0]} {block['surface'][0]}", ""] if len(block["x"]) else []
        for label in CLASSES:
            indices = np.flatnonzero((block["classification"] == label) & block["in_evaluation_window"])[:10]
            if not len(indices):
                continue
            lines += [f"### {label}: up to 10 evaluation-window faces, all CSV columns", "", "```csv"]
            import io
            stream = io.StringIO()
            writer = csv.writer(stream)
            writer.writerow(block)
            for i in indices:
                writer.writerow([values[i] for values in block.values()])
            lines += [stream.getvalue().rstrip(), "```", ""]
    lines += ["## Proposed minimal guard (report only; not applied)", "",
              "This is a conditional fail-closed guard for non-finite inputs/intermediates, not an "
              "established repair for the observed cm0 band. If recomputation is positive and the "
              "raw cell data really contain zero, investigate compiled-library provenance and "
              "parallel storage before choosing a physics or storage change. Use a new dated UDF.", "", "```diff",
              "--- 260822_RO_UDF.c", "+++ NEW_DATED_RO_UDF.c",
              "@@ after reading Yi_s, before its MIN/MAX clamp @@",
              "+            if (!isfinite(Yi_s) || !isfinite(dp) || !isfinite(dAm) || !isfinite(dVm))",
              '+                Error("RO: non-finite membrane input\\n");',
              "@@ in ro_cwall_from_film, immediately before the negative clamp @@",
              "+    if (!isfinite(c_wall) || (c_1 > 0.0 && c_wall <= 0.0))",
              '+        Error("RO: invalid film reconstruction\\n");',
              "@@ after the Picard quadratic, before cp_face and any UDM writes @@",
              "+            if (!isfinite(cm) || !isfinite(Jw_phys) || !isfinite(Js_phys))",
              '+                Error("RO: non-finite membrane flux\\n");', "```", "",
              "Test proposal, not executed: validate compiler support and parallel Error semantics "
              "first; use an isolated copy of this one sinusoidal case and a new dated UDF. Exercise "
              "Yi=NaN/inf, finite high salt and geometric extremes in an offline arithmetic test. "
              "After approval for solving, run the required 20-iteration host smoke, then compare "
              "one isolated case at the original processor count and at four processes: direct-cell "
              "cm0/cmmax counts, sink identity, finite-input failures, mass balance, LMH and CP. "
              "Do not infer corrected LMH/CP from a no-iteration read.", ""]
    (out / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")


def run(args):
    if os.name != "nt":
        raise RuntimeError("Use C:/pyfluent/.venv/Scripts/python.exe on the Windows Fluent host")
    import psutil
    import ansys.fluent.core as pyfluent
    import pyfluent_report_extract as extract
    from ro.fluent_launch import fluent_mpi_argument
    from seminar.export_membrane_cm import require_free_ram

    leaf = Path(args.leaf).resolve(strict=True)
    out = guard_destination(args.out, leaf)
    guard_destination(args.work_root, leaf)
    out.mkdir(parents=True, exist_ok=True)
    for name in ("REPORT.md", "faces.csv", "session.json", "metadata.json", "fields_info.json", "transcript.txt", "cells.csv"):
        if (out / name).exists():
            raise FileExistsError(f"Refusing to replace previous evidence: {out / name}; choose a fresh --out")
    metadata = {"status": "preparing", "leaf": str(leaf), "processors": args.processors,
                "recorded_pids": {}, "scalar_reads": [], "read_errors": [], "clip_comparisons": {}}
    blocks = []
    session = None
    transcript_started = False
    original_cwd = Path.cwd()
    try:
        check_queue_idle()
        scratch, case_name, manifest, provenance = prepare(leaf, args.work_root)
        metadata.update(scratch=str(scratch), provenance=provenance, evaluation=evaluation_bounds(leaf, manifest))
        metadata["manifest_iterations_run"] = manifest.get("iterations_run")
        recorded_iterations = manifest.get("iterations_run")
        if isinstance(recorded_iterations, bool) or not isinstance(recorded_iterations, (int, float)) or not math.isfinite(recorded_iterations) or recorded_iterations < 150:
            raise ValueError("Need a manifest final iteration >= 150 to establish the saved source ramp = 1")
        constants = read_constants(scratch / Path(provenance[2]["copy"]).name)
        metadata["constants"] = constants
        metadata["macro_headers"] = macro_headers(scratch)
        modes, confirmed = macro_model(metadata["macro_headers"])
        metadata["macro_model"] = modes
        metadata["macro_header_confirmed"] = confirmed
        metadata["macro_model_note"] = "Each mode is (comparison, true argument index, false argument index); unconfirmed modes use the explicitly assumed default"
        metadata["libudf_files"] = [{"file": str(p.relative_to(scratch)), "sha256": digest(p)} for p in (scratch / "libudf").rglob("*") if p.is_file()]
        print(FLOW, flush=True)
        require_free_ram()
        baseline = set(psutil.pids())
        metadata["baseline_processes"] = [{"pid": p.pid, "name": p.info["name"]} for p in psutil.process_iter(["name"]) if re.search(r"fluent|fl\d|cortex|mpiexec", p.info["name"] or "", re.I)]
        # Local chdir also catches Python-side relative paths; Fluent gets cwd explicitly.
        os.chdir(scratch)
        pyfluent.config.check_health_timeout = 600
        session = pyfluent.launch_fluent(product_version="25.1.0", mode="meshing", dimension=3,
            precision="double", processor_count=args.processors, ui_mode="no_gui", start_timeout=600,
            additional_arguments=fluent_mpi_argument(), cwd=str(scratch).replace("\\", "/"))
        record_session(session, baseline, metadata, out)
        session = session.switch_to_solver()
        solver = session
        record_session(solver, baseline, metadata, out)
        solver.transcript.start(file_name=str(out / "transcript.txt").replace("\\", "/"))
        transcript_started = True
        solver.settings.file.read_case_data(file_name=str(scratch / case_name).replace("\\", "/"))
        record_session(solver, baseline, metadata, out)
        metadata["operating_pressure"] = float(read_rp(solver, "operating-pressure"))
        if not math.isfinite(metadata["operating_pressure"]):
            raise ValueError("Non-finite operating pressure")
        metadata["iteration_counter"] = read_iteration(solver, metadata)
        for zone in solver.settings.setup.cell_zone_conditions.fluid.get_object_names():
            try:
                metadata.setdefault("saved_source_hooks", {})[zone] = solver.settings.setup.cell_zone_conditions.fluid[zone].sources.get_state()
            except Exception as exc:
                metadata["read_errors"].append(f"Saved source-hook settings {zone}: {exc}")
        fields_info = solver.fields.field_info.get_scalar_fields_info()
        json_write(out / "fields_info.json", fields_info)
        available = set(fields_info)
        optional = [name for name in available if "partition" in name.casefold() or name in {"cell-volume", "cell-id", "cell-zone", "cell-zone-id", "cell-node-id"}]
        metadata["optional_fields"] = optional or "No advertised cell ID/volume/partition field"
        fields = ["nacl", "pressure", *(f"udm-{i}" for i in range(13)), *sorted(optional)]
        zones = extract.collect_boundary_zones(solver.settings.setup)
        zone_names = [name for group in zones.values() for name in group]
        for base in BASES:
            names = extract.find_zones_by_base_name(zone_names, base)
            if not names:
                raise RuntimeError(f"No membrane zone for {base}")
            metadata.setdefault("membrane_zones", {})[base] = names
            direct = []
            for name in names:
                print(f"Reading membrane zone {name}", flush=True)
                block = read_surface(solver, name, "zone", fields, metadata)
                direct.append(block)
                blocks.append(block)
            clip_name = f"cm0_diag_{base}_{os.getpid()}"
            bounds = metadata["evaluation"]
            extract.create_x_range_iso_clip(solver, clip_name, names, bounds["clip_x_min"], bounds["clip_x_max"])
            try:
                print(f"Reading exporter-equivalent clip {clip_name}", flush=True)
                clip = read_surface(solver, clip_name, "clip", fields, metadata)
                metadata["clip_comparisons"][base] = compare_clip(combine(direct), clip)
                blocks.append(clip)
            finally:
                extract.delete_iso_clip(solver, clip_name)
        metadata["cell_sink"] = cell_sink_read(solver, out, constants, metadata)
        # Snapshot all arrays before the on-demand hook. The hook is read-only;
        # do not execute ADJUST or initialize merely to refresh diagnostics.
        print(f"Executing read-only probe: {PROBE}", flush=True)
        try:
            solver.execute_tui(PROBE)
            metadata["probe"] = "command returned; verify marker in transcript.txt"
        except Exception as exc:
            metadata["probe"] = f"UNAVAILABLE: {type(exc).__name__}: {exc}"
        metadata["iteration_counter_after_probe"] = read_iteration(solver, metadata)
        if metadata["iteration_counter_after_probe"] is not None and metadata["iteration_counter"] is not None and metadata["iteration_counter_after_probe"] != metadata["iteration_counter"]:
            raise RuntimeError("Iteration counter changed unexpectedly")
        metadata["status"] = "completed read; inspect unavailable fields and verdict limits"
    except BaseException as exc:
        metadata["status"] = f"FAILED: {type(exc).__name__}: {exc}"
        metadata["traceback"] = traceback.format_exc()
        raise
    finally:
        if session is not None:
            # Capture any remaining known descendants before graceful shutdown.
            try:
                record_session(session, baseline, metadata, out)
            except Exception as exc:
                metadata["read_errors"].append(f"Final PID capture: {exc}")
            if transcript_started:
                try:
                    session.transcript.stop()
                except Exception as exc:
                    metadata["read_errors"].append(f"transcript.stop: {exc}")
            try:
                bounded_exit(session, metadata)
            except Exception as exc:
                metadata["shutdown_error"] = str(exc)
        os.chdir(original_cwd)
        bounds = metadata.get("evaluation")
        if bounds:
            for block in blocks:
                block["in_evaluation_window"] = (block["x"] >= bounds["evaluation_x_min"]) & (block["x"] <= bounds["evaluation_x_max"])
                if "operating_pressure" in metadata:
                    block.update(recompute(block["bv_false_nacl"], block["bv_false_pressure"],
                        block["bv_false_udm_12"], metadata["operating_pressure"], metadata["constants"], metadata["macro_model"]))
                metadata.setdefault("class_summaries", {})[str(block["surface"][0]) if len(block["x"]) else "empty"] = class_summary(block, bounds)
        metadata["numerical_evidence"] = numerical_evidence(blocks)
        if bounds:
            for source, key in (("zone", "ALL_ZONES"), ("clip", "ALL_CLIPS")):
                selected = [block for block in blocks if len(block["x"]) and block["source"][0] == source]
                if selected:
                    metadata.setdefault("class_summaries", {})[key] = class_summary(combine(selected), bounds)
        if blocks:
            array_csv(out / "faces.csv", combine(blocks))
        transcript = out / "transcript.txt"
        if transcript.is_file():
            text = transcript.read_text(encoding="utf-8", errors="replace")
            marker = "=== RO_UDF probe_cp_reconstruction ==="
            metadata["probe_marker_found"] = marker in text
            metadata["probe_excerpt"] = text[text.rfind(marker):][:1600] if marker in text else "UNAVAILABLE"
        json_write(out / "metadata.json", metadata)
        report(out, metadata, blocks)
        print(f"Evidence written to {out}", flush=True)
    return 0 if not metadata.get("shutdown_survivors") and not metadata.get("shutdown_error") else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--leaf", default=DEFAULT_LEAF)
    parser.add_argument("--work-root", default=DEFAULT_ROOT)
    parser.add_argument("--processors", type=int, default=4)
    parser.add_argument("--out", default=DEFAULT_ROOT)
    args = parser.parse_args(argv)
    if args.processors < 1:
        parser.error("--processors must be positive")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
