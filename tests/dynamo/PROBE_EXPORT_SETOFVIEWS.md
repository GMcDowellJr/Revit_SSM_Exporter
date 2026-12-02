# SetOfViews batching probe (`probe_export_setofviews.py`)

Measures what exporting N views per `doc.ExportImage` call would change,
model pass only, before anything is designed. Why, and what each result would
point to: [`docs/notes/export_setofviews_2026-12-01.md`](../../docs/notes/export_setofviews_2026-12-01.md).
The stall and the commit floor it builds on:
[`docs/notes/export_floor_20261118T1002.md`](../../docs/notes/export_floor_20261118T1002.md).

Standalone Dynamo node, like `probe_export_floor.py` and
`probe_colour_mode.py`: listed under `STANDALONE_PROBES` in
`revit_probe_registry.py`, never dispatched by `build_registry()` (the
registry's adapter is one view per call; this probe takes many).

**It never saves the document.** Every transaction is inside a
TransactionGroup entered through `probe_colour_mode.rolled_back_group`,
which raises when the rollback does not report `RolledBack`; the probe then
stops (`aborted` in the record) and paints nothing more. It never writes a
crop: a view without an active crop is refused.

## How to run (Greg, Revit 2025, Dynamo 3.x CPython3)

1. Open the archive in a fresh Revit session. Pull the branch so the
   checkout holds `tests/dynamo/probe_export_setofviews.py`.
2. Python node, paste the file. Inputs:
   - `IN[0]`: an output root, e.g. `C:\VOP\probes`. The probe writes
     `<root>\probe_export_setofviews_<clock>\`.
   - `IN[1]`: about **16 view ids**: plans, RCPs, sections, elevations,
     **every one with an active crop**, every one with a **unique name**
     (Revit names the batched files by view name; two views with the same
     name, or one name ending in another, map to no file and are reported
     as ambiguous).
   - `IN[2]`: options, a Dictionary or JSON string. All optional:

     | key | default | |
     |---|---|---|
     | `repo_root` | `REVIT_SSM_EXPORTER_ROOT`, then `~/Documents/Revit_SSM_Exporter` | the checkout |
     | `batch_sizes` | `[1, 4, 16]` | 1 is arm S, which always runs |
     | `pixel_size` | each view's production PixelSize | an int puts every view and arm at that size; `mixed` is then skipped as identical to `grouped` |
     | `mixed_pixel_size` | `"max"` | `"min"` or an int |
     | `control_view_id` | the first of `IN[1]` | the regime check's view |
     | `control_pixel_size` | `1000` | |
     | `layouts` | `"grouped,mixed"` | |
     | `net_watch` | on | the export-floor probe's SYN_SENT watcher with heartbeat |

3. Run. `OUT` is the record's path. Expect it to take a while: the regime
   check alone is 70 s of idling at each end, every view is exported twice
   alone, and once more per batch layout and size. **Do not touch Revit
   while it runs.**

### Suggested runs

- **First run, defaults.** Answers Q1 and Q2 on any day. With production
  PixelSizes, views rarely share a size, so the `grouped` layout may hold
  few or no batches: `batch_plan.notes.grouped_unbatched` lists the views
  left out. The `mixed` layout exports every view in a batch at the batch's
  largest size, so views whose own size is smaller come out at a different
  size from arm S and are refused for pixel comparison (their dimensions
  are still reported, which is half of what Q2 asks).
- **Second run, `{"pixel_size": 6000}`** (or larger). Every view and arm at
  one size, so every batch is comparable to arm S and Q3's `excess_ms` is
  computable for every batch. Q3 needs a batched call whose fast-baseline
  sum is 90 s or more; the analyzer says, under `q3.reach_90s`, which batch
  size or PixelSize would reach it if this run's did not.
- **On a day the stall is present** (a production run's
  `tools/analyze_export_floor.py` shows the bimodal export split): the
  second run again. Only that day answers Q3.

## Offline

```bash
python tools/analyze_export_setofviews.py <root>/probe_export_setofviews_<clock>
```

writes `export_setofviews_analysis.json` into the probe directory and prints
the summary.

## What to send back

Zip the whole `probe_export_setofviews_<clock>\` directory: the record
`probe_export_setofviews_<clock>.json`, `net_watch.tsv`, and the TIFFs under
`regime\`, `single\` and `batched\` (the analyzer compares them). If the zip
is too large, send the JSON and `net_watch.tsv` alone first: Q1 and Q3 come
from the record; Q2's per-view comparison needs the TIFFs.

## What the record holds

| key | |
|---|---|
| `views.<id>` | name, type, crop, production geometry and PixelSize, or `refused` with the reason |
| `regime_start`, `regime_end`, `stall_regime` | four exports each; `present`, `not_observed` (never "absent"), `changed_during_probe`, or `unknown: ...` |
| `arm_s[]` | per view: `group` (setup/commit ms, painted elements, memory before/after), two exports (`export_image_ms`, accepted PixelSize, dimensions, bytes), `rollback_ms`, `fast_baseline_ms` |
| `arm_b[]` | per batch: layout, N, ids, PixelSize asked and accepted, `group`, `export_image_ms` of the one call, `staging_listing`, `mapping` (`mapped`, `missing`, `stray`, `ambiguous`, `unresolved`, `multiple`, `non_tiff`), `files`, `rollback_ms` |
| `batch_plan` | the batches and the views the plan left out |
| `export_events[]` | every ExportImage call in run order, with `since_stall_end_s` |
| `environment_start`, `environment_end`, `net_watch` | as `probe_export_floor.py` |

A failed read is recorded as `{"error": ...}` or `null` with a reason, never
as zero.

## How the probe paints

Production's model pass paints the elements the pipeline collected; the
probe has no pipeline. Inside one transaction per view (arm S) or per batch
(arm B) it does what the model pass does to a view with an active crop:
detach the template, hide annotation categories and view-owned elements,
flat colours, smooth edges and shadows off, then one flat-colour override
(production's `_build_flat_color_ogs`, production's `stage_a_palette`, ids in
sorted order) per model element a view-scoped collector returns. A view gets
the same colours in arm S and arm B. Not done: link category filters, link
proxies, view-specific import handling, the phase filter. The commit cost is
known to track painted element count (r = 0.90), so every Q1 point carries
`painted_elements`.

The probe imports nothing into `vop_interwoven/` and changes nothing there.
