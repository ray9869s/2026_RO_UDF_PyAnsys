"""Read-only Q5 inputs, shared mesh binding and independent factorial analysis."""

from __future__ import annotations

import re
from pathlib import Path

from ro import pillar_cad
from ro.geometry_registry import mfbo_pillar_n_active, pillar_registry_entry
from ro.q5_transcript import workflow_paths
from ro.solver_common import require_u_mean_profile_identity, sha256_file
from ro.validation_analysis import factorial
from ro.validation_campaign import (
    Blocked, CAMPAIGN, Q5_RECOVERY_CAMPAIGN, contained, historical_path, number,
    plan, read_object,
)

PRODUCTION_HEAD = "c89319f1f6d94b3338a2c3d4250ed98b050694bd"
IDS = ("25", "26B")


def recovery_plan(fidelity):
    return [j for j in plan(fidelity) if j["group"] == "Q5" and j["id"] in IDS]


def model_paths(root, job):
    model = root / "m"
    geometry = contained(root, model / "geometries/pillar" / job["geo"])
    directory = contained(root, model / "meshes/pillar" / job["geo"] / job["mesh"])
    return geometry, directory


def cad_directory(source, job):
    return historical_path(source, source / CAMPAIGN / "models/q5" / job["mesh_group"]
                           / "geometries/pillar" / job["geo"])


def cad_hashes(directory, job, *, require_timing=True):
    """Check the generator's exact inputs, derived layout, labels and original timing.

    Q1 jobs carry no fidelity level; their active-cell count is the one the
    geometry id encodes. Q1 reuse may lack a timing record (``require_timing``).
    """
    geo = job["geo"]
    dp, dh, df = map(float, job["dimensions"])
    n = (job.get("level") or {}).get("n_active") or mfbo_pillar_n_active(geo)
    pmdb, meta, timing = [contained(directory, directory / (geo + suffix))
                          for suffix in (".pmdb", "_meta.json", "_generate_wall_time.json")]
    files = (pmdb, meta, timing) if require_timing or timing.exists() else (pmdb, meta)
    for path in files:
        if not path.is_file() or not path.stat().st_size or path.resolve() != path:
            raise Blocked(f"Missing CAD or measured generation record: {path}")
    info = read_object(meta)
    hashes = {p.name: sha256_file(p) for p in files}
    mm = pillar_cad.MM_TO_M
    layout = pillar_cad._layout_from_config(df * mm, n_active=n)
    nodes = pillar_cad._nodes(layout)
    derived = dict(a_m=layout["a_m"], channel_height_m=layout["h_m"], filament_d_m=df * mm,
                   pillar_diameter_m=dp * mm, bore_diameter_m=dh * mm,
                   pillar_end_margin_m=pillar_cad.PILLAR_END_MARGIN_M,
                   periodic_shift_y_mm=layout["periodic_shift_y_mm"], n_active_cells=n,
                   n_buffer_in=layout["n_buffer_in"], n_buffer_out=layout["n_buffer_out"],
                   x_active_m=[layout["x_active_0"], layout["x_active_1"]], x_outlet_m=layout["x_outlet"],
                   y_m=[layout["y_min"], layout["y_max"]], z_m=[layout["z_min"], layout["z_max"]],
                   filament_line_count=len(pillar_cad._filament_lines(nodes, layout)))
    seconds = number(read_object(timing).get("generate_wall_time_s")) if timing in files else 1.0
    expected = dict(
        geo_id=geo, pmdb_sha256=hashes[pmdb.name],
        inputs=pillar_cad._meta_inputs(d_p_mm=dp, d_h_mm=dh, d_f_mm=df, geo_id=geo, n_active=n),
        derived=derived, node_count=len(nodes),
        registry=pillar_registry_entry(geo, dp*mm, dh*mm, df*mm, n))
    problems = [f"{key}: meta {info.get(key)!r} != expected {value!r}"
                for key, value in expected.items() if info.get(key) != value]
    problems += face_count_problems(info.get("face_counts"), dh*mm)
    if timing in files and (seconds is None or seconds <= 0):
        problems.append(f"generate_wall_time_s: {seconds!r} is not a positive measured time")
    if problems:
        raise Blocked(f"Q5 CAD inputs, metadata, hash or timing differ: {directory}: " + "; ".join(problems))
    return hashes


def face_count_problems(counts, d_h_m):
    """The generator's face-count contract (``pillar_cad._classify_and_name``).

    Every base label has faces. ``wall_spacer_hole`` is always recorded: with
    faces when the pillar has a bore, and as an explicit 0 for a solid pillar.
    """
    if not isinstance(counts, dict):
        return [f"face_counts: {counts!r} is not an object"]
    expected = set(pillar_cad._BASE_LABELS) | {pillar_cad._HOLE_LABEL}
    problems = []
    if set(counts) != expected:
        problems.append(f"face_counts labels: missing {sorted(expected - set(counts))}, "
                        f"unexpected {sorted(set(counts) - expected)}")
    for label in sorted(expected & set(counts)):
        value = counts[label]
        if type(value) is not int:
            problems.append(f"face_counts[{label}]: {value!r} is not an integer")
        elif label == pillar_cad._HOLE_LABEL and d_h_m == 0.0:
            if value != 0:
                problems.append(f"face_counts[{label}]: {value} faces on a solid pillar (d_h=0)")
        elif value <= 0:
            problems.append(f"face_counts[{label}]: {value} is not positive")
    return problems


