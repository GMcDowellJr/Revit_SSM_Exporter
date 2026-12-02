"""SetOfViews batching probe for Revit 2025 / Dynamo 3.x CPython3.

docs/notes/export_setofviews_2026-12-01.md (what each result would point to,
written before the probe ran) and docs/notes/export_floor_20261118T1002.md
(the ~21 s stall and the ~1.16 s commit floor). Production exports one view
per ``doc.ExportImage`` call and commits about five transactions per view.
This probe measures, model pass only, what exporting N views per call would
change. It changes NOTHING in production and designs nothing.

  Phase 0  regime: one control view, unpainted, exported alone with
           production ``_export_tiff`` at idle gaps 0, 0, 35, 35 s (from the
           END of the previous export). Any ``export_image_ms`` over 15 s:
           "present", else "not_observed" (never "absent"). Run again at the
           end; disagreement is "changed_during_probe".
  Arm S    per view, in its own rolled-back group: ONE transaction prepares
           and paints the view, commit; export alone (production
           ``_export_tiff``), then again back to back. The second export is
           the view's fast baseline even when the first one stalled.
  Arm B    per batch of N views (N in ``batch_sizes`` above 1), in its own
           rolled-back group: ONE transaction prepares and paints all N
           views (commit timed; private bytes and working set before and
           after), ONE ExportImage call with all N ids, the staging
           directory listed and every file mapped to its view (missing and
           stray files are findings), rollback timed.
           Two layouts per N: ``grouped`` (every view in a batch has the same
           production PixelSize) and ``mixed`` (input order, one PixelSize
           for the batch: ``mixed_pixel_size``).

Inputs:
    IN[0] = output root (required). Writes <root>/probe_export_setofviews_<clock>/
            and its record probe_export_setofviews_<clock>.json there.
    IN[1] = view ids (a comma list or a list). Expected: about 16, mixed plans,
            RCPs, sections, elevations, every one with an ACTIVE crop (a view
            without one is refused: the probe never writes a crop).
    IN[2] = options, a Dictionary or JSON object; keys:
              repo_root          the checkout (else REVIT_SSM_EXPORTER_ROOT,
                                 then ~/Documents/Revit_SSM_Exporter)
              batch_sizes        default [1, 4, 16]. 1 is arm S, which always runs.
              pixel_size         default: each view's production PixelSize
                                 (color_id_buffer.crop_a_export_geometry on
                                 the authored crop, default Config). An int
                                 puts every view and arm at that size; the
                                 ``mixed`` layout is then identical to
                                 ``grouped`` and is skipped, with the reason.
              mixed_pixel_size   "max" (default), "min", or an int
              control_view_id    default the first of IN[1]
              control_pixel_size default 1000
              layouts            default "grouped,mixed"
              net_watch          default on (Windows): probe_export_floor's
                                 SYN_SENT watcher with heartbeat
Output: OUT = the record's path. Then, offline:
    python tools/analyze_export_setofviews.py <probe dir>

THE PROBE NEVER SAVES THE DOCUMENT. Every transaction is inside a group
entered through ``rolled_back_group`` (probe_colour_mode), which raises when
the rollback does not report RolledBack; the probe then stops and records
why. tests/test_probe_export_setofviews.py pins that, the no-save AST check,
and every pure function below.
"""
from __future__ import print_function

import json
import os
import re
import shutil
import sys
import tempfile
import time
import traceback

PROBE_NAME = "export_setofviews"
PROBE_VERSION = "2026-12-01.1"
SCHEMA = "vop.probe.export_setofviews.v1"
SLOW_MS = 15000.0
REGIME_GAPS_S = (0, 0, 35, 35)
DEFAULT_BATCH_SIZES = (1, 4, 16)
DEFAULT_CONTROL_PIXEL_SIZE = 1000
LAYOUTS = ("grouped", "mixed")
# What Revit puts before the view type in a staged file name: FilePath is
# <stage>/<STAGE_PREFIX>, as production's "t".
STAGE_PREFIX = "t"
REQUIRED_PRODUCTION = {"vop_interwoven.color_id_buffer": (
    "_export_tiff", "_set_pixel_size_with_backoff", "_fit_direction",
    "_build_flat_color_ogs", "_get_solid_pattern_id", "stage_a_palette",
    "choose_step", "crop_a_export_geometry", "resolve_crop_a",
    "export_subkeys_ms", "read_image_dimensions")}


# ======================================================================
# PURE (tests/test_probe_export_setofviews.py)
# ======================================================================

def parse_ids(value):
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = str(value).replace(";", ",").split(",")
    return [int(str(v).strip()) for v in items if str(v).strip()]


def parse_options(value):
    if value is None or value == "":
        return {}
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "Keys"):
        return dict((str(k), value[k]) for k in value.Keys)
    return json.loads(str(value))


