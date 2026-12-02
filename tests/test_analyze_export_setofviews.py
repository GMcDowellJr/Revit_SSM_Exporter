"""tools/analyze_export_setofviews.py, offline: Q1's fit and arithmetic, Q2's
per-view comparison on real TIFFs (byte-identical, pixel-identical,
differing, refused on dimensions), and every Q3 outcome -- ``per_call``,
``on_clock_inside_call``, ``unclassified`` and ``not_answerable_this_run``
(stall not present; present but no call long enough)."""
import json
import os

import numpy as np
import pytest
from PIL import Image

from tools import analyze_export_setofviews as an


# ---------------------------------------------------------------- Q1

def test_the_fit_recovers_a_line_and_refuses_one_n():
    fit = an.fit_linear([(1, 1200.0), (4, 1500.0), (16, 2700.0)])
    assert fit["a"] == pytest.approx(1100.0) and fit["b"] == pytest.approx(100.0)
    assert fit["max_abs_residual"] == pytest.approx(0.0, abs=1e-6)
    assert "refused" in an.fit_linear([(4, 1.0), (4, 2.0)])
    assert an.q1_reading(50.0) == "flat"
    assert an.q1_reading(1200.0) == "grows_with_n"
    assert an.q1_reading(500.0) == "intermediate"


def test_the_saving_is_arithmetic_from_a_and_b():
    s = an.commit_saving_ms(1160.0, 0.0, views=8, sizes=(4, 3))
    # 8 single commits at 1160 against 2 batched: 6 floors saved.
    assert s["4"]["per_commit_kind_ms"] == pytest.approx(6 * 1160.0)
    # 3 + 3 + 2: three batched commits.
    assert s["3"]["per_commit_kind_ms"] == pytest.approx(5 * 1160.0)
    assert s["4"]["all_commit_kinds_h_inference"] == pytest.approx(
        6 * 1160.0 * an.COMMITS_PER_VIEW / 3.6e6, abs=1e-3)
    grows = an.commit_saving_ms(0.0, 1160.0, views=8, sizes=(4,))
    assert grows["4"]["per_commit_kind_ms"] == pytest.approx(0.0)


def test_q1_points_carry_n_and_a_failed_memory_read_is_not_zero():
    rec = {"arm_s": [{"view_id": 1, "rollback_ms": 900.0,
                      "group": {"commit_ms": 1200.0, "memory_before": {"error": "x"},
                                "memory_after": {"private_bytes": 5}}}],
           "arm_b": [{"layout": "grouped", "n": 4, "index": 0, "view_ids": [1, 2, 3],
                      "rollback_ms": 1000.0,
                      "group": {"commit_ms": 1300.0,
                                "memory_before": {"private_bytes": 100, "working_set": 1},
                                "memory_after": {"private_bytes": 400, "working_set": 2}}}]}
    q1 = an.analyze_q1(rec)
    assert [p["n"] for p in q1["points"]] == [1, 3]           # the ACTUAL batch size
    assert q1["points"][0]["private_bytes_growth"] is None
    assert q1["points"][1]["private_bytes_growth"] == 300
    assert q1["memory_reads_failed"] == [1]
    assert q1["commit_fit"]["b"] == pytest.approx(50.0)
    assert q1["reading"] == "flat"


# ---------------------------------------------------------------- Q2 on TIFFs