def check_mesh(directory, job, cad_sha):
    """A surface checkpoint cannot substitute for a gated volume mesh."""
    geo, mesh, level = job["geo"], job["mesh"], job["level"]
    manifest = read_object(contained(directory, directory / "manifest.json"))
    record = read_object(contained(directory, directory / "mesh_run_record.json"))
    evidence = record.get("q5_transcript", {})
    final = contained(directory, directory / f"{geo}_{mesh}.msh.h5")
    snapshot = contained(directory, directory / "q5_quality.txt")
    expected = dict(geo_id=geo, family="pillar", mesh_id=mesh, n_active_cells=level["n_active"],
                    n_lead_excluded=level["n_lead_excluded"], n_trail_excluded=0,
                    max_size_mm=level["m_max"], min_size_mm=level["m_min"], cpg=level["m_cpg"],
                    bl=level["bl_layers"], spacer_bl=level["spacer_bl_layers"], peel=level["peel_layers"])
    if (any(manifest.get(k) != v for k, v in expected.items())
            or not final.is_file() or not final.stat().st_size
            or manifest.get("mesh_sha256") != sha256_file(final)
            or (number(manifest.get("cell_count")) or 0) <= 0
            or record.get("status") != "SUCCESS" or record.get("quality_gate_passed") is not True
            or evidence.get("geometry_sha256") != cad_sha
            or evidence.get("geo_id") != geo or evidence.get("mesh_id") != mesh
            or set(evidence.get("stages", {})) != {"surface", "volume"}
            or not snapshot.is_file() or sha256_file(snapshot) != evidence.get("snapshot_sha256")):
        raise Blocked(f"Missing or incompatible gated Q5 volume mesh: {directory}")
    return {name: sha256_file(directory / name)
            for name in ("manifest.json", "mesh_run_record.json", "q5_quality.txt")} | {
                final.name: manifest["mesh_sha256"]}


def resume_mesh(directory, leaf, shared, job):
    """The solver fills inlet_profile_G once in the attempt-local manifest."""
    local = read_object(contained(directory, directory / "manifest.json"))
    manifest = read_object(contained(leaf, leaf / "manifest.json"))
    profile = number(local.get("inlet_profile_G"))
    expected = dict(shared)
    if expected.get("inlet_profile_G") is None and profile is not None:
        if (profile <= 0 or manifest.get("inlet_bc_type") != "parabolic"
                or number(manifest.get("u_mean_ms")) is None):
            raise Blocked("Unverified Q5 inlet profile update.")
        require_u_mean_profile_identity(manifest["u_mean_ms"], profile, float(job["velocity"]))
        expected["inlet_profile_G"] = profile
    mesh_file = contained(directory, directory / f"{job['geo']}_{job['mesh']}.msh.h5")
    if (local != expected or manifest.get("mesh_sha256") != shared["mesh_sha256"]
            or sha256_file(mesh_file) != shared["mesh_sha256"]):
        raise Blocked("Existing attempt differs from the shared Q5 mesh.")


def inspect_sources(root, source, jobs, fidelity, fingerprint):
    production = historical_path(source, source / CAMPAIGN)
    queue = read_object(contained(production, production / "validation.queue.json"))
    state = read_object(contained(production, production / "validation.state.json"))
    key = queue.pop("fingerprint", None)
    expected = [j for j in plan(fidelity) if j["group"] == "Q5"]
    if (not key or fingerprint(queue) != key or state.get("fingerprint") != key
            or queue.get("campaign_id") != CAMPAIGN or queue.get("git_head") != PRODUCTION_HEAD
            or Path(queue.get("source_root", "")) != source
            or {j["id"] for j in queue["jobs"]} != set(state["jobs"])
            or [j for j in queue["jobs"] if j["group"] == "Q5"] != expected
            or any(s["status"] in {"running", "pending", "interrupted"} for s in state["jobs"].values())):
        raise Blocked("Original production queue is unfinished or Q5 provenance differs.")
    receipts = {}
    for j in expected:
        jid = j["id"]
        entry = state["jobs"].get(jid, {})
        if jid in IDS:
            if entry.get("status") not in ("failed", "blocked") or entry.get("result"):
                raise Blocked(f"Unexpected original Q5 status for {jid}")
        else:
            result = receipt_path(production, state, jid)
            receipts[jid] = sha256_file(result)
    geometry, directory = model_paths(root, jobs[0])
    workflow_paths(directory)
    cad = cad_directory(source, jobs[0])
    return dict(production_fingerprint=key, original_receipts=receipts, cad_source=str(cad),
                cad_hashes=cad_hashes(cad, jobs[0]), recovery_cad=str(geometry), mesh_directory=str(directory))


