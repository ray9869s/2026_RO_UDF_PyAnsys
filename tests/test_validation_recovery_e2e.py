"""End to end through the recovery orchestrator ``main()`` on one synthetic workspace.

plan -> preflight -> prepare -> sealed plan reload -> run --confirm-production
-> status -> interrupted -> refused without --resume -> --resume -> combine.

Real code paths: both CLIs' ``main``, ``evidence``, plan construction, ``atomic_json``
and reload, every stage's preflight/prepare/run, queue fingerprints and Git HEAD
checks, ``runner_lock``, ``run_queue``, receipts, ``combine-q5``, ``combine`` and
``summarize``. Q1 CAD staging, Q5 factorial, R01 restaging and the Q6 searches
(real BO policy, transactional history, receipts and aggregation) run in the real
worker.

Replaced, because they need the Windows host, Discovery or Fluent:
- ``os.name`` in the two CLIs (Windows-only guard), ``msvcrt`` (by ``flock``),
  ``process_identity`` (PowerShell), the live-Fluent scan and disk checks;
- the child-process boundary: ``Worker.launch``/``Worker.extract`` for Q5 and R01,
  ``job_queue._run_with_timeout`` for the Q6 mesh/solve children;
- Q1/Q3 mesh+solve (``Worker.solve_v3`` writes a synthetic final leaf after the
  real Q1 CAD staging and returns the real ``diagnostic_result``);
- Q3 historical initialization evidence (``Worker.inspect_initialization``);
- the presence of the Fluent template case, which is not in Git.
- Stage dispatch runs in process through the stage CLI's ``entry``; the
  subprocess command line itself is checked separately below.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import types

import pytest

from ro import mfbo_3d as bo, q5_recovery as q5, validation_recovery as recovery
from ro.solver_common import sha256_file
from ro.validation_campaign import (
    RECOVERY_CAMPAIGN, UDF, Blocked, atomic_json, plan, read_object,
)
from helpers import check_path_room, require_path_room
from test_q5_recovery import build_mesh, make_cad as make_q5_cad, native_leaf, write_generator_cad
from test_validation_q6_guard import SyntheticChildren, grid_points, write_cad
from test_validation_recovery import FIDELITY, fingerprint, make_production

REPO = Path(__file__).resolve().parents[1]
JOBS = {j["id"]: j for j in plan(FIDELITY)}


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    from mfbo import job_queue, validation_20261216 as cli, validation_recovery as orchestrator
    from mfbo import validation_worker as worker
    return types.SimpleNamespace(job_queue=job_queue, cli=cli, orchestrator=orchestrator, worker=worker)


# ----------------------------------------------------------------------------- synthetic production

def touch(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def write_reports(leaf, *, lmh=24.0):
    """What the extract worker leaves in a leaf: bound reports and the membrane diagnostics."""
    _, _, pair = recovery.source_pair(leaf)
    reports = leaf / "post/reports"
    atomic_json(reports / "extract_source.json", dict(final_case_sha256=pair[0], final_data_sha256=pair[1]))
    (reports / "summary_metrics_wide.csv").write_text(
        "cpc_window_avg_flux,pressure_drop_spacer_per_m,lmh_window_module,"
        f"cp_meanfirst_live_window_avg,cp_meanfirst_live_window_avg_midplane\n1.03,70000,{lmh},1.04,1.05\n")
    for ext in ("json", "npz"):
        touch(reports / f"validation_membrane.{ext}", b"fixture")


def build_source(source, monkeypatch):
    """One production campaign that every stage preflight accepts."""
    production, queue, state = make_production(source)
    # Q5: original CAD, six completed original receipts, the two recovered jobs not completed.
    make_q5_cad(source, monkeypatch)
    for job in (j for j in JOBS.values() if j["group"] == "Q5" and j["id"] not in q5.IDS):
        base = production / "jobs" / job["id"] / "a01"
        leaf = native_leaf(base, job, "a" * 64)
        file = leaf / "post/reports/summary_metrics_wide.csv"
        manifest = read_object(leaf / "manifest.json")
        atomic_json(base / "result.json", dict(
            leaf=str(leaf), factors=job["factors"], stopping_bundle=job["level"], mesh_sha256="a" * 64,
            pair_sha256=[manifest["final_case_sha256"], manifest["final_data_sha256"]],
            artifacts={str(file): sha256_file(file)}, response=dict(valid=True, installed_lmh=24,
            pressure_gradient_pa_per_m=70000), native_cp_c_modulus=1.03,
            native_acceptance={"raw": {"convergence_quality": "PASS"}},
            diagnostic_gate={"convergence_quality": "FAIL"}, solver_s=60, extraction_s=12, mesh_s=45,
            cad_s=27, standardized_total_s=144, wall_time_s=150.0))
        state["jobs"][job["id"]]["result"] = f"jobs/{job['id']}/a01/result.json"
        mesh = production / "models/q5" / job["mesh_group"] / "meshes/pillar" / job["geo"] / job["mesh"]
        touch(mesh / f"{job['geo']}_{job['mesh']}.msh.h5")
    # Other completed production records carry a receipt (the false-completed Q6 do not).
    for jid, entry in state["jobs"].items():
        if entry["status"] == "completed" and not entry.get("result") and jid not in recovery.Q6_IDS:
            atomic_json(production / "jobs" / jid / "a01/result.json", {"wall_time_s": 100.0})
            entry["result"] = f"jobs/{jid}/a01/result.json"
    # Path-budget analogs: the Q1 mesh and v3 leaves production wrote.
    for jid in ("1", "15"):
        j = JOBS[jid]
        touch(production / "jobs" / jid / "a01/d/runs" / j["family"] / j["geo"] / j["mesh"] / j["run"]
              / f"{j['geo']}_{j['run']}_final.cas.h5")
    j = JOBS["1"]
    touch(production / "models/v3/meshes" / j["family"] / j["geo"] / j["mesh"] / f"{j['geo']}_{j['mesh']}.msh.h5")
    # Q1: the independently generated CAD in production models/v3 (solid pillars carry hole count 0).
    for job in recovery.q1_plan(FIDELITY):
        directory = production / "models/v3/geometries/pillar" / job["geo"]
        if not directory.exists():
            write_generator_cad(directory, job)
    # R01: the sealed final pair with its UDF and mesh manifest.
    r01 = next(j for j in queue["jobs"] if j["id"] == "R01")
    leaf = source / r01["source_id"]
    (leaf / UDF).write_bytes(b"udf")
    atomic_json(leaf / "manifest.json", dict(read_object(leaf / "manifest.json"), mesh_sha256="d" * 64,
                convergence_quality="PASS", u_target_ms=.2, p_gauge_pa=6e6))
    atomic_json(source / "campaign_v3/meshes/diamond/D0817_a30" / r01["mesh"] / "manifest.json",
                {"mesh_sha256": "d" * 64})
    # Q6: the pregenerated BO CAD grid.
    for point in grid_points():
        write_cad(source, *point)
        write_cad(source, *point, n_active=3)
    atomic_json(production / "validation.state.json", state)
    return production


# ----------------------------------------------------------------------------- host and child stand-ins

def fake_msvcrt():
    """``msvcrt.locking`` semantics on ``flock``: a second handle cannot take a held lock."""
    import fcntl

    module = types.ModuleType("msvcrt")
    module.LK_NBLCK, module.LK_UNLCK = 2, 0

    def locking(fd, mode, nbytes):
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB if mode == module.LK_NBLCK else fcntl.LOCK_UN)

    module.locking = locking
    return module


class WindowsOs:
    """``os`` as the two CLIs see it on the Windows host; everything else is the real module."""
    name = "nt"

    def __getattr__(self, attr):
        return getattr(os, attr)


class Host:
    """Fluent, Discovery and Windows stand-ins. Records what the real paths asked of them."""

    def __init__(self, scripts, monkeypatch, tmp_path):
        self.s = scripts
        self.children = SyntheticChildren()
        self.calls = []
        self.interrupts = {"Q5": 1, "Q6": 1}
        self.absorbed = 0
        w = scripts.worker
        monkeypatch.setattr(scripts.cli, "os", WindowsOs())
        monkeypatch.setattr(scripts.orchestrator, "os", WindowsOs())
        if os.name != "nt":
            monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt())
        monkeypatch.setattr(scripts.cli, "process_identity", lambda pid: dict(
            created_utc="2026-12-24T00:00:00+00:00", boot_utc="2026-12-24T00:00:00+00:00", command="pytest"))
        monkeypatch.setattr(scripts.job_queue, "require_no_live_fluent", lambda *a: None)
        monkeypatch.setattr(scripts.cli, "disk_check", lambda *a, **k: 1e15)
        monkeypatch.setattr(w, "disk_check", lambda *a, **k: 1e15)
        monkeypatch.setattr(scripts.job_queue, "_run_with_timeout", self.children)
        from configs import run_config
        monkeypatch.setattr(run_config, "template_case_file_name", "cff_wall_shear_rate.scm")
        monkeypatch.setenv("PYFLUENT_PROJECT_ROOT", str(REPO))
        monkeypatch.delenv("RO_FLUENT_MPI", raising=False)
        host = self

        def inspect_initialization(self):
            return {"mesh_sha256": "e" * 64, "source_sha256": ["1" * 64, "2" * 64]}

        def solve_v3(self):
            j = self.job
            host.calls.append((j["id"], "solve_v3"))
            if j.get("dimensions"):
                self.ensure_cad(self.safe(self.root / "models/v3"), j)   # real sealed CAD staging
            leaf = self.data / "runs" / j["family"] / j["geo"] / j["mesh"] / j["run"]
            leaf.mkdir(parents=True)
            pair = {}
            for ext, field in (("cas", "final_case_sha256"), ("dat", "final_data_sha256")):
                pair[field] = sha256_file(touch(leaf / f"{j['geo']}_{j['run']}_final.{ext}.h5", j["id"].encode()))
            atomic_json(leaf / "manifest.json", dict(geo_id=j["geo"], run_id=j["run"], mesh_id=j["mesh"],
                        family=j["family"], mesh_sha256="e" * 64, iterations_run=300, convergence_quality="PASS",
                        udf_version=UDF, solver_wall_time_s=600, extraction_wall_time_s=60,
                        continuity_final=1e-5, u_target_ms=float(j["velocity"]), p_gauge_pa=6e6, **pair))
            touch(leaf / UDF, b"udf")
            write_reports(leaf)
            output = self.diagnostic_result(leaf)
            output["mesh"] = {"mesh_sha256": "e" * 64}
            if self.recovery_cad is not None:
                output["cad_provenance"] = self.recovery_cad[j["geo"]]
            return output

        def launch(self, script, args, **kwargs):
            host.calls.append((self.job["id"], Path(script).stem))
            if script.endswith("mesh_mfbo_case.py"):
                build_mesh(self.root, self.job)
                return
            assert script.endswith("solve_mfbo_case.py") and "--init-from" not in args
            manifest = read_object(q5.model_paths(self.root, self.job)[1] / "manifest.json")
            leaf = native_leaf(self.attempt, self.job, manifest["mesh_sha256"])
            local_mesh = self.data / "meshes/pillar" / self.job["geo"] / self.job["mesh"]
            atomic_json(local_mesh / "manifest.json", dict(manifest, inlet_profile_G=1.005))
            atomic_json(leaf / "manifest.json", dict(read_object(leaf / "manifest.json"),
                        inlet_bc_type="parabolic", u_mean_ms=.2 / 1.005))

        def extract(self, leaf, **kwargs):
            host.calls.append((self.job["id"], "extract"))
            if self.job["group"] == "Q5" and host.interrupts["Q5"]:
                host.interrupts["Q5"] -= 1
                raise KeyboardInterrupt()
            if self.job["group"] == "Q5":
                for ext in ("json", "npz"):
                    touch(leaf / "post/reports" / f"validation_membrane.{ext}", b"fixture")
            else:
                write_reports(leaf)

        original_absorb = bo._absorb

        def absorb(*args, **kwargs):
            # Interrupt once inside a search, after its receipt is committed.
            host.absorbed += 1
            if host.absorbed == 40 and host.interrupts["Q6"]:
                host.interrupts["Q6"] -= 1
                raise KeyboardInterrupt()
            return original_absorb(*args, **kwargs)

        monkeypatch.setattr(w.Worker, "inspect_initialization", inspect_initialization)
        monkeypatch.setattr(w.Worker, "solve_v3", solve_v3)
        monkeypatch.setattr(w.Worker, "launch", launch)
        monkeypatch.setattr(w.Worker, "extract", extract)
        monkeypatch.setattr(bo, "_absorb", absorb)
        # One child per stage command, in process: the stage CLI's console entry and exit code.
        self.stage_argv = []

        def call_stage(argv):
            self.stage_argv.append(list(argv))
            return scripts.cli.entry(list(argv))

        monkeypatch.setattr(scripts.orchestrator, "call_stage", call_stage)


def files(root):
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


@contextmanager
def unchanged(*roots):
    before = [files(r) for r in roots]
    yield
    assert [files(r) for r in roots] == before


# ----------------------------------------------------------------------------- the test

# Longest path below tmp_path: s/vr6/bo/<id>/e/<token>/a01/runs/.../<geo>_<run>_final.cas.h5
E2E_TREE = 183


def test_orchestrator_end_to_end(tmp_path, scripts, monkeypatch, capsys):
    require_path_room(tmp_path, E2E_TREE)
    source = tmp_path / "s"
    production = build_source(source, monkeypatch)
    smoke = [source / name for name in ("vr6l", "vr6h")]
    for path in smoke:
        atomic_json(path / "bo/29/e/x/result.json", {"outcome": {"status": "valid"}})
    host = Host(scripts, monkeypatch, tmp_path)
    o = scripts.orchestrator
    root = source / RECOVERY_CAMPAIGN
    common = ["--root", str(root), "--sources", str(source), "--reserve-gib", "0",
              "--stage-start-free-gib", "1", "--preferred-free-gib", "0"]
    head = o.read_git_head(REPO)
    roots = o.stage_roots(root)

    with unchanged(production, *smoke):
        monkeypatch.chdir(tmp_path)
        assert o.main(["plan"]) == 0
        assert o.main(["preflight", *common]) == 0
        out = capsys.readouterr().out
        assert 'STAGE_PREFLIGHT {"Q1": 0, "Q3": 0, "Q5": 0, "R01": 0, "Q6": 0}' in out
        assert not any(r.exists() for r in roots.values())

        # prepare: five stage queues, then the sealed plan, read back and checked like run.
        assert o.main(["prepare", *common]) == 0
        assert [a[:2] for a in host.stage_argv[-5:]] == [["prepare", s["flag"]] for s in recovery.STAGES]
        sealed = json.loads((root / "recovery_plan.json").read_text(encoding="utf-8"))
        assert sealed["roster"] == list(recovery.ROSTER)
        assert set(sealed["production_roster_status"]) == set(recovery.ROSTER)
        assert sealed["production_roster_status"]["25"]["status"] == "blocked"
        assert sealed["git_head"] == head and sealed["stage_roots"] == {k: str(v) for k, v in roots.items()}
        assert sealed["production_snapshot"] == recovery.production_snapshot(production, read_object(
            production / "validation.state.json"))
        assert sealed["path_budget"]["passed"] and sealed["disk"]["passes"]
        for stage in recovery.STAGES:
            queue = read_object(roots[stage["name"]] / "validation.queue.json")
            assert queue["git_head"] == head and queue["campaign_id"] == stage["campaign"]
            assert [j["id"] for j in queue["jobs"]] == list(stage["ids"])
        assert o.load_sealed(root, source) == sealed
        with pytest.raises(Blocked, match="overwrite the sealed recovery plan"):
            o.main(["prepare", *common])
        with pytest.raises(Blocked, match="--confirm-production"):
            o.main(["run", *common])

        # First run: Q1 and Q3 finish, the Q5 diagnostic extraction is interrupted.
        assert o.main(["run", *common, "--confirm-production"]) == 2
        progress = read_object(root / "recovery_progress.json")["stages"]
        assert list(progress) == ["Q1", "Q3", "Q5"]
        assert all(s["status"] == "completed" for s in progress["Q1"][-1]["jobs"].values())
        assert progress["Q5"][-1]["jobs"]["25"]["status"] == "interrupted"
        assert not roots["R01"].joinpath("validation.state.json").exists()
        capsys.readouterr()
        assert o.main(["status", *common]) == 0
        status = capsys.readouterr().out.splitlines()
        assert len(status) == 16 and status[0] == "Q1 2 completed a01  "
        assert any(line.startswith("Q5 25 interrupted a01 ") and "KeyboardInterrupt" in line for line in status)
        assert "Q5 26B pending   " in status and "R01 R01 pending   " in status

        # Without --resume the interrupted stage refuses; completed stages are not run again.
        calls = len(host.stage_argv)
        assert o.main(["run", *common, "--confirm-production"]) == 2
        assert [a[:2] for a in host.stage_argv[calls:]] == [["run", "--q5-recovery"]]
        assert read_object(roots["Q5"] / "validation.state.json")["jobs"]["25"]["status"] == "interrupted"

        # --resume: Q5 finishes on the shared mesh, R01 restages, a Q6 search is interrupted once.
        assert o.main(["run", *common, "--confirm-production", "--resume"]) == 2
        q6 = read_object(roots["Q6"] / "validation.state.json")["jobs"]
        interrupted = [jid for jid, e in q6.items() if e["status"] == "interrupted"]
        assert len(interrupted) == 1 and all(e["status"] in ("completed", "pending", "interrupted")
                                             for e in q6.values())
        jid = interrupted[0]
        journal = read_object(roots["Q6"] / "bo" / jid / "validation_history.json")["history"]
        committed = len(list((roots["Q6"] / "bo" / jid / "e").glob("*/result.json")))
        assert committed == len(journal) + 1   # receipt committed, journal row not yet absorbed

        def solves():
            work = roots["Q6"] / "bo" / jid
            return len([c for c in host.children.calls if c[0] == "solve_mfbo_case.py" and c[1].is_relative_to(work)])

        before = solves()
        assert o.main(["run", *common, "--confirm-production", "--resume"]) == 0
        for stage in recovery.STAGES:
            jobs = read_object(roots[stage["name"]] / "validation.state.json")["jobs"]
            assert {j: e["status"] for j, e in jobs.items()} == {j: "completed" for j in stage["ids"]}
        # The receipt committed before the interruption was replayed, not solved again.
        history = read_object(roots["Q6"] / "bo" / jid / "validation_history.json")["history"]
        assert len({(r["d_p_mm"], r["d_h_mm"], r["fidelity"]) for r in history}) == len(history)
        assert len(history) == len(list((roots["Q6"] / "bo" / jid / "e").glob("*/result.json")))
        assert before == committed and solves() == len(history)
        assert [c for c in host.calls if c[1] == "mesh_mfbo_case"] == [("25", "mesh_mfbo_case")]
        q1 = read_object(roots["Q1"] / "jobs/2/a01/result.json")
        assert q1["cad_provenance"]["decision"] == "reuse"
        assert o.main(["run", *common, "--confirm-production"]) == 0   # nothing left to run

        # combine: combine-q5, then 71 production and 16 recovered records.
        capsys.readouterr()
        assert o.main(["combine", *common]) == 0
        assert ["combine-q5", "--q5-recovery"] == host.stage_argv[-1][:2]
        provenance = read_object(root / "recovery_provenance.json")
        assert provenance["production_immutable"] and provenance["git_head"] == head
        assert provenance["counts"] == dict(total=len(JOBS), recovered=16, completed=len(JOBS))
        assert {j for j, p in provenance["jobs"].items() if p["origin"].startswith("recovery:")} \
            == set(recovery.ROSTER)
        for jid in recovery.Q6_IDS:
            assert provenance["jobs"][jid]["search_integrity"]["completed"] is True
        assert (root / "validation_summary.csv").is_file() and (roots["Q5"] / "q5_combined.json").is_file()
        assert "RECOVERY_COMBINED" in capsys.readouterr().out
    check_path_room(tmp_path, E2E_TREE)


def test_prepare_rejects_a_field_recorded_twice(scripts):
    with pytest.raises(ValueError, match=r"recorded twice: \['roster'\]"):
        scripts.orchestrator.seal({"roster": ["2"]}, {"roster": {"2": {}}, "path_budget": {}})


# ----------------------------------------------------------------------------- partial preparation

def prepared_at(root, stage, head, **extra):
    queue = dict(schema_version=1, campaign_id=stage["campaign"], created_at="2026-12-24T07:00:00+00:00",
                 git_head=head, source_root=str(root.parent), inventory=[],
                 jobs=[{"id": j} for j in stage["ids"]], **extra)
    atomic_json(root / "validation.queue.json", dict(queue, fingerprint=fingerprint(queue)))


def test_audit_and_retire_unstarted_preparation(tmp_path, scripts, monkeypatch, capsys):
    """Windows: all five stages prepared at bc8fc8b, then the sealed plan failed (TypeError)."""
    require_path_room(tmp_path, E2E_TREE)
    o = scripts.orchestrator
    source = tmp_path / "s"
    production = build_source(source, monkeypatch)
    Host(scripts, monkeypatch, tmp_path)
    root = source / RECOVERY_CAMPAIGN
    roots = o.stage_roots(root)
    old = "1" * 40   # stands for bc8fc8b: any revision other than HEAD
    for stage in recovery.STAGES:
        prepared_at(roots[stage["name"]], stage, old)
    (root / "orchestrator.lock").parent.mkdir(parents=True, exist_ok=True)
    (root / "orchestrator.lock").write_bytes(b"")
    smoke = source / "vr6l"
    atomic_json(smoke / "bo/29/e/x/result.json", {"outcome": {"status": "valid"}})
    common = ["--root", str(root), "--sources", str(source), "--reserve-gib", "0",
              "--stage-start-free-gib", "1", "--preferred-free-gib", "0"]
    queues = {name: (r / "validation.queue.json").read_bytes() for name, r in roots.items()}

    with unchanged(production, smoke):
        with pytest.raises(Blocked, match="another revision.*retire-prepared"):
            o.main(["prepare", *common])
        assert o.main(["audit-prepared", *common]) == 0
        report = json.loads(capsys.readouterr().out.split("RECOVERY_AUDIT ", 1)[1].splitlines()[0])
        assert report["retirable"] and report["stale"] == [s["name"] for s in recovery.STAGES]
        assert {r["queue_git_head"] for r in report["stages"].values()} == {old}
        with pytest.raises(Blocked, match="--confirm-retire"):
            o.main(["retire-prepared", *common])
        assert o.main(["retire-prepared", *common, "--confirm-retire"]) == 0
        retired = next(source.glob("vr_retired_*"))
        receipt = read_object(retired / "retirement.json")
        assert receipt["phase"] == "moved" and set(receipt["moves"]) == set(queues)
        for name, r in roots.items():
            assert not r.exists()
            assert (retired / r.name / "validation.queue.json").read_bytes() == queues[name]
        assert sorted(p.name for p in root.iterdir()) == ["orchestrator.lock"]
        # The new revision prepares fresh stage roots and seals the plan.
        assert o.main(["prepare", *common]) == 0
        assert read_object(root / "recovery_plan.json")["git_head"] == o.read_git_head(REPO)
        assert all(read_object(r / "validation.queue.json")["git_head"] == o.read_git_head(REPO)
                   for r in roots.values())
    check_path_room(tmp_path, E2E_TREE)


@pytest.mark.parametrize("started", ["state", "attempt", "plan", "lock_owner", "fingerprint"])
def test_retire_refuses_anything_that_may_have_started(tmp_path, scripts, monkeypatch, started):
    require_path_room(tmp_path, E2E_TREE)
    o = scripts.orchestrator
    source = tmp_path / "s"
    build_source(source, monkeypatch)
    Host(scripts, monkeypatch, tmp_path)
    root = source / RECOVERY_CAMPAIGN
    roots = o.stage_roots(root)
    for stage in recovery.STAGES:
        prepared_at(roots[stage["name"]], stage, "b" * 40)
    q5_root = roots["Q5"]
    if started == "state":
        atomic_json(q5_root / "validation.state.json", {"jobs": {"25": {"status": "pending", "attempts": []}}})
    elif started == "attempt":
        touch(q5_root / "jobs/25/a01/attempt_manifest.json")
    elif started == "plan":
        atomic_json(root / "recovery_plan.json", {})
    elif started == "lock_owner":
        atomic_json(q5_root / "lock_owner.json", {"pid": 1})
    else:
        atomic_json(q5_root / "validation.queue.json", dict(read_object(q5_root / "validation.queue.json"),
                    git_head="c" * 40))
    common = ["--root", str(root), "--sources", str(source), "--reserve-gib", "0",
              "--stage-start-free-gib", "1"]
    before = files(source)
    assert o.main(["audit-prepared", *common]) == 2
    with pytest.raises(Blocked, match="Nothing safely retirable"):
        o.main(["retire-prepared", *common, "--confirm-retire"])
    after = files(source)
    after.pop(root / "orchestrator.lock", None)
    before.pop(root / "orchestrator.lock", None)
    assert after == before and not list(source.glob("vr_retired_*"))
    check_path_room(tmp_path, E2E_TREE)


# ----------------------------------------------------------------------------- the real child command line

CHILD = """
import sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from mfbo import validation_20261216 as cli
args = cli.parser().parse_args(sys.argv[3:])
print(cli.campaign_id(args), args.command, args.root, args.q1_cad_root, args.confirm_production, args.resume)
"""


@pytest.mark.parametrize("command,extra", [("preflight", []), ("prepare", ["--detailed"]),
                                           ("run", ["--confirm-production", "--resume"]),
                                           ("combine-q5", [])])
def test_stage_argv_parses_in_a_real_child(tmp_path, scripts, monkeypatch, command, extra):
    """Every orchestrator command line is accepted by the stage parser in a fresh interpreter."""
    o = scripts.orchestrator
    args = o.parser().parse_args(["run", "--sources", str(tmp_path), "--q1-cad-root", str(tmp_path / "m")])
    root = tmp_path / RECOVERY_CAMPAIGN
    launched = []
    monkeypatch.setattr(o.subprocess, "run", lambda argv, **kw: launched.append((argv, kw)) or
                        types.SimpleNamespace(returncode=0))
    for stage in recovery.STAGES:
        if command == "combine-q5" and stage["name"] != "Q5":
            continue
        sroot = o.stage_roots(root)[stage["name"]]
        argv = o.stage_argv(stage, command, args, sroot, *extra)
        assert o.call_stage(argv) == 0
        assert launched[-1] == ([sys.executable, "-B", str(o.STAGE_SCRIPT), *argv], dict(cwd=o.REPO, check=False))
        monkeypatch.undo()
        child = subprocess.run([sys.executable, "-B", "-c", CHILD, str(REPO / "scripts"), str(REPO), *argv],
                               cwd=tmp_path, capture_output=True, text=True, check=False)
        assert child.returncode == 0, child.stderr
        assert child.stdout.split() == [stage["campaign"], command, str(sroot),
                                         str(tmp_path / "m") if stage["name"] == "Q1" else "None",
                                         str("--confirm-production" in extra), str("--resume" in extra)]
        monkeypatch.setattr(o.subprocess, "run", lambda argv, **kw: launched.append((argv, kw)) or
                            types.SimpleNamespace(returncode=0))
