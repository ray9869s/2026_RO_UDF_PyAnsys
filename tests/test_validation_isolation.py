"""The validation membrane export guard, through the real report worker entry.

``scripts/pyfluent_report_extract.py`` runs as ``__main__`` with the real post
config, overrides, path resolution and guard. Only ``launch_fluent`` is replaced:
reaching it means every check before Fluent passed. A refusal is the worker's own
``ValueError`` before anything is written under the leaf.
"""

from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys

import pytest

from helpers import CONFIGS_DIR, REPO_ROOT, SCRIPTS_DIR
from ro.manifest import read_run_manifest, write_run_manifest
from ro.paths import using_data_root
from ro.solver_common import sha256_file
from ro.validation_campaign import (
    BENCHMARK_EXPANSION_CAMPAIGN, CAMPAIGN, EXTRACT_RECOVERY_CAMPAIGN, INIT_RECOVERY_CAMPAIGN, MEMBRANE_CAMPAIGNS, Q1_RECOVERY_CAMPAIGN,
    Q5_RECOVERY_CAMPAIGN, Q6_RECOVERY_CAMPAIGN, R01_RECOVERY_CAMPAIGN, UDF, atomic_json, membrane_leaf,
    queue_fingerprint, unlinked, workspace,
)
from test_manifest import FAMILY, GEO_ID, MESH_ID, RUN_ID, run_payload

EXTRACT_PATH = SCRIPTS_DIR / "pyfluent_report_extract.py"
GUARD = "isolated validation leaf"


class ExtractReachedFluent(RuntimeError):
    """Sentinel raised in place of a real Fluent launch."""


def job_record(campaign, jid, pair):
    """The queue record each campaign's runner would hold for this leaf."""
    identity = dict(family=FAMILY, geo=GEO_ID, mesh=MESH_ID, run=RUN_ID)
    if campaign == R01_RECOVERY_CAMPAIGN:
        return dict(id=jid, group="R", kind="historical_extract", hashes=pair,
                    source_id=f"campaign_v3/runs/{FAMILY}/{GEO_ID}/{MESH_ID}/{RUN_ID}")
    if campaign == EXTRACT_RECOVERY_CAMPAIGN:
        return dict(id=jid, group="Q1", kind="extract_only", **identity, source={"final_sha256": pair})
    if campaign == BENCHMARK_EXPANSION_CAMPAIGN:
        return dict(id=jid, group="G1", kind="benchmark_solve", **identity, velocity="0.05", trial=True)
    return dict(id=jid, group="Q1", kind="solve", **identity)


def touch(path, data):
    path.write_bytes(data)
    return path


def write_leaf(leaf):
    leaf.mkdir(parents=True)
    payload = run_payload()
    payload["mesh_id"] = MESH_ID
    payload["u_mean_source_mesh_id"] = MESH_ID
    for ext, field in (("cas", "final_case_sha256"), ("dat", "final_data_sha256")):
        payload[field] = sha256_file(touch(leaf / f"{GEO_ID}_{RUN_ID}_final.{ext}.h5", ext.encode()))
    with using_data_root(leaf.parents[4]):
        write_run_manifest(leaf, payload)
        manifest = read_run_manifest(leaf)
    shutil.copy2(REPO_ROOT / "udfs" / UDF, leaf / UDF)
    (leaf / "fluent-y1.trn").write_text("y1 area-weighted mean = 5.0 um\n", encoding="utf-8")
    return [manifest.get("final_case_sha256"), manifest.get("final_data_sha256")]


def campaign_leaf(source, campaign, jid="2", *, status="running", attempt="a01", queue_source=None):
    """``<source>/<campaign>/jobs/<jid>/<attempt>/d/runs/...`` with a sealed queue and a running state."""
    root = source / campaign
    data = root / "jobs" / jid / attempt / "d"
    leaf = data / "runs" / FAMILY / GEO_ID / MESH_ID / RUN_ID
    pair = write_leaf(leaf)
    queue = dict(schema_version=1, campaign_id=campaign, git_head="0" * 40,
                 source_root=str(queue_source or source), jobs=[job_record(campaign, jid, pair)])
    key = queue_fingerprint(queue)
    atomic_json(root / "validation.queue.json", dict(queue, fingerprint=key))
    atomic_json(root / "validation.state.json", dict(fingerprint=key, jobs={jid: dict(
        id=jid, status=status, attempt=attempt,
        attempts=[dict(attempt=attempt, directory=f"jobs/{jid}/{attempt}")])}))
    return root, data, leaf


