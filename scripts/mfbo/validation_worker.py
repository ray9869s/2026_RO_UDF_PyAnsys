"""Windows execution adapters for the isolated post-thesis validation queue."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

from mfbo import _common, job_queue, mesh_mfbo_case, mesh_study_case, solve_campaign_case, solve_mfbo_case
from ro import mfbo_3d as bo
from ro import extraction_recovery, q5_recovery
from ro.q5_transcript import RECOVERY_ENV
from ro.convergence_quality import evaluate_convergence_quality, metrics_from_summary_row
from ro.geometry_registry import mfbo_pillar_n_active
from ro.infrastructure_failure import (
    AMBIGUOUS, INFRASTRUCTURE, InfrastructureFailure, classify_stage_failure, stage_transcripts,
)
from ro.init_from import resolve_init_from_leaf
from ro.leaf_disk import release_after_pass
from ro.mesh_spec import read_git_head
from ro.pillar_cad import write_generate_timing
from ro.process_ownership import AttemptProcesses, cleanup_problem
from ro.mfbo_adapter import (
    PillarDesign, mesh_id_for_settings, record_from_leaves,
)
from ro.mfbo_drivers import make_drivers
from ro.mfbo_fidelity import extraction_cli_args, parse_fidelity_level, run_id_for_level, solver_cli_args
from ro.paths import geometry_dir, mesh_dir, run_dir, using_data_root
from ro.report_binding import report_binding_status
from ro.solve_checkpoint import latest_checkpoint
from ro.solver_common import make_base_case_name, sha256_file
from ro.udf_patch import patch_case_udf
from ro.validation_analysis import bo_report, response
from ro.validation_search import (
    ControllerError, SearchIncomplete, absorbed_exception, absorbed_fault_class, fault_class, guard_drivers,
    search_integrity,
)
from ro.validation_campaign import (
    BASE, BO_REFERENCE, FINE, HF_SECONDS, INIT_SOURCE_VELOCITIES, PRESSURE, STANDARD, TRAVEL_HEAD, UDF, UDF_SHA,
    Blocked, DiskBlocked, InfrastructureBlocked, Unavailable, acceptance, atomic_json, contained,
    historical_path, initialization_source_id, number, r2_acceptance, read_object, read_wide, source_pair,
)

REPO = Path(__file__).resolve().parents[2]
GIB = 1024**3
# Operator-shell settings that must never reach a validation child process.
CHILD_ENV_DROP = ("PYFLUENT_SKIP_VALIDATION", "PYFLUENT_RUN_CONFIG", "PYFLUENT_RUN_OVERRIDES",
                  "PYFLUENT_POST_CONFIG", "PYFLUENT_POST_OVERRIDES", "RO_PROCESS_SCAN",
                  "RO_VALIDATION_MEMBRANE", "RO_DISCOVERY_CONSOLE", "RO_DISCOVERY_LOG", RECOVERY_ENV)


def child_env(env, data_root):
    """Copy of ``env`` bound to ``data_root`` without operator overrides."""
    result = dict(env if env is not None else os.environ)
    for var in CHILD_ENV_DROP:
        result.pop(var, None)
    result["RO_DATA_ROOT"] = Path(data_root).as_posix()
    return result


# Consecutive confirmed infrastructure failures before a search stops in a recoverable
# blocked state (the native backoff waits between them). Bounded, never zero.
INFRA_LIMIT_ENV = "RO_INFRA_MAX_FAILURES"
DEFAULT_INFRA_LIMIT = 3
STAGE_ARTIFACTS = {"mesh_mfbo_case.py": "mesh", "solve_mfbo_case.py": "final", "reextract_runs.py": None}


def infrastructure_limit():
    text = os.environ.get(INFRA_LIMIT_ENV, "")
    value = int(text) if text.strip() else DEFAULT_INFRA_LIMIT
    if not 1 <= value <= 10:
        raise ValueError(f"{INFRA_LIMIT_ENV} must be 1..10, got {text!r}.")
    return value


def process_watch(markers):
    """The process observer of one stage child (replaced in tests)."""
    return AttemptProcesses(markers=markers)


def evaluation_token(point, fidelity):
    return hashlib.sha256(json.dumps([*point.key(), fidelity]).encode()).hexdigest()[:16]


def disk_check(root, reserve_gib, extra_gib=0):
    free = shutil.disk_usage(root).free
    need = (reserve_gib + extra_gib) * GIB
    if free < need:
        raise DiskBlocked(f"{root.drive}: {free/GIB:.2f} GiB free, need {need/GIB:.2f} GiB "
                          f"({reserve_gib:g} reserve + {extra_gib:g} stage allowance).")
    return free


def safe_copy(root, source, destination, *, expected=None, link_local=False):
    dest = contained(root, destination)
    if source.resolve() != source or not source.is_file():
        raise Unavailable(f"Missing or linked source: {source}")
    digest = expected or sha256_file(source)
    if dest.is_file():
        if sha256_file(dest) != digest:
            raise Blocked(f"Copy destination does not match source: {dest}")
        return digest
    dest.parent.mkdir(parents=True, exist_ok=True)
    pending = dest.with_name(dest.name + ".copy_pending")
    if pending.exists():
        pending = dest.with_name(f"{dest.name}.copy_pending_{time.time_ns()}")
    contained(root, pending)
    if link_local:
        contained(root, source)
        os.link(source, pending)
    else:
        shutil.copy2(source, pending)
    if sha256_file(pending) != digest:
        raise Blocked(f"Copy SHA-256 mismatch: {pending}")
    os.replace(pending, dest)
    return digest


def paths(data, family, geo, mesh, run):
    with using_data_root(data):
        return geometry_dir(family, geo), mesh_dir(family, geo, mesh), run_dir(family, geo, mesh, run)


def template(name):
    from configs import run_config
    return getattr(run_config, name)


def version_evidence(head):
    paths_to_compare = ("configs/run_config.py", "configs/batch_config.py",
                        "src/ro/solver_common.py", f"udfs/{UDF}")
    if not isinstance(head, str) or len(head) != 40 or any(c not in "0123456789abcdef" for c in head):
        raise Blocked("Source solver revision is unavailable.")
    result = subprocess.run(["git", "diff", "--name-only", head, "--", *paths_to_compare],
                            cwd=REPO, check=True, text=True, capture_output=True)
    if result.stdout.strip():
        raise Blocked(f"Source physics/solver revision differs in: {result.stdout.strip()}")
    return list(paths_to_compare)


def initialization_udf_evidence(master, source_udf, *, source_velocity, target_velocity):
    """Compare the entire case-local file to the solver's authorized patch."""
    raw = master.read_bytes()
    if hashlib.sha256(raw).hexdigest() != UDF_SHA:
        raise Blocked(f"Initialization master UDF SHA-256 differs: {master}")
    if not source_udf.is_file() or source_udf.resolve() != source_udf:
        raise Blocked(f"Initialization source UDF is missing or linked: {source_udf}")
    salt_yi_index = 0  # NaCl in the verified 260822 model.
    observed = source_udf.read_bytes()
    expected = patch_case_udf(raw, salt_yi_index, source_velocity)
    if observed != expected:
        raise Blocked(f"Initialization source UDF bytes differ from the expected case patch: {source_udf}")
    target = patch_case_udf(raw, salt_yi_index, target_velocity)
    return {"master_sha256": UDF_SHA, "source_case_sha256": hashlib.sha256(observed).hexdigest(),
            "target_case_sha256": hashlib.sha256(target).hexdigest(), "salt_yi_index": salt_yi_index,
            "source_velocity_m_s": source_velocity, "target_velocity_m_s": target_velocity}


def source_material_states(leaf):
    """Read the solver's actual Fluent material readbacks, without opening a session."""
    record = read_object(leaf / "solver_retry_record.json")
    attempts = record.get("attempt_logs") or []
    latest = leaf / Path(attempts[-1]).name if attempts else None
    if latest is None or not latest.is_file() or latest.resolve() != latest:
        raise Blocked(f"Source material readback log unavailable: {leaf}")
    names = {f"Mixture {key} state:": key for key in ("density", "viscosity", "mass diffusivity")}
    states = {}
    with latest.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            label = names.get(line.strip())
            if label:
                try:
                    state = ast.literal_eval(next(stream, "").strip())
                except (ValueError, SyntaxError) as exc:
                    raise Blocked(f"Unusable material readback {label}: {latest}") from exc
                if not isinstance(state, dict):
                    raise Blocked(f"Missing material readback {label}: {latest}")
                states[label] = state
    if len(states) != len(names):
        raise Blocked(f"Incomplete source material readbacks: {latest}")
    return states, {"path": str(latest), "sha256": sha256_file(latest)}


