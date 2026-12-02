"""The SetOfViews batching probe (tests/dynamo/probe_export_setofviews.py),
offline, against the fake Revit.

Pinned here: regime detection (present, not observed, changed, unknown), the
batch plan, the file-to-view mapping (a missing file and a stray file are
findings, an ambiguous file maps to nothing), ``excess_ms``, the batched arm
driven end to end through the probe's own ``_arm_b`` and the sibling probe's
``rolled_back_group``, the options it hands ExportImage composed against the
options production builds (CLAUDE.md defect class 1), a failed memory read
recorded rather than zeroed, and the no-save AST gate.
"""
import ast
import os
import types

import pytest

from tests.dynamo import probe_export_setofviews as probe
from tests.dynamo.probe_colour_mode import Laps, rolled_back_group
from tests.stage_a_capture_fakes import (FakeDoc, FakeElementId, FakeTransaction,
                                         FakeTransactionStatus, install_fake_revit_db)

PROBE_FILE = os.path.join(os.path.dirname(probe.__file__), "probe_export_setofviews.py")


# ---------------------------------------------------------------- regime

def _ex(*ms):
    return [{"export_image_ms": m} for m in ms]


def test_regime_present_when_any_export_is_over_15_s():
    check = probe.check_regime(_ex(300.0, 280.0, 21400.0, 290.0))
    assert check["state"] == "present" and check["slow"] == 1
    # A stall outweighs a failed export: present is observed either way.
    assert probe.check_regime(_ex(300.0, None, 21400.0, 290.0))["state"] == "present"


def test_regime_not_observed_is_not_absent_and_needs_every_export():
    assert probe.check_regime(_ex(300.0, 280.0, 310.0, 290.0))["state"] == "not_observed"
    # Exactly 15 s is not over 15 s.
    assert probe.check_regime(_ex(300.0, 15000.0, 310.0, 290.0))["state"] == "not_observed"
    # A failed export cannot rule a stall out of the window.
    unknown = probe.check_regime(_ex(300.0, None, 310.0, 290.0))
    assert unknown["state"] == "unknown" and unknown["failed"] == 1
    assert probe.check_regime(_ex(300.0, 310.0))["state"] == "unknown"


def test_combined_regime():
    assert probe.combine_regime("present", "present") == "present"
    assert probe.combine_regime("not_observed", "not_observed") == "not_observed"
    assert probe.combine_regime("present", "not_observed") == "changed_during_probe"
    assert probe.combine_regime("not_observed", "present") == "changed_during_probe"
    assert probe.combine_regime("present", "unknown").startswith("unknown")


def test_the_regime_check_waits_its_gaps_and_reads_the_slowest_call(monkeypatch):
    """``_regime_check`` wired to a stand-in export: the 15 s rule reads each
    export's slowest single ExportImage call, and every gap is slept from
    the end of the previous export."""
    slept, calls = [], iter([300.0, 280.0, 21400.0, 290.0])

    def fake_export(doc, view, out, px, fit, run_key, events, label):
        e = {"label": label, "max_attempt_export_image_ms": next(calls)}
        events.append(e)
        return e
    monkeypatch.setattr(probe, "_export_single", fake_export)
    monkeypatch.setattr(probe.time, "sleep", lambda s: slept.append(round(s)))
    ctx = {"probe_dir": "x", "control_px": 1000, "control_fit": "horizontal",
           "run_key": "k", "events": []}
    check = probe._regime_check(None, None, ctx, "start")
    assert check["state"] == "present"
    assert slept == [35, 35]
    assert [e["gap_s"] for e in check["exports_detail"]] == list(probe.REGIME_GAPS_S)
    assert [e["label"] for e in ctx["events"]] == ["regime_start_{0}".format(i)
                                                   for i in range(4)]


# ---------------------------------------------------------------- plan

def test_grouped_batches_share_a_pixel_size_and_mixed_ones_take_the_max():
    view_px = [(1, 2000), (2, 3000), (3, 2000), (4, 2000), (5, 3000), (6, 4000)]
    batches, notes = probe.plan_batches(view_px, [1, 4])
    grouped = [b for b in batches if b["layout"] == "grouped"]
    assert [(b["view_ids"], b["pixel_size"]) for b in grouped] == [
        ([1, 3, 4], 2000), ([2, 5], 3000)]
    assert notes["grouped_unbatched"]["4"] == [6]
    mixed = [b for b in batches if b["layout"] == "mixed"]
    assert [(b["view_ids"], b["pixel_size"]) for b in mixed] == [
        ([1, 2, 3, 4], 3000), ([5, 6], 4000)]
    assert not [b for b in batches if b["n"] == 1]        # 1 is arm S
    batches, _ = probe.plan_batches(view_px, [4], layouts=["mixed"], mixed_px="min")
    assert [b["pixel_size"] for b in batches] == [2000, 3000]


def test_a_uniform_pixel_size_skips_mixed_with_the_reason():
    batches, notes = probe.plan_batches([(1, 2000), (2, 2000), (3, 2000)], [2], uniform=True)
    assert {b["layout"] for b in batches} == {"grouped"}
    assert "mixed" in notes["skipped_layouts"]


