"""Run the 16-job recovery with the code of f0f17cf, the revision running on Windows.

Usage: python f0f17cf_recovery_driver.py <f0f17cf checkout> <source root>

Every module, including the e2e test helpers, is imported from the checkout, so
the stage queues, state, attempt manifests, ``phases.json``, ``resolved_settings.json``,
``initialization.json``, ``native.json``/``native.csv``, ``m/shared_mesh.json``,
the Q1 CAD staging, the R01 restaging and receipts are written by f0f17cf itself.

Only what needs Fluent, Discovery or the Windows host is replaced, at the lowest
boundary the worker calls:
- meshing (``mesh_study_case.launch_meshing``; the Q5 mesher via the e2e host)
  and the reusable-mesh/CAD-parity checks that inspect real Fluent meshes;
- the solver child (``solve_campaign_case.launch_solver`` and the Q5
  ``solve_mfbo_case.py`` launch). The stand-in writes the run manifest with the
  real solver's own functions (``build_run_manifest_payload``, ``write_run_manifest``,
  ``copy_and_patch_udf_to_case_folder``, ``stamp_run_manifest_final_artifact_hashes``)
  from the settings the worker passed;
- the report worker child (``_common.launch_extract``): f0f17cf's guard, which
  refuses every leaf outside ``validation_20261216`` before Fluent, writing the
  extract attempt log where ``run_extract_attempts`` writes it.

The 2026-12-26 license outage is reproduced for the seed-3 searches (Jobs 30
and 31): every Fluent stage child of those searches writes the transcript lines
the Windows run recorded and exits 1. f0f17cf records each one as a failed
design observation and keeps proposing candidates, as it did on Windows.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import types

CHECKOUT, SOURCE = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
for part in ("tests", "scripts", "src", ""):
    sys.path.insert(0, str(CHECKOUT / part))
os.chdir(CHECKOUT)
os.environ["PYFLUENT_PROJECT_ROOT"] = str(CHECKOUT)

import pytest  # noqa: E402

from mfbo import job_queue, mesh_study_case, solve_campaign_case  # noqa: E402
from mfbo import validation_20261216 as cli, validation_recovery as orchestrator, validation_worker as worker  # noqa: E402
from ro.manifest import update_run_manifest_fields, write_run_manifest  # noqa: E402
from ro.paths import using_data_root  # noqa: E402
from ro.solver_common import make_base_case_name, sha256_file  # noqa: E402
from ro.validation_campaign import (  # noqa: E402
    CAMPAIGN, INIT_SOURCE_VELOCITIES, PRESSURE, RECOVERY_CAMPAIGN, STANDARD, UDF, atomic_json, read_object,
)
import solver_code_260616 as solver  # noqa: E402
from test_validation_recovery_e2e import Host, build_source, touch, write_reports  # noqa: E402

HEAD = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=CHECKOUT, text=True).strip()
GUARD = "Validation membrane export requires an isolated validation leaf."
LICENSE_OUTAGE = ("Connected License Server List: <Shared_Web_License_Server>\n"
                  "Unexpected license problem; exiting.\n")
OUTAGE_JOBS = ("30", "31")
MASTER = CHECKOUT / "udfs" / UDF


def run_config(settings):
    spec = importlib.util.spec_from_file_location("active_run_config", CHECKOUT / "configs/run_config.py")
    cfg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cfg)
    cfg.apply_run_config_overrides(cfg, settings)
    return cfg


def solved_leaf(settings, data_root, leaf, *, stop_reason, seconds, iterations):
    """A finished leaf as solver_code_260616 writes it, without Fluent."""
    cfg = run_config(settings)
    family, geo, mesh = cfg.family, cfg.geo_id, cfg.mesh_id
    with using_data_root(data_root):
        payload = solver.build_run_manifest_payload(
            cfg, read_object(Path(data_root) / "meshes" / family / geo / mesh / "manifest.json"))
        if getattr(cfg, "init_from", None) is not None:
            payload[solver.INIT_FROM_FIELD] = solver.init_from_manifest_record(cfg.init_from)
        leaf.mkdir(parents=True, exist_ok=True)
        write_run_manifest(leaf, payload)
        solver.copy_and_patch_udf_to_case_folder(str(MASTER), str(leaf / UDF), 0, cfg.inlet_velocity_value)
        files = [touch(leaf / f"{geo}_{cfg.run_id}_final.{ext}.h5", f"{leaf}:{ext}".encode()) for ext in ("cas", "dat")]
        update_run_manifest_fields(leaf, {"stop_reason": stop_reason, "iterations_run": iterations,
                                          "u_mean_ms": cfg.inlet_velocity_value / 1.005, "solver_wall_time_s": seconds})
        solver.stamp_run_manifest_final_artifact_hashes(leaf, *files)
    return read_object(leaf / "manifest.json")


def initialization_sources():
    """The 0.15 / 0.25 m/s benchmark finals, their mesh, CAD and material readbacks."""
    family, geo = "diamond", "D2450_a45"
    mesh_dir = SOURCE / "campaign_v3/meshes" / family / geo / STANDARD
    mesh_file = touch(mesh_dir / f"{geo}_{STANDARD}.msh.h5", b"benchmark mesh")
    atomic_json(mesh_dir / "manifest.json", dict(mesh_sha256=sha256_file(mesh_file), geo_id=geo, mesh_id=STANDARD))
    touch(SOURCE / "geometries_pmdb" / family / f"{geo}.pmdb", b"benchmark CAD")
    job = next(j for j in cli.initialization_recovery_plan(read_object(cli.FIDELITY)) if j["id"] == "17A")
    template = worker.Worker.__new__(worker.Worker)
    template.smoke = False
    for jid, velocity in INIT_SOURCE_VELOCITIES.items():
        settings = template.v3_templates(job)[1]
        run = make_base_case_name(velocity, PRESSURE)
        settings.update(inlet_velocity_value=velocity, run_id=run, case_name=run, git_head=HEAD)
        data = SOURCE / "campaign_v3"
        leaf = data / "runs" / family / geo / STANDARD / run
        solved_leaf(settings, data, leaf, stop_reason="residual_converged", seconds=5000.0, iterations=1500)
        manifest = read_object(leaf / "manifest.json")
        atomic_json(leaf / "manifest.json", dict(manifest, convergence_quality="PASS"))
        log = leaf / f"{geo}_{run}__solver_attempt1.log"
        log.write_text("".join(f"Mixture {k} state:\n{{'option': 'constant', 'value': 1.0}}\n"
                               for k in ("density", "viscosity", "mass diffusivity")), encoding="utf-8")
        atomic_json(leaf / "solver_retry_record.json", {"attempt_logs": [str(log)]})


def mesh_stand_in(mesh_setup, model, canonical_mesh, mesh, retries):
    geo = mesh_setup.get("geo_id") or Path(canonical_mesh).parent.name
    canonical_mesh = Path(canonical_mesh)
    mesh_file = touch(canonical_mesh / f"{geo}_{mesh}.msh.h5", f"mesh {geo}".encode())
    atomic_json(canonical_mesh / "manifest.json", dict(mesh_sha256=sha256_file(mesh_file), geo_id=geo, mesh_id=mesh,
                                                       mesh_wall_time_s=900.0))
    return subprocess.CompletedProcess([], 0)


def solver_stand_in(settings, data_root, run_directory, *, geo_id, mesh_id, run_id, max_retries, settle_s):
    solved_leaf(settings, data_root, Path(run_directory), stop_reason="residual_converged", seconds=5400.0,
                iterations=1400)
    return subprocess.CompletedProcess([], 0)


def extract_stand_in(data_root, run_directory, case, *, geo_id, mesh_id, run_id, extra_argv=None, **kwargs):
    from batch_report_extract import extract_attempt_log_path

    leaf = Path(run_directory)
    log = extract_attempt_log_path(leaf, geo_id, mesh_id, run_id, 1)
    if os.environ.get("RO_VALIDATION_MEMBRANE") == "1" and \
            next((p for p in leaf.absolute().parents if p.name == CAMPAIGN), None) is None:
        log.write_text(f"Traceback (most recent call last):\nValueError: {GUARD}\n", encoding="utf-8")
        return subprocess.CompletedProcess([], 1)
    raise AssertionError(f"f0f17cf extracted a recovery leaf: {leaf}")


def main():
    mp = pytest.MonkeyPatch()
    w = worker.Worker
    real = {name: getattr(w, name) for name in ("extract", "solve_v3", "inspect_initialization", "launch")}
    production = build_source(SOURCE, mp)
    initialization_sources()
    scripts = types.SimpleNamespace(job_queue=job_queue, cli=cli, orchestrator=orchestrator, worker=worker)
    host = Host(scripts, mp, SOURCE.parent)
    host.interrupts.update(Q5=0, Q6=0)
    for name in ("extract", "solve_v3", "inspect_initialization"):
        mp.setattr(w, name, real[name])
    host_launch = w.launch

    def launch(self, script, args, **kwargs):
        if script.endswith("solve_mfbo_case.py"):
            j = self.job
            leaf = self.data / "runs/pillar" / j["geo"] / j["mesh"] / j["run"]
            settings = dict(family="pillar", geo_id=j["geo"], geo_name=j["geo"], mesh_id=j["mesh"], run_id=j["run"],
                            case_name=j["run"], inlet_velocity_value=0.2, outlet_gauge_pressure=PRESSURE,
                            use_inlet_velocity_profile=True)
            stop = "hf_monitor_stable" if j["run"].endswith("hfm") else "lf_monitor_stable"
            solved_leaf(settings, self.data, leaf, stop_reason=stop, seconds=60.0, iterations=300)
            write_reports(leaf)   # the native extraction of solve_mfbo_case.py: no membrane export
            for ext in ("json", "npz"):
                (leaf / "post/reports" / f"validation_membrane.{ext}").unlink()
            atomic_json(leaf / "manifest.json", dict(read_object(leaf / "manifest.json"), convergence_quality="PASS",
                        extraction_wall_time_s=12.0, continuity_final=5e-6))
            return
        return host_launch(self, script, args, **kwargs)

    mp.setattr(w, "launch", launch)
    healthy = host.children

    def outage(argv, **kwargs):
        data_root = Path(argv[argv.index("--data-root") + 1]).as_posix()
        if any(f"/bo/{jid}/" in data_root for jid in OUTAGE_JOBS):
            kwargs["stdout"].write(LICENSE_OUTAGE.encode())
            return 1, False
        return healthy(argv, **kwargs)

    mp.setattr(job_queue, "_run_with_timeout", outage)
    mp.setattr(worker._common, "launch_extract", extract_stand_in)
    mp.setattr(mesh_study_case, "launch_meshing", mesh_stand_in)
    mp.setattr(mesh_study_case, "require_reusable_mesh", lambda *a, **k: None)
    mp.setattr(mesh_study_case, "require_converted_pmdb",
               lambda root, family, geo: Path(root) / family / f"{geo}.pmdb")
    mp.setattr(mesh_study_case, "require_passed_parity", lambda *a, **k: None)
    mp.setattr(solve_campaign_case, "launch_solver", solver_stand_in)
    root = SOURCE / RECOVERY_CAMPAIGN
    common = ["--root", str(root), "--sources", str(SOURCE), "--reserve-gib", "0",
              "--stage-start-free-gib", "1", "--preferred-free-gib", "0"]
    codes = [orchestrator.main(["preflight", *common]), orchestrator.main(["prepare", *common]),
             orchestrator.main(["run", *common, "--confirm-production"])]
    states = {}
    for stage in orchestrator.recovery.STAGES:
        jobs = read_object(SOURCE / stage["campaign"] / "validation.state.json").get("jobs", {})
        states.update({jid: {k: e.get(k) for k in ("status", "reason", "failure_class")} for jid, e in jobs.items()})
    print("F0F17CF_RECOVERY " + json.dumps(dict(head=HEAD, codes=codes, states=states,
                                                production=str(production))))


if __name__ == "__main__":
    main()
