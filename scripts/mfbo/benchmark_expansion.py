"""Plan, read-only preflight, preparation and sequential Windows runner of the benchmark expansion (``bx1``).

Every job is one missing geometry x velocity key of ``campaign_v3``, solved by
the original campaign_v3 solve command (``mesh_study_case.py``) on the original
benchmark mesh, with ``--require-mesh`` and a data root inside its own attempt
under ``<sources>/bx1``. The extraction of that command also writes the
validation membrane export (``RO_VALIDATION_MEMBRANE=1``).

Commands::

    plan          WSL or Windows. Lists the jobs; reads nothing on disk.
    preflight     Read-only evidence and problems (campaign_v3, CAD, UDF, revisions,
                  validation roots, paths, disk).
    prepare       Seals the queue in a new, empty bx1 root (refuses any problem).
    run           --confirm-production. Before the trial review only ``--only b01``.
    review-trial  Read-only review of the trial; ``--approve`` records the approval.
    status        Job states.
    summarize     Summary CSV/JSON with accepted, quality-hold, failed and blocked keys apart.

``campaign_v3``, the CAD root and the validation roots are never written. A
confirmed license failure, a process of unproven ownership, an ambiguous
stage failure, a disk shortfall or any failed verification stops the queue.
"""

from __future__ import annotations

import argparse
import csv
import errno
import hashlib
import json
import math
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import time
import traceback
import uuid
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
for _path in (SCRIPTS, REPO):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from mfbo import job_queue  # noqa: E402
from mfbo.validation_20261216 import runner_lock, utc_now, verify_receipt  # noqa: E402
from mfbo.validation_worker import child_env, disk_check, process_watch, safe_copy, source_material_states  # noqa: E402
from ro import benchmark_expansion as bx  # noqa: E402
from ro.convergence_quality import convergence_class  # noqa: E402
from ro.infrastructure_failure import (  # noqa: E402
    AMBIGUOUS, classify_stage_failure, decode_output, stage_transcripts,
)
from ro.mesh_spec import read_git_head  # noqa: E402
from ro.process_ownership import cleanup_problem  # noqa: E402
from ro.report_binding import report_binding_status  # noqa: E402
from ro.solve_checkpoint import latest_checkpoint  # noqa: E402
from ro.solver_common import sha256_file  # noqa: E402
from ro.udf_patch import patch_case_udf  # noqa: E402
from ro.validation_analysis import response  # noqa: E402
from ro.validation_campaign import (  # noqa: E402
    PRESSURE, UDF, UDF_SHA, Blocked, DiskBlocked, InfrastructureBlocked, Unavailable, atomic_json, contained,
    number, queue_fingerprint, read_object, read_wide, source_pair, workspace,
)

DEFAULT_SOURCE = "C:/ro_data_mfbo"
DEFAULT_ROOT = f"{DEFAULT_SOURCE}/{bx.CAMPAIGN}"
QUEUE = "validation.queue.json"     # names membrane_leaf() requires
STATE = "validation.state.json"
REVIEW = "trial_review.json"
TERMINAL = {"completed", "failed"}
LAYOUT_TOL_M = 1e-9
# Replaced in tests; on Windows the OS-held validation lock plus the host lock.
LOCK = runner_lock


class StageFailed(RuntimeError):
    """The CFD stage ran Fluent and failed without an infrastructure cause."""

    failure_class = "cfd_stage"

    def __init__(self, message, signature=None):
        super().__init__(message)
        self.signature = signature