def test_option_parsing():
    assert probe.parse_batch_sizes(None) == [1, 4, 16]
    assert probe.parse_batch_sizes("16, 4") == [4, 16]
    with pytest.raises(ValueError):
        probe.parse_batch_sizes([0, 4])
    assert probe.parse_layouts("mixed") == ["mixed"]
    with pytest.raises(ValueError):
        probe.parse_layouts("sorted")


# ---------------------------------------------------------------- mapping

VIEWS = [{"view_id": 11, "name": "LEVEL 1"}, {"view_id": 12, "name": "LEVEL 1 - RCP"},
         {"view_id": 13, "name": "E-W SECTION"}]


def test_every_file_maps_to_its_view():
    files = ["t - Floor Plan - LEVEL 1.tif", "t - Reflected Ceiling Plan - LEVEL 1 - RCP.tif",
             "t - Section - E-W SECTION.tif"]
    m = probe.map_files_to_views(files, VIEWS)
    assert m["mapped"] == {"11": files[0], "12": files[1], "13": files[2]}
    assert m["missing"] == m["stray"] == m["ambiguous"] == []
    assert m["files_written"] == 3 and m["views_requested"] == 3


def test_a_missing_file_and_a_stray_file_are_findings():
    files = ["t - Floor Plan - LEVEL 1.tif", "t - Section - SOMETHING ELSE.tif", "t.log"]
    m = probe.map_files_to_views(files, VIEWS)
    assert m["mapped"] == {"11": files[0]}
    assert sorted(m["missing"]) == [12, 13]
    assert m["stray"] == ["t - Section - SOMETHING ELSE.tif"]
    assert m["non_tiff"] == ["t.log"] and m["files_written"] == 2


def test_an_ambiguous_file_maps_to_no_view():
    views = [{"view_id": 1, "name": "A"}, {"view_id": 2, "name": "Plan - A"}]
    m = probe.map_files_to_views(["t - Floor Plan - Plan - A.tif"], views)
    assert m["mapped"] == {}
    assert m["ambiguous"] == [{"file": "t - Floor Plan - Plan - A.tif", "view_ids": [1, 2]}]
    assert m["unresolved"] == [1, 2] and m["missing"] == []


def test_forbidden_characters_in_a_name_may_be_replaced_or_dropped():
    views = [{"view_id": 7, "name": 'A/B: "C"?'}]
    for written in ("t - Section - A_B_ _C__.tif", "t - Section - AB C.tif"):
        assert probe.map_files_to_views([written], views)["mapped"] == {"7": written}, written


# ---------------------------------------------------------------- excess

def test_excess_and_its_refusals():
    assert probe.excess_ms(40000.0, {1: 8000.0, 2: 9000.0}) == (23000.0, None)
    assert probe.excess_ms(None, {1: 8000.0})[0] is None
    value, reason = probe.excess_ms(40000.0, {1: 8000.0, 2: None})
    assert value is None and "2" in reason
    assert probe.fast_baseline_ms([21400.0, 610.0]) == 610.0
    assert probe.fast_baseline_ms([21400.0, None]) is None


def test_a_failed_read_is_recorded_never_zero():
    def boom():
        raise OSError("no process")
    assert probe.safe_read(boom) == {"error": "OSError: no process"}


# ---------------------------------------------------------------- arm B, driven

class _Group(object):
    log = []
    status = FakeTransactionStatus.RolledBack

    def __init__(self, doc, name):
        self.name = name

    def Start(self):
        return FakeTransactionStatus.Started

    def RollBack(self):
        _Group.log.append(self.name)
        return _Group.status


def _api():
    return types.SimpleNamespace(TransactionGroup=_Group, Transaction=FakeTransaction,
                                 TransactionStatus=FakeTransactionStatus)


class _View(object):
    def __init__(self, vid, name):
        self.Id = FakeElementId(vid)
        self.Name = name


class _BatchDoc(FakeDoc):
    """Writes Revit's names for every requested view but ``drop``, and one
    file no view owns."""

    def __init__(self, views, drop=()):
        FakeDoc.__init__(self, elements=views)
        self.drop = set(drop)

    def ExportImage(self, opts):
        self.export_image_calls.append(opts)
        for eid in opts.view_ids:
            if eid.IntegerValue in self.drop:
                continue
            view = self.GetElement(eid)
            with open("{0} - Floor Plan - {1}.tif".format(opts.FilePath, view.Name), "wb") as f:
                f.write(b"II*\x00")
        with open(opts.FilePath + " - Sheet - NOT REQUESTED.tif", "wb") as f:
            f.write(b"II*\x00")


def _ctx(tmp_path, views):
    return {"probe_dir": str(tmp_path), "events": [], "solid": None,
            "views": dict((str(v.Id.IntegerValue), {"name": v.Name,
                                                    "fit_direction": "horizontal"})
                          for v in views)}