def parse_batch_sizes(value):
    sizes = parse_ids(value) if value not in (None, "") else list(DEFAULT_BATCH_SIZES)
    if not sizes or any(n < 1 for n in sizes):
        raise ValueError("batch_sizes must be positive integers, got {0!r}".format(value))
    return sorted(set(sizes))


def parse_layouts(value):
    if value in (None, ""):
        return list(LAYOUTS)
    names = [p.strip() for p in str(value).replace(";", ",").split(",") if p.strip()]
    unknown = [n for n in names if n not in LAYOUTS]
    if unknown:
        raise ValueError("unknown layout(s) {0}; known: {1}".format(unknown, LAYOUTS))
    return [n for n in LAYOUTS if n in names]


def check_regime(exports, slow_ms=SLOW_MS):
    """PURE. One four-export regime check -> ``{"state", "slow", "failed",
    "max_export_image_ms"}``. ``exports``: dicts with ``export_image_ms``
    (None when the export failed or the part was not reached).

    "present": any export_image_ms over ``slow_ms``. "not_observed": every
    export completed, none slow -- NOT "absent": seventy seconds without a
    stall says nothing about the next hour. "unknown": none slow, and at
    least one export did not complete or was never made, so a stall cannot
    be ruled out of this window either."""
    values = [e.get("export_image_ms") for e in exports]
    done = [float(v) for v in values if v is not None]
    slow = sum(1 for v in done if v > slow_ms)
    failed = sum(1 for v in values if v is None)
    if slow:
        state = "present"
    elif failed or len(done) < len(REGIME_GAPS_S):
        state = "unknown"
    else:
        state = "not_observed"
    return {"state": state, "slow": slow, "failed": failed, "exports": len(values),
            "max_export_image_ms": max(done) if done else None}


def combine_regime(start, end):
    """PURE. The run's ``stall_regime`` from the two checks' states."""
    if start == end and start in ("present", "not_observed"):
        return start
    if {start, end} == {"present", "not_observed"}:
        return "changed_during_probe"
    return "unknown: start {0}, end {1}".format(start, end)


def plan_batches(view_px, batch_sizes, layouts=LAYOUTS, uniform=False, mixed_px="max"):
    """PURE. ``view_px``: ``[(view_id, pixel_size)]`` in input order (views
    whose size could not be resolved are not passed). Returns
    ``(batches, notes)``; each batch ``{"layout", "n", "index",
    "view_ids", "pixel_size"}``. Sizes of 1 are arm S and plan nothing here.

    grouped: views bucketed by identical PixelSize (in order of first
    appearance), each bucket chunked by N. A chunk of one is not a batch;
    those views are listed in ``notes["grouped_unbatched"][n]``. A chunk
    shorter than N is still a batch: ``n`` is the target, ``len(view_ids)``
    the actual size.
    mixed: input order chunked by N, one PixelSize per batch (the chunk's
    max, min, or a fixed int). Skipped when ``uniform`` (identical to
    grouped), and the reason recorded."""
    batches, notes = [], {"grouped_unbatched": {}, "skipped_layouts": {}}
    sizes = [int(n) for n in batch_sizes if int(n) > 1]
    for layout in layouts:
        if layout == "mixed" and uniform:
            notes["skipped_layouts"]["mixed"] = (
                "pixel_size is one value for every view, so a mixed batch is a "
                "grouped batch")
            continue
        for n in sizes:
            index = 0
            if layout == "grouped":
                buckets, order = {}, []
                for vid, px in view_px:
                    if px not in buckets:
                        buckets[px] = []
                        order.append(px)
                    buckets[px].append(vid)
                unbatched = []
                for px in order:
                    ids = buckets[px]
                    for i in range(0, len(ids), n):
                        chunk = ids[i:i + n]
                        if len(chunk) < 2:
                            unbatched.extend(chunk)
                            continue
                        batches.append({"layout": layout, "n": n, "index": index,
                                        "view_ids": chunk, "pixel_size": int(px)})
                        index += 1
                notes["grouped_unbatched"][str(n)] = unbatched
            else:
                for i in range(0, len(view_px), n):
                    chunk = view_px[i:i + n]
                    if len(chunk) < 2:
                        continue
                    pxs = [px for _vid, px in chunk]
                    if mixed_px == "max":
                        px = max(pxs)
                    elif mixed_px == "min":
                        px = min(pxs)
                    else:
                        px = int(mixed_px)
                    batches.append({"layout": layout, "n": n, "index": index,
                                    "view_ids": [vid for vid, _px in chunk],
                                    "pixel_size": int(px),
                                    "view_pixel_sizes": dict((str(v), int(p)) for v, p in chunk)})
                    index += 1
    return batches, notes


