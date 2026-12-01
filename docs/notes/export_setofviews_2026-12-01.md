# Exporting N views per ExportImage call: the SetOfViews probe

Written 2026-12-01, **before the probe has run**. Background, not repeated
here: [`export_floor_20261118T1002.md`](export_floor_20261118T1002.md) (the
~21 s stall inside `doc.ExportImage`, intermittent and on a clock; the
~1.16 s floor under every committed transaction). How to run it:
[`tests/dynamo/PROBE_EXPORT_SETOFVIEWS.md`](../../tests/dynamo/PROBE_EXPORT_SETOFVIEWS.md).
Every claim is labelled **OBSERVED** (read from a file or record, path and
key named) or **INFERENCE**.

## Why

Greg wants daily captures. Run `20261118T1002` took 13.2 h of capture time for
1,330 captured views (OBSERVED, export_floor note). Production exports one
view per `doc.ExportImage` call (OBSERVED: `color_id_buffer._export_one_tiff`
builds an `ExportRange.SetOfViews` list holding one id) and commits about five
transactions per view (INFERENCE, export_floor note, Step 6). Before anything
is designed, this measures what one call for N views would change.

## The questions

- **Q1, commits** (any day). N views prepared and painted in ONE transaction,
  restored by ONE rollback: does commit time stay near one floor or grow with
  N? What does it cost in memory and rollback time?
- **Q2, the export call** (any day). Is one N-view call faster, slower or
  equal to N single-view calls? Does it write exactly N files, each identical
  to the single-view export of the same view in the same painted state?
- **Q3, the stall** (only when the stall is present). Inside one long N-view
  call, is the stall paid once per call, or on the clock?

The stall cannot be predicted (Greg, 2026-12-01). The probe does not assume it
present or absent: it checks at both ends and labels every result with
`stall_regime`.

## The decision rules, fixed before the run

All of these are constants in `tools/analyze_export_setofviews.py`.

- **Regime.** Four exports of a control view, unpainted, at idle gaps 0, 0,
  35, 35 s, at the start and at the end. Any one `export_image_ms` over 15 s:
  `present`. None, all four completed: `not_observed`, which is **not**
  "absent" (70 s without a stall is what 2026-12-01 looked like and says
  nothing about the next hour). A failed export with none slow: `unknown`.
  Start and end disagree: `changed_during_probe`.