def test_the_batched_arm_records_missing_and_stray_files_and_rolls_back(tmp_path, monkeypatch):
    views = [_View(21, "LEVEL 1"), _View(22, "LEVEL 2"), _View(23, "LEVEL 3")]
    monkeypatch.setattr(probe, "_prepare_and_paint",
                        lambda doc, view, solid: {"painted": 5})
    _Group.log[:] = []
    batch = {"layout": "grouped", "n": 4, "index": 0, "view_ids": [21, 22, 23],
             "pixel_size": 2000}
    with install_fake_revit_db():
        doc = _BatchDoc(views, drop={22})
        rec = probe._arm_b(doc, batch, _ctx(tmp_path, views), _api(), rolled_back_group, Laps)
    assert len(doc.export_image_calls) == 1                     # ONE call, N ids
    assert [e.IntegerValue for e in doc.export_image_calls[0].view_ids] == [21, 22, 23]
    assert rec["accepted_px"] == 2000
    assert rec["mapping"]["missing"] == [22]
    assert rec["mapping"]["stray"] == ["t - Sheet - NOT REQUESTED.tif"]
    assert sorted(rec["files"]) == ["21", "23"]
    for f in rec["files"].values():
        assert os.path.isfile(os.path.join(str(tmp_path), f["rel_path"]))
    assert os.listdir(os.path.join(str(tmp_path), rec["unmapped_kept_in"])) == [
        "t - Sheet - NOT REQUESTED.tif"]
    assert not os.path.exists(rec["stage_dir"])                 # staging removed
    assert rec["rolled_back"] is True and _Group.log == ["VOP probe SetOfViews arm B "
                                                         "grouped_n4_00"]
    assert rec["group"]["commit_status"] == "Committed"
    assert rec["group"]["painted_elements"] == 15
    # Gate 5: no System.Diagnostics here, so the memory read FAILS -- and is
    # recorded as an error, not a zero.
    assert "error" in rec["group"]["memory_before"]
    assert rec["export_image_ms"] is not None


def test_a_rollback_that_does_not_report_rolled_back_raises(tmp_path, monkeypatch):
    views = [_View(21, "LEVEL 1"), _View(22, "LEVEL 2")]
    monkeypatch.setattr(probe, "_prepare_and_paint", lambda doc, view, solid: {"painted": 1})
    monkeypatch.setattr(_Group, "status", "Failed")
    batch = {"layout": "mixed", "n": 2, "index": 0, "view_ids": [21, 22], "pixel_size": 900}
    with install_fake_revit_db():
        with pytest.raises(RuntimeError, match="did not roll back"):
            probe._arm_b(_BatchDoc(views), batch, _ctx(tmp_path, views), _api(),
                         rolled_back_group, Laps)


def test_the_batch_options_are_productions_with_n_ids(tmp_path):
    """Composition, not a copy: production builds its options for one view,
    the probe for three, and every field but the id list and the path must
    agree."""
    from vop_interwoven import color_id_buffer as cib
    with install_fake_revit_db():
        doc = FakeDoc()
        cib._export_one_tiff(doc, _View(31, "A"), None, str(tmp_path / "p.tiff"), 1234,
                             fit_direction="vertical")
        production = vars(doc.export_image_calls[0])
        opts, accepted = probe._batch_options([31, 32, 33], 1234, "vertical", "x/t")
    mine = vars(opts)
    assert accepted == 1234
    assert [e.IntegerValue for e in mine["view_ids"]] == [31, 32, 33]
    skip = {"view_ids", "FilePath"}
    assert set(production) == set(mine)
    assert dict((k, v) for k, v in production.items() if k not in skip) == \
        dict((k, v) for k, v in mine.items() if k not in skip)


# ---------------------------------------------------------------- gates

def test_the_probe_file_never_saves_and_never_makes_its_own_group():
    tree = ast.parse(open(PROBE_FILE).read())
    called = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            called.add(node.func.attr)
    assert not called & {"Save", "SaveAs", "Close", "SaveToProjectAsImage"}
    assert "TransactionGroup" not in called             # only via rolled_back_group
    src = open(PROBE_FILE).read()
    assert "from tests.dynamo.probe_colour_mode import Laps, rolled_back_group" in src
    assert src.count("rbg(doc, ") == 2                   # arm S and arm B


def test_the_record_is_written_last():
    """Defect class 4: no assignment into the record after its json.dump."""
    tree = ast.parse(open(PROBE_FILE).read())
    run = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
               and n.name == "run_probe")
    dump_line = max(n.lineno for n in ast.walk(run) if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute) and n.func.attr == "dump")
    late = [n.lineno for n in ast.walk(run) if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Subscript) and getattr(t.value, "id", None) == "record"
                    for t in n.targets) and n.lineno > dump_line]
    assert late == []


def test_the_probe_is_registered_as_standalone():
    from tests.dynamo import revit_probe_registry as reg
    assert reg.STANDALONE_PROBES["export_setofviews"] == "tests.dynamo.probe_export_setofviews"
    assert "export_setofviews" not in reg.build_registry()