_ILLEGAL = '\\/:*?"<>|'
_TIFF_EXT = (".tif", ".tiff")


def _name_pattern(name):
    """A view name as Revit could have written it into a file name: every
    character Windows forbids in a name may have been replaced or dropped
    (INFERENCE: which Revit does is not known from code; the mapping
    accepts either and the listing is recorded raw)."""
    parts = []
    for ch in str(name or ""):
        parts.append(".?" if ch in _ILLEGAL else re.escape(ch))
    return "".join(parts)


def map_files_to_views(filenames, views, prefix=STAGE_PREFIX):
    """PURE. Map a staging listing to the batch's views.

    ``views``: ``[{"view_id", "name"}]``. Revit names each file
    ``<prefix> - <view type> - <view name>.tif``. A file maps to a view when
    it starts with ``<prefix> - `` and ends with `` - <view name>`` plus a
    TIFF extension. Returns ``{"mapped": {vid: file}, "missing": [vid],
    "stray": [file], "ambiguous": [{"file", "view_ids"}], "multiple":
    {vid: [files]}, "non_tiff": [file]}``. A view is ``missing`` only when
    no file names it at all; a view named only by ambiguous files is under
    ``unresolved``. Nothing is guessed: an ambiguous file maps to no view."""
    out = {"mapped": {}, "missing": [], "stray": [], "ambiguous": [], "multiple": {},
           "unresolved": [], "non_tiff": []}
    lead = re.escape(prefix) + " - "
    pats = [(int(v["view_id"]),
             re.compile("^" + lead + ".* - " + _name_pattern(v.get("name")) + "$",
                        re.IGNORECASE | re.DOTALL)) for v in views]
    per_view, in_ambiguous = {}, set()
    for fname in sorted(filenames):
        stem, ext = os.path.splitext(fname)
        if ext.lower() not in _TIFF_EXT:
            out["non_tiff"].append(fname)
            continue
        hits = [vid for vid, pat in pats if pat.match(stem)]
        if len(hits) == 1:
            per_view.setdefault(hits[0], []).append(fname)
        elif hits:
            out["ambiguous"].append({"file": fname, "view_ids": hits})
            in_ambiguous.update(hits)
        else:
            out["stray"].append(fname)
    for vid, _pat in pats:
        files = per_view.get(vid, [])
        if len(files) == 1:
            out["mapped"][str(vid)] = files[0]
        elif len(files) > 1:
            out["multiple"][str(vid)] = files
        elif vid in in_ambiguous:
            out["unresolved"].append(vid)
        else:
            out["missing"].append(vid)
    out["files_written"] = sum(1 for f in filenames
                               if os.path.splitext(f)[1].lower() in _TIFF_EXT)
    out["views_requested"] = len(views)
    return out


def fast_baseline_ms(export_image_ms_values, slow_ms=SLOW_MS):
    """PURE. A view's fast baseline: the smallest arm-S export_image_ms at or
    under ``slow_ms``; None when neither export completed fast."""
    fast = [float(v) for v in export_image_ms_values if v is not None and float(v) <= slow_ms]
    return min(fast) if fast else None


def excess_ms(call_export_image_ms, baselines):
    """PURE. ``(excess, reason)``: the batched call's ExportImage time less
    the sum of its views' fast single baselines. ``baselines``: ``{vid:
    ms or None}``. Refuses (None, reason) on a failed call or any missing
    baseline -- never sums a partial set."""
    if call_export_image_ms is None:
        return None, "the batched call did not complete"
    missing = sorted(str(v) for v, ms in baselines.items() if ms is None)
    if missing:
        return None, "no fast baseline for view(s) {0}".format(", ".join(missing))
    if not baselines:
        return None, "no views"
    return round(float(call_export_image_ms) - sum(float(m) for m in baselines.values()),
                 3), None


def safe_read(reader):
    """Gate 5: a value, or ``{"error": "<type>: <message>"}``. Never raises,
    never stands in a zero for a read that failed."""
    try:
        return reader()
    except Exception as ex:
        return {"error": "{0}: {1}".format(type(ex).__name__, ex)}


# ======================================================================
# REVIT
# ======================================================================

def _ensure_repo(repo_root):
    import importlib
    candidates = [repo_root, os.environ.get("REVIT_SSM_EXPORTER_ROOT"),
                  os.path.join(os.path.expanduser("~"), "Documents", "Revit_SSM_Exporter")]
    for name in [k for k in list(sys.modules)
                 if k == "vop_interwoven" or k.startswith("vop_interwoven.")]:
        del sys.modules[name]
    importlib.invalidate_caches()
    root = next((c for c in candidates if c and os.path.isdir(
        os.path.join(c, "vop_interwoven"))), None)
    if root is None:
        raise RuntimeError("vop_interwoven not found; set repo_root. Tried: {0}".format(
            [c for c in candidates if c]))
    if root in sys.path:
        sys.path.remove(root)
    sys.path.insert(0, root)
    missing = []
    for name, symbols in REQUIRED_PRODUCTION.items():
        module = importlib.import_module(name)
        missing.extend("{0}.{1}".format(name, s) for s in symbols if not hasattr(module, s))
    if missing:
        raise RuntimeError("the vop_interwoven loaded lacks {0}".format(missing))
    return root