_ERROR_LINE = re.compile(r"error|exception|traceback|failed|failure|refus|diverg|abort|fatal", re.IGNORECASE)
_NORMALIZE = (
    (re.compile(r"[A-Za-z]:[\\/][^\s'\"]*|(?<![\w.])/[^\s'\"]+"), "<path>"),
    (re.compile(r"\b(?:P_p\d+_h\d+|M_c\d+|D\d{4}_a\d+|S_a\d+_l\d+|REF_empty|MFP_\w+)\b"), "<geo>"),
    (re.compile(r"\bu\d+p\d+_p\d+M\b"), "<run>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?|\d{8}T\d{6}Z"), "<time>"),
    (re.compile(r"\b(?:pid|PID)[ =:]*\d+"), "pid <n>"),
    (re.compile(r"\b[0-9a-f]{8,}\b"), "<hex>"),
    (re.compile(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"), "<n>"),
    (re.compile(r"\s+"), " "),
)


def failure_signature(mode, text):
    """A cause that stays the same across geometries, runs, times, PIDs and temporary paths."""
    lines = [l for l in (text or "").splitlines() if l.strip()]
    line = next((l for l in reversed(lines) if _ERROR_LINE.search(l)), lines[-1] if lines else "no output")
    for pattern, token in _NORMALIZE:
        line = pattern.sub(token, line)
    return f"{mode}: {line.strip()[:200]}"


# -- paths -------------------------------------------------------------------------
def host_paths(args):
    """``(root, source)`` on the Windows host. Only ``plan`` runs elsewhere."""
    if os.name != "nt":
        raise ValueError("Only the plan command runs on WSL. Execution requires Windows Python.")
    os.environ.pop("RO_PROCESS_SCAN", None)
    os.environ["PYFLUENT_PROJECT_ROOT"] = str(REPO)
    return checked_paths(args.root or DEFAULT_ROOT, args.sources)


def checked_paths(root_text, source_text):
    root = workspace(root_text, campaign=bx.CAMPAIGN)
    source = Path(source_text)
    if not source.is_absolute() or source.resolve() != source:
        raise ValueError(f"Source root must be canonical: {source}")
    if root.parent != source:
        raise ValueError(f"The {bx.CAMPAIGN} root must be a direct child of the source root {source}.")
    return root, source


def require_environment():
    if os.environ.get("RO_FLUENT_MPI", "intel").casefold() != "intel":
        raise Blocked("The benchmark requires the original Intel MPI setting (RO_FLUENT_MPI=intel).")
    if sha256_file(REPO / "udfs" / UDF) != UDF_SHA:
        raise Blocked(f"udfs/{UDF} is not the production UDF.")


# -- queue -------------------------------------------------------------------------
def inspect(root, source, args, *, sealed=None):
    return bx.preflight_inputs(
        source, root, include_sin=args.include_sin if sealed is None else sealed["include_sin"],
        reserve_gib=args.reserve_gib, hash_meshes=sealed is None, verify_final_hashes=args.verify_final_hashes,
        verify_receipt=verify_receipt, sealed_meshes=None if sealed is None else sealed["meshes"])


def print_preflight(inputs, free_gib, args):
    disk = inputs["disk"]
    report = dict(inputs, free_gib=free_gib, preferred_free_gib=args.preferred_free_gib,
                  passes_preferred_free=free_gib >= args.preferred_free_gib,
                  passes_need=free_gib >= disk["need_gib"])
    print("BENCHMARK_PREFLIGHT", json.dumps(report, ensure_ascii=False, default=str))
    for run, rows in inputs["execution_policy"]["existing_by_velocity"].items():
        for row in rows:
            print("POLICY", run, len(row["leaves"]), "leaves", json.dumps(row["policy"]), "heads",
                  [h[:7] for h in row["git_heads"]])
    for run, policy in inputs["execution_policy"]["planned"].items():
        print("POLICY planned", run, json.dumps(policy))
    for leaf, found in inputs["historical_variations"].items():
        for v in found["variations"]:
            print("VARIATION", leaf, v["rule"], json.dumps(v["existing"]), "planned", json.dumps(v["planned"]),
                  "iterations_run", found["execution"]["iterations_run"], found["execution"]["stop_reason"],
                  found["execution"]["convergence_quality"], "-", v["basis"])
    problems = list(inputs["problems"])
    if free_gib < args.preferred_free_gib:
        problems.append(f"{free_gib:.1f} GiB free, preferred {args.preferred_free_gib:g} GiB")
    if free_gib < disk["need_gib"]:
        problems.append(f"{free_gib:.1f} GiB free, need {disk['need_gib']:.1f} GiB (reserve, staged meshes, "
                        "retained finals and reports, largest transient solve, one failed retry)")
    for problem in problems:
        print("PROBLEM", problem)
    return problems


def free_gib(root):
    parent = next(p for p in (root, *root.parents) if p.is_dir())
    return shutil.disk_usage(parent).free / bx.GIB


def load_queue(root, source):
    queue = read_object(contained(root, root / QUEUE))
    given = queue.pop("fingerprint", None)
    if (not given or queue_fingerprint(queue) != given or queue.get("campaign_id") != bx.CAMPAIGN
            or queue.get("source_root") != str(source)):
        raise Blocked("Missing queue, altered configuration or source root mismatch.")
    jobs = bx.candidate_jobs(include_sin=queue["include_sin"])
    if queue["jobs"] != jobs or queue.get("trial") != bx.TRIAL_ID:
        raise Blocked("The sealed jobs differ from the benchmark plan.")
    return dict(queue, fingerprint=given)


def load_state(root, queue):
    state = read_object(contained(root, root / STATE)) or {"fingerprint": queue["fingerprint"], "jobs": {
        j["id"]: dict(id=j["id"], status="pending", attempts=[]) for j in queue["jobs"]}}
    if state["fingerprint"] != queue["fingerprint"] or set(state["jobs"]) != {j["id"] for j in queue["jobs"]}:
        raise Blocked("Queue/state identity mismatch.")
    return state


def trial_approved(root, queue, state):
    review = read_object(root / REVIEW)
    if not review:
        return False
    entry = state["jobs"].get(queue["trial"], {})
    result = root / entry.get("result", "") if entry.get("result") else None
    if (review.get("trial") != queue["trial"] or review.get("queue_fingerprint") != queue["fingerprint"]
            or result is None or not result.is_file() or sha256_file(result) != review.get("receipt_sha256")
            or review.get("approved") is not True):
        raise Blocked(f"The trial approval does not match the trial receipt: {root / REVIEW}")
    return True


# -- one job -----------------------------------------------------------------------
class BenchmarkJob:
    def __init__(self, root, source, queue, job, attempt, *, reserve_gib):
        self.root, self.source, self.queue, self.job = root, source, queue, job
        self.attempt = contained(root, attempt)
        self.data = self.attempt / "d"
        self.reserve_gib = reserve_gib
        self.sealed = queue["inputs"]
        self.leaf = bx.attempt_leaf(root, job, self.attempt.name)
        self.stages = read_object(self.attempt / "stages.json").get("stages", [])

    def safe(self, path):
        return contained(self.root, Path(path))

    def log(self, message):
        with self.safe(self.attempt / "attempt.log").open("a", encoding="utf-8") as stream:
            stream.write(f"{utc_now()} {message}\n")

    # staging
    def stage_mesh(self):
        """The sealed campaign_v3 mesh, copied once into bx1/models and hard-linked into the attempt."""
        j, mesh = self.job, self.sealed["meshes"][self.job["id"]]
        origin = bx.historical_path(self.source, self.source / mesh["directory"])
        model = self.safe(self.root / "models" / "meshes" / j["family"] / j["geo"] / j["mesh"])
        local = self.safe(self.data / "meshes" / j["family"] / j["geo"] / j["mesh"])
        files = {f"{j['geo']}_{j['mesh']}.msh.h5": mesh["mesh_sha256"], "manifest.json": mesh["manifest_sha256"],
                 "mesh_run_record.json": mesh["record_sha256"]}
        if mesh.get("log_sha256"):
            files[f"mesh_log_{j['mesh']}.txt"] = mesh["log_sha256"]
        for name, digest in files.items():
            safe_copy(self.root, origin / name, model / name, expected=digest)   # a copy, never a link
            if name.endswith(".msh.h5"):
                if os.path.samefile(origin / name, model / name):
                    raise Blocked(f"Staged mesh is the campaign_v3 file itself: {model / name}")
                read_only(model / name)
                link_read_only(self.root, model / name, local / name, digest)
            else:
                safe_copy(self.root, model / name, local / name, expected=digest)
        return local

    def mode(self):
        """fresh, extract (verified final pair), checkpoint (resume an interrupted solve) or verify."""
        if not self.leaf.exists():
            return "fresh"
        try:
            manifest, _, _ = source_pair(self.leaf)
        except Unavailable:
            manifest = read_object(self.leaf / "manifest.json")
            found = latest_checkpoint(self.leaf, self.job["geo"], self.job["run"])
            if (found and manifest.get("stop_reason") == "RUNNING" and not manifest.get("init_from")
                    and manifest.get("mesh_sha256") == self.sealed["meshes"][self.job["id"]]["mesh_sha256"]
                    and number(manifest.get("u_target_ms")) == float(self.job["velocity"])
                    and number(manifest.get("p_gauge_pa")) == PRESSURE):
                problems = bx.new_run_problems(self.sealed["settings"][self.job["id"]], manifest, complete=False)
                if problems:
                    raise Blocked(f"The checkpoint was not solved with this key's settings: {self.leaf}: "
                                  f"{problems}") from None
                return "checkpoint"
            raise Blocked(f"Attempt holds no verified final pair and no resumable checkpoint: {self.leaf}") from None
        self.preverify(manifest)
        if report_binding_status(self.leaf) == "bound" and (
                self.leaf / "post/reports/validation_membrane.npz").is_file():
            return "verify"
        return "extract"

    def preverify(self, manifest):
        """A saved final pair is only extracted again after its solve identity and settings are checked."""
        mismatches = bx.new_run_problems(self.sealed["settings"][self.job["id"]], manifest)
        if (manifest.get("stop_reason") in (None, "", "RUNNING") or manifest.get("init_from")
                or number(manifest.get("u_target_ms")) != float(self.job["velocity"]) or mismatches
                or (self.leaf / "BROKEN").exists()):
            raise Blocked(f"Saved final pair is not this key's verified solve: {self.leaf}: {mismatches}")

    # stage launch
    def launch(self, mode):
        argv = bx.study_argv(self.job, self.data, resume=mode in ("extract", "checkpoint"))
        env = child_env(os.environ, self.data)
        env["RO_VALIDATION_MEMBRANE"] = "1"
        number_ = len(self.stages) + 1
        log = self.safe(self.attempt / f"stage_{number_:02d}_{mode}.log")
        pre_existing = [p for p in self.leaf.glob("*_final.*.h5")] if mode == "extract" else []
        started, clock = time.time(), time.perf_counter()
        code, timed_out, error, cleanup = None, False, None, None
        watch = process_watch([self.data.as_posix(), str(self.data)])
        self.log(f"START {mode} {argv}")
        with log.open("ab") as out:
            try:
                watch.start()
                code, timed_out = job_queue._run_with_timeout(argv, timeout_s=None, on_start=watch.attach, cwd=REPO,
                                                              env=env, stdout=out, stderr=subprocess.STDOUT)
            except BaseException as exc:
                error = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                cleanup = watch.finish()
                self.stages.append(dict(mode=mode, argv=argv, log=str(log), returncode=code, timed_out=timed_out,
                                        started_utc=started, controller_wall_s=time.perf_counter() - clock,
                                        process_cleanup=cleanup, **({"error": error} if error else {})))
                atomic_json(self.attempt / "stages.json", {"stages": self.stages})
                self.log(f"END {mode} returncode={code} timed_out={timed_out}")
        problem = cleanup_problem(cleanup)
        if problem:
            raise InfrastructureBlocked(f"{self.job['id']} {mode}: {problem}. The queue is blocked; inspect the host "
                                        "before --resume.")
        code = 75 if timed_out else code
        if code == 0:
            return
        artifacts = [p for p in self.leaf.glob("*_final.*.h5") if p not in pre_existing]
        found = classify_stage_failure(stage_transcripts(self.data, since=started, extra=[log]), returncode=code,
                                       artifacts=artifacts)
        if found:
            found.update(job=self.job["id"], mode=mode, attempt=self.attempt.name, process_cleanup=cleanup,
                         controller_wall_s=self.stages[-1]["controller_wall_s"])
            atomic_json(self.attempt / "infrastructure_failure.json", found)
            hit = found["signatures"][0]
            raise InfrastructureBlocked(
                f"{self.job['id']} {mode} {found['kind']} license failure ({hit['signature']}): {hit['line']}. "
                "Nothing is recorded for this key; confirm the license, then --resume.",
                failure_class="infrastructure_ambiguous" if found["kind"] == AMBIGUOUS else "infrastructure")
        fluent = [p for p in stage_transcripts(self.leaf, since=started) if p.name.startswith(("fluent", "solver_log"))]
        if not fluent:
            atomic_json(self.attempt / "infrastructure_failure.json", dict(
                kind=AMBIGUOUS, source="no_fluent_output", job=self.job["id"], mode=mode, returncode=code,
                log=str(log), process_cleanup=cleanup))
            raise InfrastructureBlocked(
                f"{self.job['id']} {mode} exited {code} without Fluent output and without a confirmed cause; "
                f"see {log}. Review before --resume.", failure_class="infrastructure_ambiguous")
        signature = failure_signature(mode, decode_output(log.read_bytes()[-65536:]))
        raise StageFailed(f"{self.job['id']} {mode} exited {code} ({signature}); see {log}", signature)

    # verification
    def references(self):
        return [self.source / r["source_id"] for r in self.sealed["references"][self.job["id"]]]

    def verify(self, trial_materials=None):
        """Every check of the finished key; the receipt records each one."""
        j, leaf = self.job, self.leaf
        manifest, _, pair = source_pair(leaf)
        binding = report_binding_status(leaf)
        reports = leaf / "post/reports"
        required = ("summary_metrics_wide.csv", "extract_source.json", "raw_report_values.json",
                    "validation_membrane.npz", "validation_membrane.json")
        if binding != "bound" or not all((reports / f).is_file() for f in required):
            raise Blocked(f"Reports are not bound to the final pair or the membrane export is missing: {leaf} ({binding})")
        checks = []

        def check(name, ok, detail=None):
            checks.append(dict(name=name, ok=bool(ok), detail=detail))

        sealed_mesh = self.sealed["meshes"][j["id"]]["mesh_sha256"]
        check("identity", (manifest.get("geo_id"), manifest.get("mesh_id"), manifest.get("run_id"),
                           manifest.get("family")) == (j["geo"], j["mesh"], j["run"], j["family"]))
        check("velocity", number(manifest.get("u_target_ms")) == float(j["velocity"]), manifest.get("u_target_ms"))
        check("pressure", number(manifest.get("p_gauge_pa")) == PRESSURE, manifest.get("p_gauge_pa"))
        check("mesh_sha256", manifest.get("mesh_sha256") == sealed_mesh, manifest.get("mesh_sha256"))
        check("fresh_solve", not manifest.get("init_from") and number(manifest.get("iterations_run")),
              manifest.get("iterations_run"))
        check("git_head", manifest.get("git_head") == self.queue["git_head"], manifest.get("git_head"))
        master = (REPO / "udfs" / UDF).read_bytes()
        expected_udf = patch_case_udf(master, 0, float(j["velocity"]))
        case_udf = (leaf / UDF).read_bytes() if (leaf / UDF).is_file() else b""
        check("case_udf", case_udf == expected_udf, dict(case_sha256=sha256_file(leaf / UDF) if case_udf else None,
                                                         expected_sha256=hashlib.sha256(expected_udf).hexdigest()))
        history = (self.sealed["case_udf_by_velocity"]["by_velocity"].get(format(float(j["velocity"]), ".10g")) or {})
        check("case_udf_vs_existing_velocity", not history or set(history["digests"]) == {
            hashlib.sha256(case_udf).hexdigest()}, dict(velocity=j["velocity"], existing=history.get("digests"),
                                                        note=None if history else "no existing leaf at this velocity"))
        staged = self.data / "meshes" / j["family"] / j["geo"] / j["mesh"] / f"{j['geo']}_{j['mesh']}.msh.h5"
        check("staged_mesh_unchanged", staged.is_file() and sha256_file(staged) == sealed_mesh
              and not os.access(staged, os.W_OK), str(staged))
        settings = self.sealed["settings"][j["id"]]
        planned_problems = bx.new_run_problems(settings, manifest)
        check("settings_as_planned", not planned_problems, dict(problems=planned_problems,
                                                                recorded=bx.execution_record(manifest)))
        # The same comparison as preflight, and the same accepted variations as sealed.
        sealed_variations = {r["source_id"]: r["variations"] for r in settings["references"]}
        references = []
        for ref in self.references():
            name = ref.relative_to(self.source).as_posix()
            found = bx.compare_reference(settings, read_object(ref / "manifest.json"), new=manifest)
            if json.loads(json.dumps(found["variations"])) != sealed_variations.get(name):
                found["mismatches"].append("historical variations differ from the sealed queue")
            references.append(dict(source_id=name, **found))
        check("settings_vs_existing", references and not any(r["mismatches"] for r in references), references)
        materials, material_log = source_material_states(leaf)
        reference_materials, basis = None, None
        for ref in self.references():
            try:
                reference_materials, _ = source_material_states(ref)
                basis = ref.relative_to(self.source).as_posix()
                break
            except Blocked:
                continue
        if reference_materials is None and trial_materials is not None:
            reference_materials, basis = trial_materials, "approved trial"
        check("material_readbacks", reference_materials is not None and materials == reference_materials,
              dict(basis=basis, new=materials, reference=reference_materials))
        init = initialization_check(leaf, manifest, self.references(), [s["mode"] for s in self.stages],
                                    fresh_stage_logs=sorted(self.attempt.glob("stage_*_fresh.log")))
        check("initialization", init["ok"], init)
        raw = read_object(reports / "raw_report_values.json").get("derived_values", {})
        layout = self.layout_check(raw)
        check("window_layout", layout["ok"], layout)
        flow = self.flow_check(raw, manifest)
        check("inlet_flow_scaling", flow["ok"], flow)
        w = read_wide(leaf)
        gate = manifest.get("convergence_quality")
        export = read_object(reports / "validation_membrane.json")
        metrics = dict(
            response=response(w, valid=gate == "PASS"),
            bulk=dict(cup_massavg=number(w.get("c_b_cup_window_mol_m3")), midplane=number(w.get("c_b_window_mol_m3")),
                      window_cup_export=export.get("window_cup_mol_m3"),
                      window_midplane_export=export.get("window_midplane_mol_m3")),
            areas=npz_areas(reports / "validation_membrane.npz"),
            mass_balance_relative_error=manifest.get("mass_balance_relative_error"),
            continuity_final=manifest.get("continuity_final"),
            lmh_relative_difference=manifest.get("lmh_relative_difference"),
            qoi_drift={k: manifest.get(k) for k in ("monitor_trend_last500_lmh", "monitor_trend_last500_dp",
                                                     "monitor_trend_last100_lmh", "monitor_trend_last100_dp",
                                                     "monitor_trend_last100_cp")},
            convergence_quality=gate, convergence_quality_failures=manifest.get("convergence_quality_failures"),
            convergence_class=convergence_class(manifest), stop_reason=manifest.get("stop_reason"),
            iterations=manifest.get("iterations_run"))
        artifacts = {str(self.safe(reports / f)): sha256_file(reports / f) for f in required}
        artifacts[str(self.safe(leaf / UDF))] = sha256_file(leaf / UDF)
        for name in ("stages.json",):
            artifacts[str(self.safe(self.attempt / name))] = sha256_file(self.attempt / name)
        return dict(job=j, leaf=str(leaf), pair_sha256=list(pair), mesh_sha256=manifest.get("mesh_sha256"),
                    artifacts=artifacts, checks=checks, checks_passed=all(c["ok"] for c in checks),
                    quality="pass" if gate == "PASS" else "hold", metrics=metrics, materials=materials,
                    material_log=material_log, udf=dict(master_sha256=UDF_SHA, case_sha256=sha256_file(leaf / UDF)),
                    timing=dict(solver_wall_time_s=manifest.get("solver_wall_time_s"),
                                extraction_wall_time_s=manifest.get("extraction_wall_time_s"),
                                stages=[dict(mode=s["mode"], controller_wall_s=s["controller_wall_s"],
                                             returncode=s["returncode"]) for s in self.stages]),
                    modes=[s["mode"] for s in self.stages], extractor_revision=read_git_head(REPO))

    def layout_check(self, raw):
        """Window cells, crop and unit-cell boundaries from this extraction, against the existing leaves.

        The inlet buffer is never assumed to be one cell: the first window cell comes
        from the recorded spacer cells and the lead exclusion.
        """
        import numpy as np

        problems = []
        boundaries = raw.get("unit_cell_boundary_x_m") or []
        spacer = sorted(raw.get("spacer_cell_numbers") or [])
        lead, trail = raw.get("n_lead_excluded"), raw.get("n_trail_excluded") or 0
        export = read_object(self.leaf / "post/reports/validation_membrane.json")
        cells = export.get("evaluation_cells") or []
        if not boundaries or not spacer or lead is None or not cells:
            return dict(ok=False, problems=["raw report or export lacks boundaries, spacer cells, lead or cells"])
        expected = spacer[lead:len(spacer) - trail if trail else None]
        if cells != expected:
            problems.append(f"evaluation cells {cells} != spacer cells after lead/trail {expected}")
        if export.get("boundaries_m") != boundaries:
            problems.append("export boundaries differ from the raw report boundaries")
        crop_min, crop_max = boundaries[cells[0] - 1], boundaries[cells[-1]]
        manifest = read_object(self.leaf / "manifest.json")
        spacer_in = raw.get("spacer_x_in_m")
        if spacer_in is not None and manifest.get("excluded_length_m") is not None and abs(
                (crop_min - spacer_in) - manifest["excluded_length_m"]) > LAYOUT_TOL_M:
            problems.append(f"crop start {crop_min} - spacer start {spacer_in} != excluded length "
                            f"{manifest['excluded_length_m']}")
        if manifest.get("window_length_m") is not None and abs((crop_max - crop_min) - manifest["window_length_m"]) \
                > LAYOUT_TOL_M:
            problems.append(f"crop length {crop_max - crop_min} != window length {manifest['window_length_m']}")
        with np.load(self.leaf / "post/reports/validation_membrane.npz") as data:
            x = data["x"]
            if x.size == 0 or float(x.min()) < crop_min - LAYOUT_TOL_M or float(x.max()) > crop_max + LAYOUT_TOL_M:
                problems.append(f"exported faces outside the crop [{crop_min}, {crop_max}]")
        compared = []
        for ref in self.references():
            old = read_object(ref / "post/reports/raw_report_values.json").get("derived_values", {})
            for key in bx.RAW_LAYOUT_FIELDS:
                a, b = old.get(key), raw.get(key)
                if a is None or b is None:
                    continue
                if not bx.same_layout(a, b, LAYOUT_TOL_M):
                    problems.append(f"{key} differs from {ref.name}: {a} -> {b}")
            compared.append(ref.relative_to(self.source).as_posix())
        if not compared:
            problems.append("no existing leaf to compare the layout with")
        return dict(ok=not problems, problems=problems, crop_x_min_m=crop_min, crop_x_max_m=crop_max,
                    evaluation_cells=cells, n_lead_excluded=lead, n_trail_excluded=trail, compared_with=compared)

    def flow_check(self, raw, manifest):
        """Inlet mass flow scales with the target velocity against each existing leaf (same geometry and mesh)."""
        new = number(raw.get("m_in_with_sources"))
        rows = []
        for ref in self.references():
            old = number(read_object(ref / "post/reports/raw_report_values.json").get("derived_values", {})
                         .get("m_in_with_sources"))
            u_old = number(read_object(ref / "manifest.json").get("u_target_ms"))
            if None in (new, old, u_old) or old == 0:
                continue
            ratio = (abs(new) / abs(old)) / (float(self.job["velocity"]) / u_old)
            rows.append(dict(reference=ref.name, mass_flow_ratio_over_velocity_ratio=ratio,
                             ok=abs(ratio - 1) <= bx.FLOW_SCALING_TOLERANCE))
        return dict(ok=bool(rows) and all(r["ok"] for r in rows), rows=rows, m_in=new,
                    tolerance=bx.FLOW_SCALING_TOLERANCE)

    def run(self, trial_materials=None):
        self.attempt.mkdir(parents=True, exist_ok=True)
        self.stage_mesh()
        mode = self.mode()
        if mode != "verify":
            template = bx.template_path()
            sealed_template = self.sealed["template_case"]["sha256"]
            if not template.is_file() or sha256_file(template) != sealed_template:
                raise Blocked(f"Template case {template} changed after preparation (sealed {sealed_template}).")
            disk_check(self.root, self.reserve_gib, bx.job_stage_need_gib(self.sealed["disk"], self.job["id"]))
            job_queue.require_no_live_fluent(f"bx1 {self.job['id']} {mode}")
            self.launch(mode)
        if self.leaf.exists() and self.mode() != "verify":
            raise Blocked(f"The stage finished without bound reports and the membrane export: {self.leaf}")
        result = self.verify(trial_materials)
        atomic_json(self.attempt / "verification.json", result)
        if not result["checks_passed"]:
            failed = [c["name"] for c in result["checks"] if not c["ok"]]
            raise Blocked(f"{self.job['id']} post-run verification failed: {failed}; see "
                          f"{self.attempt / 'verification.json'}")
        return result


FRESH_MARKER = "Hybrid initialization completed."            # solver_code_260616.py, fresh solves only
REUSED_MARKERS = ("init_from: reading the source final data", "restart_continuation:", "checkpoint_resume:")


def _logs(leaf):
    """Every solver driver log of a leaf (attempt logs and preserved worker logs)."""
    names = ("*solver_attempt*.log", "solver_log_*.txt")
    return sorted({p for pattern in names for p in Path(leaf).glob(pattern) if p.is_file() and not p.is_symlink()})


def log_initialization(leaf):
    found = {"fresh": [], **{m: [] for m in REUSED_MARKERS}}
    for path in _logs(leaf):
        text = decode_output(path.read_bytes())
        if FRESH_MARKER in text:
            found["fresh"].append(path.name)
        for marker in REUSED_MARKERS:
            if marker in text:
                found[marker].append(path.name)
    return found


def initialization_check(leaf, manifest, references, modes, *, fresh_stage_logs=()):
    """The new solve started from a fresh hybrid initialization; nothing was copied in.

    Existing leaves are recorded as provenance only. Their logs can lack the fresh
    marker for reasons unrelated to how they started (a later continue or resume
    restarts the attempt-log numbering and overwrites ``*_solver_attempt1.log``), and
    two of them were initialised from another leaf; neither is compared with the new
    solve or makes it fail. The new leaf loses its line the same way when the runner
    resumes it from a checkpoint, so the attempt's own fresh stage logs, which carry the
    same solver output and are never overwritten, count as well.
    """
    new = log_initialization(leaf)
    new["fresh_stage_logs"] = [p.name for p in fresh_stage_logs if FRESH_MARKER in decode_output(p.read_bytes())]
    resumed = bool(new["checkpoint_resume:"])
    problems = []
    if not new["fresh"] and not new["fresh_stage_logs"]:
        problems.append(f"no '{FRESH_MARKER}' in any solver log of the new leaf or its fresh stage")
    if manifest.get("init_from") or new["init_from: reading the source final data"]:
        problems.append("the new solve read an initial field from another leaf")
    if new["restart_continuation:"]:
        problems.append("the new leaf was continued")
    if resumed and "checkpoint" not in modes:
        problems.append("a checkpoint resume the runner did not start")
    provenance = []
    for ref in references:
        m = read_object(ref / "manifest.json")
        logs = log_initialization(ref)
        provenance.append(dict(reference=ref.name, init_from=m.get("init_from") and str(m.get("init_from"))[:200],
                               fresh_marker_logs=logs["fresh"],
                               reused_marker_logs={k: v for k, v in logs.items() if k != "fresh" and v}))
    return dict(ok=not problems, problems=problems, new=new, checkpoint_resumed=resumed,
                existing_provenance=provenance)


def read_only(path):
    os.chmod(path, stat.S_IREAD)


def link_read_only(root, model, local, digest):
    """Hard-link the read-only staged mesh into the attempt (same file, so the same read-only attribute)."""
    contained(root, model)
    contained(root, local)
    if local.exists():
        if not os.path.samefile(model, local) and sha256_file(local) != digest:
            raise Blocked(f"Attempt mesh differs from the staged mesh: {local}")
    else:
        local.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(model, local)
        except PermissionError:   # a platform that refuses to link a read-only file
            os.chmod(model, stat.S_IREAD | stat.S_IWRITE)
            try:
                os.link(model, local)
            finally:
                read_only(model)
    if sha256_file(local) != digest:
        raise Blocked(f"Staged mesh SHA-256 changed: {local}")
    if os.access(local, os.W_OK):
        raise Blocked(f"Staged mesh is writable: {local}")


def npz_areas(path):
    import numpy as np

    with np.load(path) as data:
        area = np.where(np.isfinite(data["area"]), data["area"], 0.0)
        out = {"window_m2": float(area.sum())}
        for key in ("live_a", "live_b", "dead_a", "dead_b", "zero_cm", "positive_flux"):
            out[f"{key}_m2"] = float(area[data[key].astype(bool)].sum())
        out["faces"] = int(area.size)
    return out


# -- runner -------------------------------------------------------------------------
def attempt_for(root, entry, job):
    """The attempt this run uses: the last one while it holds usable work, else a new one.

    Usable work is a receipt, a final pair or a solver checkpoint. An attempt without
    any (a launch stopped by a license failure, a failed solve) stays as evidence and
    the key starts again in a new attempt; nothing is deleted.
    """
    if not entry["attempts"]:
        return new_attempt(root, entry, job)
    last = contained(root, root / entry["attempts"][-1]["directory"])
    leaf = bx.attempt_leaf(root, job, last.name)
    finals = all((leaf / f"{job['geo']}_{job['run']}_final.{e}.h5").is_file() for e in ("cas", "dat"))
    if ((last / "result.json").is_file() or finals
            or (leaf.is_dir() and latest_checkpoint(leaf, job["geo"], job["run"]) is not None)):
        return last
    if entry["status"] == "pending" and not any(last.iterdir()):
        return last
    return new_attempt(root, entry, job)


def new_attempt(root, entry, job):
    name = f"a{len(entry['attempts']) + 1:02d}"
    directory = contained(root, root / "jobs" / job["id"] / name)
    directory.mkdir(parents=True, exist_ok=False)
    entry["attempts"].append(dict(attempt=name, directory=directory.relative_to(root).as_posix(),
                                  started_at=utc_now()))
    return directory


def trial_material_states(root, state, queue):
    entry = state["jobs"].get(queue["trial"], {})
    if entry.get("status") != "completed" or not entry.get("result"):
        return None
    return read_object(root / entry["result"]).get("materials")


def record_failure(state, job_id, signature):
    """Count consecutive execution failures; at the limit the whole queue is blocked. True when blocked.

    The streak lives in the state file, so a restart or ``--resume`` keeps it; only a
    finished, verified solve resets it. License failures and processes of unproven
    ownership never reach this: they block at the first occurrence.
    """
    streak = state.setdefault("failure_streak", dict(count=0, failures=[]))
    streak["count"] += 1
    streak["failures"].append(dict(job=job_id, signature=signature, at=utc_now()))
    recent = [f["signature"] for f in streak["failures"][-bx.FAILURE_STREAK_LIMIT:]]
    if streak["count"] < bx.FAILURE_STREAK_LIMIT:
        return False
    same = len(set(recent)) == 1
    state["queue_block"] = dict(
        reason=f"{streak['count']} consecutive execution failures"
               + (f" with the same cause ({recent[0]})" if same else f" with different causes {recent}"),
        same_cause=same, at=utc_now(), jobs=[f["job"] for f in streak["failures"][-bx.FAILURE_STREAK_LIMIT:]])
    print(f"QUEUE BLOCKED: {state['queue_block']['reason']}", flush=True)
    return True


def run_queue(root, source, queue, args):
    state_file = contained(root, root / STATE)
    state = load_state(root, queue)
    if queue["git_head"] != read_git_head(REPO):
        raise Blocked("Workspace revision differs from the sealed queue.")
    approved = trial_approved(root, queue, state)
    ids = [j["id"] for j in queue["jobs"]]
    only = list(dict.fromkeys(args.only or []))
    if set(only) - set(ids):
        raise ValueError(f"--only names jobs outside the queue: {sorted(set(only) - set(ids))}")
    if not approved and only != [queue["trial"]]:
        raise Blocked(f"Run the single trial first (--only {queue['trial']}), then review-trial --approve.")
    if state.get("queue_block"):
        if not args.resume:
            raise Blocked(f"Queue blocked: {state['queue_block']['reason']}. Check the host and the failed keys, "
                          "then --resume (the failure streak is kept).")
        state.setdefault("queue_block_history", []).append({**state.pop("queue_block"), "resumed_at": utc_now()})
        atomic_json(state_file, state)
    errors = False
    with LOCK(root, "benchmark"):
        if not any(e["attempts"] for e in state["jobs"].values()):
            disk_check(root, args.preferred_free_gib)
        for j in queue["jobs"]:
            entry = state["jobs"][j["id"]]
            if only and j["id"] not in only:
                continue
            if (root / "STOP").is_file():
                print("STOP file observed before next job.")
                break
            if entry["status"] == "completed":
                try:
                    verify_receipt(root, read_object(contained(root, root / entry["result"])))
                except (OSError, Blocked, Unavailable) as exc:
                    entry.update(status="blocked", reason=str(exc), failure_class="receipt")
                    atomic_json(state_file, state)
                    errors = True
                    break
                continue
            if entry["status"] == "failed" and args.retry_job != j["id"]:
                errors = True
                continue
            if entry["status"] in ("running", "interrupted"):
                entry["status"] = "interrupted"
                atomic_json(state_file, state)
                if not args.resume:
                    raise Blocked("Interrupted queue. Use explicit --resume after host checks.")
            if entry["status"] == "blocked" and not args.resume:
                errors = True
                break
            if args.retry_job == j["id"] and not args.resume:
                raise ValueError("--retry-job requires --resume.")
            directory = attempt_for(root, entry, j)
            result_path = contained(root, directory / "result.json")
            entry.update(status="running", attempt=directory.name, reason=None, failure_class=None)
            atomic_json(state_file, state)
            print(f"JOB {j['id']} {j['geo']} {j['velocity']} {j['mesh']} {directory.name} {utc_now()}", flush=True)
            try:
                disk_check(root, args.reserve_gib)
                if result_path.is_file():
                    result = read_object(result_path)
                    verify_receipt(root, result)
                else:
                    atomic_json(directory / "attempt_manifest.json", dict(
                        campaign_id=bx.CAMPAIGN, job=j, attempt=directory.name, git_head=read_git_head(REPO),
                        udf_source_sha256=UDF_SHA, python=sys.version, host=platform.node(),
                        source_root=str(source), started_at=utc_now()))
                    started = time.time()
                    result = BenchmarkJob(root, source, queue, j, directory, reserve_gib=args.reserve_gib).run(
                        trial_material_states(root, state, queue))
                    result["wall_time_s"] = time.time() - started
                    result["copied_final_cleanup"] = False
                    atomic_json(result_path, result)
                entry.update(status="completed", result=result_path.relative_to(root).as_posix(),
                             quality=result["quality"])
                # A finished, verified solve ends a failure streak (a quality hold is a finished solve).
                if state.get("failure_streak", {}).get("count"):
                    state.setdefault("failure_streak_history", []).append(
                        {**state["failure_streak"], "reset_by": j["id"], "at": utc_now()})
                state["failure_streak"] = dict(count=0, failures=[])
                print(f"COMPLETED {j['id']} quality={result['quality']} "
                      f"dp={result['metrics']['response']['pressure_gradient_pa_per_m']}", flush=True)
            except DiskBlocked as exc:
                entry.update(status="blocked", reason=str(exc), failure_class="disk")
                errors = True
                print(f"BLOCKED {j['id']}: {exc}")
                break
            except (InfrastructureBlocked, job_queue.QueueError) as exc:
                entry.update(status="blocked", reason=str(exc),
                             failure_class=getattr(exc, "failure_class", "infrastructure"))
                errors = True
                print(f"BLOCKED {j['id']} ({entry['failure_class']}): {exc}")
                break
            except StageFailed as exc:
                entry.update(status="failed", reason=str(exc), failure_class=exc.failure_class,
                             failure_signature=exc.signature)
                errors = True
                print(f"FAILED {j['id']}: {exc}")
                if record_failure(state, j["id"], exc.signature):
                    break
            except (Blocked, Unavailable) as exc:
                entry.update(status="blocked", reason=str(exc), failure_class=getattr(exc, "failure_class", None)
                             or "verification")
                errors = True
                print(f"BLOCKED {j['id']}: {exc}")
                break
            except (Exception, KeyboardInterrupt) as exc:
                out_of_space = isinstance(exc, OSError) and (
                    exc.errno == errno.ENOSPC or getattr(exc, "winerror", 0) == 112)
                entry.update(status="interrupted" if isinstance(exc, KeyboardInterrupt) else
                             "blocked" if out_of_space else "failed", reason=f"{type(exc).__name__}: {exc}",
                             failure_class="disk" if out_of_space else "controller_error")
                with (directory / "errors.log").open("a", encoding="utf-8") as handle:
                    handle.write(traceback.format_exc())
                errors = True
                print(f"{entry['status'].upper()} {j['id']} ({entry['failure_class']}): {entry['reason']}", flush=True)
                if entry["status"] == "failed":
                    record_failure(state, j["id"], failure_signature("controller", f"{type(exc).__name__}: {exc}"))
                break
            finally:
                entry.setdefault("history", []).append(dict(attempt=directory.name, status=entry["status"],
                                                            at=utc_now(), failure_class=entry.get("failure_class")))
                atomic_json(state_file, state)
                summarize(root, source, queue, state)
            if not approved:
                break   # the trial never continues to another key
    return 2 if errors else 0


# -- review and summary -------------------------------------------------------------
def existing_points(source, queue):
    rows = []
    geos = {j["geo"] for j in queue["jobs"]}
    scan = bx.scan_campaign(source)
    for leaf in scan["leaves"]:
        if leaf["geo"] in geos and leaf["status"] == "complete" and leaf["mesh"] in bx.BENCHMARK_MESHES:
            w = read_wide(source / leaf["source_id"])
            rows.append(dict(geo=leaf["geo"], run=leaf["run"], dp=number(w.get("pressure_drop_spacer_per_m")),
                             gate=leaf["gate"], origin="campaign_v3"))
    return rows


def new_points(root, queue, state):
    rows = []
    for j in queue["jobs"]:
        entry = state["jobs"][j["id"]]
        if entry.get("status") == "completed" and entry.get("result"):
            r = read_object(root / entry["result"])
            rows.append(dict(geo=j["geo"], run=j["run"], dp=r["metrics"]["response"]["pressure_gradient_pa_per_m"],
                             gate=r["metrics"]["convergence_quality"], origin=bx.CAMPAIGN))
    return rows


def review_trial(root, source, queue, state, *, approve):
    trial = queue["trial"]
    entry = state["jobs"][trial]
    if entry.get("status") != "completed" or not entry.get("result"):
        raise Blocked(f"Trial {trial} is {entry.get('status')}; it must be completed before review.")
    path = contained(root, root / entry["result"])
    result = read_object(path)
    verify_receipt(root, result)
    job = next(j for j in queue["jobs"] if j["id"] == trial)
    brackets = bx.interpolation_brackets(
        [p for p in existing_points(source, queue) if p["geo"] == job["geo"]],
        [p for p in new_points(root, queue, state) if p["geo"] == job["geo"]])
    problems = [f"check {c['name']} failed" for c in result["checks"] if not c["ok"]]
    if result["quality"] != "pass":
        problems.append(f"trial quality is {result['metrics']['convergence_quality']}, not PASS")
    report = dict(trial=trial, job=job, receipt=str(path), receipt_sha256=sha256_file(path), quality=result["quality"],
                  metrics=result["metrics"], checks=result["checks"], timing=result["timing"],
                  interpolation=brackets.get(job["geo"]), problems=problems)
    print("TRIAL_REVIEW", json.dumps(report, ensure_ascii=False, default=str))
    if problems:
        for problem in problems:
            print("PROBLEM", problem)
        return 1
    if approve:
        if (root / REVIEW).exists():
            raise Blocked(f"Refusing to overwrite {root / REVIEW}")
        atomic_json(root / REVIEW, dict(trial=trial, approved=True, approved_at=utc_now(), receipt=str(path),
                                        receipt_sha256=report["receipt_sha256"], queue_fingerprint=queue["fingerprint"],
                                        git_head=read_git_head(REPO), host=platform.node()))
        print("TRIAL_APPROVED", root / REVIEW)
    return 0


def summarize(root, source, queue, state):
    rows = []
    for j in queue["jobs"]:
        entry = state["jobs"][j["id"]]
        row = dict(job_id=j["id"], order=j["order"], group=j["group"], family=j["family"], geo=j["geo"],
                   u_m_s=j["velocity"], mesh=j["mesh"], run=j["run"], status=entry.get("status"),
                   category=None, attempt=entry.get("attempt"), failure_class=entry.get("failure_class"),
                   reason=entry.get("reason"), result_path=entry.get("result"))
        if entry.get("status") == "completed" and entry.get("result"):
            r = read_object(root / entry["result"])
            m = r["metrics"]
            row.update(category="accepted" if r["quality"] == "pass" else "quality_hold",
                       convergence_quality=m["convergence_quality"], stop_reason=m["stop_reason"],
                       iterations=m["iterations"], **{k: v for k, v in m["response"].items() if k not in ("cp", "constraints")},
                       **{f"cp_{k}_excess": v for k, v in m["response"]["cp"].items()},
                       c_b_cup=m["bulk"]["cup_massavg"], c_b_midplane=m["bulk"]["midplane"],
                       **{f"area_{k}": v for k, v in m["areas"].items()},
                       mass_balance_relative_error=m["mass_balance_relative_error"],
                       continuity_final=m["continuity_final"], lmh_relative_difference=m["lmh_relative_difference"],
                       **{k: v for k, v in m["qoi_drift"].items()}, solver_wall_time_s=r["timing"]["solver_wall_time_s"],
                       extraction_wall_time_s=r["timing"]["extraction_wall_time_s"], pair_sha256=r["pair_sha256"])
        else:
            row["category"] = {"failed": "failed", "blocked": "blocked"}.get(entry.get("status"), "pending")
        rows.append(row)
    fields = list(dict.fromkeys(k for row in rows for k in row))
    path = contained(root, root / "benchmark_expansion_summary.csv")
    tmp = path.with_name(f"{path.name}.tmp_{uuid.uuid4().hex[:8]}")
    with tmp.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows({k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in row.items()}
                         for row in rows)
    os.replace(tmp, path)
    categories = {}
    for row in rows:
        categories.setdefault(row["category"], []).append(row["job_id"])
    atomic_json(contained(root, root / "benchmark_expansion_summary.json"), dict(
        campaign=bx.CAMPAIGN, generated_at=utc_now(), categories=categories,
        quality_hold_note="completed solves below the acceptance gate: kept apart, never retried automatically",
        interpolation_note="a geometry is interpolable at 25 kPa/m only when PASS points measured below and above "
                           "exist; see review-trial and the brackets below",
        brackets=bx.interpolation_brackets([], new_points(root, queue, state))))
    return rows


# -- CLI -------------------------------------------------------------------------------
def parser():
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("command", choices=("plan", "preflight", "prepare", "run", "review-trial", "status", "summarize"))
    cli.add_argument("--root")
    cli.add_argument("--sources", default=DEFAULT_SOURCE)
    cli.add_argument("--include-sin", action="store_true", help="Also plan the 24 sinusoidal keys (default: excluded).")
    cli.add_argument("--reserve-gib", type=float, default=80)
    cli.add_argument("--preferred-free-gib", type=float, default=100)
    cli.add_argument("--verify-final-hashes", action="store_true",
                     help="preflight: also hash every existing campaign_v3 final pair (slow).")
    cli.add_argument("--only", action="append", metavar="JOB_ID")
    cli.add_argument("--resume", action="store_true")
    cli.add_argument("--retry-job", metavar="JOB_ID")
    cli.add_argument("--confirm-production", action="store_true")
    cli.add_argument("--approve", action="store_true", help="review-trial: record the approval when every check passed.")
    return cli


def main(argv=None, *, paths=host_paths):
    args = parser().parse_args(argv)
    if (not math.isfinite(args.reserve_gib) or not math.isfinite(args.preferred_free_gib)
            or not 0 <= args.reserve_gib < args.preferred_free_gib):
        raise ValueError("Disk budgets must be finite, with 0 <= reserve < preferred.")
    if args.command == "plan":
        jobs = bx.candidate_jobs(include_sin=args.include_sin)
        print(f"{bx.CAMPAIGN}: {len(jobs)} keys{' (with sinusoidal)' if args.include_sin else ' (sinusoidal excluded)'}"
              f"; trial {bx.TRIAL_ID}; estimated {sum(j['audit_hours'] for j in jobs):.1f} h")
        for j in jobs:
            print(j["id"], j["group"], j["family"], j["geo"], j["velocity"], j["run"], j["mesh"],
                  f"{j['audit_hours']:.3f}h", f"{j['audit_pair_gib']:.3f}GiB", "TRIAL" if j["trial"] else "")
        return 0
    root, source = paths(args)
    if args.command in ("preflight", "prepare"):
        require_environment()
        job_queue.require_no_live_fluent("benchmark expansion preflight")
        inputs = inspect(root, source, args)
        problems = print_preflight(inputs, free_gib(root), args)
        if args.command == "preflight":
            return 1 if problems else 0
        if problems:
            raise Blocked(f"{len(problems)} problem(s); nothing prepared.")
        if root.exists() and any(root.iterdir()):
            raise Blocked(f"{bx.CAMPAIGN} requires an unused output root: {root}")
        root.mkdir(exist_ok=True)
        queue = dict(schema_version=1, campaign_id=bx.CAMPAIGN, created_at=utc_now(), git_head=read_git_head(REPO),
                     source_root=str(source), include_sin=args.include_sin, trial=bx.TRIAL_ID,
                     jobs=bx.candidate_jobs(include_sin=args.include_sin), inputs=inputs)
        atomic_json(contained(root, root / QUEUE), dict(queue, fingerprint=queue_fingerprint(queue)))
        print("PREPARED", root / QUEUE, len(queue["jobs"]), "jobs")
        return 0
    queue = load_queue(root, source)
    state = load_state(root, queue)
    if args.command == "status":
        approved = (root / REVIEW).is_file()
        print(f"trial {queue['trial']} approved={approved}")
        streak = state.get("failure_streak") or {}
        print(f"failure_streak={streak.get('count', 0)} queue_block={state.get('queue_block')}")
        for j in queue["jobs"]:
            e = state["jobs"][j["id"]]
            print(j["id"], j["geo"], j["velocity"], j["mesh"], e.get("status"), e.get("quality") or "",
                  e.get("attempt") or "", e.get("failure_class") or "", e.get("reason") or "")
        return 0
    if args.command == "summarize":
        with LOCK(root, "summary"):
            summarize(root, source, queue, state)
        return 0
    if args.command == "review-trial":
        with LOCK(root, "review"):
            return review_trial(root, source, queue, state, approve=args.approve)
    if not args.confirm_production:
        raise Blocked("Production launch requires --confirm-production.")
    require_environment()
    current = inspect(root, source, args, sealed=queue["inputs"])
    if current["problems"] or bx.stable(current) != bx.stable(queue["inputs"]):
        changed = [k for k in bx.stable(current) if bx.stable(current)[k] != bx.stable(queue["inputs"]).get(k)]
        raise Blocked(f"Benchmark evidence changed after preparation: {changed} {current['problems'][:5]}")
    return run_queue(root, source, queue, args)


def entry(argv=None):
    try:
        return main(argv)
    except (Blocked, Unavailable, OSError, ValueError, job_queue.QueueError) as exc:
        print(f"BENCHMARK: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(entry())