def run_worker(monkeypatch, data, leaf, *, script=EXTRACT_PATH, **overrides):
    """The real report worker main up to its Fluent launch."""
    monkeypatch.setenv("RO_DATA_ROOT", str(data))
    monkeypatch.setenv("PYFLUENT_PROJECT_ROOT", str(REPO_ROOT))
    monkeypatch.setenv("PYFLUENT_POST_CONFIG", str(CONFIGS_DIR / "post_config.py"))
    monkeypatch.setenv("RO_VALIDATION_MEMBRANE", "1")
    monkeypatch.setattr(sys, "argv", ["pyfluent_report_extract.py"])
    monkeypatch.setenv("PYFLUENT_POST_OVERRIDES", json.dumps({
        "geo_name": GEO_ID, "case_name": RUN_ID, "case_path": str(leaf), "n_buffer_in": 1, "n_active": 7,
        "n_buffer_out": 3, "cell_length_x_m": 0.003465, "buffer_length_in_m": 0.003465,
        "buffer_length_out_m": 0.00693, **overrides}))
    import ansys.fluent.core as pyfluent

    def stop(*_args, **_kwargs):
        raise ExtractReachedFluent("launch_fluent")

    monkeypatch.setattr(pyfluent, "launch_fluent", stop)
    saved_main = sys.modules.get("__main__")
    try:
        runpy.run_path(str(script), run_name="__main__")
    finally:
        if saved_main is None:
            sys.modules.pop("__main__", None)
        else:
            sys.modules["__main__"] = saved_main


def accepted(monkeypatch, capsys, data, leaf, **overrides):
    with pytest.raises(ExtractReachedFluent):
        run_worker(monkeypatch, data, leaf, **overrides)
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if line.startswith("VALIDATION_LEAF "))
    return json.loads(line.split(" ", 1)[1])


def refused(monkeypatch, capsys, data, leaf, match, **overrides):
    with pytest.raises(ValueError, match=match):
        run_worker(monkeypatch, data, leaf, **overrides)
    assert "VALIDATION_LEAF" not in capsys.readouterr().out
    assert not (leaf / "post").exists()


@pytest.mark.parametrize("campaign,jid", [
    (CAMPAIGN, "1"), (Q1_RECOVERY_CAMPAIGN, "2"), (INIT_RECOVERY_CAMPAIGN, "17A"),
    (Q5_RECOVERY_CAMPAIGN, "25"), (R01_RECOVERY_CAMPAIGN, "R01"), (EXTRACT_RECOVERY_CAMPAIGN, "26B"),
    (BENCHMARK_EXPANSION_CAMPAIGN, "b01"),
])
def test_every_approved_validation_leaf_reaches_fluent(tmp_path, monkeypatch, capsys, campaign, jid):
    root, data, leaf = campaign_leaf(tmp_path.resolve() / "s", campaign, jid)
    found = accepted(monkeypatch, capsys, data, leaf)
    assert found["campaign"] == campaign and found["job_id"] == jid and found["attempt"] == "a01"
    assert found["root"] == str(root) and (leaf / "post").is_dir()


def test_approved_campaigns_are_explicit():
    assert set(MEMBRANE_CAMPAIGNS) == {CAMPAIGN, Q1_RECOVERY_CAMPAIGN, INIT_RECOVERY_CAMPAIGN,
                                       Q5_RECOVERY_CAMPAIGN, R01_RECOVERY_CAMPAIGN, EXTRACT_RECOVERY_CAMPAIGN,
                                       BENCHMARK_EXPANSION_CAMPAIGN}
    with pytest.raises(TypeError):
        workspace("/x/validation_20261216")   # no default campaign
    with pytest.raises(ValueError, match="Unknown validation campaign"):
        workspace("/x/validation_20261216_anything", campaign="validation_20261216_anything")


@pytest.mark.parametrize("historical", ["campaign_v3", "mfbo3d"])
def test_historical_leaves_are_refused(tmp_path, monkeypatch, capsys, historical):
    data = tmp_path.resolve() / "s" / historical
    leaf = data / "runs" / FAMILY / GEO_ID / MESH_ID / RUN_ID
    write_leaf(leaf)
    refused(monkeypatch, capsys, data, leaf, GUARD)


def test_q6_and_unapproved_roots_are_refused(tmp_path, monkeypatch, capsys):
    _, data, leaf = campaign_leaf(tmp_path.resolve() / "s", Q6_RECOVERY_CAMPAIGN, "28")
    refused(monkeypatch, capsys, data, leaf, GUARD)
    data = tmp_path.resolve() / "s" / "validation_20261216_copy" / "jobs/2/a01/d"
    leaf = data / "runs" / FAMILY / GEO_ID / MESH_ID / RUN_ID
    write_leaf(leaf)
    refused(monkeypatch, capsys, data, leaf, GUARD)


def test_an_approved_name_elsewhere_is_refused(tmp_path, monkeypatch, capsys):
    source = tmp_path.resolve() / "s"
    # A campaign directory without a sealed queue.
    data = tmp_path.resolve() / "elsewhere" / Q1_RECOVERY_CAMPAIGN / "jobs/2/a01/d"
    leaf = data / "runs" / FAMILY / GEO_ID / MESH_ID / RUN_ID
    write_leaf(leaf)
    refused(monkeypatch, capsys, data, leaf, "sealed queue")
    # A sealed queue whose source root is not the directory holding the campaign.
    _, data, leaf = campaign_leaf(tmp_path.resolve() / "copy", EXTRACT_RECOVERY_CAMPAIGN, queue_source=source)
    refused(monkeypatch, capsys, data, leaf, "does not identify")
    # One approved campaign inside another.
    _, data, leaf = campaign_leaf(source / CAMPAIGN / "x", EXTRACT_RECOVERY_CAMPAIGN)
    refused(monkeypatch, capsys, data, leaf, GUARD)


