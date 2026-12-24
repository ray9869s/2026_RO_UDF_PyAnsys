"""Synthetic production and recovery trees only. No Windows tools or Ansys."""

from contextlib import nullcontext
import json
from pathlib import Path

import pytest

from helpers import check_path_room, generator_pillar_meta, require_path_room
from ro import pillar_cad as cad, q5_recovery as q5
from ro.solver_common import sha256_file
from ro.validation_campaign import (
    Blocked, CAMPAIGN, Q5_RECOVERY_CAMPAIGN, UDF, atomic_json, plan, read_object, workspace,
)

REPO = Path(__file__).resolve().parents[1]
FIDELITY = read_object(REPO / "configs/mfbo_fidelity_table.3d_v1.json")
JOBS = q5.recovery_plan(FIDELITY)


def make_cad(source, monkeypatch):
    job = JOBS[0]
    geo = job["geo"]
    directory = q5.cad_directory(source, job)
    directory.mkdir(parents=True)
    pmdb = directory / (geo + ".pmdb")
    pmdb.write_bytes(b"synthetic CAD")
    dp, dh, df = map(float, job["dimensions"])
    info = generator_pillar_meta(geo_id=geo, d_p_mm=dp, d_h_mm=dh, d_f_mm=df, n_active=3,
                                 pmdb_sha256=sha256_file(pmdb), backend_version="fixture")
    atomic_json(directory / (geo + "_meta.json"), info)
    cad.write_generate_timing(directory, geo, 27.0, session_reused=True)
    return directory


@pytest.mark.parametrize("bad", ["ulp", "layout", "registry", "labels", "pmdb", "timing"])
def test_cad_exact_identity(tmp_path, monkeypatch, bad):
    folder = make_cad(tmp_path, monkeypatch)
    job = JOBS[0]
    assert len(q5.cad_hashes(folder, job)) == 3
    meta = folder / (job["geo"] + "_meta.json")
    info = read_object(meta)
    if bad == "ulp":
        info["inputs"]["d_h_mm"] = .056249999999999994
    if bad == "layout":
        info["derived"]["n_buffer_out"] = 1
    if bad == "registry":
        info["registry"]["n_active_cells"] = 7
    if bad == "labels":
        del info["face_counts"]["wall_spacer_hole"]
    if bad == "pmdb":
        (folder / (job["geo"] + ".pmdb")).write_bytes(b"changed")
    if bad == "timing":
        cad.write_generate_timing(folder, job["geo"], 0)
    atomic_json(meta, info)
    with pytest.raises(Blocked):
        q5.cad_hashes(folder, job)


