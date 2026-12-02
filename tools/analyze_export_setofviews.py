#!/usr/bin/env python3
"""Offline analysis of a SetOfViews batching probe run.

    python tools/analyze_export_setofviews.py <probe dir> [--out <json>]

Reads ``probe_export_setofviews_<clock>.json`` and the TIFFs beside it
(tests/dynamo/probe_export_setofviews.py) and answers, from the record only:

  Q1  commits: commit ms against N, fitted ``commit_ms = a + b*N`` with
      residuals; private-bytes growth and rollback ms against N.
  Q2  the export call: per batch, the call's ExportImage time against the
      sum of its views' fast single baselines (``excess_ms``), beside the
      run's ``stall_regime``; per view, byte-identical to arm S, else
      pixel-identical, else the count of differing pixels. A view whose
      dimensions differ is REFUSED for pixel comparison, never resampled.
  Q3  the stall: only when ``stall_regime`` is "present" at both ends and a
      batched call's fast-baseline sum is 90 s or more. Otherwise
      ``"not_answerable_this_run"`` with the reason -- never "no stall in
      batched calls" from a run where the stall was not observed.

Writes ``export_setofviews_analysis.json`` into the probe directory (or
``--out``) and prints a summary. The thresholds are module constants and are
the ones docs/notes/export_setofviews_2026-12-01.md states before any run.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import os
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

SLOW_MS = 15000.0
# The stall's size (median 21.05 s above the fast baseline, run 20261118T1002)
# and its period (about one per ~50 s of export time while exporting).
STALL_MS = 21050.0
CLOCK_PERIOD_MS = 50000.0
Q3_MIN_BASELINE_SUM_MS = 90000.0
Q3_TOLERANCE_STALLS = 0.5
# The commit floor, OBSERVED minimum of suppress_commit / restore_commit.
COMMIT_FLOOR_MS = 1160.0
Q1_FLAT_B_MS = 0.15 * COMMIT_FLOOR_MS
Q1_GROWS_B_MS = 0.75 * COMMIT_FLOOR_MS
RUN_20261118_VIEWS = 1330
SAVING_BATCH_SIZES = (4, 16, 64)
# INFERENCE (export_floor note): about five fixed commits per view.
COMMITS_PER_VIEW = 5


def _num(value):
    """A number, or None for a missing or failed read (a dict with
    ``error``). Never a zero standing in for a failure."""
    if isinstance(value, bool) or value is None or isinstance(value, dict):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fit_linear(points):
    """PURE. Least squares ``y = a + b*x`` over ``[(x, y)]``. Refuses
    (returns a dict with ``refused``) with fewer than two distinct x."""
    pts = [(float(x), float(y)) for x, y in points if x is not None and y is not None]
    xs = sorted(set(x for x, _ in pts))
    if len(xs) < 2:
        return {"refused": "needs points at two or more distinct N; have {0}".format(xs),
                "points": len(pts)}
    n = float(len(pts))
    mx = sum(x for x, _ in pts) / n
    my = sum(y for _, y in pts) / n
    sxx = sum((x - mx) ** 2 for x, _ in pts)
    b = sum((x - mx) * (y - my) for x, y in pts) / sxx
    a = my - b * mx
    residuals = [round(y - (a + b * x), 3) for x, y in pts]
    return {"a": round(a, 3), "b": round(b, 3), "points": len(pts),
            "residuals": residuals,
            "max_abs_residual": max(abs(r) for r in residuals)}


def q1_reading(b):
    if b is None:
        return None
    if b < Q1_FLAT_B_MS:
        return "flat"
    if b >= Q1_GROWS_B_MS:
        return "grows_with_n"
    return "intermediate"


def commit_saving_ms(a, b, views=RUN_20261118_VIEWS, sizes=SAVING_BATCH_SIZES,
                     commits_per_view=COMMITS_PER_VIEW):
    """PURE arithmetic from the fit. Per commit kind: N views committed one
    by one cost ``views*(a+b)``; in batches of N, ``ceil(views/N)`` commits
    of ``a + b*N`` each (the last batch shorter). The saving for all the
    view's commit kinds is that times ``commits_per_view`` -- INFERENCE, as
    the note states: it assumes every one of production's ~5 commits would
    batch the same way, which this probe does not measure."""
    single = views * (a + b)
    out = {}
    for n in sizes:
        full, rest = divmod(views, n)
        batched = full * (a + b * n) + ((a + b * rest) if rest else 0.0)
        saving = single - batched
        out[str(n)] = {"per_commit_kind_ms": round(saving, 1),
                       "per_commit_kind_h": round(saving / 3.6e6, 3),
                       "all_commit_kinds_h_inference": round(
                           saving * commits_per_view / 3.6e6, 3)}
    return out


def analyze_q1(record):
    points = []
    for s in record.get("arm_s") or []:
        g = s.get("group") or {}
        if "commit_ms" in g:
            points.append(_q1_point("S", s.get("view_id"), 1, g, s.get("rollback_ms")))
    for bt in record.get("arm_b") or []:
        g = bt.get("group") or {}
        if "commit_ms" in g:
            points.append(_q1_point("B", "{0}_n{1}_{2:02d}".format(
                bt["layout"], bt["n"], bt["index"]), len(bt["view_ids"]), g,
                bt.get("rollback_ms")))
    commit = fit_linear([(p["n"], p["commit_ms"]) for p in points])
    rollback = fit_linear([(p["n"], p["rollback_ms"]) for p in points])
    memory = fit_linear([(p["n"], p["private_bytes_growth"]) for p in points])
    out = {"points": points, "commit_fit": commit, "rollback_fit": rollback,
           "private_bytes_growth_fit": memory,
           "thresholds": {"flat_b_below_ms": Q1_FLAT_B_MS,
                          "grows_b_at_or_above_ms": Q1_GROWS_B_MS,
                          "commit_floor_ms": COMMIT_FLOOR_MS},
           "memory_reads_failed": [p["id"] for p in points
                                   if p["private_bytes_growth"] is None]}
    if "refused" not in commit:
        out["reading"] = q1_reading(commit["b"])
        out["saving_run_20261118T1002"] = commit_saving_ms(commit["a"], commit["b"])
    else:
        out["reading"] = None
    return out


def _q1_point(arm, ident, n, group, rollback_ms):
    before = (group.get("memory_before") or {})
    after = (group.get("memory_after") or {})
    pb0, pb1 = _num(before.get("private_bytes")), _num(after.get("private_bytes"))
    ws0, ws1 = _num(before.get("working_set")), _num(after.get("working_set"))
    return {"arm": arm, "id": ident, "n": n, "commit_ms": _num(group.get("commit_ms")),
            "setup_ms": _num(group.get("setup_ms")),
            "painted_elements": group.get("painted_elements"),
            "rollback_ms": _num(rollback_ms),
            "private_bytes_growth": None if pb0 is None or pb1 is None else pb1 - pb0,
            "working_set_growth": None if ws0 is None or ws1 is None else ws1 - ws0}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _dims(path):
    from vop_interwoven.color_id_buffer import read_image_dimensions
    return tuple(int(v) for v in read_image_dimensions(path))


def compare_tiffs(single_path, batch_path):
    """PURE over two files. ``status``: byte_identical, pixel_identical,
    pixels_differ (with ``differing_pixels``), refused_dimensions_differ, or
    unreadable (with the reason). Dimensions differ -> refused, never
    resampled."""
    out = {"single": str(single_path), "batch": str(batch_path)}
    for key, p in (("single", single_path), ("batch", batch_path)):
        if not p or not os.path.isfile(p):
            out.update(status="unreadable", reason="{0} file missing: {1}".format(key, p))
            return out
    try:
        if sha256(single_path) == sha256(batch_path):
            out["status"] = "byte_identical"
            return out
        d_single, d_batch = _dims(single_path), _dims(batch_path)
    except Exception as ex:
        out.update(status="unreadable", reason="{0}: {1}".format(type(ex).__name__, ex))
        return out
    out.update(single_dims=list(d_single), batch_dims=list(d_batch))
    if d_single != d_batch:
        out["status"] = "refused_dimensions_differ"
        return out
    try:
        import numpy as np
        from PIL import Image
        with Image.open(single_path) as a, Image.open(batch_path) as b:
            arr_a = np.asarray(a.convert("RGB"))
            arr_b = np.asarray(b.convert("RGB"))
    except Exception as ex:
        out.update(status="unreadable", reason="{0}: {1}".format(type(ex).__name__, ex))
        return out
    diff = int((arr_a != arr_b).any(axis=2).sum())
    out["differing_pixels"] = diff
    out["total_pixels"] = int(arr_a.shape[0] * arr_a.shape[1])
    out["status"] = "pixel_identical" if diff == 0 else "pixels_differ"
    return out


def production_dim_check(w, h, accepted_px, fit_direction="horizontal", max_axis_px=None):
    """PURE. The rule ``_export_tiff`` applies to one export: the fitted axis
    within 1 px of the accepted PixelSize and neither axis over the
    ceiling."""
    if max_axis_px is None:
        from vop_interwoven.color_id_buffer import MAX_STAGE_A_AXIS_PX as max_axis_px
    if w is None or h is None or accepted_px is None:
        return "read_failed"
    on_axis = h if str(fit_direction).lower() == "vertical" else w
    ok = abs(int(on_axis) - int(accepted_px)) <= 1 and max(int(w), int(h)) <= int(max_axis_px)
    return "pass" if ok else "mismatch"


def _single_paths(probe_dir, view_id):
    return [os.path.join(probe_dir, "single", "{0}_{1}.tiff".format(view_id, k)) for k in (1, 2)]


def analyze_q2(record, probe_dir, compare=compare_tiffs):
    from tests.dynamo.probe_export_setofviews import excess_ms
    singles = dict((str(s.get("view_id")), s) for s in record.get("arm_s") or [])
    repeat_control = {}
    for vid, s in sorted(singles.items()):
        p1, p2 = _single_paths(probe_dir, vid)
        repeat_control[vid] = compare(p1, p2)["status"]
    batches = []
    for bt in record.get("arm_b") or []:
        row = {"id": "{0}_n{1}_{2:02d}".format(bt["layout"], bt["n"], bt["index"]),
               "layout": bt["layout"], "n": len(bt["view_ids"]),
               "pixel_size": bt.get("pixel_size"), "accepted_px": bt.get("accepted_px"),
               "export_image_ms": _num(bt.get("export_image_ms")),
               "export_error": bt.get("export_error") or bt.get("error"),
               "stall_regime": record.get("stall_regime")}
        mapping = bt.get("mapping") or {}
        row["files_written"] = mapping.get("files_written")
        row["missing_view_ids"] = mapping.get("missing", [])
        row["stray_files"] = mapping.get("stray", [])
        row["ambiguous_files"] = mapping.get("ambiguous", [])
        row["unresolved_view_ids"] = mapping.get("unresolved", [])
        row["multiple_files"] = mapping.get("multiple", {})
        row["non_tiff_files"] = mapping.get("non_tiff", [])
        baselines, px_mismatch = {}, []
        for vid in bt["view_ids"]:
            s = singles.get(str(vid)) or {}
            baselines[str(vid)] = _num(s.get("fast_baseline_ms"))
            accepted = [e.get("accepted_px") for e in s.get("exports") or []
                        if e.get("accepted_px") is not None]
            if not accepted or accepted[0] != bt.get("accepted_px"):
                px_mismatch.append(vid)
        row["baselines_ms"] = baselines
        if px_mismatch:
            row["excess_ms"] = None
            row["excess_refused"] = ("arm S exported view(s) {0} at a different PixelSize "
                                     "than this call".format(px_mismatch))
        else:
            row["excess_ms"], row["excess_refused"] = excess_ms(
                None if row["export_error"] else row["export_image_ms"], baselines)
        row["baseline_sum_ms"] = (None if any(v is None for v in baselines.values())
                                  else round(sum(baselines.values()), 3))
        views = {}
        for vid in bt["view_ids"]:
            f = (bt.get("files") or {}).get(str(vid))
            v = {}
            if f is None:
                v["status"] = "no_file"
            else:
                path = os.path.join(probe_dir, f.get("rel_path") or "")
                cmp_ = compare(_single_paths(probe_dir, vid)[0], path)
                v.update(cmp_)
                dims = f.get("dims")
                w, h = (dims if isinstance(dims, list) and len(dims) == 2 else (None, None))
                v["dim_check"] = production_dim_check(w, h, bt.get("accepted_px"),
                                                      bt.get("fit_direction") or "horizontal")
                s = singles.get(str(vid)) or {}
                first = (s.get("exports") or [{}])[0]
                v["single_dims"] = [first.get("actual_w"), first.get("actual_h")]
                v["single_accepted_px"] = first.get("accepted_px")
            views[str(vid)] = v
        row["views"] = views
        failing = [vid for vid, v in views.items() if v.get("dim_check") == "mismatch"]
        row["per_view_retry"] = {
            "views_failing_dim_check": failing,
            "redo_whole_call_ms": row["export_image_ms"] if failing else None,
            "redo_failing_alone_fast_baseline_ms": (
                None if not failing or any(baselines.get(v) is None for v in failing)
                else round(sum(baselines[v] for v in failing), 3)),
            "note": "production halves the ACCEPTED PixelSize of the failing view and "
                    "re-exports; one shared call has one PixelSize, so a retry is either "
                    "the whole call at the new size or the failing view split out alone"}
        batches.append(row)
    statuses = {}
    for row in batches:
        for v in row["views"].values():
            statuses[v["status"]] = statuses.get(v["status"], 0) + 1
    return {"repeat_control": repeat_control, "batches": batches,
            "view_status_counts": statuses}


def q3_classify(call_ms, excess, tol=Q3_TOLERANCE_STALLS):
    """PURE. One qualifying call -> ``(reading, n_observed, n_clock)``."""
    n_obs = excess / STALL_MS
    n_clock = call_ms / CLOCK_PERIOD_MS
    per_call = abs(n_obs - 1.0) <= tol
    on_clock = abs(n_obs - n_clock) <= tol
    if per_call and not on_clock:
        reading = "per_call"
    elif on_clock and not per_call:
        reading = "on_clock_inside_call"
    else:
        reading = "unclassified"
    return reading, round(n_obs, 3), round(n_clock, 3)


def analyze_q3(record, q2):
    start = (record.get("regime_start") or {}).get("state")
    end = (record.get("regime_end") or {}).get("state")
    out = {"regime_start": start, "regime_end": end,
           "stall_regime": record.get("stall_regime"),
           "min_baseline_sum_ms": Q3_MIN_BASELINE_SUM_MS}
    sums = [(r["id"], r["baseline_sum_ms"], r) for r in q2["batches"]
            if r.get("baseline_sum_ms") is not None]
    largest = max(sums, key=lambda t: t[1]) if sums else None
    if largest is not None and largest[1] < Q3_MIN_BASELINE_SUM_MS:
        out["reach_90s"] = reach_90s(largest[2])
    if not (start == "present" and end == "present"):
        out["q3"] = "not_answerable_this_run"
        out["reason"] = ("the stall was not present at both ends of the probe (start {0}, "
                         "end {1}); nothing about the stall inside a batched call can be "
                         "read from this run".format(start, end))
        return out
    qualifying = [r for _id, s, r in sums if s >= Q3_MIN_BASELINE_SUM_MS
                  and r.get("excess_ms") is not None]
    if not qualifying:
        out["q3"] = "not_answerable_this_run"
        out["reason"] = ("no batched call has a fast-baseline sum of {0:.0f} s or more with "
                         "an excess it can compute (largest sum: {1})".format(
                             Q3_MIN_BASELINE_SUM_MS / 1000.0,
                             None if largest is None else largest[1]))
        return out
    calls = []
    for r in qualifying:
        reading, n_obs, n_clock = q3_classify(r["export_image_ms"], r["excess_ms"])
        calls.append({"id": r["id"], "export_image_ms": r["export_image_ms"],
                      "baseline_sum_ms": r["baseline_sum_ms"], "excess_ms": r["excess_ms"],
                      "stalls_observed": n_obs, "stalls_if_on_clock": n_clock,
                      "reading": reading})
    readings = set(c["reading"] for c in calls)
    out["q3"] = readings.pop() if len(readings) == 1 else "unclassified"
    out["calls"] = calls
    return out


def reach_90s(batch_row):
    """INFERENCE arithmetic for a run whose largest batch is under 90 s:
    the batch size at this batch's mean per-view baseline, and the PixelSize
    scale if export time grows with pixel count (pixels ~ PixelSize^2)."""
    vals = [v for v in batch_row["baselines_ms"].values() if v is not None]
    total = sum(vals)
    mean = total / len(vals) if vals else None
    out = {"batch": batch_row["id"], "baseline_sum_ms": round(total, 3),
           "n": len(vals), "pixel_size": batch_row.get("accepted_px")}
    if mean:
        out["batch_size_needed_at_this_pixel_size"] = int(math.ceil(
            Q3_MIN_BASELINE_SUM_MS / mean))
    if total and batch_row.get("accepted_px"):
        out["pixel_size_needed_at_this_batch_size_inference"] = int(math.ceil(
            batch_row["accepted_px"] * math.sqrt(Q3_MIN_BASELINE_SUM_MS / total)))
    out["label"] = "INFERENCE: assumes export time scales with view count and pixel count"
    return out


def find_record(probe_dir):
    hits = sorted(glob.glob(os.path.join(probe_dir, "probe_export_setofviews_*.json")))
    if len(hits) != 1:
        raise SystemExit("expected one probe_export_setofviews_*.json in {0}, found {1}".format(
            probe_dir, hits))
    return hits[0]


def analyze(probe_dir, compare=compare_tiffs):
    path = find_record(probe_dir)
    with open(path) as f:
        record = json.load(f)
    if not record.get("finalized"):
        raise SystemExit("the record is not finalized: {0}".format(path))
    q2 = analyze_q2(record, probe_dir, compare=compare)
    return {"record": os.path.basename(path), "probe_version": (record.get("probe") or {}).get(
                "version"),
            "stall_regime": record.get("stall_regime"), "aborted": record.get("aborted"),
            "refused_views": dict((k, v["refused"]) for k, v in (record.get("views") or {}).items()
                                  if isinstance(v, dict) and v.get("refused")),
            "batch_plan_notes": (record.get("batch_plan") or {}).get("notes"),
            "q1": analyze_q1(record), "q2": q2, "q3": analyze_q3(record, q2)}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("probe_dir")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)
    result = analyze(args.probe_dir)
    out = args.out or os.path.join(args.probe_dir, "export_setofviews_analysis.json")
    with open(out, "w") as f:
        json.dump(result, f, indent=2, sort_keys=True)
    q1, q3 = result["q1"], result["q3"]
    print("stall_regime:", result["stall_regime"])
    print("Q1 commit fit:", q1["commit_fit"], "reading:", q1["reading"])
    for row in result["q2"]["batches"]:
        print("Q2 {0}: call {1} ms, baseline sum {2}, excess {3}, missing {4}, stray {5}".format(
            row["id"], row["export_image_ms"], row["baseline_sum_ms"], row["excess_ms"],
            row["missing_view_ids"], row["stray_files"]))
    print("Q2 view statuses:", result["q2"]["view_status_counts"])
    print("Q3:", q3["q3"], q3.get("reason", ""))
    print("wrote", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
