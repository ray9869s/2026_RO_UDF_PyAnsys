"""The validation-only membrane export from the report worker's sampled window."""

from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np

from ro.cp_concentration_stats import B_PERM_M_PER_S, C_INLET_REF_MOL_PER_M3


def export_window(destination, faces, *, boundaries, cells, midplane, cup, bulk_metadata):
    started = time.perf_counter()
    destination = Path(destination)
    keys = ("x", "y", "z", "area", "cm", "jw", "y1", "yi", "js", "wall_shear_pa")
    data = {key: np.array([f.get(key, np.nan) for f in faces], dtype=np.float64) for key in keys}
    cp = np.divide(B_PERM_M_PER_S * data["cm"], data["jw"] + B_PERM_M_PER_S,
                   out=np.full(len(faces), np.nan), where=data["jw"] != -B_PERM_M_PER_S)
    boundary = np.asarray(boundaries, dtype=np.float64)
    cell = np.clip(np.searchsorted(boundary, data["x"], side="right"), 1, len(boundary)-1)
    point_ok = np.isfinite(data["area"]) & (data["area"] > 0) & np.isfinite(cp)
    live_a = point_ok & (cp < min(C_INLET_REF_MOL_PER_M3, cup))
    live_b = point_ok & (cp < min(C_INLET_REF_MOL_PER_M3, midplane))
    np.savez_compressed(
        destination / "validation_membrane.npz", **data, cp=cp,
        sampled_face_index=np.arange(len(faces)), unit_cell_index=cell, in_window=np.ones(len(faces), dtype=bool),
        side=np.where(data["z"] >= 0, "top", "bottom"), live_a=live_a, live_b=live_b,
        dead_a=point_ok & ~live_a, dead_b=point_ok & ~live_b,
        positive_flux=point_ok & (data["jw"] > 0), zero_cm=data["cm"] == 0,
    )
    per_cell = {}
    for c in cells:
        mask = (cell == c) & point_ok
        shear = mask & np.isfinite(data["wall_shear_pa"])
        per_cell[int(c)] = {
            "sampled_area_m2": float(data["area"][mask].sum()),
            "wall_shear_pa_area_mean": float(np.average(data["wall_shear_pa"][shear],
                                                       weights=data["area"][shear])) if shear.any() else None,
        }
    metadata = {
        **bulk_metadata, "boundaries_m": list(map(float, boundaries)),
        "evaluation_cells": list(map(int, cells)), "b_perm_m_s": B_PERM_M_PER_S,
        "c_inlet_mol_m3": C_INLET_REF_MOL_PER_M3, "window_cup_mol_m3": cup,
        "window_midplane_mol_m3": midplane, "per_cell_face_aggregates": per_cell,
        "optional_available_faces": {k: int(np.isfinite(data[k]).sum()) for k in ("js","wall_shear_pa")},
        "export_build_and_npz_write_s": time.perf_counter() - started,
        "face_id_scope": "row in evaluation-window clip, not original Fluent face ID",
    }
    (destination / "validation_membrane.json").write_text(json.dumps(metadata, indent=2, allow_nan=False), encoding="utf-8")