def receipt_path(root, state, jid):
    entry = state.get("jobs", {}).get(jid, {})
    if entry.get("status") != "completed" or not re.fullmatch(r"a\d+", entry.get("attempt") or ""):
        raise Blocked(f"Q5 job {jid} has no completed attempt under {root}")
    path = contained(root, root / "jobs" / jid / entry["attempt"] / "result.json")
    if not path.is_file() or root / entry.get("result", "") != path:
        raise Blocked(f"Unexpected Q5 receipt path: {path}")
    return path


def combine(root, source, queue, state, fidelity, verify, *, extracted=None):
    """Use exactly six original and two recovery receipts. Write nothing here.

    ``extracted`` maps a recovered job to ``(base, state)`` of the extraction-only
    campaign that extracted the saved native final again; its receipt keeps the
    pair hashes of the Q5 recovery leaf, whose copy it removed after verification.
    """
    if queue.get("campaign_id") != Q5_RECOVERY_CAMPAIGN or state.get("fingerprint") != queue["fingerprint"]:
        raise Blocked("Q5 recovery state mismatch.")
    origin = queue["q5_sources"]
    production = historical_path(source, source / CAMPAIGN)
    original = read_object(contained(production, production / "validation.state.json"))
    if original.get("fingerprint") != origin["production_fingerprint"]:
        raise Blocked("Q5 production state mismatch.")
    rows, groups = [], {}
    for job in plan(fidelity):
        if job["group"] != "Q5":
            continue
        jid = job["id"]
        base, records = (root, state) if jid in IDS else (production, original)
        if extracted and jid in extracted:
            base, records = extracted[jid]
        path = receipt_path(base, records, jid)
        digest = sha256_file(path)
        if jid not in IDS and digest != origin["original_receipts"][jid]:
            raise Blocked(f"Original Q5 receipt changed: {path}")
        r = read_object(path)
        leaf = path.parent / "d/runs/pillar" / job["geo"] / job["mesh"] / job["run"]
        mesh = r.get("mesh_sha256")
        manifest = read_object(contained(base, leaf / "manifest.json"))
        if (Path(r.get("leaf", "")) != leaf or r.get("factors") != job["factors"]
                or manifest.get("mesh_sha256") != mesh
                or (r.get("copied_final_cleanup") and not (extracted and jid in extracted
                    and r.get("extraction_recovery", {}).get("final_sha256") == r.get("pair_sha256")))
                or r.get("stopping_bundle") != job["level"] or not r.get("pair_sha256")
                or not r.get("artifacts") or not re.fullmatch(r"[a-f0-9]{64}", mesh or "")
                or groups.setdefault(job["mesh_group"], mesh) != mesh):
            raise Blocked(f"Q5 identity or paired mesh mismatch: {path}")
        verify(base, r)
        response = r["response"]
        native = r["native_acceptance"]
        valid = response.get("valid") is True and native["raw"]["convergence_quality"] == "PASS"
        cp = number(r.get("native_cp_c_modulus"))
        row = dict(job_id=jid, factors=job["factors"], source=str(path), receipt_sha256=digest,
                   mesh_sha256=mesh, response_valid=valid, native_acceptance=native,
                   diagnostic_gate=r["diagnostic_gate"], response=response,
                   cp_c_excess=None if cp is None else cp - 1,
                   installed_lmh=number(response.get("installed_lmh")),
                   pressure_gradient_pa_per_m=number(response.get("pressure_gradient_pa_per_m")))
        for k in ("mesh_s", "solver_s", "extraction_s", "cad_s", "cad_staging_s", "standardized_total_s",
                  "wall_time_s", "diagnostic_extraction_s"):
            value = number(r.get(k))
            row[k] = value if value is not None and value > 0 else None
        primary = [row[k] for k in ("mesh_s", "solver_s", "extraction_s")]
        row["mesh_solve_extract_s"] = None if None in primary else sum(primary)
        if row["cad_s"] is None or row["mesh_solve_extract_s"] is None:
            row["standardized_total_s"] = None
        rows.append(row)
    analysis = factorial(rows, extra_fields=("mesh_solve_extract_s",))
    analysis["missing_or_invalid_jobs"] = {
        key: [r["job_id"] for r in rows if not r["response_valid"] or r[key] is None]
        for key in ("cp_c_excess", "installed_lmh", "pressure_gradient_pa_per_m",
                    "solver_s", "extraction_s", "standardized_total_s", "mesh_solve_extract_s")
    }
    return dict(rows=rows, mesh_sha256_by_ab=groups, analysis=analysis,
                factor_names=dict(A="domain configuration", B="membrane boundary-layer count",
                                  C="stopping policy"),
                production_fingerprint=origin["production_fingerprint"], recovery_fingerprint=queue["fingerprint"])