def _process_memory():
    from System.Diagnostics import Process
    proc = Process.GetCurrentProcess()
    proc.Refresh()
    return {"private_bytes": int(proc.PrivateMemorySize64),
            "working_set": int(proc.WorkingSet64)}


class _CropFrame(object):
    """The raster attributes resolve_crop_a reads. ``bounds_xy`` is reached
    only for a crop-INACTIVE or unreadable crop, which the probe refuses
    before sizing, so its value never decides a size."""

    def __init__(self, view_basis):
        self.view_basis = view_basis
        self.bounds_xy = type("B", (), {"xmin": 0.0, "ymin": 0.0, "xmax": 1.0, "ymax": 1.0})()
        self.anno_frame_bounds = None
        self.model_clip_bounds = None


def _view_info(doc, view):
    """Name, type, crop and production sizing, each read recorded."""
    from vop_interwoven import color_id_buffer as cib
    from vop_interwoven.config import Config
    from vop_interwoven.revit.view_basis import make_view_basis
    info = {"name": safe_read(lambda: str(view.Name)),
            "view_type": safe_read(lambda: str(view.ViewType)),
            "crop_box_active": safe_read(lambda: bool(view.CropBoxActive)),
            "template_id": safe_read(lambda: int(view.ViewTemplateId.IntegerValue))}
    try:
        stub = _CropFrame(make_view_basis(view))
        _uv, crop = cib.resolve_crop_a(view, stub)
        info["crop_a"] = crop
        if crop.get("source") != "authored_read":
            info["refused"] = ("crop A is {0!r}, not an active authored crop as read; the "
                               "probe never writes a crop".format(crop.get("source")))
            return info
        geom = cib.crop_a_export_geometry(view, stub, Config())
        info["production_geometry"] = dict(
            (k, geom.get(k)) for k in ("requested_px", "predicted_derived_px", "fit_direction",
                                       "cap_applied", "achieved_export_dpi", "sizing_frame"))
        info["production_pixel_size"] = int(geom["requested_px"])
        info["fit_direction"] = str(geom.get("fit_direction") or "horizontal")
    except Exception as ex:
        info["refused"] = "production sizing failed: {0}: {1}".format(type(ex).__name__, ex)
    return info


def _prepare_and_paint(doc, view, solid_pattern_id):
    """Inside the caller's open transaction: what the production model pass
    does to a view with an ACTIVE crop, short of the pipeline's element
    collection -- detach the template, hide annotation categories and
    view-owned elements, flat colours, smooth edges and shadows off, then one
    flat-colour element override per visible model element (production's
    ``_build_flat_color_ogs``, ``stage_a_palette`` in sorted id order, so a
    view gets the SAME colours in arm S and arm B). Every step's failure is
    recorded and the next step runs."""
    import System.Collections.Generic as SCG
    from Autodesk.Revit.DB import (CategoryType, Color, DisplayStyle, ElementId,
                                   FilteredElementCollector)
    from vop_interwoven import color_id_buffer as cib
    rec = {"step_errors": {}, "template_detached": False, "categories_hidden": 0,
           "elements_hidden": 0, "painted": 0, "paint_failures": 0}

    def _step(name, fn):
        try:
            fn()
        except Exception as ex:
            rec["step_errors"][name] = "{0}: {1}".format(type(ex).__name__, ex)

    def _detach():
        if view.ViewTemplateId != ElementId.InvalidElementId:
            view.ViewTemplateId = ElementId.InvalidElementId
            rec["template_detached"] = True

    def _hide_annotation():
        for cat in doc.Settings.Categories:
            if cat.CategoryType == CategoryType.Annotation and view.CanCategoryBeHidden(cat.Id):
                if not view.GetCategoryHidden(cat.Id):
                    view.SetCategoryHidden(cat.Id, True)
                    rec["categories_hidden"] += 1

    def _hide_owned():
        owned = SCG.List[ElementId]()
        for e in FilteredElementCollector(doc, view.Id).OwnedByView(view.Id):
            if e.CanBeHidden(view):
                owned.Add(e.Id)
        if owned.Count:
            view.HideElements(owned)
            rec["elements_hidden"] = int(owned.Count)

    def _flat():
        view.DisplayStyle = DisplayStyle.FlatColors

    def _display_model(attr):
        def _set():
            dm = view.GetViewDisplayModel()
            try:
                setattr(dm, attr, False)
                view.SetViewDisplayModel(dm)
            finally:
                dm.Dispose()
        return _set

    _step("template_detach", _detach)
    _step("hide_annotation_categories", _hide_annotation)
    _step("hide_view_owned", _hide_owned)
    _step("display_style", _flat)
    _step("smooth_edges", _display_model("SmoothEdges"))
    _step("show_shadows", _display_model("ShowShadows"))
    ids = []

    def _collect():
        for e in FilteredElementCollector(doc, view.Id).WhereElementIsNotElementType():
            cat = e.Category
            if cat is None or cat.CategoryType != CategoryType.Model:
                continue
            if e.OwnerViewId != ElementId.InvalidElementId:
                continue
            ids.append(int(e.Id.IntegerValue))
    _step("collect_model_elements", _collect)
    ids.sort()
    rec["model_elements"] = len(ids)
    if ids:
        palette, step, _r = cib.stage_a_palette(len(ids), cib.choose_step(len(ids)),
                                                reserve_tick_colour=True)
        rec["palette_step"] = step
        for eid_int, rgb in zip(ids, palette):
            try:
                view.SetElementOverrides(ElementId(eid_int), cib._build_flat_color_ogs(
                    solid_pattern_id, Color(int(rgb[0]), int(rgb[1]), int(rgb[2]))))
                rec["painted"] += 1
            except Exception as ex:
                rec["paint_failures"] += 1
                rec.setdefault("paint_failure_sample", []).append(
                    {"element_id": eid_int, "error": "{0}: {1}".format(type(ex).__name__, ex)})
                del rec["paint_failure_sample"][20:]
    return rec


