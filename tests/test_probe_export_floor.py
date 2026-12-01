"""The export-floor A/B probe's pure parts: the plan, the verdict on each of
the three readings, and the net-watch log (tests/dynamo/probe_export_floor.py).
"""
import pytest

from tests.dynamo import probe_export_floor as probe


def test_the_plan_runs_every_gap_per_view_per_arm():
    plan = probe.build_plan([1, 2], gaps_s=(0, 30), staging="both")
    assert len(plan) == 2 * 2 * 3
    assert [(p["arm"], p["view_id"], p["repeat"], p["gap_s"]) for p in plan[:3]] == [
        ("temp", 1, 0, 0.0), ("temp", 1, 1, 0.0), ("temp", 1, 2, 30.0)]
    assert {p["arm"] for p in plan} == set(probe.STAGING_ARMS)
    assert {p["arm"] for p in probe.build_plan([1], staging="temp")} == {"temp"}
    with pytest.raises(ValueError):
        probe.build_plan([1], staging="network")
    with pytest.raises(ValueError):
        probe.build_plan([])


def _simulate(rule, gaps=probe.DEFAULT_GAPS_S, views=(1, 2), arms=("temp", "run_folder")):
    """Run the plan against a stall ``rule(state, step) -> slow``."""
    t, exports, state = 0.0, [], {"last_stall_end": -1e9, "seen": set()}
    for step in probe.build_plan(list(views), gaps, "both" if len(arms) == 2 else arms[0]):
        t += step["gap_s"]
        slow = rule(state, step, t)
        ms = 21500.0 if slow else 400.0
        parts = {"export_image": ms - 50.0, "move": 20.0, "read_dims": 1.0}
        exports.append(dict(step, t_start=t, ms=ms, parts_ms=parts))
        state["seen"].add((step["arm"], step["view_id"]))
        t += ms / 1000.0
        if slow:
            state["last_stall_end"] = t
    return probe.verdict(probe.annotate(exports))


def test_a_clock_reads_as_c():
    v = _simulate(lambda s, step, t: t - s["last_stall_end"] > 28.0)
    assert v["reading"] == "c_clock", v
    assert v["stall_part"] == "export_image"


def test_first_export_of_each_view_reads_as_a():
    v = _simulate(lambda s, step, t: (step["arm"], step["view_id"]) not in s["seen"])
    assert v["reading"] == "a_first_export_of_view", v
    assert v["first_export_slow"] == 1.0


def test_every_export_reads_as_b():
    v = _simulate(lambda s, step, t: True)
    assert v["reading"] == "b_every_export", v


def test_one_arm_only_shows_in_slow_by_arm():
    v = _simulate(lambda s, step, t: step["arm"] == "temp")
    assert v["slow_by_arm"] == {"run_folder": 0.0, "temp": 1.0}
    assert v["reading"] == "mixed"


def test_no_long_gaps_is_inconclusive():
    v = _simulate(lambda s, step, t: False, gaps=(0, 0, 5))
    assert v["reading"].startswith("inconclusive")


def test_no_stall_after_long_gaps_reads_as_not_reproduced():
    """The 2026-12-01 printer-swap run: no stall, five repeats after 20-45 s
    idle. It read "inconclusive" before; it is the decisive negative."""
    v = _simulate(lambda s, step, t: False, gaps=(0, 0, 20, 25, 30, 35, 45),
                  views=(1,), arms=("temp",))
    assert v["slow"] == 0
    assert v["reading"] == "no_stall_reproduced"
    # Control: the same plan under a clock still reads as one.
    c = _simulate(lambda s, step, t: t - s["last_stall_end"] > 28.0,
                  gaps=(0, 0, 20, 25, 30, 35, 45), views=(1,), arms=("temp",))
    assert c["slow"] > 0 and c["reading"] != "no_stall_reproduced"


def test_net_watch_lines_are_parsed_and_counted():
    lines = ["2026-11-19T10:00:00.0\t4321\tRevit\t10.0.0.9\t445\n",       # first version
             "2026-11-19T10:00:00.5\t4321\tRevit\t10.0.0.9\t445\t1000500\n",
             "2026-11-19T10:00:00.5\t888\tspoolsv\t10.0.0.7\t135\t1000500\n",
             "2026-11-19T10:00:00.5\tHB\t1000500\t2\n",
             "garbage\n", ""]
    entries, heartbeats = probe.parse_net_watch(lines)
    assert len(entries) == 3 and heartbeats == [1000.5]
    assert entries[0]["epoch_s"] is None and entries[1]["epoch_s"] == 1000.5
    assert probe.summarize_net_watch(entries)[0] == {
        "process": "Revit", "remote": "10.0.0.9", "port": "445", "samples": 2}


def _stall(index, t, ms=21000.0):
    return {"index": index, "t_start": t, "ms": ms, "slow": True}


def test_coverage_proves_a_quiet_stall_was_watched():
    heartbeats = [float(t) for t in range(0, 61)]          # one a second, 0..60 s
    entries = [{"process": "Revit", "remote": "10.0.0.9", "port": "445", "epoch_s": 45.0}]
    exports = [_stall(1, 2.0), {"index": 2, "t_start": 24.0, "ms": 300.0, "slow": False},
               _stall(3, 30.0)]
    cov = probe.watch_coverage(exports, entries, heartbeats)
    assert cov["stalls"] == 2 and cov["stalls_watched"] == 2
    assert cov["per_stall"][0]["syn_sent_during"] == []      # watched AND quiet
    assert cov["per_stall"][1]["syn_sent_during"] == ["Revit 10.0.0.9:445"]
    assert cov["stalls_with_syn_sent"] == 1


def test_coverage_refuses_a_stall_the_watcher_was_not_running_across():
    # The watcher died at 10 s (the 2026-11-19 log could not rule this out).
    heartbeats = [float(t) for t in range(0, 11)]
    cov = probe.watch_coverage([_stall(1, 2.0), _stall(2, 40.0)], [], heartbeats)
    assert [s["watched"] for s in cov["per_stall"]] == [False, False]
    # A gap inside the window over the limit is not watched either.
    gappy = [0.0, 1.0, 12.0, 30.0]
    cov = probe.watch_coverage([_stall(1, 2.0)], [], gappy)
    assert cov["per_stall"][0]["watched"] is False
    assert cov["per_stall"][0]["max_heartbeat_gap_s"] == 18.0


def test_options_accept_a_dict_or_json():
    assert probe.parse_options('{"staging": "temp"}') == {"staging": "temp"}
    assert probe.parse_options({"a": 1}) == {"a": 1}
    assert probe.parse_ids("1, 2;3") == [1, 2, 3]


def test_environment_snapshot_records_a_failed_read_and_goes_on():
    def boom():
        raise OSError("no spooler")
    snap = probe.environment_snapshot({"windows_default_printer": lambda: "Bluebeam PDF",
                                       "revit_print_driver": boom})
    assert snap["windows_default_printer"] == "Bluebeam PDF"
    assert snap["revit_print_driver"] == {"error": "OSError: no spooler"}


def test_the_probe_snapshots_its_environment_at_both_ends():
    src = open(probe.__file__).read()
    assert "environment_start" in src and "environment_end" in src
    readers = ("windows_default_printer", "revit_print_driver", "revit_process_started",
               "network_interfaces_up")
    for name in readers:
        assert '"{0}": {0}'.format(name) in src, name
