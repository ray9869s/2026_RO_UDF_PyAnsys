"""Offline checks only; never construct or launch a Fluent session."""

import csv
import importlib.util
from pathlib import Path

import numpy as np
import pytest

SPEC = importlib.util.spec_from_file_location("udf_cm0_diag", Path(__file__).with_name("udf_cm0_diag.py"))
diag = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(diag)


@pytest.fixture
def constants():
    return diag.read_constants(diag.PROJECT / "udfs" / "260822_RO_UDF.c")


def test_high_salt_reconstructs_positive_and_low_flux(constants):
    result = diag.recompute(np.array([5000., 11000.]) * .05844 / 998.2,
                            np.array([6e6, 6e6]), np.array([1e-5, 1e-5]), 101325., constants)
    np.testing.assert_allclose(result["py_cwall"], [5000.048244972856, 11000.018691212867])
    np.testing.assert_allclose(result["py_jw_second"], [7.977267932307547e-9, 3.089641083604724e-9], rtol=1e-10)


def test_nan_clamp_model_and_film_nonfinite_are_preserved(constants):
    result = diag.recompute(np.array([np.nan, .035, .035]), np.array([6e6] * 3),
                            np.array([1e-5, np.nan, np.inf]), 101325., constants)
    assert result["py_yi_clamped"][0] == 1.
    assert result["py_cwall"][0] >= 17000.
    assert np.isnan(result["py_cwall"][1])
    assert np.isposinf(result["py_cwall"][2])
    # MAX(NaN, 0) returns 0 in the explicitly selected ordered ternary model.
    assert result["py_jw_second"][1] == 0.


def test_installed_ternary_macro_order_can_change_nan_result(constants):
    headers = {
        "MIN": [{"definition": "#define MIN(x,y) (((x) < (y)) ? (x) : (y))"}],
        "MAX": [{"definition": "#define MAX(a,b) (((a) > (b)) ? (a) : (b))"}],
    }
    modes, confirmed = diag.macro_model(headers)
    assert modes == diag.DEFAULT_MACROS
    assert all(confirmed.values())
    assert diag.parse_macro("MAX", "#define MAX(x,y) (((x)<(y)) ? (y) : (x))") == ("<", 1, 0)
    # An alternative valid MIN/MAX implementation can turn NaN species into
    # zero instead of one. This is why the report preserves header evidence.
    alternative = {"MIN": (">", 1, 0), "MAX": ("<", 1, 0)}
    result = diag.recompute(np.array([np.nan]), np.array([6e6]), np.array([1e-5]), 101325., constants, alternative)
    assert result["py_cwall"][0] == 0.
    np.testing.assert_allclose(result["py_jw_second"], 1.5e-5)
    assert diag.macro_model({})[1] == {"MIN": False, "MAX": False}


def test_classification_does_not_hide_nonfinite():
    assert diag.classify([0., 17000., 18000., 500., np.nan, np.inf, -np.inf]).tolist() == [
        "cm0", "cmmax", "cmmax", "normal", "nonfinite", "nonfinite", "nonfinite"]


def test_sink_subtracts_salt_and_sums_cell_area():
    udm = np.zeros((3, 13))
    volume = np.array([1e-12, 2e-12, 1e-12])
    udm[:, 6] = 1.5e-5
    udm[:, 11] = [2e-9, 5e-9, 0]
    udm[:, 0] = [100., 20., 0]
    udm[:, 1] = udm[:, 0] + 998.2 * udm[:, 6] * udm[:, 11] / volume
    lhs, rhs, relative, valid = diag.sink_identity(udm, volume, 998.2)
    np.testing.assert_allclose(lhs, rhs)
    assert np.all(relative < 1e-12)
    assert valid.tolist() == [True, True, False]
    udm[1, 1] = 20.
    assert diag.sink_identity(udm, volume, 998.2)[2][1] == 1.


def test_centroid_matching_is_unique_and_checks_distance():
    zone = dict(x=np.array([0., 1., 1.]), y=np.zeros(3), z=np.zeros(3))
    clip = dict(x=np.array([.5e-10, 1., 2.]), y=np.zeros(3), z=np.zeros(3))
    assert diag.centroid_matches(zone, clip).tolist() == [0, -2, -1]
    clip = dict(x=np.array([0., .5e-10]), y=np.zeros(2), z=np.zeros(2))
    assert diag.centroid_matches(zone, clip).tolist() == [-2, -2]


def test_clip_mismatch_includes_cm0_evidence():
    zone = dict(x=np.array([0., 1.]), y=np.zeros(2), z=np.zeros(2), bv_false_udm_7=np.array([600., 0.]))
    clip = dict(x=np.array([0., 1.]), y=np.zeros(2), z=np.zeros(2), bv_false_udm_7=np.array([0., 0.]))
    result = diag.compare_clip(zone, clip)
    assert result["clip_cm0_matched"] == 2
    assert result["clip_cm0_zone_positive"] == 1


def test_csv_keeps_nan_inf_and_counts(tmp_path):
    values = np.array([0., np.nan, np.inf, -np.inf])
    path = tmp_path / "faces.csv"
    diag.array_csv(path, {"field": values})
    with path.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["field"] for row in rows] == ["0.0", "nan", "inf", "-inf"]
    assert diag.stats(values) == dict(n=4, finite=1, nan=1, **{"+inf": 1, "-inf": 1}, zero=1, min=0., max=0.)


def test_destination_refuses_leaf_ancestors_and_descendants(tmp_path):
    leaf = tmp_path / "campaign" / "runs" / "sin" / "geo" / "mesh" / "run"
    for path in (leaf, leaf / "post", leaf.parent):
        with pytest.raises(ValueError):
            diag.guard_destination(path, leaf)
    assert diag.guard_destination(tmp_path / "scratch", leaf) == tmp_path / "scratch"
    with pytest.raises(ValueError):
        diag.guard_destination("C:/ro_data/example", leaf)
    with pytest.raises(ValueError):
        diag.guard_destination("C:/ro_data_mfbo/campaign_v3/runs/sin/example", leaf)


def test_copy_hashes_inputs_and_refuses_mismatched_manifest(tmp_path):
    import json
    import hashlib

    leaf = tmp_path / "campaign" / "runs" / "sin" / "S_a144_l3465" / "mesh" / "u0p2_p6M"
    leaf.mkdir(parents=True)
    (leaf / "libudf").mkdir()
    for kind in ("cas", "dat"):
        (leaf / f"S_a144_l3465_u0p2_p6M_final.{kind}.h5").write_bytes(kind.encode())
    (leaf / "260822_RO_UDF.c").write_text("source")
    manifest = {"udf_version": "260822_RO_UDF.c", "final_case_sha256": hashlib.sha256(b"cas").hexdigest()}
    (leaf / "manifest.json").write_text(json.dumps(manifest))
    before = {p.name: p.read_bytes() for p in leaf.iterdir() if p.is_file()}
    scratch, _, _, provenance = diag.prepare(leaf, tmp_path / "scratch")
    assert (scratch / "libudf").is_dir()
    assert len(provenance) == 3
    assert before == {p.name: p.read_bytes() for p in leaf.iterdir() if p.is_file()}
    manifest["final_case_sha256"] = "wrong"
    (leaf / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(RuntimeError, match="Final hash differs"):
        diag.prepare(leaf, tmp_path / "other_scratch")


def test_report_can_record_preflight_failure(tmp_path):
    diag.report(tmp_path, {"status": "FAILED: unavailable input"}, [])
    text = (tmp_path / "REPORT.md").read_text()
    assert "UNRESOLVED" in text
    assert "not an established repair" not in text or "conditional" in text