def test_links_traversal_and_escaping_paths_are_refused(tmp_path, monkeypatch, capsys):
    source = tmp_path.resolve() / "s"
    root, data, leaf = campaign_leaf(source, EXTRACT_RECOVERY_CAMPAIGN)
    # A linked job directory: the worker resolves it, so the leaf is not the requested path.
    real = root / "jobs" / "2"
    moved = tmp_path.resolve() / "moved"
    real.rename(moved)
    os.symlink(moved, real, target_is_directory=True)
    refused(monkeypatch, capsys, data, leaf, "canonical, unlinked")
    with pytest.raises(ValueError, match="reparse"):
        unlinked(root, leaf)
    real.unlink()
    moved.rename(real)
    # Traversal inside the requested path.
    traversed = data / "runs" / ".." / "runs" / FAMILY / GEO_ID / MESH_ID / RUN_ID
    refused(monkeypatch, capsys, data, leaf, "canonical, unlinked", case_path=str(traversed))
    # A final pair (or any output) outside the leaf.
    outside = tmp_path.resolve() / "outside.cas.h5"
    outside.write_bytes(b"cas")
    refused(monkeypatch, capsys, data, leaf, "Unsafe validation output", final_case_file=str(outside))
    accepted(monkeypatch, capsys, data, leaf)


@pytest.mark.parametrize("change,match", [
    ("fingerprint", "sealed queue"),
    ("status", "No running validation job"),
    ("attempt", "No running validation job"),
    ("identity", "identity differs"),
    ("pair", "another final pair"),
    ("data_root", "RO_DATA_ROOT"),
])
def test_metadata_mismatch_is_refused(tmp_path, monkeypatch, capsys, change, match):
    source = tmp_path.resolve() / "s"
    root, data, leaf = campaign_leaf(source, EXTRACT_RECOVERY_CAMPAIGN, status="failed" if change == "status" else
                                     "running", attempt="a01")
    queue = json.loads((root / "validation.queue.json").read_text(encoding="utf-8"))
    state = json.loads((root / "validation.state.json").read_text(encoding="utf-8"))
    job = queue["jobs"][0]
    if change == "fingerprint":
        job["run"] = "u0p3_p6M"
    if change == "attempt":
        state["jobs"]["2"]["attempt"] = "a02"
    if change in ("identity", "pair"):
        if change == "identity":
            job["geo"] = "D1225_a30"
        else:
            job["source"]["final_sha256"] = ["0" * 64, "1" * 64]
        queue.pop("fingerprint")
        queue["fingerprint"] = state["fingerprint"] = queue_fingerprint(queue)
    atomic_json(root / "validation.queue.json", queue)
    atomic_json(root / "validation.state.json", state)
    if change == "data_root":
        data = root / "jobs/2/a01"
    refused(monkeypatch, capsys, data, leaf, match)


def test_guard_needs_the_explicit_case_path_and_data_root(tmp_path):
    root, data, leaf = campaign_leaf(tmp_path.resolve() / "s", EXTRACT_RECOVERY_CAMPAIGN)
    with pytest.raises(ValueError, match="explicit case_path"):
        membrane_leaf(leaf, requested=None, data_root=str(data))
    with pytest.raises(ValueError, match="explicit case_path"):
        membrane_leaf(leaf, requested=str(leaf), data_root=None)
    assert membrane_leaf(leaf, requested=str(leaf), data_root=str(data))["kind"] == "extract_only"


def test_the_f0f17cf_worker_refuses_every_recovery_leaf_and_this_one_accepts(tmp_path, monkeypatch, capsys):
    """The Windows failure, reproduced with the report worker of the running revision."""
    old = tmp_path / "f0f17cf" / "pyfluent_report_extract.py"
    old.parent.mkdir()
    old.write_bytes(subprocess.check_output(
        ["git", "show", "f0f17cf93fea3367a8c8a1af5b5982aca2d30ddb:scripts/pyfluent_report_extract.py"], cwd=REPO_ROOT))
    source = tmp_path.resolve() / "s"
    for campaign, jid in ((Q1_RECOVERY_CAMPAIGN, "2"), (INIT_RECOVERY_CAMPAIGN, "17A"),
                          (Q5_RECOVERY_CAMPAIGN, "25"), (R01_RECOVERY_CAMPAIGN, "R01")):
        _, data, leaf = campaign_leaf(source, campaign, jid)
        with pytest.raises(ValueError, match="Validation membrane export requires an isolated validation leaf.$"):
            run_worker(monkeypatch, data, leaf, script=old)
        assert not (leaf / "post").exists()
        assert accepted(monkeypatch, capsys, data, leaf)["campaign"] == campaign