@pytest.fixture
def cli(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    from mfbo import validation_20261216
    return validation_20261216


def test_dry_runs_isolated(cli, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["plan", "--q5-recovery", "--detailed"]) == 0
    head, *jobs = map(json.loads, capsys.readouterr().out.splitlines())
    assert head["campaign"] == Q5_RECOVERY_CAMPAIGN
    assert [j["id"] for j in jobs] == ["25", "26B"]
    for job, expected in zip(jobs, JOBS):
        assert all(job[k] == v for k, v in expected.items())
        assert Q5_RECOVERY_CAMPAIGN in job["output"]
        assert job["level"]["n_lead_excluded"] == 1 and job["level"]["n_active"] == 3
        assert job["level"]["bl_layers"] == 12 and job["level"]["spacer_bl_layers"] == 4
    assert cli.main(["plan", "--init-recovery"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 3
    assert cli.main(["plan"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 88
    assert not list(tmp_path.iterdir())
    with pytest.raises(ValueError):
        workspace(tmp_path / CAMPAIGN / Q5_RECOVERY_CAMPAIGN, campaign=Q5_RECOVERY_CAMPAIGN)
    with pytest.raises(SystemExit):
        cli.main(["plan", "--q5-recovery", "--init-recovery"])


def build_mesh(root, job):
    geometry, path = q5.model_paths(root, job)
    path.mkdir(parents=True)
    geo, mesh = job["geo"], job["mesh"]
    file = path / f"{geo}_{mesh}.msh.h5"
    file.write_bytes(b"synthetic volume mesh")
    atomic_json(path / "manifest.json", dict(
        geo_id=geo, mesh_id=mesh, family="pillar", n_active_cells=3, n_lead_excluded=1,
        n_trail_excluded=0, max_size_mm=.085, min_size_mm=.006, cpg=5, bl=12,
        spacer_bl=4, peel=2, cell_count=100, mesh_sha256=sha256_file(file), mesh_wall_time_s=45))
    snapshot = path / "q5_quality.txt"
    snapshot.write_bytes(b"synthetic evidence")
    atomic_json(path / "mesh_run_record.json", dict(status="SUCCESS", quality_gate_passed=True,
                q5_transcript=dict(geo_id=geo, mesh_id=mesh, stages={"surface": {}, "volume": {}},
                                   geometry_sha256=sha256_file(geometry / (geo + ".pmdb")),
                                   snapshot_sha256=sha256_file(snapshot))))
    return file


def native_leaf(base, job, digest):
    geo, mesh, run = job["geo"], job["mesh"], job["run"]
    leaf = base / "d/runs/pillar" / geo / mesh / run
    reports = leaf / "post/reports"
    reports.mkdir(parents=True)
    pair = {}
    for ext, name in [("cas", "case"), ("dat", "data")]:
        path = leaf / f"{geo}_{run}_final.{ext}.h5"
        path.write_bytes((job["id"] + ext).encode())
        pair["final_" + name + "_sha256"] = sha256_file(path)
    atomic_json(leaf / "manifest.json", dict(
        geo_id=geo, run_id=run, mesh_id=mesh, family="pillar", mesh_sha256=digest, iterations_run=300,
        convergence_quality="PASS", udf_version=UDF, solver_wall_time_s=60, extraction_wall_time_s=12,
        continuity_final=.0005, **pair))
    (leaf / UDF).write_bytes(b"fixture")
    atomic_json(reports / "extract_source.json", pair)
    (reports / "summary_metrics_wide.csv").write_text(
        "cpc_window_avg_flux,pressure_drop_spacer_per_m,lmh_window_module,"
        "cp_meanfirst_live_window_avg,cp_meanfirst_live_window_avg_midplane\n1.03,70000,24,1.04,1.05\n")
    return leaf


def make_production(source, cli, monkeypatch):
    make_cad(source, monkeypatch)
    root = source / CAMPAIGN
    jobs = plan(FIDELITY)
    queue = dict(jobs=jobs, git_head=q5.PRODUCTION_HEAD, campaign_id=CAMPAIGN, source_root=str(source))
    key = cli.queue_fingerprint(queue)
    atomic_json(root / "validation.queue.json", dict(queue, fingerprint=key))
    state = dict(fingerprint=key, jobs={})
    for job in jobs:
        jid = job["id"]
        entry = state["jobs"][jid] = dict(status="completed", attempt="a01")
        if job["group"] != "Q5":
            continue
        if jid in q5.IDS:
            entry.update(status="failed" if jid == "25" else "blocked")
            continue
        base = root / "jobs" / jid / "a01"
        digest = "a"*64
        leaf = native_leaf(base, job, digest)
        file = leaf / "post/reports/summary_metrics_wide.csv"
        manifest = read_object(leaf / "manifest.json")
        result = dict(leaf=str(leaf), factors=job["factors"], stopping_bundle=job["level"],
                      mesh_sha256=digest, pair_sha256=[manifest["final_case_sha256"], manifest["final_data_sha256"]],
                      artifacts={str(file): sha256_file(file)}, response=dict(valid=True, installed_lmh=24,
                      pressure_gradient_pa_per_m=70000), native_cp_c_modulus=1.03,
                      native_acceptance={"raw": {"convergence_quality": "PASS"}},
                      diagnostic_gate={"convergence_quality": "FAIL"},
                      solver_s=60, extraction_s=12, mesh_s=45, cad_s=27, standardized_total_s=144)
        if jid == "27":
            result["native_cp_c_modulus"] = None
        atomic_json(base / "result.json", result)
        entry["result"] = f"jobs/{jid}/a01/result.json"
    atomic_json(root / "validation.state.json", state)
    return root


# Longest path below tmp_path: jobs/26B/a01/d/meshes/.../<geo>_<mesh>.msh.h5
Q5_TREE = 181


@pytest.mark.parametrize("interrupt", [False, True])
def test_q5_only_fresh_pair_replay_and_combine(tmp_path, monkeypatch, cli, interrupt):
    from mfbo import validation_worker as worker
    require_path_room(tmp_path, Q5_TREE)

    production = make_production(tmp_path, cli, monkeypatch)
    protected = {p: p.read_bytes() for p in production.rglob("*") if p.is_file()}
    root = tmp_path / Q5_RECOVERY_CAMPAIGN
    monkeypatch.setattr(cli, "host_only", lambda args: (root, tmp_path))
    monkeypatch.setattr(cli, "runner_lock", lambda *args: nullcontext())
    monkeypatch.setattr(cli, "disk_check", lambda *args: None)
    monkeypatch.setattr(worker, "disk_check", lambda *args: None)
    monkeypatch.setattr(cli.job_queue, "require_no_live_fluent", lambda *args: None)
    monkeypatch.setattr(cli, "preflight_q5", lambda r, s, jobs, f, a:
                        q5.inspect_sources(r, s, jobs, f, cli.queue_fingerprint))
    calls = []

    def launch(self, script, args, **kwargs):
        calls.append((self.job["id"], Path(script).stem))
        if script.endswith("mesh_mfbo_case.py"):
            build_mesh(root, self.job)
        else:
            assert script.endswith("solve_mfbo_case.py")
            assert "--init-from" not in args
            manifest = read_object(q5.model_paths(root, self.job)[1] / "manifest.json")
            leaf = native_leaf(self.attempt, self.job, manifest["mesh_sha256"])
            local_mesh = self.data / "meshes/pillar" / self.job["geo"] / self.job["mesh"]
            atomic_json(local_mesh / "manifest.json", dict(manifest, inlet_profile_G=1.005))
            atomic_json(leaf / "manifest.json", dict(read_object(leaf / "manifest.json"),
                        inlet_bc_type="parabolic", u_mean_ms=.2/1.005))

    def diagnostic(self, leaf, **kwargs):
        nonlocal interrupt
        if interrupt:
            interrupt = False
            raise KeyboardInterrupt()
        for ext in ("json", "npz"):
            (leaf / "post/reports" / ("validation_membrane." + ext)).write_bytes(b"fixture")

    monkeypatch.setattr(worker.Worker, "launch", launch)
    monkeypatch.setattr(worker.Worker, "extract", diagnostic)
    assert cli.main(["preflight", "--q5-recovery"]) == 0
    assert not root.exists()
    assert cli.main(["prepare", "--q5-recovery"]) == 0
    expected_exit = 2 if interrupt else 0
    assert cli.main(["run", "--q5-recovery", "--confirm-production"]) == expected_exit
    assert cli.main(["run", "--q5-recovery", "--confirm-production", "--resume"]) == 0
    assert calls == [("25", "mesh_mfbo_case"), ("25", "solve_mfbo_case"), ("26B", "solve_mfbo_case")]
    assert cli.main(["combine-q5", "--q5-recovery"]) == 0
    result = read_object(root / "q5_combined.json")
    assert len(result["rows"]) == 8
    recovered = [r for r in result["rows"] if r["job_id"] in q5.IDS]
    assert len({r["mesh_sha256"] for r in recovered}) == 1
    assert all(r["response_valid"] and r["mesh_solve_extract_s"] == 117 and r["standardized_total_s"] == 144
               for r in recovered)
    effects = result["analysis"]["effects"]
    assert "cp_c_excess" not in effects and len(effects["installed_lmh"]) == 7
    assert not result["analysis"]["complete"]
    assert protected == {p: p.read_bytes() for p in production.rglob("*") if p.is_file()}
    path = root / "jobs/26B/a01/result.json"
    atomic_json(path, dict(read_object(path), mesh_sha256="b"*64))
    with pytest.raises(Blocked, match="paired mesh"):
        cli.main(["combine-q5", "--q5-recovery"])
    check_path_room(tmp_path, Q5_TREE)


def test_incomplete_checkpoint_never_reused(tmp_path):
    path = tmp_path / "mesh"
    path.mkdir()
    (path / "s.msh.h5").write_bytes(b"surface")
    with pytest.raises(Blocked, match="gated Q5"):
        q5.check_mesh(path, JOBS[0], "a"*64)


def test_resume_does_not_accept_other_mesh_changes(tmp_path):
    local, leaf = tmp_path / "local", tmp_path / "leaf"
    shared = dict(bl=12, mesh_sha256="a"*64, inlet_profile_G=None)
    atomic_json(local / "manifest.json", dict(shared, bl=4, inlet_profile_G=1.005))
    atomic_json(leaf / "manifest.json", dict(mesh_sha256="a"*64, inlet_bc_type="parabolic", u_mean_ms=.2/1.005))
    with pytest.raises(Blocked, match="shared Q5 mesh"):
        q5.resume_mesh(local, leaf, shared, JOBS[0])


@pytest.mark.parametrize("change", ["active", "incomplete", "completed_25", "tampered"])
def test_refuse_wrong_production_state(tmp_path, cli, monkeypatch, change):
    root = make_production(tmp_path, cli, monkeypatch)
    state = read_object(root / "validation.state.json")
    if change == "active":
        state["jobs"]["29"]["status"] = "running"
    elif change == "incomplete":
        state["jobs"].pop("29")
    elif change == "completed_25":
        state["jobs"]["25"]["status"] = "completed"
    else:
        state["fingerprint"] = "wrong"
    atomic_json(root / "validation.state.json", state)
    with pytest.raises(Blocked):
        q5.inspect_sources(tmp_path / Q5_RECOVERY_CAMPAIGN, tmp_path, JOBS, FIDELITY, cli.queue_fingerprint)


def write_generator_cad(directory, job):
    geo = job["geo"]
    directory.mkdir(parents=True)
    pmdb = directory / (geo + ".pmdb")
    pmdb.write_bytes(geo.encode())
    dp, dh, df = map(float, job["dimensions"])
    n = (job.get("level") or {}).get("n_active") or 7
    atomic_json(directory / (geo + "_meta.json"), generator_pillar_meta(
        geo_id=geo, d_p_mm=dp, d_h_mm=dh, d_f_mm=df, n_active=n, pmdb_sha256=sha256_file(pmdb)))
    return directory / (geo + "_meta.json")


Q1_JOBS = {j["geo"]: j for j in plan(FIDELITY) if j["group"] == "Q1" and j.get("dimensions")}
SOLID = "MFP_d0750_h0000_f0400"
BORED = "MFP_d0750_h0075_f0400"


@pytest.mark.parametrize("geo", sorted(Q1_JOBS))
def test_generator_face_counts_pass_for_every_q1_design(tmp_path, geo):
    """Solid pillars carry the generator's explicit wall_spacer_hole: 0."""
    job = Q1_JOBS[geo]
    meta = write_generator_cad(tmp_path / geo, job)
    counts = read_object(meta)["face_counts"]
    assert set(counts) == set(cad._BASE_LABELS) | {cad._HOLE_LABEL}
    assert (counts[cad._HOLE_LABEL] == 0) == (float(job["dimensions"][1]) == 0.0)
    assert len(q5.cad_hashes(tmp_path / geo, job, require_timing=False)) == 2


@pytest.mark.parametrize("geo, change, field", [
    (SOLID, lambda c: c.update(wall_spacer_hole=1), "face_counts[wall_spacer_hole]: 1 faces on a solid"),
    (SOLID, lambda c: c.pop("wall_spacer_hole"), "missing ['wall_spacer_hole']"),
    (BORED, lambda c: c.update(wall_spacer_hole=0), "face_counts[wall_spacer_hole]: 0 is not positive"),
    (BORED, lambda c: c.pop("wall_spacer_hole"), "missing ['wall_spacer_hole']"),
    (SOLID, lambda c: c.update(inlet=0), "face_counts[inlet]: 0 is not positive"),
    (BORED, lambda c: c.update(wall_top_mem=True), "face_counts[wall_top_mem]: True is not an integer"),
    (SOLID, lambda c: c.update(wall_spacer_hole=0.0), "face_counts[wall_spacer_hole]: 0.0 is not an integer"),
    (SOLID, lambda c: c.update(wall_extra=1), "unexpected ['wall_extra']"),
])
def test_face_count_contract_names_the_field(tmp_path, geo, change, field):
    job = Q1_JOBS[geo]
    meta = write_generator_cad(tmp_path / geo, job)
    info = read_object(meta)
    change(info["face_counts"])
    atomic_json(meta, info)
    with pytest.raises(Blocked) as error:
        q5.cad_hashes(tmp_path / geo, job, require_timing=False)
    assert field in str(error.value)


@pytest.mark.parametrize("key, value, field", [
    ("inputs", {"d_p_mm": .75, "d_h_mm": 0.0, "d_f_mm": .4, "geo_id": "x"}, "inputs: meta"),
    ("node_count", 1, "node_count: meta 1 != expected"),
    ("pmdb_sha256", "0" * 64, "pmdb_sha256: meta '" + "0" * 64),
    ("geo_id", "other", "geo_id: meta 'other'"),
])
def test_cad_mismatch_names_the_field(tmp_path, key, value, field):
    job = Q1_JOBS[SOLID]
    meta = write_generator_cad(tmp_path / SOLID, job)
    info = read_object(meta)
    info[key] = value
    atomic_json(meta, info)
    with pytest.raises(Blocked) as error:
        q5.cad_hashes(tmp_path / SOLID, job, require_timing=False)
    assert field in str(error.value)
    assert "face_counts" not in str(error.value)
