"""16-job recovery: roster, production evidence and immutability, stages and the orchestrator.

Synthetic trees only. No Windows tools, Discovery or Fluent.
"""

from contextlib import nullcontext
import hashlib
import json
from pathlib import Path

import pytest

from ro import q5_recovery, validation_recovery as recovery
from ro.solver_common import sha256_file
from ro.validation_campaign import (
    BASE, CAMPAIGN, Q1_RECOVERY_CAMPAIGN, Q6_RECOVERY_CAMPAIGN, Q6_SMOKE_CAMPAIGN, R01_RECOVERY_CAMPAIGN, RECOVERY_CAMPAIGN,
    STANDARD, Blocked, atomic_json, plan, read_object, workspace,
)
from ro.validation_search import ControllerError, SearchIncomplete
from helpers import check_path_room, generator_pillar_meta, require_path_room
from test_validation_q6_guard import SyntheticChildren, grid_points, write_cad

REPO = Path(__file__).resolve().parents[1]
FIDELITY = read_object(REPO / "configs/mfbo_fidelity_table.3d_v1.json")


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    from mfbo import job_queue, validation_20261216 as cli, validation_recovery as orchestrator
    from mfbo import validation_worker as worker
    return dict(job_queue=job_queue, cli=cli, orchestrator=orchestrator, worker=worker)


# ----------------------------------------------------------------------------- roster and production

def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def make_production(source, *, r01_reason="Copy destination does not match source: x/.sconsign.dblite"):
    root = source / CAMPAIGN
    jobs = plan(FIDELITY)
    r01 = next(j for j in jobs if j["id"] == "R01")
    leaf = source / "campaign_v3/runs/diamond/D0817_a30" / STANDARD / BASE
    leaf.mkdir(parents=True)
    pair = {}
    for ext, field in (("cas", "final_case_sha256"), ("dat", "final_data_sha256")):
        path = leaf / f"D0817_a30_{BASE}_final.{ext}.h5"
        path.write_bytes(ext.encode() * 10)
        pair[field] = sha256_file(path)
    atomic_json(leaf / "manifest.json", dict(family="diamond", geo_id="D0817_a30", mesh_id=STANDARD,
                                             run_id=BASE, **pair))
    r01.update(source_id=leaf.relative_to(source).as_posix(), geo="D0817_a30", run=BASE, family="diamond",
               mesh=STANDARD, memberships=["R1"], hashes=list(pair.values()), aliases=[])
    queue = dict(jobs=jobs, git_head=q5_recovery.PRODUCTION_HEAD, campaign_id=CAMPAIGN, source_root=str(source),
                 inventory=[])
    key = fingerprint(queue)
    atomic_json(root / "validation.queue.json", dict(queue, fingerprint=key))
    state = dict(fingerprint=key, jobs={})
    for job in jobs:
        jid = job["id"]
        entry = state["jobs"][jid] = dict(id=jid, status="completed", attempt="a01", attempts=[])
        if jid in recovery.ROSTER and jid not in recovery.Q6_IDS:
            entry.update(status="failed" if jid in recovery.Q1_IDS else "blocked")
            if jid == "R01":
                entry["reason"] = r01_reason
        (root / "jobs" / jid / "a01").mkdir(parents=True)
        (root / "jobs" / jid / "a01/attempt.log").write_text("synthetic")
    for jid in recovery.Q6_IDS:
        atomic_json(root / "bo" / jid / "validation_history.json", {"history": [
            dict(status="execution_failed", failure_reason="NameError: name 'j' is not defined",
                 failure_class=None, sequential=False, fidelity="HF")] * 4})
    atomic_json(root / "validation.state.json", state)
    return root, queue, state