def verify_bo_reference():
    """Allow journal changes while proving the named scientific policies still match."""
    import ast

    current = ast.parse((REPO / "src/ro/mfbo_3d.py").read_text(encoding="utf-8"))
    old = subprocess.check_output(["git", "show", f"{BO_REFERENCE}:src/ro/mfbo_3d.py"], cwd=REPO)
    reference = ast.parse(old)
    checked = {"_initial_plan", "draw_maximin_lhs", "_propose", "_recommend", "_fit",
               "_predict", "_tie_priority", "_candidates", "_sequential_budget_allows",
               "_absorb", "_feasible", "_recorded_failure_wall_s", "Dataset", "WallBudget"}
    def selected(tree):
        return {node.name: ast.dump(node) for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in checked}
    if set(selected(current)) != checked or selected(current) != selected(reference):
        raise Blocked("The live BO policy differs from the seed-1 reference.")
    for name in ("configs/mfbo_fidelity_table.3d_v1.json", "src/ro/mfbo_adapter.py",
                 "src/ro/mfbo_fidelity.py", "scripts/mfbo/solve_mfbo_case.py"):
        old_bytes = subprocess.check_output(["git", "show", f"{BO_REFERENCE}:{name}"], cwd=REPO)
        current_bytes = (REPO / name).read_bytes().replace(b"\r\n", b"\n")
        if old_bytes != current_bytes:
            raise Blocked(f"Native BO worker differs from the seed-1 reference: {name}")
    return sorted(checked)


def bo_config(root, job, *, config_path=None):
    data = read_object(REPO / "configs/mfbo_3d_experiment.v2.json")
    data.pop("screen_csv", None)
    data.update(seed=job["seed"], method=job["method"], experiment_id=f"validation_seed{job['seed']}",
                reference_hf_wall_s=HF_SECONDS, budget_stop="expected")
    if config_path is None:
        return data
    atomic_json(config_path, data)
    return bo.load_experiment(config_path, repo_root=REPO, data_root=root)


