"""Session selection tests. No Fluent session is created."""

import os
from pathlib import PureWindowsPath
import time

import pytest

from ro.expression_window import marker
from ro.mesh_common import _parse_surface_skewness_table
from ro.q5_transcript import MeshTranscript, workflow_paths
from ro.validation_campaign import HF_MESH, Q5_RECOVERY_CAMPAIGN
from test_mesh_ledger import load_meshing_code

GEO = "MFP_d0750_h0056_f0400_n3"
# Table reconstructed from the operator's Job 25 excerpt, using the Fluent header.
TABLE = """
name skewed-cells (> 0.80) averaged-skewness maximum-skewness face count
------------------------------------------- ---------------- ---------------- ----------
ac08d6d8-fd23-460e-b57b-2466098dee3b-solid 0 0.01985942 0.52329826 184718
"""
SUMMARY = "Surface Meshing complete in 0.73 minutes, with a maximum skewness of 0.52."
NATIVE = "fluent-20261221-211140-44392.trn"


def test_original_parser_job25_repeated_uuid_solid():
    assert _parse_surface_skewness_table(TABLE * 2 + SUMMARY) == dict(
        averaged_skewness=pytest.approx(.01985942), max_skewness=.52329826,
        skewed_faces_over_080=0, skewed_face_fraction=0, surface_face_count=184718)


@pytest.fixture
def capture(tmp_path):
    pmdb = tmp_path / f"{GEO}.pmdb"
    pmdb.write_bytes(b"geometry")
    (tmp_path / "fluent-old.trn").write_text(TABLE)
    stream = MeshTranscript(tmp_path / "mesh_log.txt", pmdb, HF_MESH)
    time.sleep(.015)  # File timestamps may be quantized to a filesystem clock tick.
    return stream


def transcript(capture, data=TABLE*2):
    return "\n".join((marker("RO_Q5_BEGIN", capture.identity), data, SUMMARY,
                      marker("RO_Q5_SURFACE", capture.identity), "Number of Cells = 12345",
                      "Minimum Orthogonal Quality = 0.09", "Maximum Aspect Ratio = 105",
                      marker("RO_Q5_END", capture.identity)))


@pytest.mark.parametrize("fallback", [False, True])
def test_both_gates_use_same_session_and_keep_raw_logs(capture, fallback):
    meshing = load_meshing_code()
    raw = transcript(capture)
    capture.log.write_text("MESHING INPUT SUMMARY" if fallback else raw)
    native = capture.directory / NATIVE
    native.write_bytes(raw.replace("\n", "\r\n").encode())
    path = capture.capture("surface", timeout=0)
    assert meshing.apply_surface_mesh_quality_gate(path, .85, .00003)["surface_face_count"] == 184718
    assert capture.capture("volume", timeout=0) == path
    metrics = meshing.apply_mesh_quality_gate(path, .05, 150, .85, .00003, True)
    assert metrics["surface_face_count"] == 184718
    assert metrics["max_aspect_ratio"] == 105
    for stage in capture.evidence["stages"].values():
        assert stage["fallback"] is fallback
        assert stage["path"] == str(native if fallback else capture.log)
        assert stage["prefix_sha256"]
    assert native.read_text() == raw
    assert capture.log.read_text() == ("MESHING INPUT SUMMARY" if fallback else raw)


@pytest.mark.parametrize("kind", [
    "missing", "old", "stale_mtime", "other_session", "other_geometry", "other_mesh",
    "ambiguous", "summary", "unmarked", "no_end", "malformed",
])
def test_no_unverified_transcript(capture, kind):
    path = capture.directory / NATIVE
    raw = transcript(capture)
    if kind == "old":
        path = capture.directory / "fluent-old.trn"
    if kind == "ambiguous":
        (capture.directory / "fluent-extra.trn").write_text(raw)
    if kind != "missing":
        path.write_text({
            "other_session": raw.replace(capture.token, "wrong"),
            "other_geometry": raw.replace(GEO, "D2450_a45"),
            "other_mesh": raw.replace(HF_MESH, "other"),
            "unmarked": TABLE, "no_end": raw.split("RO_Q5_SURFACE")[0],
            "summary": transcript(capture, ""), "malformed": raw.replace("184718", "bad"),
        }.get(kind, raw))
    if kind == "stale_mtime":
        os.utime(path, (1_600_000_000, 1_600_000_000))
    with pytest.raises(RuntimeError):
        capture.capture("surface", timeout=0)
    assert not capture.snapshot.exists()


@pytest.mark.parametrize("bad", [TABLE.replace("0.52329826", "0.851"),
                                 TABLE.replace(" 0 0.", " 6 0.")])
@pytest.mark.parametrize("fallback", [True, False])
def test_thresholds_never_bypassed(capture, bad, fallback):
    native = capture.directory / NATIVE
    native.write_text(transcript(capture, bad if fallback else TABLE))
    if not fallback:
        capture.log.write_text(transcript(capture, bad))
    with pytest.raises(RuntimeError, match="Surface mesh quality failed"):
        load_meshing_code().apply_surface_mesh_quality_gate(capture.capture("surface", timeout=0), .85, .00003)


def test_short_workflow_paths_and_budget():
    root = PureWindowsPath("C:/ro_data_mfbo") / Q5_RECOVERY_CAMPAIGN
    leaf = root / "m/meshes/pillar" / GEO / HF_MESH
    paths = workflow_paths(leaf)
    assert {p.name for p in paths if p.suffix == ".wft"} == {"s.wft", "v.wft"}
    assert max(len(str(p)) for p in paths) < 200
    with pytest.raises(ValueError, match="Shorten"):
        workflow_paths(leaf / ("x" * 130))