def test_recovery_plan_is_sixteen_jobs_in_order(scripts, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert scripts["orchestrator"].main(["plan"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[2] for line in lines] == list(recovery.ROSTER) == [
        "2", "3", "4", "5", "6", "7", "8", "17A", "17B", "25", "26B", "R01", "28", "29", "30", "31"]
    assert [line.split()[1] for line in lines] == ["Q1"] * 7 + ["Q3"] * 2 + ["Q5"] * 2 + ["R01"] + ["Q6"] * 4
    assert not list(tmp_path.iterdir())
    for flag, ids in (("--q1-recovery", recovery.Q1_IDS), ("--q6-recovery", recovery.Q6_IDS),
                      ("--r01-recovery", ("R01",))):
        assert scripts["cli"].main(["plan", flag]) == 0
        assert [line.split()[0] for line in capsys.readouterr().out.splitlines()[1:]] == list(ids)
    q6 = recovery.q6_plan(FIDELITY)
    assert [(j["seed"], j["method"]) for j in q6] == [(2, "hf_bo"), (2, "mfbo"), (3, "hf_bo"), (3, "mfbo")]


def test_q6_config_keeps_the_scientific_policy(scripts, tmp_path):
    for job in recovery.q6_plan(FIDELITY):
        config = scripts["worker"].bo_config(tmp_path / job["id"], job, config_path=tmp_path / job["id"] / "e.json")
        assert config.lf_over_hf_cost_ratio == 0.54
        assert config.reference_hf_wall_s == 1723.0332789999884
        assert config.budget_stop == "expected" and config.seed == job["seed"]
        assert config.budget_hf_equivalent * config.reference_hf_wall_s == pytest.approx(11 * 3600)
    from ro.validation_campaign import TARGET
    assert str(TARGET) == "24.3895015837008"


def test_roster_refuses_completed_work_and_reports_superseded_q6(tmp_path):
    root, queue, state = make_production(tmp_path)
    production, q, s, key = recovery.production(tmp_path, fingerprint)
    report = recovery.roster_status(q, s)
    assert set(report) == set(recovery.ROSTER)
    evidence = recovery.q6_production_evidence(production, s)
    assert all(e["controller_faults"] == 4 and e["valid"] == 0 for e in evidence.values())
    s["jobs"]["3"]["status"] = "completed"
    with pytest.raises(Blocked, match="must not be recomputed"):
        recovery.roster_status(q, s)


def test_r01_uses_sealed_production_record_and_verified_pair(tmp_path):
    make_production(tmp_path)
    _, queue, state, _ = recovery.production(tmp_path, fingerprint)
    found = recovery.inspect_r01(tmp_path, queue, state)
    assert found["job"]["id"] == "R01" and found["production_status"] == "blocked"
    leaf = Path(found["source"])
    (leaf / f"D0817_a30_{BASE}_final.dat.h5").write_bytes(b"changed")
    with pytest.raises(Exception, match="SHA-256 mismatch"):
        recovery.inspect_r01(tmp_path, queue, state)


def test_restaged_extract_does_not_recompare_rebuilt_udf_products(tmp_path, scripts, monkeypatch):
    """The R01 production block: libudf/**/.sconsign.dblite is rewritten by extraction."""
    make_production(tmp_path)
    _, queue, state, _ = recovery.production(tmp_path, fingerprint)
    job = recovery.inspect_r01(tmp_path, queue, state)["job"]
    source = tmp_path / job["source_id"]
    (source / "260822_RO_UDF.c").write_bytes(b"udf")
    sconsign = source / "libudf/win64/3ddp_host/.sconsign.dblite"
    sconsign.parent.mkdir(parents=True)
    sconsign.write_bytes(b"original build state")
    atomic_json(tmp_path / "campaign_v3/meshes/diamond/D0817_a30" / STANDARD / "manifest.json", {})
    monkeypatch.setattr(scripts["worker"], "disk_check", lambda *a, **k: None)
    root = workspace(tmp_path / R01_RECOVERY_CAMPAIGN, campaign=R01_RECOVERY_CAMPAIGN)
    attempt = root / "jobs/R01/a01"
    attempt.mkdir(parents=True)
    w = scripts["worker"].Worker(root, tmp_path, job, attempt, 80)
    manifest = read_object(source / "manifest.json")
    atomic_json(source / "manifest.json", dict(manifest, mesh_sha256="d" * 64))
    atomic_json(tmp_path / "campaign_v3/meshes/diamond/D0817_a30" / STANDARD / "manifest.json",
                {"mesh_sha256": "d" * 64})
    leaf, first = w.clone_solution(job["source_id"], expected=job["hashes"])
    staged = leaf / "libudf/win64/3ddp_host/.sconsign.dblite"
    staged.write_bytes(b"rebuilt by the extract worker")
    again, second = w.clone_solution(job["source_id"], expected=job["hashes"])
    assert again == leaf and second == first
    (leaf / f"D0817_a30_{BASE}_final.cas.h5").write_bytes(b"other")
    with pytest.raises(Exception, match="SHA-256 mismatch"):
        w.clone_solution(job["source_id"], expected=job["hashes"])


def test_q1_cad_decisions_are_exact(tmp_path):
    make_production(tmp_path)
    cad_root = tmp_path / CAMPAIGN / "models/v3"
    jobs = recovery.q1_plan(FIDELITY)
    assert sum(float(j["dimensions"][1]) == 0.0 for j in jobs) == 3
    for job in jobs[:-1]:
        geo = job["geo"]
        directory = cad_root / "geometries/pillar" / geo
        directory.mkdir(parents=True)
        pmdb = directory / f"{geo}.pmdb"
        pmdb.write_bytes(geo.encode())
        dp, dh, df = map(float, job["dimensions"])
        info = generator_pillar_meta(geo_id=geo, d_p_mm=dp, d_h_mm=dh, d_f_mm=df, n_active=7,
                                     pmdb_sha256=sha256_file(pmdb))
        atomic_json(directory / f"{geo}_meta.json", info)
    # The second design carries the one-ULP grid spelling: not the exact decimal input.
    meta = cad_root / "geometries/pillar" / jobs[1]["geo"] / f"{jobs[1]['geo']}_meta.json"
    info = read_object(meta)
    info["inputs"]["d_h_mm"] = 0.07500000000000001
    atomic_json(meta, info)
    decisions = recovery.inspect_q1_cad(tmp_path, jobs, cad_root)
    assert {j["geo"]: decisions[j["geo"]]["decision"] for j in jobs} == {
        j["geo"]: "mismatch" if j is jobs[1] else "generate" if j is jobs[-1] else "reuse" for j in jobs}
    # Solid pillars (Jobs 2, 6, 7) are reused with the generator's explicit zero hole count.
    solids = [j for j in jobs if float(j["dimensions"][1]) == 0.0]
    assert [j["id"] for j in solids] == ["2", "6", "7"]
    for j in solids:
        assert decisions[j["geo"]]["provenance"]["face_counts"]["wall_spacer_hole"] == 0
    assert "inputs: meta" in decisions[jobs[1]["geo"]]["reason"]
    assert "0.07500000000000001" in decisions[jobs[1]["geo"]]["reason"]


def test_new_recovery_roots_never_nest_in_campaigns(tmp_path):
    for campaign in (Q1_RECOVERY_CAMPAIGN, R01_RECOVERY_CAMPAIGN, Q6_RECOVERY_CAMPAIGN, RECOVERY_CAMPAIGN):
        assert workspace(tmp_path / campaign, campaign=campaign).name == campaign
        with pytest.raises(ValueError):
            workspace(tmp_path / CAMPAIGN / campaign, campaign=campaign)
    assert all(len(c) <= len(CAMPAIGN) for c in (Q1_RECOVERY_CAMPAIGN, R01_RECOVERY_CAMPAIGN, Q6_RECOVERY_CAMPAIGN))


def test_path_budget_uses_production_lengths(tmp_path):
    # Short relative names: the fixture must stay well inside Windows MAX_PATH even
    # under a long pytest base directory. Prediction depends on relative lengths only.
    root, queue, state = make_production(tmp_path)
    jobs = {j["id"]: j for j in plan(FIDELITY)}
    first = jobs["1"]
    deep = root / "models/v3/meshes/pillar" / first["geo"] / first["mesh"] / ("w" * 8) / "T3.msh.h5"
    deep.parent.mkdir(parents=True)
    deep.write_text("x")
    leaf = root / "jobs/1/a01/d/runs/pillar" / first["geo"] / first["mesh"] / first["run"] / "libudf/win64/x"
    leaf.parent.mkdir(parents=True)
    leaf.write_text("x")
    roots = {"Q1": tmp_path / Q1_RECOVERY_CAMPAIGN}
    result = recovery.path_budget(root, state, FIDELITY, roots)
    assert result["passed"], result
    assert {c["stage"].split(":")[0] for c in result["checks"]} == {"Q1"}
    longer = {"Q1": tmp_path / ("x" * 40) / Q1_RECOVERY_CAMPAIGN}
    assert not recovery.path_budget(root, state, FIDELITY, longer)["passed"]
    missing = recovery.path_budget(root, state, FIDELITY, {"Q6": tmp_path / Q6_RECOVERY_CAMPAIGN})
    # No production analogue files: every Q6 prediction is unknown, which fails closed.
    assert missing["failed"] and all(name.startswith("Q6:") for name in missing["failed"])
    assert not missing["passed"]


def q5_analogs(root):
    """Q5 production trees the Q6 evaluations mirror: mesh workflow files, solve, checkpoint, extraction."""
    jobs = {j["id"]: j for j in plan(FIDELITY)}
    for jid in ("25C", "26C"):
        j = jobs[jid]
        mesh = root / "models/q5" / j["mesh_group"] / "meshes/pillar" / j["geo"] / j["mesh"]
        run = root / "jobs" / jid / "a01/d/runs/pillar" / j["geo"] / j["mesh"] / j["run"]
        for path in (mesh / "workflow_files/wf.wft", run / "checkpoints/c.cas.h5",
                     run / "post/reports/validation_membrane.json"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
    return max(len(str(p)) for p in root.rglob("*"))


def test_q6_and_smoke_roots_fit_the_production_path_budget(tmp_path):
    """The Windows preflight measured 256 > 254 under vrec_20261216_q6; the short roots fit."""
    root, queue, state = make_production(tmp_path)
    budget = q5_analogs(root)
    roots = {"Q6": tmp_path / Q6_RECOVERY_CAMPAIGN, "Q6S": tmp_path / Q6_SMOKE_CAMPAIGN}
    result = recovery.path_budget(root, state, FIDELITY, roots)
    assert result["production_longest_path"] == budget
    assert result["passed"], result
    stages = {c["stage"]: c for c in result["checks"]}
    assert set(stages) == {f"{r}:{f}:{k}" for r in ("Q6", "Q6S") for f in ("HF", "LF") for k in ("mesh", "leaf")}
    for name, c in stages.items():
        assert c["enforced"] and c["ok"] and c["predicted"] <= budget
        assert c["recovery"].startswith(str(roots[name.split(":")[0]]))
        assert set(c["subtrees"]) == ({"workflow_files"} if name.endswith("mesh") else {"checkpoints", "post"})
        assert max(c["subtrees"].values()) == c["predicted"]
    assert "bo/28/e/0000000000000000/a01" in Path(stages["Q6:HF:mesh"]["recovery"]).as_posix()
    assert "bo/29/e/0000000000000000/a01" in Path(stages["Q6S:LF:leaf"]["recovery"]).as_posix()
    # The previous root names exceed the same budget: the check is enforced, not relaxed.
    old = recovery.path_budget(root, state, FIDELITY, {"Q6": tmp_path / "vrec_20261216_q6",
                                                       "Q6S": tmp_path / "vrec_20261216_q6s"})
    assert not old["passed"] and old["failed"]
    assert all(c["predicted"] - stages[c["stage"]]["predicted"] == len("vrec_20261216_q6") - len(Q6_RECOVERY_CAMPAIGN)
               for c in old["checks"] if c["stage"].startswith("Q6:"))


def test_q6_leaf_bounds():
    counts = recovery.q6_counts()
    assert counts["hf_bo"] == {"hf": 4 + 18 + 1, "lf": 0}
    assert max(h for h, _ in counts["mfbo_pairs"]) <= 4 + 16 + 1


def test_orchestrator_runs_stages_in_order_and_stops_on_incomplete(tmp_path, scripts, monkeypatch):
    orchestrator = scripts["orchestrator"]
    source = tmp_path
    production, _, state = make_production(source)
    root = workspace(tmp_path / RECOVERY_CAMPAIGN, campaign=RECOVERY_CAMPAIGN)
    root.mkdir()
    snapshot = recovery.production_snapshot(production, state)
    atomic_json(root / "recovery_plan.json", dict(git_head=orchestrator.read_git_head(REPO),
                production_fingerprint=read_object(production / "validation.state.json")["fingerprint"],
                production_snapshot=snapshot, q1_cad_root=None, superseded_production_q6={},
                roster=list(recovery.ROSTER),
                stage_roots={k: str(v) for k, v in orchestrator.stage_roots(root).items()}))
    calls = []

    def fake_stage(argv):
        command, flag = argv[0], argv[1]
        calls.append((command, flag))
        stage = next(s for s in recovery.STAGES if s["flag"] == flag)
        sroot = Path(argv[argv.index("--root") + 1])
        statuses = {jid: "completed" for jid in stage["ids"]}
        if stage["name"] == "R01":
            statuses = {"R01": "blocked"}
        if stage["name"] == "Q6":
            statuses = {"28": "completed", "29": "failed", "30": "pending", "31": "pending"}
        atomic_json(sroot / "validation.state.json", {"jobs": {
            jid: {"status": st, "failure_class": "controller_error" if st == "failed" else None}
            for jid, st in statuses.items()}})
        return 0 if all(v == "completed" for v in statuses.values()) else 2

    monkeypatch.setattr(orchestrator, "call_stage", fake_stage)
    args = orchestrator.parser().parse_args(["run", "--confirm-production"])
    assert orchestrator.run(root, source, FIDELITY, args) == 2
    assert [flag for _, flag in calls] == ["--q1-recovery", "--init-recovery", "--q5-recovery",
                                            "--r01-recovery", "--q6-recovery"]
    progress = read_object(root / "recovery_progress.json")["stages"]
    assert progress["R01"][-1]["jobs"]["R01"]["status"] == "blocked"
    # Completed stages are not run again; production is unchanged.
    calls.clear()
    assert orchestrator.run(root, source, FIDELITY, args) == 2
    assert [flag for _, flag in calls] == ["--r01-recovery", "--q6-recovery"]
    assert recovery.production_snapshot(production, state) == snapshot
    (production / "jobs/R01/a01/attempt.log").write_text("modified")
    with pytest.raises(Blocked, match="production campaign changed"):
        orchestrator.run(root, source, FIDELITY, args)


def test_runner_records_controller_error_as_failed_not_completed(tmp_path, scripts, monkeypatch):
    cli = scripts["cli"]
    root = tmp_path / Q6_RECOVERY_CAMPAIGN
    root.mkdir()

    class Synthetic:
        def __init__(self, root, source, job, attempt, reserve, **kwargs):
            self.job = job

        def run(self):
            if self.job["id"] == "28":
                raise ControllerError("BO 28 was not a CFD result (controller_error): NameError: j")
            raise SearchIncomplete("no_valid_cfd_observation", "BO 29 is not a completed search")

    monkeypatch.setattr(cli, "Worker", Synthetic)
    monkeypatch.setattr(cli, "runner_lock", lambda *a: nullcontext())
    monkeypatch.setattr(cli, "disk_check", lambda *a: None)
    jobs = recovery.q6_plan(FIDELITY)[:2]
    from types import SimpleNamespace
    args = SimpleNamespace(resume=False, new_attempt=None, retry_job=None, preferred_free_gib=100., reserve_gib=80.)
    assert cli.run_queue(root, tmp_path, {"fingerprint": "f", "inventory": [], "jobs": jobs}, args) == 2
    state = read_object(root / "validation.state.json")["jobs"]
    assert (state["28"]["status"], state["28"]["failure_class"]) == ("failed", "controller_error")
    assert (state["29"]["status"], state["29"]["failure_class"]) == ("failed", "no_valid_cfd_observation")


def test_combine_merges_production_and_recovery_without_touching_production(tmp_path, scripts):
    orchestrator = scripts["orchestrator"]
    production, queue, state = make_production(tmp_path)
    for jid, entry in state["jobs"].items():
        if entry["status"] == "completed" and jid not in recovery.Q6_IDS:
            atomic_json(production / "jobs" / jid / "a01/result.json", {"wall_time_s": 1.0})
            entry["result"] = f"jobs/{jid}/a01/result.json"
    atomic_json(production / "validation.state.json", state)
    root = workspace(tmp_path / RECOVERY_CAMPAIGN, campaign=RECOVERY_CAMPAIGN)
    root.mkdir()
    for stage in recovery.STAGES:
        sroot = tmp_path / stage["campaign"]
        jobs = {}
        for jid in stage["ids"]:
            atomic_json(sroot / "jobs" / jid / "a01/result.json", {"wall_time_s": 2.0, "bo": {
                "search_integrity": {"status": "feasible_found"}}})
            jobs[jid] = {"status": "completed", "attempt": "a01", "result": f"jobs/{jid}/a01/result.json"}
        atomic_json(sroot / "validation.state.json", {"jobs": jobs})
    _, _, s, key = recovery.production(tmp_path, fingerprint)
    atomic_json(root / "recovery_plan.json", dict(production_fingerprint=key,
                production_snapshot=recovery.production_snapshot(production, s)))
    before = {p: p.read_bytes() for p in production.rglob("*") if p.is_file()}
    args = orchestrator.parser().parse_args(["combine"])
    assert orchestrator.combine(root, tmp_path, FIDELITY, args) == 0
    provenance = read_object(root / "recovery_provenance.json")
    assert provenance["production_immutable"] and provenance["counts"]["total"] == len(plan(FIDELITY))
    assert {j for j, p in provenance["jobs"].items() if p["origin"].startswith("recovery")} == set(recovery.ROSTER)
    assert provenance["jobs"]["28"]["search_integrity"] == {"status": "feasible_found"}
    assert provenance["jobs"]["1"]["origin"] == "production"
    assert (root / "validation_summary.csv").is_file() and (root / "validation_comparisons.json").is_file()
    assert before == {p: p.read_bytes() for p in production.rglob("*") if p.is_file()}


# Longest path below tmp_path: src/<smoke root>/bo/29/e/<token>/a01/runs/.../<geo>_<run>_final.cas.h5
Q6_SMOKE_TREE = 167


def test_q6_smoke_uses_its_own_root(tmp_path, scripts, monkeypatch):
    orchestrator = scripts["orchestrator"]
    require_path_room(tmp_path, Q6_SMOKE_TREE)
    source = tmp_path / "src"
    for point in grid_points():
        write_cad(source, *point)
        write_cad(source, *point, n_active=3)
    monkeypatch.setattr(scripts["worker"], "disk_check", lambda *a, **k: None)
    monkeypatch.setattr(scripts["worker"], "verify_bo_reference", lambda: ["checked"])
    monkeypatch.setattr(scripts["job_queue"], "require_no_live_fluent", lambda *a: None)
    monkeypatch.setattr(scripts["cli"], "runner_lock", lambda *a: nullcontext())
    children = SyntheticChildren()
    monkeypatch.setattr(scripts["job_queue"], "_run_with_timeout", children)
    args = orchestrator.parser().parse_args(["smoke-q6"])
    assert orchestrator.smoke_q6(source, "LF", args) == 0
    assert all(Path(c[1]).is_relative_to(source / Q6_SMOKE_CAMPAIGN) for c in children.calls)
    assert not (source / Q6_RECOVERY_CAMPAIGN).exists()
    with pytest.raises(Blocked, match="unused"):
        orchestrator.smoke_q6(source, "LF", args)
    check_path_room(tmp_path, Q6_SMOKE_TREE)