class Worker:
    def __init__(self, root, sources, job, attempt, reserve, *, smoke=False, retry_incomplete=False):
        self.root = root
        self.sources = sources
        self.job = job
        self.attempt = contained(root, attempt)
        self.data = self.attempt / "d"
        self.reserve = reserve
        self.smoke = smoke
        self.retry_incomplete = retry_incomplete
        self.q5_sources = None
        self.recovery_cad = None
        self.journal = self.attempt / "phases.json"
        self.phases = read_object(self.journal)

    def log(self, message):
        with self.safe(self.attempt / "attempt.log").open("a", encoding="utf-8") as stream:
            stream.write(f"{time.time():.3f} {message}\n")

    def safe(self, path):
        return contained(self.root, path)

    def phase(self, name, action, *, extra_gib=0):
        if (self.job.get("kind") in extraction_recovery.EXTRACT_ONLY_KINDS
                and name not in extraction_recovery.EXTRACT_ONLY_PHASES):
            raise Blocked(f"Extraction-only job {self.job['id']} must not run phase {name}.")
        self.disk(extra_gib)
        job_queue.require_no_live_fluent(f"{self.job['id']}:{name}")
        self.phases.setdefault(name, []).append(dict(status="running", started=time.time()))
        entry = self.phases[name][-1]
        atomic_json(self.journal, self.phases)
        self.log(f"START {name}")
        try:
            value = action()
        except Exception as exc:
            entry.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            raise
        else:
            entry["status"] = "completed"
            return value
        finally:
            entry["ended"] = time.time()
            entry["wall_s"] = entry["ended"] - entry["started"]
            atomic_json(self.journal, self.phases)
            self.log(f"END {name} {entry['status']} {entry['wall_s']:.3f}s {entry.get('error', '')}")

    def disk(self, extra_gib=0):
        return disk_check(self.root, self.reserve, extra_gib)

    def source(self, identity):
        return historical_path(self.sources, self.sources / identity)

    def copy(self, source, dest, **kwargs):
        return safe_copy(self.root, source, dest, **kwargs)

    def launch(self, script, args, *, discovery=False):
        if self.job.get("kind") in extraction_recovery.EXTRACT_ONLY_KINDS:
            raise Blocked(f"Extraction-only job {self.job['id']} must not launch {script}.")
        env = dict(os.environ, RO_DATA_ROOT=str(self.data))
        env.pop(RECOVERY_ENV, None)
        if self.q5_sources and script == "scripts/mfbo/mesh_mfbo_case.py":
            env[RECOVERY_ENV] = self.q5_sources["mesh_directory"]
        for var in ("PYFLUENT_SKIP_VALIDATION", "PYFLUENT_RUN_CONFIG", "PYFLUENT_RUN_OVERRIDES",
                    "PYFLUENT_POST_CONFIG", "PYFLUENT_POST_OVERRIDES", "RO_PROCESS_SCAN",
                    "RO_VALIDATION_MEMBRANE", "RO_DISCOVERY_CONSOLE", "RO_DISCOVERY_LOG"):
            env.pop(var, None)
        kwargs = {}
        if discovery:
            env.update(RO_DISCOVERY_CONSOLE="1", RO_DISCOVERY_LOG=str(self.attempt / "discovery.log"))
            kwargs = job_queue.discovery_stdio_kwargs()
        argv = [sys.executable, str(REPO / script), *map(str, args)]
        code, timed_out = job_queue._run_with_timeout(argv, cwd=REPO, env=env, timeout_s=None, **kwargs)
        if code or timed_out:
            self.disk()
            raise RuntimeError(f"{script} exited {code}")

    @staticmethod
    def check(process, stage):
        if process.returncode != 0:
            raise RuntimeError(f"{stage} exited {process.returncode}")

    def copy_mesh(self, source_dir, target, geo, mesh, *, local=False):
        info = read_object(source_dir / "manifest.json")
        if not info.get("mesh_sha256") or info.get("geo_id") != geo or info.get("mesh_id") != mesh:
            raise Unavailable(f"Mesh identity/hash missing: {source_dir}")
        name = f"{geo}_{mesh}.msh.h5"
        self.copy(source_dir / name, target / name, expected=info["mesh_sha256"], link_local=local)
        self.copy(source_dir / "manifest.json", target / "manifest.json")
        manifest = read_object(target / "manifest.json")
        if manifest != info:
            raise Blocked(f"Mesh manifest changed while copying: {source_dir}")
        record = source_dir / "mesh_run_record.json"
        if record.is_file():
            self.copy(record, target / record.name)
        return info

    def ensure_cad(self, model, job):
        geo, family, mesh, run = (job[k] for k in ("geo", "family", "mesh", "run"))
        g, _, _ = paths(model, family, geo, mesh, run)
        pmdb = self.safe(g / f"{geo}.pmdb")
        meta = g / f"{geo}_meta.json"
        if job.get("dimensions"):
            dp, h, df = job["dimensions"]
            sealed = None if self.recovery_cad is None else self.recovery_cad.get(geo)
            if self.recovery_cad is not None and (sealed or {}).get("decision") not in ("reuse", "generate"):
                raise Blocked(f"No sealed Q1 CAD decision for {geo}.")
            if sealed and sealed["decision"] == "reuse":
                self.phase("stage_cad", lambda: self.stage_cad(sealed, g))
            if not (pmdb.is_file() and meta.is_file()):
                n = mfbo_pillar_n_active(geo)
                self.phase("cad", lambda: self.launch(
                    "scripts/generate_pillar_cad.py",
                    ("--d-p-mm", dp, "--d-h-mm", h, "--d-f-mm", df, "--geo-id", geo,
                     "--out-dir", g, "--n-active", n), discovery=True))
                write_generate_timing(g, geo, self.phases["cad"][-1]["wall_s"])
            info = read_object(meta)
            inputs = info.get("inputs", {})
            expected = (float(dp), float(h), float(df))
            if (tuple(inputs.get(k) for k in ("d_p_mm","d_h_mm","d_f_mm")) != expected
                    or sha256_file(pmdb) != info.get("pmdb_sha256")):
                raise Blocked(f"CAD input or PMDB fingerprint mismatch: {g}")
        else:
            cad_root = self.source("geometries_pmdb")
            src = mesh_study_case.require_converted_pmdb(cad_root, family, geo)
            mesh_study_case.require_passed_parity(cad_root, geo)
            self.copy(src, pmdb)
        return g

    def stage_cad(self, sealed, geometry):
        """Copy a sealed, independently generated CAD and verify it at both ends."""
        origin = historical_path(self.sources, Path(sealed["source"]))
        hashes = sealed["hashes"]
        if q5_recovery.cad_hashes(origin, self.job, require_timing=False) != hashes:
            raise Blocked(f"Sealed Q1 CAD evidence changed: {origin}")
        for name, digest in hashes.items():
            self.copy(origin / name, self.safe(geometry / name), expected=digest)
        if q5_recovery.cad_hashes(geometry, self.job, require_timing=False) != hashes:
            raise Blocked(f"Staged Q1 CAD differs from the sealed evidence: {geometry}")

    def v3_templates(self, job, registry=None):
        geo = job["geo"]
        template_geo = "P_p100_h30" if job.get("dimensions") else geo
        case, mesh_template, mesh_retries = mesh_study_case.load_mesh_template(template_geo)
        entry, settings, solve_retries, settle = solve_campaign_case.load_template(
            template_geo, case["mesh_id"], BASE)
        if registry is not None:
            mesh_template = mesh_mfbo_case.apply_mfbo_overrides(mesh_template, geo, registry, n_lead_excluded=4)
            settings = solve_mfbo_case.apply_mfbo_overrides(settings, geo, registry)
        changes = dict(m_max=.035, m_min=.006, m_cpg=5, bl_layers=4, peel_layers=2,
                       membrane_bl_y1_um=2.0, bulk_max_size_mm=.020 if job["mesh"] == FINE else .034)
        mesh_settings = mesh_study_case.apply_study_overrides(mesh_template, changes)
        if mesh_settings["mesh_id"] != job["mesh"]:
            raise Blocked(f"Unexpected mesh id {mesh_settings['mesh_id']} for {job['id']}.")
        mesh_settings.update(max_prism_aspect_ratio_threshold=250., geometry_suffix=".pmdb",
                             git_head=read_git_head(REPO))
        settings = mesh_study_case.solver_overrides_for_study(settings, job["mesh"])
        settings.update(mesh_study_case.convergence_profile_overrides("campaign_v3"))
        settings.update(mesh_id=job["mesh"], run_id=job["run"], case_name=job["run"],
                        inlet_velocity_value=float(job["velocity"]), outlet_gauge_pressure=PRESSURE,
                        checkpoint_every=10 if self.smoke else 200,
                        max_iterations=20 if self.smoke else 2000, enable_cp_live_monitor=False,
                        git_head=read_git_head(REPO))
        return mesh_settings, settings, mesh_retries, solve_retries, settle

    def v3_model(self):
        j = self.job
        family, geo, mesh, run = (j[k] for k in ("family","geo","mesh","run"))
        model = self.safe(self.root / ("smoke_models" if self.smoke else "models") / "v3")
        g, canonical_mesh, _ = paths(model, family, geo, mesh, run)
        native_g = self.ensure_cad(model, j)
        registry = read_object(native_g / f"{geo}_meta.json").get("registry") if j.get("dimensions") else None
        if j.get("dimensions") and registry is None:
            raise Blocked(f"CAD registry missing: {g}")
        mesh_setup, setup, mesh_retries, retries, settle = self.v3_templates(j, registry)
        mesh_setup["geometry_root"] = str(model / "geometries")
        if (canonical_mesh / "manifest.json").is_file():
            info = read_object(canonical_mesh / "manifest.json")
        elif mesh == STANDARD and not j.get("dimensions"):
            history_mesh = self.source(f"campaign_v3/meshes/{family}/{geo}/{mesh}")
            info = self.phase("copy_mesh", lambda: self.copy_mesh(history_mesh, canonical_mesh, geo, mesh), extra_gib=2)
            if info.get("geometry_sha256") and info["geometry_sha256"] != sha256_file(g / f"{geo}.pmdb"):
                raise Blocked(f"Benchmark CAD does not match the mesh: {geo}")
        elif canonical_mesh.exists():
            raise Blocked(f"Incomplete meshing exists; preserve and review: {canonical_mesh}")
        else:
            self.phase("mesh", lambda: self.check(mesh_study_case.launch_meshing(
                mesh_setup, model, canonical_mesh, mesh, mesh_retries), "mesh"),
                extra_gib=14 if mesh == FINE else 5)
            info = read_object(canonical_mesh / "manifest.json")
        cad_file = g / f"{geo}.pmdb"
        mesh_study_case.require_reusable_mesh(canonical_mesh, mesh_setup, cad_file, sha256_file(cad_file))
        local_g, local_mesh, leaf = paths(self.data, family, geo, mesh, run)
        for file in (g / f"{geo}.pmdb", g / f"{geo}_meta.json"):
            if file.is_file():
                self.copy(file, local_g / file.name, link_local=True)
        self.copy_mesh(canonical_mesh, self.safe(local_mesh), geo, mesh, local=True)
        for key in ("mesh_spec_sha256", "mesh_spec_effective_sha256"):
            if info.get(key):
                setup[key] = info[key]
        atomic_json(self.attempt / "resolved_settings.json", {"mesh": mesh_setup, "solver": setup, "mesh_manifest": info})
        return leaf, info, setup, retries, settle

    def clone_solution(self, identity, *, expected=None, meta=None):
        """Copy a verified final pair into this attempt's data root.

        ``identity`` is ``<data root>/runs/<family>/<geo>/<mesh>/<run>`` relative to the
        source root: ``campaign_v3/...`` or a recovery attempt's ``.../aNN/d/...``. The
        mesh manifest is read from the same data root; ``meta`` names the geometry
        metadata the solve used, when it is not the pregenerated ``mfbo3d`` one.
        """
        source = self.source(identity)
        m, files, hashes = source_pair(source)
        if expected is not None and tuple(expected) != hashes:
            raise Unavailable(f"Historical source changed after the plan was sealed: {source}")
        family, geo, mesh, run = source.parts[-4:]
        local_g, local_mesh, local_leaf = paths(self.data, family, geo, mesh, run)
        prior = read_object(self.safe(self.attempt / "source.json"))
        if prior:
            # A finished staging is not copied again. Extraction recompiles the UDF and
            # rewrites build products such as libudf/**/.sconsign.dblite, so those files
            # legitimately differ from the source. The final pair must not.
            if prior.get("source_id") != identity or prior.get("source_sha256") != list(hashes):
                raise Blocked(f"Staged source evidence names another solution: {self.attempt / 'source.json'}")
            if source_pair(local_leaf)[2] != hashes:
                raise Blocked(f"Staged final pair differs from the source: {local_leaf}")
            return local_leaf, prior
        self.disk(sum(f.stat().st_size for f in files) / GIB + 2)
        for original, digest in zip(files, hashes):
            self.copy(original, local_leaf / original.name, expected=digest)
        local_manifest = self.safe(local_leaf / "manifest.json")
        recorded = read_object(local_manifest)
        if not recorded:
            self.copy(source / "manifest.json", local_manifest)
        elif tuple(recorded.get(k) for k in ("final_case_sha256", "final_data_sha256")) != hashes:
            raise Blocked(f"Staged manifest refers to another solution: {local_manifest}")
        mesh_source = self.source("/".join([*identity.split("/")[:-5], "meshes", family, geo, mesh]))
        mesh_manifest = read_object(mesh_source / "manifest.json")
        if not m.get("mesh_sha256") or mesh_manifest.get("mesh_sha256") != m["mesh_sha256"]:
            raise Unavailable(f"Source run and mesh manifests have different mesh hashes: {source}")
        self.copy(mesh_source / "manifest.json", local_mesh / "manifest.json")
        if meta is not None:
            self.copy(self.source(meta["path"]), local_g / Path(meta["path"]).name, expected=meta["sha256"])
        elif geo.startswith("MFP_"):
            meta = self.source(f"mfbo3d/geometries/{family}/{geo}/{geo}_meta.json")
            self.copy(meta, local_g / meta.name)
        udf = source / UDF
        if not udf.is_file():
            raise Unavailable(f"Case-local UDF source missing: {udf}")
        self.copy(udf, local_leaf / UDF)
        for pattern in ("solver_log_*.txt", "fluent-*.trn", "*.out", "*.res"):
            for file in source.glob(pattern):
                if file.is_file() and not (local_leaf / file.name).exists():
                    self.copy(file, local_leaf / file.name)
        library = self.source(str(Path(identity) / "libudf"))
        if library.is_dir():
            for file in library.rglob("*"):
                if file.is_file():
                    self.copy(file, local_leaf / "libudf" / file.relative_to(library))
        evidence = dict(source_id=identity, source_manifest=m, source_sha256=list(hashes),
                        source_udf_sha256=sha256_file(udf), source_file_sizes=[f.stat().st_size for f in files])
        atomic_json(self.attempt / "source.json", evidence)
        return local_leaf, evidence

    def extract(self, leaf, *, diagnostics=True, level=None):
        _, geo, mesh, run = leaf.parts[-4:]
        m, _, _ = source_pair(leaf)
        extra = extraction_cli_args(level) if level else []
        # The profile is passed separately. Keep the original native window and acceptance flags.
        for flag in ("--profile", "--window-source"):
            if diagnostics and flag in extra:
                idx = extra.index(flag)
                del extra[idx:idx+2]
        previous = os.environ.get("RO_VALIDATION_MEMBRANE")
        try:
            if diagnostics:
                os.environ["RO_VALIDATION_MEMBRANE"] = "1"
            result = _common.launch_extract(
                self.data, leaf, dict(inlet_velocity_value=m["u_target_ms"], outlet_gauge_pressure=m["p_gauge_pa"]),
                geo_id=geo, mesh_id=mesh, run_id=run, extra_argv=extra)
            self.check(result, "extract")
        finally:
            if previous is None:
                os.environ.pop("RO_VALIDATION_MEMBRANE", None)
            else:
                os.environ["RO_VALIDATION_MEMBRANE"] = previous

    def verified_report(self, leaf, *, membrane=True):
        m, _, pair = source_pair(leaf)
        binding = report_binding_status(leaf)
        if binding != "bound":
            raise Blocked(f"Output report does not bind to the final: {leaf}: {binding}")
        reports = leaf / "post/reports"
        required = ["summary_metrics_wide.csv", "extract_source.json"]
        if membrane:
            required += ["validation_membrane.npz", "validation_membrane.json"]
        artifacts = {str(self.safe(reports / f)): sha256_file(reports / f) for f in required}
        return m, pair, artifacts

    def diagnostic_result(self, leaf, *, native_gate=None):
        m, pair, artifacts = self.verified_report(leaf)
        w = read_wide(leaf)
        valid = m.get("convergence_quality") == "PASS" if native_gate is None else native_gate == "PASS"
        r = response(w, valid=valid)
        diagnostics = evaluate_convergence_quality(metrics_from_summary_row(w), continuity_final=m.get("continuity_final"))
        return {"leaf": str(leaf), "pair_sha256": pair, "artifacts": artifacts, "response": r,
                "diagnostic_gate": diagnostics, "acceptance": acceptance(m), "stop": m.get("stop_reason"),
                "iterations": m.get("iterations_run"), "mesh_sha256": m.get("mesh_sha256"),
                "udf": {"name": m.get("udf_version"), "case_sha256": sha256_file(leaf / UDF)},
                "solver_s": m.get("solver_wall_time_s"), "extraction_s": m.get("extraction_wall_time_s")}

    def initialization_evidence(self, mesh_sha256, settings):
        j = self.job
        expected_velocity = INIT_SOURCE_VELOCITIES.get(j["id"])
        if (expected_velocity is None or j["init_source"] != initialization_source_id(j["id"])
                or (j["family"], j["geo"], j["mesh"], j["run"], number(j["velocity"]), j["pressure_pa"])
                != ("diamond", "D2450_a45", STANDARD, BASE, 0.2, PRESSURE)):
            raise Blocked(f"Unexpected initialization source or target identity for {j['id']}")
        source = self.source(j["init_source"])
        manifest, _, hashes = source_pair(source)
        if j.get("init_source_hashes") is not None and tuple(j["init_source_hashes"]) != hashes:
            raise Blocked(f"Initialization final hashes differ from the sealed queue: {source}")
        source_run = make_base_case_name(expected_velocity, PRESSURE)
        source_velocity = manifest.get("u_target_ms")
        if (source.name != source_run or manifest.get("run_id") != source_run
                or source_velocity != expected_velocity):
            raise Blocked(f"Initialization source velocity or run ID differs: {source}")
        if not mesh_sha256 or manifest.get("mesh_sha256") != mesh_sha256:
            raise Blocked(f"Initialization mesh SHA-256 differs: {source}")
        keys = ("max_iterations", "residual_target", "viscous_model", "operating_pressure")
        recorded = manifest.get("solver_settings", {})
        if (manifest.get("convergence_quality") != "PASS"
                or manifest.get("stop_reason") in (None, "", "RUNNING")
                or manifest.get("p_gauge_pa") != PRESSURE
                or manifest.get("analytic_cwall") != 1 or manifest.get("udf_version") != UDF
                or any(recorded.get(k) != settings.get(k, template(k)) for k in keys)):
            raise Blocked(f"Initialization source acceptance, operating point or solver settings differ: {source}")
        target_velocity = settings.get("inlet_velocity_value")
        if (target_velocity != 0.2 or settings.get("outlet_gauge_pressure") != PRESSURE
                or settings.get("udf_source_file_name", template("udf_source_file_name")) != UDF
                or settings.get("target_species_name", template("target_species_name")) != "nacl"
                or settings.get("use_inlet_velocity_profile") is not True):
            raise Blocked("Initialization target requires the original 0.20 m/s NaCl UDF inlet profile.")
        udf = initialization_udf_evidence(REPO / "udfs" / UDF, source / UDF,
                                          source_velocity=source_velocity, target_velocity=target_velocity)
        files = version_evidence(manifest.get("git_head"))
        material, log = source_material_states(source)
        return {"source_id": j["init_source"], "source_manifest": manifest, "source_sha256": list(hashes),
                "udf_compatibility": udf, "compared_source_files": files,
                "source_material_states": material, "source_material_log": log}

    def inspect_initialization(self):
        """Read-only preflight against the original mesh, CAD, and source solution."""
        j = self.job
        family, geo, mesh = (j[k] for k in ("family", "geo", "mesh"))
        directory = self.source(f"campaign_v3/meshes/{family}/{geo}/{mesh}")
        file = self.source(f"campaign_v3/meshes/{family}/{geo}/{mesh}/{geo}_{mesh}.msh.h5")
        manifest = read_object(directory / "manifest.json")
        digest = sha256_file(file)
        if (manifest.get("mesh_sha256") != digest or manifest.get("geo_id") != geo
                or manifest.get("mesh_id") != mesh):
            raise Blocked(f"Initialization benchmark mesh manifest or file differs: {file}")
        cad_root = self.source("geometries_pmdb")
        cad = mesh_study_case.require_converted_pmdb(cad_root, family, geo)
        mesh_study_case.require_passed_parity(cad_root, geo)
        mesh_settings, settings, *_ = self.v3_templates(j)
        mesh_study_case.require_reusable_mesh(directory, mesh_settings, cad, sha256_file(cad))
        return {"mesh_sha256": digest, **self.initialization_evidence(digest, settings)}

    def verify_initialized_target(self, leaf, mesh_sha256):
        evidence = read_object(self.safe(self.attempt / "initialization.json"))
        manifest = read_object(leaf / "manifest.json")
        if not extraction_recovery.initialized_target_matches(
                evidence, manifest, sha256_file(leaf / UDF), self.job, leaf, mesh_sha256):
            raise Blocked(f"Target does not match the verified fresh initialization: {leaf}")

    def solve_v3(self):
        j = self.job
        leaf, mesh, settings, retries, settle = self.v3_model()
        if leaf.exists():
            try:
                source_pair(leaf)
                already_solved = True
            except Unavailable:
                already_solved = False
                found = latest_checkpoint(leaf, j["geo"], j["run"])
                m = read_object(leaf / "manifest.json")
                if (not found or m.get("stop_reason") != "RUNNING" or j.get("init_source")
                        or m.get("mesh_sha256") != mesh["mesh_sha256"]
                        or number(m.get("u_target_ms")) != float(j["velocity"])
                        or number(m.get("p_gauge_pa")) != PRESSURE):
                    raise Blocked(f"Interrupted attempt needs review before repeating: {leaf}")
                previous_logs = self.attempt / "resume_logs" / str(time.time_ns())
                for pattern in ("*__solver_attempt*.log", "solver_log_*.txt", "solver_retry_record.json"):
                    for file in leaf.glob(pattern):
                        if file.is_file():
                            self.copy(file, previous_logs / file.name)
                settings["checkpoint_resume"] = True
        else:
            already_solved = False
            if j.get("init_source"):
                evidence = self.initialization_evidence(mesh["mesh_sha256"], settings)
                udf = evidence["udf_compatibility"]
                copied, info = self.phase("copy_initialization", lambda: self.clone_solution(
                    j["init_source"], expected=evidence["source_sha256"]))
                if (info["source_manifest"] != evidence["source_manifest"]
                        or sha256_file(copied / UDF) != udf["source_case_sha256"]):
                    raise Blocked(f"Staged initialization source changed during copy: {copied}")
                settings["init_from"] = resolve_init_from_leaf(
                    copied, data_root=self.data, family=j["family"], geo_id=j["geo"], mesh_id=j["mesh"],
                    case_id=j["run"], mesh_sha256=mesh["mesh_sha256"])
                settings["init_from"].update(validation_material_states=evidence["source_material_states"],
                                             validation_udf=udf)
                atomic_json(self.attempt / "initialization.json", {**info, **evidence,
                           "target_velocity": j["velocity"], "target_run": str(leaf)})
        if not already_solved:
            def solve():
                result = solve_campaign_case.launch_solver(
                    settings, self.data, self.safe(leaf), geo_id=j["geo"], mesh_id=j["mesh"], run_id=j["run"],
                    max_retries=retries, settle_s=settle)
                if j.get("init_source") and result.returncode:
                    for log in leaf.glob("*__solver_attempt*.log"):
                        with log.open(encoding="utf-8", errors="replace") as stream:
                            if any("VALIDATION_INIT_INCOMPATIBLE" in line for line in stream):
                                raise Blocked(f"Initialization compatibility failed: {log}")
                self.check(result, "solve")
            self.phase("solve", solve, extra_gib=21 if j["mesh"] == FINE else 8)
        if j.get("init_source"):
            self.verify_initialized_target(leaf, mesh["mesh_sha256"])
        if not (report_binding_status(leaf) == "bound" and (leaf / "post/reports/validation_membrane.npz").is_file()):
            self.phase("extract", lambda: self.extract(leaf), extra_gib=3)
        output = self.diagnostic_result(leaf)
        if j.get("init_source"):
            for path in (self.attempt / "initialization.json", leaf / UDF):
                output["artifacts"][str(self.safe(path))] = sha256_file(path)
        if not number(output["iterations"]) or output["iterations"] <= 0:
            raise Blocked(f"No fresh solver iterations were recorded: {leaf}")
        if self.smoke:
            checkpoint = latest_checkpoint(leaf, j["geo"], j["run"])
            if output["iterations"] != 20 or checkpoint is None or checkpoint.iteration != 20:
                raise Blocked("Expected 20-iteration smoke and retained checkpoint pair.")
        if self.smoke and not (output["response"]["installed_lmh"] or 0) > 0:
            raise Blocked("Smoke extraction produced no positive installed-area flux.")
        if self.recovery_cad is not None:
            sealed = self.recovery_cad[j["geo"]]
            model_g = paths(self.root / "models" / "v3", j["family"], j["geo"], j["mesh"], j["run"])[0]
            output["cad_provenance"] = sealed
            for name in (f"{j['geo']}.pmdb", f"{j['geo']}_meta.json"):
                output["artifacts"][str(self.safe(model_g / name))] = sha256_file(model_g / name)
        cleanup = release_after_pass(leaf, j["geo"], j["run"], keep=self.smoke)
        if cleanup["errors"]:
            self.log(str(cleanup["errors"]))
        output["mesh"] = mesh
        return output

    def stage_q5_cad(self, geometry):
        origin = q5_recovery.cad_directory(self.sources, self.job)
        hashes = self.q5_sources["cad_hashes"]
        if q5_recovery.cad_hashes(origin, self.job) != hashes:
            raise Blocked("Original Q5 CAD evidence changed.")
        for name, digest in hashes.items():
            self.copy(origin / name, geometry / name, expected=digest)
        if q5_recovery.cad_hashes(geometry, self.job) != hashes:
            raise Blocked("Staged Q5 CAD evidence differs.")

    def solve_factorial(self):
        j = self.job
        geo, mesh, run, level = (j[k] for k in ("geo", "mesh", "run", "level"))
        recovery = self.q5_sources
        model = self.safe(self.root / "m" if recovery else self.root / "models/q5" / j["mesh_group"])
        geometry, model_mesh, _ = paths(model, "pillar", geo, mesh, run)
        if recovery:
            if (str(model_mesh) != recovery["mesh_directory"] or str(geometry) != recovery["recovery_cad"]
                    or j["id"] not in q5_recovery.IDS):
                raise Blocked("Unexpected Q5 recovery model path or job.")
            self.phase("stage_cad", lambda: self.stage_q5_cad(geometry))
            binding = self.safe(model / "shared_mesh.json")
        else:
            self.ensure_cad(model, j)
        if not (model_mesh / "manifest.json").is_file():
            if recovery and (j["id"] != "25" or binding.exists()):
                raise Blocked("Only Job 25 can build the shared Q5 recovery mesh.")
            if model_mesh.exists():
                raise Blocked(f"Shared factorial mesh attempt needs review: {model_mesh}")
            mesh_args = [
                "--data-root", model, "--geo-id", geo, "--mesh-id", mesh, "--m-max", level["m_max"],
                "--m-min", level["m_min"], "--m-cpg", level["m_cpg"], "--bl-layers", level["bl_layers"],
                "--spacer-bl-layers", level["spacer_bl_layers"], "--peel-layers", level["peel_layers"],
                "--n-lead-excluded", level["n_lead_excluded"],
            ]
            self.phase("mesh", lambda: self.launch("scripts/mfbo/mesh_mfbo_case.py", mesh_args, discovery=True),
                       extra_gib=5)
            if recovery:
                verified = q5_recovery.check_mesh(model_mesh, j, recovery["cad_hashes"][geo + ".pmdb"])
                atomic_json(binding, verified)
        if recovery:
            verified = q5_recovery.check_mesh(model_mesh, j, recovery["cad_hashes"][geo + ".pmdb"])
            if read_object(binding) != verified:
                raise Blocked("Q5 recovery shared mesh binding missing or changed.")
        local_geometry, local_mesh, leaf = paths(self.data, "pillar", geo, mesh, run)
        pmdb = geometry / f"{geo}.pmdb"
        cad_meta = geometry / f"{geo}_meta.json"
        self.copy(pmdb, local_geometry / pmdb.name, link_local=True)
        self.copy(cad_meta, local_geometry / cad_meta.name, link_local=True)
        if recovery and leaf.exists():
            shared = read_object(model_mesh / "manifest.json")
            q5_recovery.resume_mesh(self.safe(local_mesh), self.safe(leaf), shared, j)
        else:
            shared = self.copy_mesh(model_mesh, local_mesh, geo, mesh, local=True)
        native_record = self.attempt / "native.json"
        if not native_record.is_file():
            if leaf.exists():
                if report_binding_status(leaf) != "bound":
                    raise Blocked(f"Incomplete native Q5 solve/extract needs review: {leaf}")
                preview = read_object(leaf / "manifest.json")
                if (level["solver_overrides"].get("hf_monitor_stop")
                        and preview.get("stop_reason") == "hf_monitor_stable"
                        and preview.get("convergence_quality") != "PASS"):
                    raise Blocked(f"Native HF fallback completion is unverified: {leaf}")
            else:
                args = ["--data-root", self.data, "--geo-id", geo, "--mesh-id", mesh, "--case", run]
                args += solver_cli_args(level) + extraction_cli_args(level)
                self.phase("native_solve_extract", lambda: self.launch("scripts/mfbo/solve_mfbo_case.py", args),
                           extra_gib=5)
            native, _, artifacts = self.verified_report(leaf, membrane=False)
            native_wide = read_wide(leaf)
            shutil.copy2(leaf / "post/reports/summary_metrics_wide.csv", self.safe(self.attempt / "native.csv"))
            atomic_json(native_record, {"manifest": native, "report_hashes": artifacts,
                                       "native_cp_c_modulus": number(native_wide.get("cpc_window_avg_flux"))})
        native = read_object(native_record)
        if recovery:
            manifest, _, pair = source_pair(leaf)
            original = native["manifest"]
            if (tuple(original.get(k) for k in ("final_case_sha256", "final_data_sha256")) != pair
                    or original.get("mesh_sha256") != shared["mesh_sha256"]
                    or manifest.get("init_from") or manifest.get("run_id") != run):
                raise Blocked(f"Q5 native solve provenance differs: {leaf}")
        if (report_binding_status(leaf) != "bound" or
                not (leaf / "post/reports/validation_membrane.npz").is_file()):
            self.phase("diagnostic_extract", lambda: self.extract(leaf, level=level), extra_gib=3)
        m = native["manifest"]
        result = self.diagnostic_result(leaf, native_gate=m.get("convergence_quality"))
        if result["mesh_sha256"] != shared["mesh_sha256"] or not number(m.get("iterations_run")):
            raise Blocked(f"Q5 fresh solve or paired mesh identity unverified: {leaf}")
        result["native_acceptance"] = acceptance(m)
        result["native_cp_c_modulus"] = native["native_cp_c_modulus"]
        result["solver_s"] = number(m.get("solver_wall_time_s"))
        result["diagnostic_extraction_s"] = result["extraction_s"]
        result["extraction_s"] = number(m.get("extraction_wall_time_s"))
        result["mesh_s"] = number(shared.get("mesh_wall_time_s"))
        generate = read_object(geometry / f"{geo}_generate_wall_time.json")
        result["cad_s"] = number(generate.get("generate_wall_time_s"))
        measured = [result[k] for k in ("cad_s","mesh_s","solver_s","extraction_s")]
        result["standardized_total_s"] = None if None in measured else sum(measured)
        result["mesh"] = shared
        result["factors"] = j["factors"]
        result["stopping_bundle"] = level
        if recovery:
            if shared["mesh_sha256"] != verified[f"{geo}_{mesh}.msh.h5"]:
                raise Blocked("Q5 mesh changed during staging.")
            result["artifacts"].update({str(model_mesh / name): digest for name, digest in verified.items()})
            result["artifacts"][str(binding)] = sha256_file(binding)
            for path in (native_record, self.attempt / "native.csv", leaf / UDF):
                result["artifacts"][str(self.safe(path))] = sha256_file(path)
            result["cad_source"] = recovery["cad_source"]
            result["cad_staging_s"] = sum(p["wall_s"] for p in self.phases["stage_cad"])
            result["mesh_solve_extract_s"] = None if None in measured[1:] else sum(measured[1:])
        return result

    def travel(self):
        q = self.source("campaign_v3/queues/travel_20261203.json")
        raw = json.loads(q.read_text(encoding="utf-8-sig"))
        record = next((r for r in raw if r["id"] == "rerun-u0p2-D2450_a45"), {})
        state = read_object(q.with_name(q.name + ".state.json"))
        run = next((r for r in state.get("jobs", []) if r["id"] == record.get("id")), {})
        argv = record.get("argv", [])
        required = {"--geo-id": "D2450_a45", "--case": BASE, "--convergence-profile": "campaign_v3",
                    "--max-iterations": "2000", "--bulk-max-size": "0.034",
                    "--max-prism-aspect-ratio": "250", "--checkpoint-every": "200"}
        actual = {key: argv[argv.index(key)+1] for key in required if key in argv and argv.index(key)+1 < len(argv)}
        if (actual != required or "--require-mesh" not in argv
                or {"--resume", "--init-from", "--continue-iterations", "--cp-live"}.intersection(argv)
                or run.get("return_code") != 0 or run.get("git_head") != TRAVEL_HEAD
                or run.get("convergence_quality") != "PASS"):
            raise Blocked("Travel queue evidence for Job 17 does not match the approved configuration.")
        leaf = self.source(self.job["source_id"])
        m, _, hashes = source_pair(leaf)
        logfile = q.parent / "logs/rerun-u0p2-D2450_a45.log"
        with logfile.open(encoding="utf-8", errors="replace") as stream:
            hybrid = any("Hybrid initialization completed." in line for line in stream)
        if (not hybrid or not run.get("run_directory") or Path(run["run_directory"]).resolve() != leaf
                or m.get("git_head") != TRAVEL_HEAD or m.get("convergence_quality") != "PASS"
                or report_binding_status(leaf) != "bound" or m.get("init_from")
                or number(m.get("u_target_ms")) != .2 or number(m.get("p_gauge_pa")) != PRESSURE):
            raise Blocked("Travel final identity or fresh initialization evidence is unresolved.")
        return {"queue": str(q), "job": record, "queue_record": run, "hybrid_initialization": hybrid,
                "final_sha256": hashes, "original_results": response(read_wide(leaf), valid=True)}

    def historical(self):
        j = self.job
        if j.get("unavailable"):
            raise Unavailable(j["unavailable"])
        travel = self.travel() if j["kind"] == "travel_reference" else None
        local, evidence = self.phase("copy_source", lambda: self.clone_solution(
            j["source_id"], expected=j.get("hashes")))
        original = self.source(j["source_id"])
        w = read_wide(original)
        m = evidence["source_manifest"]
        original_acceptance = r2_acceptance(original, m) if "R2" in j.get("memberships", []) else acceptance(m)
        partial = {"source_provenance": evidence, "source_acceptance": original_acceptance,
                   "source_binding": report_binding_status(original), "travel": travel,
                   "original_response": response(w, valid=m.get("convergence_quality") == "PASS"),
                   "original_cp": j.get("cp"), "original_definition": j.get("definition"),
                   "original_bulk": {"cup": j.get("cb_cup"), "midplane": j.get("cb_midplane")},
                   "canonical_dimensions": j.get("dimensions"), "raw_dimensions": j.get("raw_dimensions")}
        atomic_json(self.attempt / "historical_inputs.json", partial)
        level = None
        if "R4" in j.get("memberships", []):
            level = parse_fidelity_level(read_object(REPO / "configs/mfbo_fidelity_table.3d_v1.json")["HF_m"])
        if (report_binding_status(local) != "bound" or
                not (local / "post/reports/validation_membrane.npz").is_file()):
            self.phase("extract", lambda: self.extract(local, level=level), extra_gib=3)
        output = self.diagnostic_result(local, native_gate=m.get("convergence_quality", "UNKNOWN"))
        output.update(partial, copied_final_cleanup=True)
        return output

    def search(self):
        j = self.job
        work = self.safe(self.root / "bo" / j["id"])
        work.mkdir(parents=True, exist_ok=True)
        config = bo_config(work, j, config_path=work / "experiment.json")
        atomic_json(work / "algorithm_reference.json", {"git_head": BO_REFERENCE, "verified": verify_bo_reference()})
        evaluator = self.evaluator(config, work)
        start = time.time()
        try:
            result = bo.run_optimization(config, evaluator, work, transactional_history=True)
        finally:
            elapsed = read_object(work / "validation_elapsed.json").get("segments_s", [])
            atomic_json(work / "validation_elapsed.json", {"segments_s": [*elapsed, time.time()-start]})
        if result.get("stop_reason") == "infrastructure":
            raise InfrastructureBlocked(f"Search paused: infrastructure (native backoff cap reached); "
                                        f"{self.infrastructure_summary(work)}")
        if result.get("stopped"):
            raise Blocked(f"Search paused: {result.get('stop_reason')}")
        journal = read_object(work / "validation_history.json")
        history = journal.get("history", [])
        initial_count = len(config.initial_hf) + (len(config.initial_lf) if j["method"] == "mfbo" else 0)
        summary = bo_report(history, initial_count)
        integrity = search_integrity(self.receipt_rows(work, history), initial_count=initial_count)
        summary.update(native_summary=result, native_cost_s=result["cumulative_wall_s"],
                       measured_workstation_s=sum(read_object(work / "validation_elapsed.json")["segments_s"]),
                       initial_hf=[asdict(p) for p in config.initial_hf],
                       initial_lf=[asdict(p) for p in config.initial_lf] if j["method"] == "mfbo" else [],
                       search_integrity=integrity, infrastructure=self.infrastructure_summary(work))
        atomic_json(work / "validation_bo_summary.json", summary)
        if not integrity["completed"]:
            raise SearchIncomplete(integrity["status"], f"BO {j['id']} is not a completed search: "
                                   f"{integrity['status']} {json.dumps(integrity['counts'])}")
        return {"bo": summary, "history": str(work / "validation_history.json"),
                "artifacts": {str(work / f): sha256_file(work / f)
                              for f in ("validation_history.json","validation_bo_summary.json")}}

    # -- infrastructure incidents ------------------------------------------------
    def infrastructure_incident(self, work, token, design, fidelity, data, exc):
        """Record a confirmed infrastructure failure; stop the search when the bounded limit is reached.

        The attempt's stage time is recorded here and never charged to the BO
        budget (the design is not absorbed). The native backoff wait is in
        the search's own ``infrastructure.json``.
        """
        ledger_path = self.safe(work / "infrastructure_incidents.json")
        ledger = read_object(ledger_path) or {"incidents": [], "resolved": []}
        stages = json.loads((data / "external_stage_execution.json").read_text(encoding="utf-8")) if \
            (data / "external_stage_execution.json").is_file() else []
        stages = stages if isinstance(stages, list) else []
        self._infra_streak = getattr(self, "_infra_streak", 0) + 1
        limit = infrastructure_limit()
        incident = dict(token=token, design=asdict(design), fidelity=fidelity, attempt=str(data), at=time.time(),
                        error=str(exc), evidence=str(data / "infrastructure_failure.json")
                        if (data / "infrastructure_failure.json").is_file() else None,
                        consumed_s=sum(float(e.get("controller_wall_s") or 0) for e in stages),
                        streak=self._infra_streak, limit=limit, excluded_from_budget=True)
        ledger["incidents"].append(incident)
        atomic_json(ledger_path, ledger)
        if self._infra_streak >= limit:
            history = read_object(work / "validation_history.json").get("history", [])
            atomic_json(self.safe(work / "pending_candidate.json"), dict(
                token=token, design=asdict(design), fidelity=fidelity, history_steps=len(history), at=time.time()))
            raise InfrastructureBlocked(
                f"BO {self.job['id']}: {self._infra_streak} consecutive infrastructure failures (limit {limit}) at "
                f"{asdict(design)} {fidelity}: {exc}. Candidate and optimizer state are kept; resume after the "
                "license service is confirmed.") from exc

    def require_pending_candidate(self, work, token):
        """After an infrastructure stop, the first evaluation must be the same candidate."""
        pending = read_object(work / "pending_candidate.json") if (work / "pending_candidate.json").is_file() else {}
        if not pending:
            return
        history = read_object(work / "validation_history.json").get("history", [])
        if len(history) == pending.get("history_steps") and token != pending.get("token"):
            raise Blocked(f"BO {self.job['id']} resumed with another candidate ({token}) than the one stopped by "
                          f"infrastructure ({pending.get('token')}).")

    def resolve_pending_candidate(self, work, token):
        self._infra_streak = 0
        path = work / "pending_candidate.json"
        if path.is_file() and read_object(path).get("token") == token:
            ledger_path = self.safe(work / "infrastructure_incidents.json")
            ledger = read_object(ledger_path) or {"incidents": [], "resolved": []}
            ledger.setdefault("resolved", []).append({**read_object(path), "resolved_at": time.time()})
            atomic_json(ledger_path, ledger)
            path.unlink()

    def infrastructure_summary(self, work):
        ledger = read_object(work / "infrastructure_incidents.json") if \
            (work / "infrastructure_incidents.json").is_file() else {}
        native = read_object(work / "infrastructure.json") if (work / "infrastructure.json").is_file() else {}
        incidents = ledger.get("incidents", [])
        return dict(incidents=len(incidents), consumed_s=sum(i.get("consumed_s", 0) for i in incidents),
                    native_wait_s=native.get("infrastructure_wall_s", 0.0), charged_to_budget_s=0.0,
                    pending=read_object(work / "pending_candidate.json") if
                    (work / "pending_candidate.json").is_file() else None)

    def receipt_rows(self, work, history):
        """Every journal row must match its committed evaluation receipt."""
        rows = []
        for event in history:
            point = bo.PillarPoint(event["d_p_mm"], event["d_h_mm"])
            receipt = read_object(self.safe(work / "e" / evaluation_token(point, event["fidelity"]) / "result.json"))
            outcome = receipt.get("outcome", {})
            if (not receipt or receipt.get("request", {}).get("fidelity") != event["fidelity"]
                    or any(outcome.get(k) != event.get(k) for k in ("status", "failure_reason", "lmh"))):
                raise Blocked(f"BO {self.job['id']} journal row {event.get('step')} has no matching receipt.")
            rows.append({**event, "bound": bool(receipt.get("leaf"))})
        return rows

    def evaluator(self, config, work):
        def evaluate(design, fidelity):
            token = evaluation_token(design, fidelity)
            self.require_pending_candidate(work, token)
            parent = self.safe(work / "e" / token)
            request = {"design": asdict(design), "fidelity": fidelity, "seed": config.seed, "method": config.method}
            record = parent / "result.json"
            if record.is_file():
                saved = read_object(record)
                if saved.get("request") != request:
                    raise Blocked(f"Search evaluation request identity changed: {parent}")
                if saved.get("leaf"):
                    _, _, hashes = source_pair(Path(saved["leaf"]))
                    if list(hashes) != saved.get("hashes") or report_binding_status(saved["leaf"]) != "bound":
                        raise Blocked(f"Search evaluation artifacts changed: {parent}")
                return bo.PillarOutcome(**saved["outcome"])
            level = parse_fidelity_level(config.fidelity_settings[fidelity])
            from ro.geometry_registry import format_mfbo_pillar_geo_id
            geo = format_mfbo_pillar_geo_id(design.d_p_mm, design.d_h_mm, config.d_f_mm, level["n_active"])
            mesh, run = mesh_id_for_settings(level), run_id_for_level(BASE, level)
            parent.mkdir(parents=True, exist_ok=True)
            occupied = sorted(child for child in parent.glob("a*") if child.is_dir())
            external_stage_execution = []
            data = occupied[-1] if occupied else self.safe(parent / "a01")
            g, mesh_dir_path, leaf = paths(data, "pillar", geo, mesh, run)
            actual = None
            if leaf.is_dir():
                if report_binding_status(leaf) == "bound":
                    m, _, _ = source_pair(leaf)
                    if (fidelity == bo.HF and m.get("stop_reason") == "hf_monitor_stable"
                            and m.get("convergence_quality") != "PASS"):
                        raise Blocked(f"Native HF fallback status is ambiguous for {leaf}")
                    raw = record_from_leaves(PillarDesign(design.d_p_mm, design.d_h_mm, config.d_f_mm),
                                             fidelity, run_id=BASE, data_root=data,
                                             fidelity_table=config.fidelity_settings)
                    actual = bo.outcome_from_record(raw, reused_existing=False)
                elif any(leaf.glob("*_final.*.h5")):
                    raise Blocked(f"Native extraction or HF fallback is incomplete: {leaf}")
            if actual is None and occupied:
                prior = read_object(data / "evaluation_request.json")
                if prior.get("phase") in ("evaluating", "controller_error") and not self.retry_incomplete:
                    raise Blocked(f"Interrupted BO evaluation lacks a terminal receipt ({prior.get('phase')}): {data}")
                data = self.safe(parent / f"a{len(occupied)+1:02d}")
                g, mesh_dir_path, leaf = paths(data, "pillar", geo, mesh, run)
            if actual is None:
                self.disk(5)
                historical = self.source(f"mfbo3d/geometries/pillar/{geo}")
                pmdb, meta = historical / f"{geo}.pmdb", historical / f"{geo}_meta.json"
                cad = read_object(meta)
                if not cad.get("pmdb_sha256"):
                    raise Blocked(f"Pregenerated BO CAD is unavailable: {historical}")
                self.copy(pmdb, g / pmdb.name, expected=cad["pmdb_sha256"])
                self.copy(meta, g / meta.name)
                started_request = {**request, "phase": "evaluating", "started": time.time()}
                atomic_json(data / "evaluation_request.json", started_request)
                interrupted, faults = [], []

                def guarded_run(*args, **kwargs):
                    try:
                        self.disk(4)
                        job_queue.require_no_live_fluent(f"BO {self.job['id']} {token}")
                    except (Blocked, job_queue.QueueError) as exc:
                        interrupted.append(exc)
                        raise
                    argv, = args
                    kwargs.pop("check", None)
                    kwargs["env"] = child_env(kwargs.get("env"), data)
                    script = Path(argv[1]).name
                    log = Path(getattr(kwargs.get("stdout"), "name", "") or "") if kwargs.get("stdout") else None
                    started, wall_started = time.perf_counter(), time.time()
                    code, timed_out, error, cleanup = None, False, None, None
                    watch = process_watch([data.as_posix(), str(data)])
                    try:
                        watch.start()
                        code, timed_out = job_queue._run_with_timeout(argv, timeout_s=None, on_start=watch.attach,
                                                                      **kwargs)
                    except BaseException as exc:
                        # No return code: the child never ran or the controller failed
                        # around it. The driver would report DriverFailed(stage, None),
                        # a CFD stage failure; record the cause as a fault instead.
                        error = f"{type(exc).__name__}: {exc}"
                        faults.append(exc)
                        raise
                    finally:
                        cleanup = watch.finish()
                        external_stage_execution.append({"script": script, "returncode": code,
                                                         "controller_wall_s": time.perf_counter()-started,
                                                         "started_utc": wall_started, "process_cleanup": cleanup,
                                                         **({"error": error} if error else {})})
                        atomic_json(data / "external_stage_execution.json", external_stage_execution)
                    problem = cleanup_problem(cleanup)
                    if problem:
                        exc = InfrastructureBlocked(f"BO {self.job['id']} {token} {script}: {problem}. "
                                                    "The queue is blocked; inspect the host before --resume.")
                        interrupted.append(exc)
                        raise exc
                    code = code if not timed_out else 75
                    if code != 0:
                        if hasattr(kwargs.get("stdout"), "flush"):
                            kwargs["stdout"].flush()
                        kind = STAGE_ARTIFACTS.get(script)
                        artifacts = (sorted(Path(mesh_dir_path).glob("*.msh.h5")) if kind == "mesh" else
                                     sorted(leaf.glob("*_final.*.h5")) if kind == "final" else [])
                        found = classify_stage_failure(
                            stage_transcripts(data, since=wall_started, extra=[log] if log else []),
                            returncode=code, artifacts=artifacts)
                        if found:
                            found.update(stage=script, token=token, design=asdict(design), fidelity=fidelity,
                                         attempt=data.name, controller_wall_s=time.perf_counter()-started,
                                         process_cleanup=cleanup)
                            atomic_json(data / "infrastructure_failure.json", found)
                            message = (f"{script} {found['kind']} failure ({found['signatures'][0]['signature']}): "
                                       f"{found['signatures'][0]['line']}")
                            if found["kind"] == AMBIGUOUS:
                                exc = InfrastructureBlocked(
                                    f"BO {self.job['id']} {token} {message}; a finished artifact exists, so it is "
                                    "neither retried nor recorded. Review before --resume.",
                                    failure_class="infrastructure_ambiguous")
                                interrupted.append(exc)
                                raise exc
                            raise InfrastructureFailure(message, found)
                    return subprocess.CompletedProcess(argv, code)

                drivers = guard_drivers(make_drivers(data, runner=guarded_run), faults)
                try:
                    actual = bo.LiveEvaluator(data, config.fidelity_settings, BASE, config.d_f_mm, drivers,
                                              geometry=bo.GEOMETRY_PREGENERATED)(design, fidelity)
                    if interrupted:
                        raise interrupted[0]
                    if (actual.status == bo.STATUS_EXECUTION_FAILED and actual.failure_class == INFRASTRUCTURE
                            and not faults):
                        # The adapter's own label: the stage left no Fluent output, and no license
                        # signature confirmed the cause. Not a design observation; not retried blindly.
                        atomic_json(data / "infrastructure_failure.json", dict(
                            kind=AMBIGUOUS, source="adapter_label", failure_reason=actual.failure_reason,
                            token=token, design=asdict(design), fidelity=fidelity, attempt=data.name))
                        atomic_json(data / "evaluation_request.json", {**started_request,
                                    "phase": "infrastructure_blocked", "failure_class": "infrastructure_ambiguous",
                                    "error": actual.failure_reason, "ended": time.time()})
                        raise InfrastructureBlocked(
                            f"BO {self.job['id']} {token} {fidelity}: the stage failed without Fluent output and "
                            f"without a confirmed cause ({actual.failure_reason}); it is not recorded as a design "
                            "failure. Review the attempt before --resume.", failure_class="infrastructure_ambiguous")
                except bo.InfrastructureUnavailable as exc:
                    if interrupted:  # an unproven process or an ambiguous failure blocks; it is never retried
                        raise interrupted[0] from exc
                    # Nothing is recorded for the design. The native backoff calls this
                    # evaluator again (a new attempt) unless the bounded limit is reached.
                    atomic_json(data / "evaluation_request.json", {**started_request, "phase": "infrastructure_retry",
                                "failure_class": INFRASTRUCTURE, "error": str(exc), "ended": time.time()})
                    self.infrastructure_incident(work, token, design, fidelity, data, exc)
                    raise
                absorbed = absorbed_exception(actual.status, actual.failure_reason, actual.failure_class)
                if faults or absorbed:
                    kind = fault_class(faults[0]) if faults else absorbed_fault_class(absorbed)
                    reason = f"{type(faults[0]).__name__}: {faults[0]}" if faults else actual.failure_reason
                    atomic_json(data / "evaluation_request.json", {**started_request, "phase": "controller_error",
                                "failure_class": kind, "error": reason, "ended": time.time()})
                    message = f"BO {self.job['id']} {token} {fidelity} was not a CFD result ({kind}): {reason}"
                    if kind == "infrastructure":
                        raise InfrastructureBlocked(message) from (faults[0] if faults else None)
                    raise ControllerError(message) from (faults[0] if faults else None)
            if actual.reused_existing:
                raise Blocked(f"Unexpected evaluation reuse: {leaf}")
            bound_leaf, hashes, measurements = None, None, {}
            if report_binding_status(leaf) == "bound":
                m, _, hashes = source_pair(leaf)
                bound_leaf = str(leaf)
                w = read_wide(leaf)
                measurements = evaluate_convergence_quality(metrics_from_summary_row(w),
                                                            continuity_final=m.get("continuity_final"))
            if actual.status not in bo._FAILURE and actual.measured_wall_s() is None:
                raise Blocked(f"Native evaluation timing evidence is incomplete: {leaf}")
            stages = json.loads((data / "external_stage_execution.json").read_text(encoding="utf-8")) \
                if (data / "external_stage_execution.json").is_file() else []
            fresh = {e.get("script") for e in stages if e.get("returncode") == 0}
            if actual.status == bo.STATUS_VALID and (
                    bound_leaf is None or not {"mesh_mfbo_case.py", "solve_mfbo_case.py"} <= fresh):
                raise Blocked(f"Valid BO evaluation lacks bound reports or fresh mesh/solve evidence: {leaf}")
            atomic_json(record, {"request": request, "outcome": asdict(actual), "leaf": bound_leaf, "hashes": hashes,
                                 "common_v3_diagnostic": measurements, "stage_execution": stages,
                                 "controller_stage_execution": str(data / "external_stage_execution.json")})
            atomic_json(data / "evaluation_request.json", {**read_object(data / "evaluation_request.json"),
                        "phase": "recorded", "ended": time.time()})
            self.resolve_pending_candidate(work, token)
            return actual
        return evaluate

    def extraction_only(self):
        """Diagnostic extraction of a saved recovery final in an isolated working copy.

        No CAD, mesh or solve: ``phase`` and ``launch`` refuse them for this kind. The
        source leaf stays read-only; its pair is SHA-256 checked while it is copied,
        the evidence sealed by ``prepare`` is compared first, and the copied pair is
        removed after the receipt verifies (``copied_final_cleanup``).
        """
        j = self.job
        if j.get("unavailable"):
            raise Unavailable(j["unavailable"])
        sealed = j["source"]
        current = extraction_recovery.inspect_job(self.sources, j["id"])
        if current != sealed:
            raise Blocked(f"Source evidence of {j['id']} changed after preparation.")
        local, copied = self.phase("copy_source", lambda: self.clone_solution(
            sealed["source_id"], expected=sealed["final_sha256"], meta=sealed.get("geometry_meta")))
        evidence = {}
        for index, (path, digest) in enumerate(sorted(sealed["source_artifacts"].items())):
            target = self.safe(self.attempt / "src" / f"{index:02d}_{Path(path).name}")
            self.copy(self.source(path), target, expected=digest)
            evidence[path] = target
        native = read_object(evidence[sealed["native_record"]]) if j["group"] == "Q5" else None
        if (report_binding_status(local) != "bound"
                or not (local / "post/reports/validation_membrane.npz").is_file()):
            self.phase("extract", lambda: self.extract(local, level=j.get("level")), extra_gib=3)
        gate = native["manifest"].get("convergence_quality") if native else None
        output = self.diagnostic_result(local, native_gate=gate)
        if list(output["pair_sha256"]) != list(sealed["final_sha256"]):
            raise Blocked(f"Extracted pair differs from the sealed source: {local}")
        if not number(output["iterations"]) or output["iterations"] <= 0:
            raise Blocked(f"No solver iterations recorded in the saved final: {local}")
        if output["mesh_sha256"] != sealed["mesh_sha256"]:
            raise Blocked(f"Extracted mesh identity differs from the solve: {local}")
        for target in evidence.values():
            output["artifacts"][str(target)] = sha256_file(target)
        output["artifacts"][str(self.safe(local / UDF))] = sha256_file(local / UDF)
        output["historical_solver_s"] = output["solver_s"]
        output["recovery_extraction_s"] = output["extraction_s"]
        output["mesh"] = sealed["mesh_manifest"]
        if j["group"] == "Q1":
            output["cad_provenance"] = sealed["cad_provenance"]
        if j["group"] == "Q3":
            output["initialization"] = sealed["initialization"]
        if native:
            m = native["manifest"]
            shared = read_object(evidence[sealed["shared_mesh_manifest"]])
            timing = read_object(evidence[sealed["cad_timing"]]) if sealed.get("cad_timing") else {}
            output.update(native_acceptance=acceptance(m), native_cp_c_modulus=native["native_cp_c_modulus"],
                          solver_s=number(m.get("solver_wall_time_s")),
                          diagnostic_extraction_s=output["extraction_s"],
                          extraction_s=number(m.get("extraction_wall_time_s")),
                          mesh_s=number(shared.get("mesh_wall_time_s")),
                          cad_s=number(timing.get("generate_wall_time_s")),
                          mesh=shared, factors=sealed["factors"], stopping_bundle=sealed["level"],
                          cad_source=sealed["cad_source"], cad_staging_s=sealed["cad_staging_s"])
            output["historical_solver_s"] = output["solver_s"]
            measured = [output[k] for k in ("cad_s", "mesh_s", "solver_s", "extraction_s")]
            output["standardized_total_s"] = None if None in measured else sum(measured)
            output["mesh_solve_extract_s"] = None if None in measured[1:] else sum(measured[1:])
        output["extraction_recovery"] = dict(
            sealed, extraction_campaign=self.root.name, extractor_revision=read_git_head(REPO),
            copy_source_s=sum(p["wall_s"] for p in self.phases.get("copy_source", [])),
            extraction_phase_s=sum(p["wall_s"] for p in self.phases.get("extract", [])),
            staged_source=copied)
        output["copied_final_cleanup"] = True
        return output

    def run(self):
        if self.job["kind"] == "extract_only":
            return self.extraction_only()
        if self.job["kind"] in {"travel_reference", "historical_extract"}:
            return self.historical()
        if self.job["kind"] == "bo":
            return self.search()
        if self.job["group"] == "Q5":
            return self.solve_factorial()
        return self.solve_v3()