def _tiff(path, arr, compression=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    img = Image.fromarray(np.asarray(arr, dtype=np.uint8), "RGB")
    if compression:
        img.save(path, compression=compression)
    else:
        img.save(path)


def _probe_dir(tmp_path, regime=("not_observed", "not_observed"), call_ms=1400.0):
    base = np.full((6, 8, 3), 255, dtype=np.uint8)
    base[2:4, 2:6] = (10, 20, 30)
    d = str(tmp_path)
    views = [1, 2, 3, 4]
    for v in views:
        _tiff(os.path.join(d, "single", "{0}_1.tiff".format(v)), base)
        _tiff(os.path.join(d, "single", "{0}_2.tiff".format(v)), base)
    batch_dir = os.path.join(d, "batched", "grouped_n4_00")
    _tiff(os.path.join(batch_dir, "1.tiff"), base)                       # byte-identical
    _tiff(os.path.join(batch_dir, "2.tiff"), base, compression="tiff_lzw")  # pixels only
    changed = base.copy()
    changed[0, 0] = (1, 2, 3)
    changed[5, 7] = (1, 2, 3)
    _tiff(os.path.join(batch_dir, "3.tiff"), changed)                    # two pixels
    _tiff(os.path.join(batch_dir, "4.tiff"), np.full((6, 11, 3), 255))   # 3 px wider
    files = dict((str(v), {"rel_path": os.path.join("batched", "grouped_n4_00",
                                                    "{0}.tiff".format(v)),
                           "dims": [11 if v == 4 else 8, 6]}) for v in views)
    record = {
        "finalized": True, "probe": {"version": "t"},
        "stall_regime": regime[0] if regime[0] == regime[1] else "changed_during_probe",
        "regime_start": {"state": regime[0]}, "regime_end": {"state": regime[1]},
        "views": {"9": {"refused": "crop A is 'model_crop_a'"}},
        "arm_s": [{"view_id": v, "fast_baseline_ms": 300.0, "rollback_ms": 800.0,
                   "group": {"commit_ms": 1200.0},
                   "exports": [{"accepted_px": 8, "actual_w": 8, "actual_h": 6}]}
                  for v in views],
        "arm_b": [{"layout": "grouped", "n": 4, "index": 0, "view_ids": views,
                   "pixel_size": 8, "accepted_px": 8, "fit_direction": "horizontal",
                   "export_image_ms": call_ms, "rollback_ms": 900.0,
                   "group": {"commit_ms": 1250.0}, "files": files,
                   "mapping": {"files_written": 5, "missing": [], "stray": ["t - x - y.tif"],
                               "ambiguous": [], "unresolved": [], "multiple": {},
                               "non_tiff": []}}]}
    with open(os.path.join(d, "probe_export_setofviews_20261201T120000.json"), "w") as f:
        json.dump(record, f)
    return d


def test_q2_compares_every_view_and_refuses_a_different_size(tmp_path):
    result = an.analyze(_probe_dir(tmp_path))
    row = result["q2"]["batches"][0]
    status = dict((v, x["status"]) for v, x in row["views"].items())
    assert status == {"1": "byte_identical", "2": "pixel_identical", "3": "pixels_differ",
                      "4": "refused_dimensions_differ"}
    assert row["views"]["3"]["differing_pixels"] == 2
    assert "differing_pixels" not in row["views"]["4"]               # never resampled
    assert row["views"]["4"]["dim_check"] == "mismatch"              # 11 wide for 8
    assert row["per_view_retry"]["views_failing_dim_check"] == ["4"]
    assert row["excess_ms"] == pytest.approx(1400.0 - 4 * 300.0)
    assert row["baseline_sum_ms"] == pytest.approx(1200.0)
    assert row["stray_files"] == ["t - x - y.tif"]
    assert result["q2"]["repeat_control"] == dict((str(v), "byte_identical")
                                                  for v in (1, 2, 3, 4))
    assert result["refused_views"] == {"9": "crop A is 'model_crop_a'"}
    assert result["q3"]["q3"] == "not_answerable_this_run"
    assert "not present" in result["q3"]["reason"]


def test_a_missing_file_is_no_file_and_excess_refuses_a_px_mismatch(tmp_path):
    d = _probe_dir(tmp_path)
    path = os.path.join(d, "probe_export_setofviews_20261201T120000.json")
    rec = json.load(open(path))
    del rec["arm_b"][0]["files"]["2"]
    rec["arm_s"][0]["exports"][0]["accepted_px"] = 16
    json.dump(rec, open(path, "w"))
    row = an.analyze(d)["q2"]["batches"][0]
    assert row["views"]["2"]["status"] == "no_file"
    assert row["excess_ms"] is None and "different PixelSize" in row["excess_refused"]


def test_main_writes_the_analysis_beside_the_record(tmp_path):
    d = _probe_dir(tmp_path)
    assert an.main([d]) == 0
    assert json.load(open(os.path.join(d, "export_setofviews_analysis.json")))["q1"]


# ---------------------------------------------------------------- Q3

def _same(_a, _b):
    return {"status": "byte_identical"}


def _q3(tmp_path, call_ms, baseline_each=25000.0, regime=("present", "present")):
    d = _probe_dir(tmp_path, regime=regime, call_ms=call_ms)
    path = os.path.join(d, "probe_export_setofviews_20261201T120000.json")
    rec = json.load(open(path))
    for s in rec["arm_s"]:
        s["fast_baseline_ms"] = baseline_each
    json.dump(rec, open(path, "w"))
    return an.analyze(d, compare=_same)["q3"]


def test_q3_per_call():
    # 4 x 25 s = 100 s of fast work, one 21 s stall in the whole call.
    assert an.q3_classify(121050.0, 21050.0)[0] == "per_call"


def test_q3_on_clock_inside_call():
    # Clock: n = T / 50 s and T = 100 s + n * 21.05 s, so n = 100 / 28.95.
    n = 100.0 / (50.0 - 21.05)
    reading, n_obs, n_clock = an.q3_classify(100000.0 + n * 21050.0, n * 21050.0)
    assert reading == "on_clock_inside_call" and n_obs == pytest.approx(n_clock, abs=0.01)


def test_q3_readings_through_the_record(tmp_path):
    q3 = _q3(tmp_path / "a", 121050.0)
    assert q3["q3"] == "per_call" and q3["calls"][0]["stalls_observed"] == pytest.approx(1.0)
    n = 100.0 / (50.0 - 21.05)
    assert _q3(tmp_path / "b", 100000.0 + n * 21050.0)["q3"] == "on_clock_inside_call"
    # No stall in a 100 s call while the stall is present: neither reading.
    q3 = _q3(tmp_path / "c", 100200.0)
    assert q3["q3"] == "unclassified" and q3["calls"][0]["excess_ms"] == pytest.approx(200.0)


def test_q3_not_answerable_when_the_stall_was_not_present_at_both_ends(tmp_path):
    for i, regime in enumerate((("not_observed", "not_observed"), ("present", "not_observed"),
                                ("not_observed", "present"))):
        q3 = _q3(tmp_path / str(i), 121050.0, regime=regime)
        assert q3["q3"] == "not_answerable_this_run", regime
        assert "calls" not in q3


def test_q3_not_answerable_when_no_call_reaches_90_s_and_says_what_would(tmp_path):
    q3 = _q3(tmp_path, 41050.0, baseline_each=5000.0)   # 4 x 5 s = 20 s
    assert q3["q3"] == "not_answerable_this_run"
    assert "90 s" in q3["reason"]
    reach = q3["reach_90s"]
    assert reach["batch_size_needed_at_this_pixel_size"] == 18
    assert reach["pixel_size_needed_at_this_batch_size_inference"] == 17   # 8 * sqrt(4.5)
    assert reach["label"].startswith("INFERENCE")
