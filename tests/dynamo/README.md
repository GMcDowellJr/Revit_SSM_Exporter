# Dynamo Test Scripts

This directory contains Dynamo Python node test scripts for progressive testing of the VOP interwoven pipeline implementation.

## Prepared batch execution

PR 2's thin, resumable runner is documented in
[`REVIT_BATCH_EXECUTOR.md`](REVIT_BATCH_EXECUTOR.md). Its versioned contract and
sample input are `next_batch.schema.json` and `next_batch.example.json`. The
runner dispatches the existing callable probes without replacing their
individual Dynamo entry points or taking ownership of their transactions.

## Stage A probe callable contract

Stage A probe modules are safe to import. Importing one does not read Dynamo
`IN`, assign `OUT`, open a transaction, or create an artifact. Campaign-facing
code calls each module's `run_probe(...)` function with explicit arguments;
`dynamo_main(inputs)` is the thin compatibility adapter and returns the same
execution envelope. Every probe continues
to own its transactions, `TransactionGroup`, rollback, and restoration checks.

The campaign probes return the JSON-compatible execution envelope defined in
`stage_a_probe_contract.py`. Its `execution_status` describes Revit execution
only; image fidelity, alignment, semantic preservation, and campaign acceptance
remain downstream analysis concerns.

Pasted Dynamo nodes locate the shared contract independently from production
module imports, using their explicit repository-root or output-directory inputs
(plus the existing environment/common-path fallbacks). This still bootstraps the
checkout when `vop_interwoven` was previously installed or loaded from another
location, so the checkout does not need to be on `sys.path` before the node
starts. A selection whose variants are all intentionally skipped returns the
execution status `inconclusive`, with rollback `not_started` and restoration
`not_checked`.

Resolution failures that prevent every requested graphics-semantics or
model-linework case from starting use the same inconclusive cleanup statuses.
Image-alignment execution failures are returned in a failed envelope after the
probe attempts its own rollback and restoration attestation. When alignment is
requested with one repetition, `sequential_export_equality` is `null` because
no repeat comparison occurred.

Existing Dynamo inputs keep their prior positions and defaults. Image alignment
adds optional `IN[8]` (resolution cases, default `"all"`) and `IN[9]`
(repetitions, default `2`). External sources adds optional `IN[8]` (named
variants, default `"all"`). Minimum-ID mutations and model linework retain
their existing `IN[3]` selection. Missing selections still mean all cases;
unknown names raise `ValueError` rather than silently selecting nothing.

## Stage A color-ID anomaly probes (diagnostic, not campaign)

`probe_stage_a_drift_onset.py` (experiments D1-D5) and
`probe_stage_a_white_blend.py` (B1, B3) instrument the two color-ID buffer
anomalies from the 2026-09-15 run. They follow the same callable contract as
the campaign probes and are registered in `revit_probe_registry.py`, but they
are analyzed by `tools/analyze_stage_a_probe.py --export-metrics` rather than
by the campaign acceptance path, and so are deliberately absent from that
analyzer's `SUPPORTED_PROBES` map. See
[`PROBE_STAGE_A_COLOR_ID_ANOMALIES.md`](PROBE_STAGE_A_COLOR_ID_ANOMALIES.md)
for the metric definitions, the experiment matrix, the open hypotheses, and the
UNCONFIRMED Revit API assumptions each probe encodes.

## Stage A capture-state probe (diagnostic, standalone)

`probe_capture_state.py` asks five questions about view state (split
elevations, scope boxes and crop shapes, shadows and background, display
style with and without the template) inside one rolled-back TransactionGroup,
and writes TIFFs plus one JSON. It is standalone, not registered in
`revit_probe_registry.py`, and `OUT` is the JSON path. Pixels are measured
offline by `tools/analyze_capture_state_probe.py`. See
[`PROBE_CAPTURE_STATE.md`](PROBE_CAPTURE_STATE.md) for the questions, the view
ids, the node inputs and what the outputs mean.

## Change-detection and export-cap probes (Q1, Q2; diagnostic, standalone)

`probe_change_detection.py` (Q1) confirms by reflection whether
`Document.GetDocumentVersion` / `GetChangedElements` exist, then opens two
archive versions the batch's way (detached), and copies of them not
detached, and records what `GetChangedElements` returns and what it implies
per view. It writes nothing to any document; the archives' hashes before and
after are the evidence. `tools/analyze_change_detection_probe.py` checks its
verdict against captures already made. See
[`PROBE_CHANGE_DETECTION.md`](PROBE_CHANGE_DETECTION.md).

`probe_export_cap.py` (Q2) captures each chosen view with production's
`run_capture` at several values of `color_id_buffer_cap_axis_px`, repeated
and in a seeded order. `tools/analyze_export_cap_probe.py` fits export time
against megapixels and grids every cap with `tools/stage_a_grid.py`
unchanged. See [`PROBE_EXPORT_CAP.md`](PROBE_EXPORT_CAP.md).

Both are standalone (not in `revit_probe_registry.py`); `OUT` is the JSON path.

## SetOfViews batching probe (diagnostic, standalone)