def _painted_group(doc, views, solid_pattern_id, api, laps_cls):
    """Open ONE transaction, prepare and paint every view, commit. Returns
    the record; the caller holds the rolled-back group."""
    rec = {"views": {}, "memory_before": safe_read(_process_memory)}
    laps = laps_cls()
    tx = api.Transaction(doc, "VOP probe SetOfViews prepare and paint")
    tx.Start()
    try:
        for view in views:
            rec["views"][str(view.Id.IntegerValue)] = _prepare_and_paint(
                doc, view, solid_pattern_id)
        laps.lap("setup")
        status = tx.Commit()
        laps.lap("commit")
    except Exception:
        if tx.HasStarted() and not tx.HasEnded():
            tx.RollBack()
        raise
    rec["commit_status"] = str(status)
    if status != api.TransactionStatus.Committed:
        raise RuntimeError("the prepare-and-paint transaction did not commit ({0})".format(status))
    rec["memory_after"] = safe_read(_process_memory)
    rec["setup_ms"] = laps.ms["setup"]
    rec["commit_ms"] = laps.ms["commit"]
    rec["painted_elements"] = sum(v["painted"] for v in rec["views"].values())
    return rec


def _export_single(doc, view, out_path, pixel_size, fit_direction, run_key, events, label):
    """One production ``_export_tiff``. Appends an event for the clock."""
    from vop_interwoven import color_id_buffer as cib
    attempts = []
    entry = {"label": label, "view_id": int(view.Id.IntegerValue), "pixel_size": pixel_size}
    t0 = time.time()
    try:
        _path, accepted, report = cib._export_tiff(
            doc, view, out_path, pixel_size, view_id=int(view.Id.IntegerValue),
            fit_direction=fit_direction, timing_out=attempts, run_key=run_key)
        entry.update(accepted_px=int(accepted), actual_w=report.get("actual_w"),
                     actual_h=report.get("actual_h"), dim_check=report.get("dim_check"),
                     dim_attempts=len(report.get("attempts") or []))
    except Exception as ex:
        entry["error"] = "{0}: {1}".format(type(ex).__name__, ex)
    entry["t_start"] = round(t0, 3)
    entry["total_ms"] = round((time.time() - t0) * 1000.0, 3)
    entry["attempts"] = attempts
    parts = cib.export_subkeys_ms(attempts)
    # None, not 0, when no attempt reached ExportImage's end (gate 5).
    entry["export_image_ms"] = parts.get("export.export_image")
    calls = [a["export_image_ms"] for a in attempts if a.get("export_image_ms") is not None]
    entry["max_attempt_export_image_ms"] = max(calls) if calls else None
    entry["file_bytes"] = attempts[-1].get("file_bytes") if attempts else None
    entry["tiff_path"] = out_path
    events.append(entry)
    return entry