- **Q1.** Fit `commit_ms = a + b·N` over arm S (N = 1) and every batch (N =
  the batch's actual size). `b` under 0.15 × 1,160 ms (174 ms): `flat`. `b` at
  or over 0.75 × 1,160 ms (870 ms): `grows_with_n`. Between: `intermediate`.
  The same fit for rollback ms and private-bytes growth.
- **Q2.** Per batch, `excess_ms = export_image_ms − Σ fast baseline`, where a
  view's fast baseline is its smaller arm-S `export_image_ms` at or under
  15 s. Refused when any view has no fast baseline or was exported in arm S
  at a different PixelSize. Per view: `byte_identical`, else
  `pixel_identical`, else `pixels_differ` with a count; a view whose
  dimensions differ is `refused_dimensions_differ` and never resampled.
  Control: each view's two arm-S exports are compared too
  (`repeat_control`). If those differ, nothing about batching can be read
  from a difference.
- **Q3.** Only when `regime_start` and `regime_end` are both `present`, and
  only over batched calls whose fast-baseline sum is 90 s or more with a
  computable excess. Per call: `n_observed = excess / 21.05 s`,
  `n_clock = export_image_ms / 50 s`. `per_call` when `n_observed` is within
  0.5 of 1 and not within 0.5 of `n_clock`; `on_clock_inside_call` the other
  way round; else `unclassified`, with the numbers. The run's reading is the
  calls' common reading, else `unclassified`. At 90 s of fast work the two
  predictions are 1 and about 3.1 stalls (INFERENCE from the clock: n = 90 /
  (50 − 21.05)), well over a tolerance apart. Anything else is
  `not_answerable_this_run` with the reason, never "no stall in batched
  calls".

## What each result would point to

- **Q1 flat (`b` near 0).** Batching removes about four commit floors per view
  per batch member. The analyzer writes the saving for run `20261118T1002`'s
  1,330 views at batch sizes 4, 16 and 64, as arithmetic from the fitted `a`
  and `b`: per commit kind, `1330·(a + b) − [⌊1330/N⌋·(a + b·N) + (a + b·r)]`
  with `r = 1330 mod N` (`saving_run_20261118T1002`). It also multiplies that
  by five, labelled INFERENCE: it assumes every one of production's ~5 commits
  per view would batch the same way, which this probe measures for one
  (prepare and paint) only. For orientation, with `a` at the floor and `b = 0`
  the one-kind figure is 1,330 − 333 = 997 floors ≈ 0.32 h at N = 4, and
  1,330 − 84 = 1,246 floors ≈ 0.40 h at N = 16.
- **Q1 grows with N (`b` near or above the floor).** Batching saves nothing on
  commits: the commit cost is per view, not per transaction.
- **Q2 files identical, call time near the baseline sum.** Batching is
  output-neutral, and its gain is commits (and stalls, if Q3 reads
  `per_call`).
- **Q2 files differ, or files go missing.** Name the cause and what
  production would need:
  - dimensions differ only where the batch's PixelSize differs from the
    view's own: one PixelSize per call, so production would group by
    PixelSize;
  - a file missing, with the staged path near 260 characters: Revit's silent
    path-limit drop (OBSERVED in production, `_export_one_tiff` docstring);
    production would need shorter staging names;
  - a file missing otherwise, or pixels differ at the same size: a per-view
    fallback, and the difference itself is the finding.
  - the dimension check: production halves the ACCEPTED PixelSize of a
    failing view and re-exports it (`_export_tiff`). In one shared call that
    is either the whole call again at the new size or the failing view split
    out alone; `per_view_retry` reports which views would fail and both costs.
- **Q3 `per_call`.** When the stall is present, stalls fall from about one per
  50 s of export time to one per call.
- **Q3 `on_clock_inside_call`.** Batching does not touch the stall.
- **Q3 not answerable.** Say so. Greg reruns the probe on a day a production
  run's split timer (`tools/analyze_export_floor.py`) shows stalls.

No production design is recommended here, and none will be from the results:
they say what is ruled in or out.

## What code reading could not settle

All INFERENCE until the record says otherwise:

- **File names.** For one view, production's docstring records
  `<FilePath> - <view type> - <view name>.tif`. That the same holds per view
  for an N-view call, and how Revit treats characters Windows forbids in a
  view name (replaced or dropped), is assumed. The mapping accepts either,
  refuses an ambiguous file, and the raw listing is in the record
  (`staging_listing`).
- **Sizing.** With `ZoomType = FitToPage` and one `PixelSize`, each view is
  expected to come out with its fitted axis at the PixelSize and its other
  axis by its own aspect. The `mixed` layout measures it.
- **Partial failure.** Whether one view that cannot export stops the others,
  and whether the call raises, is unknown; `export_error`, `missing` and the
  listing record whichever happens.
- **The probe's paint is not production's.** Production paints the pipeline's
  collected membership with link filters, link proxies, import handling and
  a phase-filter path; the probe paints what a view-scoped collector returns
  (see the probe's document). Commit cost tracks painted element count
  (r = 0.90, OBSERVED in the export_floor note), so each Q1 point records
  `painted_elements` and the fit's residuals should be read beside it.
- **PixelSize.** "Production PixelSize" is `crop_a_export_geometry` on the
  authored crop with a default `Config()`: the model pass's first-attempt
  size. Co-sizing (a second attempt sized for the annotation export) is not
  applied: this is model pass only.

## Results

None yet. Appended as a dated section when Greg returns the record.