`probe_export_setofviews.py` measures, model pass only, what exporting N views
per `ExportImage` call would change: commit time against N (one transaction
painting N views), one N-view call against N single-view calls of the same
painted views (file count, file-to-view mapping, byte and pixel identity), and,
only on a day the ~21 s stall is present, whether the stall is paid once per
call or on its clock. It detects the stall regime itself at both ends. Every
transaction is rolled back; it never saves. Listed under `STANDALONE_PROBES` in
`revit_probe_registry.py`; `OUT` is the JSON path.
`tools/analyze_export_setofviews.py` reads the record and the TIFFs. See
[`PROBE_EXPORT_SETOFVIEWS.md`](PROBE_EXPORT_SETOFVIEWS.md).

## Usage

1. **Open Dynamo** in Revit with your test model loaded
2. **Create a Python Script node** in Dynamo
3. **Copy the test script** content into the Python node
4. **Run the script** - all paths are pre-configured for `C:\Users\gmcdowell\Documents\Revit_SSM_Exporter`
5. Check the output

## Test Scripts

### `test_all_phases.py` - Quick Validation
**Use this first** to check which phases are implemented and working.

- Tests all phases at once
- Shows ✅/❌/⚠/⏸ status for each phase
- Good for sanity checking after changes

### `test_phase1_view_basis.py` - Phase 1
Tests view coordinate system extraction and transforms.

**Prerequisites**: Phase 1 implementation complete

**Checks**:
- View basis extraction
- Vector orthonormality
- Coordinate transforms

### `test_phase2_collection.py` - Phase 2
Tests element collection and bounding box projection.

**Prerequisites**: Phases 1-2 implementation complete

**Checks**:
- Raster initialization
- Element collection
- Category counts
- Bounding box projection

### `test_phase3_classification.py` - Phase 3
Tests UV classification and proxy generation.

**Prerequisites**: Phases 1-3 implementation complete

**Checks**:
- TINY/LINEAR/AREAL classification
- Classification distribution
- UV_AABB proxy generation
- Proxy dimensions

### `test_phase7_csv_export.py` - Phase 7
Tests CSV export with invariant validation.

**Prerequisites**: Phases 1-7 implementation complete

**Checks**:
- Core CSV creation (views_core_YYYY-MM-DD.csv)
- VOP CSV creation (views_vop_YYYY-MM-DD.csv)
- CSV invariant validation (ModelCells + AnnoCells ≤ TotalCells)
- Export to `C:\temp\vop_output`

### `test_phase8a_annotations.py` - Phase 8a
Tests annotation collection, classification, and rasterization.

**Prerequisites**: Phase 8a implementation complete

**Checks**:
- Annotation collection by category whitelist
- Classification into 7 types (TEXT/TAG/DIM/DETAIL/LINES/REGION/OTHER)
- Keynote handling (Material Element→TAG, User→TEXT)
- ViewSpecific filter (detail lines vs model lines)
- Anno_key array population
- CSV export with AnnoCells_* metrics

### `thinrunner.py` - Quick Iteration Runner
**Use this for rapid development iteration** with automatic module reloading.

**Features**:
- Accepts IN[0] as list of views (or uses current view)
- Automatic module reloading (no need to restart Dynamo)
- Concise output summary
- CSV and JSON export
- Error handling with full traceback

**Perfect for**: Active development, testing code changes without restarting Dynamo

## Recommended Testing Workflow

1. Start with `test_all_phases.py` to see current status
2. Implement next phase based on IMPLEMENTATION_PLAN.md
3. Run phase-specific test to verify implementation
4. Fix any errors reported
5. Re-run `test_all_phases.py` to confirm nothing broke
6. Move to next phase

## Example Dynamo Python Node Setup

```python
# Dynamo Python Script node

import sys
sys.path.append(r'C:\Users\gmcdowell\Documents\Revit_SSM_Exporter')  # ✅ Pre-configured

# Paste test script content here
# ...

# Output goes to OUT variable
OUT = results
```

**Note**: All test scripts are pre-configured with the correct path. No manual updates needed!

## Troubleshooting

### "ImportError: No module named vop_interwoven"
- Check that `sys.path.append()` points to the correct directory
- Path should be the parent directory containing `vop_interwoven/`

### "RuntimeError: Not running in Revit/Dynamo context"
- Make sure you're running inside Dynamo, not standalone Python
- Use `get_current_document()` and `get_current_view()` helpers

### "AttributeError: 'View3D' object has no attribute..."
- This means the Revit API integration needs updating
- Report the full error back for fixing
- Check IMPLEMENTATION_PLAN.md for correct API usage

### "No elements found"
- Check that your view isn't empty
- Try a different view with visible model elements
- Check category filters in `collect_view_elements()`

### "0 views processed"
- **FIXED**: DraftingViews now supported (commit 16eb3a7)
- Supported view types: FloorPlan, CeilingPlan, Elevation, Section, AreaPlan, EngineeringPlan, Detail, DraftingView
- Not supported: 3D views, schedules, sheets, legends

### AttributeError: 'Bounds2D' object has no attribute 'min_x'
- **FIXED**: Bounds2D attribute names corrected (commit c0f55af)
- If still occurring, ensure you have the latest code
- Use `thinrunner.py` with module reloading to pick up fixes

## Output Format

Test scripts output multi-line strings showing:
- ✅ Success indicators
- ❌ Error indicators
- ⚠ Warnings
- Detailed results (counts, dimensions, etc.)
- Stack traces on errors

## Next Steps

After all phase tests pass, move to full pipeline testing with `run_vop_pipeline()` from `entry_dynamo.py`.