def _regime_check(doc, view, ctx, which):
    exports = []
    last_end = time.time()
    for i, gap in enumerate(REGIME_GAPS_S):
        wait = gap - (time.time() - last_end)
        if wait > 0:
            time.sleep(wait)
        out = os.path.join(ctx["probe_dir"], "regime", "{0}_{1}.tiff".format(which, i))
        e = _export_single(doc, view, out, ctx["control_px"], ctx["control_fit"],
                           ctx["run_key"], ctx["events"], "regime_{0}_{1}".format(which, i))
        e["gap_s"] = gap
        last_end = time.time()
        exports.append(e)
    # Production telemetry: the slowest single ExportImage call is what the
    # 15 s rule reads (a dim-check retry is a second call, not a longer one).
    check = check_regime([{"export_image_ms": e["max_attempt_export_image_ms"]} for e in exports])
    check["exports_detail"] = exports
    return check


def _arm_s(doc, view, ctx, api, rbg, laps_cls):
    vid = int(view.Id.IntegerValue)
    info = ctx["views"][str(vid)]
    px = ctx["pixel_size"].get(vid)
    rec = {"view_id": vid, "pixel_size": px, "exports": []}
    group = rbg(doc, "VOP probe SetOfViews arm S {0}".format(vid), api)
    try:
        with group:
            rec["group"] = _painted_group(doc, [view], ctx["solid"], api, laps_cls)
            for k in (1, 2):
                out = os.path.join(ctx["probe_dir"], "single", "{0}_{1}.tiff".format(vid, k))
                rec["exports"].append(_export_single(
                    doc, view, out, px, info["fit_direction"], ctx["run_key"], ctx["events"],
                    "single_{0}_{1}".format(vid, k)))
    finally:
        rec["rollback_ms"] = group.rollback_ms
    rec["rolled_back"] = True
    rec["fast_baseline_ms"] = fast_baseline_ms(
        [e.get("max_attempt_export_image_ms") if e.get("dim_attempts") == 1
         else None for e in rec["exports"]])
    return rec


def _batch_options(view_ids, pixel_size, fit_direction, file_path):
    """Production's ImageExportOptions (``_export_one_tiff``) with N ids.
    tests/test_probe_export_setofviews.py compares every field against the
    options production builds, so the two cannot drift."""
    import System.Collections.Generic as SCG
    from Autodesk.Revit.DB import (ElementId, ExportRange, ImageExportOptions, ImageFileType,
                                   ZoomFitType)
    from vop_interwoven import color_id_buffer as cib
    ids = SCG.List[ElementId]()
    for vid in view_ids:
        ids.Add(ElementId(int(vid)))
    opts = ImageExportOptions()
    opts.ExportRange = ExportRange.SetOfViews
    opts.SetViewsAndSheets(ids)
    opts.ZoomType = ZoomFitType.FitToPage
    opts.FitDirection = cib._fit_direction(fit_direction)
    accepted = cib._set_pixel_size_with_backoff(opts, pixel_size)
    tiff = getattr(ImageFileType, "TIFF", getattr(ImageFileType, "TIF", None))
    opts.HLRandWFViewsFileType = tiff
    opts.ShadowViewsFileType = tiff
    opts.FilePath = file_path
    return opts, accepted


def _arm_b(doc, batch, ctx, api, rbg, laps_cls):
    from Autodesk.Revit.DB import ElementId
    from vop_interwoven import color_id_buffer as cib
    rec = dict(batch)
    views = [doc.GetElement(ElementId(int(v))) for v in batch["view_ids"]]
    fits = sorted(set(ctx["views"][str(v)]["fit_direction"] for v in batch["view_ids"]))
    rec["fit_direction"] = fits[0]
    if len(fits) > 1:
        rec["fit_direction_conflict"] = fits
    tag = "{0}_n{1}_{2:02d}".format(batch["layout"], batch["n"], batch["index"])
    dest = os.path.join(ctx["probe_dir"], "batched", tag)
    os.makedirs(dest)
    group = rbg(doc, "VOP probe SetOfViews arm B " + tag, api)
    try:
        with group:
            rec["group"] = _painted_group(doc, views, ctx["solid"], api, laps_cls)
            stage = tempfile.mkdtemp(prefix="vop_")
            rec["stage_dir"] = stage
            try:
                opts, rec["accepted_px"] = _batch_options(
                    batch["view_ids"], batch["pixel_size"], rec["fit_direction"],
                    os.path.join(stage, STAGE_PREFIX))
                event = {"label": "batch_" + tag, "view_ids": list(batch["view_ids"])}
                t0 = time.time()
                try:
                    doc.ExportImage(opts)
                except Exception as ex:
                    rec["export_error"] = "{0}: {1}".format(type(ex).__name__, ex)
                finally:
                    t1 = time.time()
                event.update(t_start=round(t0, 3), export_image_ms=round((t1 - t0) * 1000.0, 3),
                             max_attempt_export_image_ms=round((t1 - t0) * 1000.0, 3))
                ctx["events"].append(event)
                rec["t_start"] = event["t_start"]
                rec["export_image_ms"] = event["export_image_ms"]
                listing = sorted(os.listdir(stage))
                rec["staging_listing"] = listing
                names = [{"view_id": v, "name": ctx["views"][str(v)]["name"]}
                         for v in batch["view_ids"]]
                rec["mapping"] = map_files_to_views(listing, names)
                rec["files"] = {}
                for vid, fname in rec["mapping"]["mapped"].items():
                    target = os.path.join(dest, "{0}.tiff".format(vid))
                    shutil.move(os.path.join(stage, fname), target)
                    dims = safe_read(lambda: cib.read_image_dimensions(target))
                    rec["files"][vid] = {
                        "staged_name": fname, "tiff_path": target,
                        "rel_path": os.path.relpath(target, ctx["probe_dir"]),
                        "file_bytes": safe_read(lambda: int(os.path.getsize(target))),
                        "dims": (list(dims) if isinstance(dims, tuple) else dims)}
                kept = [f for f in os.listdir(stage)]
                if kept:
                    strays = os.path.join(dest, "unmapped")
                    os.makedirs(strays)
                    for f in kept:
                        shutil.move(os.path.join(stage, f), os.path.join(strays, f))
                    rec["unmapped_kept_in"] = os.path.relpath(strays, ctx["probe_dir"])
            finally:
                rec["stage_cleanup_error"] = safe_read(lambda: shutil.rmtree(stage))
    finally:
        rec["rollback_ms"] = group.rollback_ms
    rec["rolled_back"] = True
    return rec


def run_probe(inputs):
    inputs = list(inputs)
    at = (lambda i: inputs[i] if len(inputs) > i else None)
    if not at(0):
        raise ValueError("IN[0] output root is required")
    view_ids = parse_ids(at(1))
    if not view_ids:
        raise ValueError("IN[1]: at least one view id")
    options = parse_options(at(2))
    repo = _ensure_repo(options.get("repo_root"))
    batch_sizes = parse_batch_sizes(options.get("batch_sizes"))
    layouts = parse_layouts(options.get("layouts"))
    import Autodesk.Revit.DB as api
    from RevitServices.Persistence import DocumentManager
    from RevitServices.Transactions import TransactionManager
    from vop_interwoven import color_id_buffer as cib
    # Single source: the group, the laps, the environment and the watcher
    # are the sibling probes' own (on sys.path once the repo is).
    from tests.dynamo.probe_colour_mode import Laps, rolled_back_group
    from tests.dynamo import probe_export_floor as pef
    doc = DocumentManager.Instance.CurrentDBDocument
    TransactionManager.Instance.ForceCloseTransaction()
    stamp = time.strftime("%Y%m%dT%H%M%S")
    probe_dir = os.path.join(os.path.abspath(str(at(0))), "probe_export_setofviews_" + stamp)
    for sub in ("regime", "single", "batched"):
        os.makedirs(os.path.join(probe_dir, sub))
    fixed_px = options.get("pixel_size")
    control_id = int(options.get("control_view_id") or view_ids[0])
    record = {"schema": SCHEMA, "probe": {"name": PROBE_NAME, "version": PROBE_VERSION},
              "started_at": stamp, "finalized": False, "repo_root": repo,
              "doc_title": getattr(doc, "Title", None),
              "inputs": {"view_ids": view_ids, "batch_sizes": batch_sizes, "layouts": layouts,
                         "pixel_size": fixed_px,
                         "mixed_pixel_size": options.get("mixed_pixel_size") or "max",
                         "control_view_id": control_id,
                         "control_pixel_size": int(options.get("control_pixel_size")
                                                   or DEFAULT_CONTROL_PIXEL_SIZE),
                         "regime_gaps_s": list(REGIME_GAPS_S), "slow_ms": SLOW_MS},
              "views": {}, "arm_s": [], "arm_b": [], "exceptions": [], "aborted": None,
              "environment_start": pef.environment_snapshot(pef._environment_readers(doc))}
    watch = None
    if options.get("net_watch", os.name == "nt"):
        try:
            watch = pef._start_net_watch(probe_dir)
            record["net_watch"] = {"path": watch[1], "started": True}
        except Exception as ex:
            record["net_watch"] = {"started": False,
                                   "error": "{0}: {1}".format(type(ex).__name__, ex)}
    events = []
    ctx = {"probe_dir": probe_dir, "run_key": "probe_export_setofviews_" + stamp,
           "events": events, "views": record["views"], "pixel_size": {},
           "control_px": record["inputs"]["control_pixel_size"]}
    try:
        for vid in view_ids:
            view = doc.GetElement(api.ElementId(vid))
            if view is None:
                record["views"][str(vid)] = {"refused": "no element with this id"}
                continue
            info = _view_info(doc, view)
            if fixed_px:
                info["pixel_size"] = int(fixed_px)
            elif "production_pixel_size" in info:
                info["pixel_size"] = info["production_pixel_size"]
            record["views"][str(vid)] = info
            if "refused" not in info:
                ctx["pixel_size"][vid] = info["pixel_size"]
        usable = [v for v in view_ids if v in ctx["pixel_size"]]
        control = doc.GetElement(api.ElementId(control_id))
        if control is None:
            raise ValueError("control_view_id {0}: no such element".format(control_id))
        ctx["control_fit"] = (record["views"].get(str(control_id), {}).get("fit_direction")
                              or "horizontal")
        ctx["solid"] = cib._get_solid_pattern_id(doc)
        record["solid_pattern_id"] = (None if ctx["solid"] is None
                                      else int(ctx["solid"].IntegerValue))
        record["regime_start"] = _regime_check(doc, control, ctx, "start")
        mixed = options.get("mixed_pixel_size") or "max"
        batches, notes = plan_batches([(v, ctx["pixel_size"][v]) for v in usable], batch_sizes,
                                      layouts, uniform=bool(fixed_px), mixed_px=mixed)
        record["batch_plan"] = {"batches": batches, "notes": notes}
        try:
            for vid in usable:
                view = doc.GetElement(api.ElementId(vid))
                try:
                    record["arm_s"].append(_arm_s(doc, view, ctx, api, rolled_back_group, Laps))
                except Exception as ex:
                    record["arm_s"].append({"view_id": vid, "error": "{0}: {1}".format(
                        type(ex).__name__, ex)})
                    record["exceptions"].append({"arm": "S", "view_id": vid,
                                                 "traceback": traceback.format_exc()})
                    if "did not roll back" in str(ex):
                        raise
            for batch in batches:
                try:
                    record["arm_b"].append(_arm_b(doc, batch, ctx, api, rolled_back_group, Laps))
                except Exception as ex:
                    record["arm_b"].append(dict(batch, error="{0}: {1}".format(
                        type(ex).__name__, ex)))
                    record["exceptions"].append({"arm": "B", "batch": batch,
                                                 "traceback": traceback.format_exc()})
                    if "did not roll back" in str(ex):
                        raise
        except Exception as ex:
            # A rollback that did not report RolledBack: stop, never paint on.
            record["aborted"] = "{0}: {1}".format(type(ex).__name__, ex)
        if record["aborted"] is None:
            record["regime_end"] = _regime_check(doc, control, ctx, "end")
            record["stall_regime"] = combine_regime(record["regime_start"]["state"],
                                                    record["regime_end"]["state"])
        else:
            record["stall_regime"] = "unknown: probe aborted"
    except Exception as ex:
        record["aborted"] = record["aborted"] or "{0}: {1}".format(type(ex).__name__, ex)
        record["exceptions"].append({"fatal": True, "traceback": traceback.format_exc()})
        record.setdefault("stall_regime", "unknown: probe aborted")
    finally:
        if watch is not None:
            try:
                watch[0].terminate()
            except Exception as ex:
                record["net_watch"]["stop_error"] = "{0}: {1}".format(type(ex).__name__, ex)
        for e in events:
            e["ms"] = e.get("max_attempt_export_image_ms")
        pef.annotate(events, slow_ms=SLOW_MS)
        for i, e in enumerate(events):
            e["index"] = i
        record["export_events"] = events
        record["environment_end"] = pef.environment_snapshot(pef._environment_readers(doc))
        if watch is not None and os.path.isfile(watch[1]):
            try:
                with open(watch[1], encoding="utf-8-sig", errors="replace") as handle:
                    entries, heartbeats = pef.parse_net_watch(handle)
                record["net_watch"]["syn_sent"] = pef.summarize_net_watch(entries)
                record["net_watch"]["coverage"] = pef.watch_coverage(
                    [e for e in events if e.get("ms") is not None], entries, heartbeats)
            except Exception as ex:
                record["net_watch"]["read_error"] = "{0}: {1}".format(type(ex).__name__, ex)
        record["document_modified_after"] = safe_read(lambda: bool(doc.IsModified))
        record["finished_at"] = time.strftime("%Y%m%dT%H%M%S")
        record["finalized"] = True
        json_path = os.path.join(probe_dir, "probe_export_setofviews_{0}.json".format(stamp))
        # Written LAST, once every field is final (CLAUDE.md, defect class 4).
        with open(json_path, "w") as handle:
            json.dump(record, handle, indent=2, sort_keys=True, default=str)
    return json_path


if "IN" in globals():
    try:
        OUT = run_probe(IN)  # noqa: F821
    except Exception as _fatal:
        OUT = {"json_path": None, "fatal": "{0}: {1}".format(type(_fatal).__name__, _fatal),
               "traceback": traceback.format_exc()}
