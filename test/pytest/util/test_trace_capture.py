# Copyright 2026 Christopher Wright
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The freeze/check/compare oracle harness over canonical MMIO traces.

Exercises the operational layer (:mod:`halucinator.util.trace_capture`) end to
end against synthetic ``mmio_trace`` databases built to the exact schema
``RecordingPeripheral.flush`` writes, so no avatar2/unicorn/firmware is needed.
"""
from __future__ import annotations

import json
import sqlite3

from halucinator.util.trace_canon import CanonicalTrace
from halucinator.util.trace_capture import (check_against_golden, compare_runs,
                                            freeze_golden, main)
from halucinator.util.run_outcome import RunOutcome


# -- helpers -----------------------------------------------------------------

def _make_trace_db(path, rows, region="mmio"):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mmio_trace ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, region TEXT, seq INTEGER,"
        " pc INTEGER, addr INTEGER, size INTEGER, value INTEGER, rw TEXT)")
    conn.executemany(
        "INSERT INTO mmio_trace(region, seq, pc, addr, size, value, rw)"
        " VALUES (?,?,?,?,?,?,?)",
        [(region, s, pc, a, sz, v, rw) for (s, pc, a, sz, v, rw) in rows])
    conn.commit()
    conn.close()
    return path


ROWS = [
    (0, 0x8000, 0x40001000, 4, 0,        "r"),
    (1, 0x8004, 0x40001004, 4, 0x1,      "w"),
    (2, 0x8008, 0x40001008, 1, ord("H"), "w"),
]
# the same accesses a second backend made, from shifted instruction addresses
ROWS_PC_SHIFTED = [(s, pc + 0x10000, a, sz, v, rw)
                   for (s, pc, a, sz, v, rw) in ROWS]


# -- freeze / check (regression oracle) --------------------------------------

def test_freeze_writes_a_loadable_golden(tmp_path):
    db = _make_trace_db(str(tmp_path / "run.sqlite"), ROWS)
    golden = str(tmp_path / "golden.json")
    frozen = freeze_golden(db, golden, region="mmio")
    assert len(frozen) == 3
    reloaded = CanonicalTrace.from_json(open(golden, encoding="utf-8").read())
    assert reloaded.to_dict() == frozen.to_dict()


def test_freeze_creates_missing_parent_dirs(tmp_path):
    db = _make_trace_db(str(tmp_path / "run.sqlite"), ROWS)
    golden = str(tmp_path / "nested" / "dir" / "golden.json")
    freeze_golden(db, golden, region="mmio")
    assert json.load(open(golden, encoding="utf-8"))["version"] == 1


def test_check_passes_on_an_identical_rerun(tmp_path):
    first = _make_trace_db(str(tmp_path / "first.sqlite"), ROWS)
    golden = str(tmp_path / "golden.json")
    freeze_golden(first, golden, region="mmio")
    rerun = _make_trace_db(str(tmp_path / "rerun.sqlite"), ROWS)
    assert check_against_golden(rerun, golden, region="mmio").equal


def test_check_fails_on_drift(tmp_path):
    base = _make_trace_db(str(tmp_path / "base.sqlite"), ROWS)
    golden = str(tmp_path / "golden.json")
    freeze_golden(base, golden, region="mmio")
    drifted = ROWS[:]
    drifted[1] = (1, 0x8004, 0x40001004, 4, 0x2, "w")   # wrote 0x2, not 0x1
    bad = _make_trace_db(str(tmp_path / "bad.sqlite"), drifted)
    diff = check_against_golden(bad, golden, region="mmio")
    assert not diff.equal
    idx, run_ev, golden_ev = diff.first_divergence
    assert idx == 1 and run_ev.value == 0x2 and golden_ev.value == 0x1


def test_check_can_carry_outcome_markers(tmp_path):
    # a golden frozen with a firmware outcome fails a run that faulted even
    # though the access sequence is byte-identical.
    base = _make_trace_db(str(tmp_path / "base.sqlite"), ROWS)
    golden = str(tmp_path / "golden.json")
    freeze_golden(base, golden, region="mmio",
                  outcome={"reached_main": True, "faulted": False})
    # the fresh run read from sqlite has no outcome recorded; so compare_outcome
    # would flag reached_main/faulted as diverging. Prove the golden kept them:
    loaded = CanonicalTrace.from_json(open(golden, encoding="utf-8").read())
    assert loaded.outcome == {"reached_main": True, "faulted": False}


# -- compare (differential oracle) -------------------------------------------

def test_compare_two_identical_runs(tmp_path):
    a = _make_trace_db(str(tmp_path / "a.sqlite"), ROWS)
    b = _make_trace_db(str(tmp_path / "b.sqlite"), ROWS)
    assert compare_runs(a, b, region="mmio").equal


def test_compare_ignores_pc_for_cross_backend(tmp_path):
    a = _make_trace_db(str(tmp_path / "a.sqlite"), ROWS)
    b = _make_trace_db(str(tmp_path / "b.sqlite"), ROWS_PC_SHIFTED)
    assert not compare_runs(a, b, region="mmio").equal            # pc differs
    fields = ("addr", "size", "value", "rw")
    assert compare_runs(a, b, region="mmio", fields=fields).equal  # accesses agree


# -- CLI ---------------------------------------------------------------------

def test_cli_freeze_then_check_roundtrip(tmp_path, capsys):
    db = _make_trace_db(str(tmp_path / "run.sqlite"), ROWS)
    golden = str(tmp_path / "golden.json")
    assert main(["--region", "mmio", "freeze", db, golden]) == 0
    assert main(["--region", "mmio", "check", db, golden]) == 0
    out = capsys.readouterr().out
    assert "froze 3 events" in out and "agree" in out


def test_cli_freeze_rejects_non_object_outcome(tmp_path):
    import pytest
    db = _make_trace_db(str(tmp_path / "run.sqlite"), ROWS)
    golden = str(tmp_path / "golden.json")
    with pytest.raises(SystemExit):   # argparse error() exits non-zero
        main(["--region", "mmio", "freeze", db, golden, "--outcome", "[1,2]"])


def test_cli_check_exits_nonzero_on_drift(tmp_path, capsys):
    base = _make_trace_db(str(tmp_path / "base.sqlite"), ROWS)
    golden = str(tmp_path / "golden.json")
    main(["--region", "mmio", "freeze", base, golden])
    drifted = ROWS[:]
    drifted[1] = (1, 0x8004, 0x40001004, 4, 0x2, "w")
    bad = _make_trace_db(str(tmp_path / "bad.sqlite"), drifted)
    assert main(["--region", "mmio", "check", bad, golden]) == 1
    assert "diverge at #1" in capsys.readouterr().out


def test_cli_compare_ignore_pc(tmp_path):
    a = _make_trace_db(str(tmp_path / "a.sqlite"), ROWS)
    b = _make_trace_db(str(tmp_path / "b.sqlite"), ROWS_PC_SHIFTED)
    assert main(["--region", "mmio", "compare", a, b]) == 1
    assert main(["--region", "mmio", "compare", a, b, "--ignore-pc"]) == 0


# -- outcome: backward compat + cross-backend projection ---------------------

def test_check_passes_against_outcomeless_golden(tmp_path):
    # a golden frozen before outcomes existed (db had no run_outcome table) must
    # not be a false regression against a fresh run that now records markers.
    base = _make_trace_db(str(tmp_path / "base.sqlite"), ROWS)
    golden = str(tmp_path / "golden.json")
    freeze_golden(base, golden, region="mmio")       # golden.outcome == {}
    fresh = _make_trace_db(str(tmp_path / "fresh.sqlite"), ROWS)
    RunOutcome().mark_completed(True).persist(fresh)  # fresh has markers
    assert check_against_golden(fresh, golden, region="mmio").equal


def test_compare_runs_tolerates_backend_specific_fault_markers(tmp_path):
    # two backends faulted at the SAME firmware point but report different
    # pc/errno: portable default agrees, strict comparison diverges.
    a = _make_trace_db(str(tmp_path / "a.sqlite"), ROWS)
    b = _make_trace_db(str(tmp_path / "b.sqlite"), ROWS)
    RunOutcome.from_backend_fault(
        type("E", (Exception,), {"errno": 6})(), pc=0x100).persist(a)
    RunOutcome.from_backend_fault(
        type("E", (Exception,), {"errno": 9})(), pc=0x200).persist(b)
    assert compare_runs(a, b, region="mmio").equal                 # portable default
    assert not compare_runs(a, b, region="mmio", outcome_fields=None).equal  # strict


def test_cli_compare_strict_outcome(tmp_path):
    a = _make_trace_db(str(tmp_path / "a.sqlite"), ROWS)
    b = _make_trace_db(str(tmp_path / "b.sqlite"), ROWS)
    RunOutcome.from_backend_fault(
        type("E", (Exception,), {"errno": 6})(), pc=0x100).persist(a)
    RunOutcome.from_backend_fault(
        type("E", (Exception,), {"errno": 9})(), pc=0x200).persist(b)
    assert main(["--region", "mmio", "compare", a, b]) == 0                  # portable
    assert main(["--region", "mmio", "compare", a, b, "--strict-outcome"]) == 1


def test_check_requires_markers_the_golden_recorded(tmp_path):
    # a golden that recorded markers must FAIL a fresh run that recorded none
    # (e.g. crashed before persisting) -- the firmware oracle is not silently
    # skipped just because the fresh side is empty.
    base = _make_trace_db(str(tmp_path / "base.sqlite"), ROWS)
    RunOutcome().mark_completed(True).persist(base)
    golden = str(tmp_path / "golden.json")
    freeze_golden(base, golden, region="mmio")
    fresh = _make_trace_db(str(tmp_path / "fresh.sqlite"), ROWS)   # no outcome
    assert not check_against_golden(fresh, golden, region="mmio").equal


def test_check_requires_golden_optional_markers_too(tmp_path):
    # a golden that recorded reached_main asserts it; a fresh run that stopped
    # recording it (regression OR config drift) must fail by default -- a
    # regression oracle favours catching a real regression over tolerating drift.
    from halucinator.util.run_outcome import PORTABLE_MARKERS
    base = _make_trace_db(str(tmp_path / "base.sqlite"), ROWS)
    RunOutcome().mark_completed(True).record_reached_main(True).persist(base)
    golden = str(tmp_path / "golden.json")
    freeze_golden(base, golden, region="mmio")
    fresh = _make_trace_db(str(tmp_path / "fresh.sqlite"), ROWS)
    RunOutcome().mark_completed(True).persist(fresh)   # reached_main no longer recorded
    assert not check_against_golden(fresh, golden, region="mmio").equal
    # ...but the portable projection deliberately tolerates it (cross-config reuse)
    assert check_against_golden(fresh, golden, region="mmio",
                                outcome_fields=PORTABLE_MARKERS).equal


def test_check_portable_outcome_tolerates_cross_backend_golden(tmp_path):
    # a golden frozen on backend X (fault_pc 0x100) checked against a backend-Y
    # run (fault_pc 0x200): strict default is a (correct, same-backend) failure;
    # the portable projection tolerates the backend-specific pc.
    from halucinator.util.run_outcome import PORTABLE_MARKERS
    base = _make_trace_db(str(tmp_path / "base.sqlite"), ROWS)
    RunOutcome.from_backend_fault(
        type("E", (Exception,), {"errno": 6})(), pc=0x100).persist(base)
    golden = str(tmp_path / "golden.json")
    freeze_golden(base, golden, region="mmio")
    fresh = _make_trace_db(str(tmp_path / "fresh.sqlite"), ROWS)
    RunOutcome.from_backend_fault(
        type("E", (Exception,), {"errno": 9})(), pc=0x200).persist(fresh)
    assert not check_against_golden(fresh, golden, region="mmio").equal        # strict default
    assert check_against_golden(fresh, golden, region="mmio",
                                outcome_fields=PORTABLE_MARKERS).equal          # portable


def test_compare_runs_ignores_unshared_markers_even_strict(tmp_path):
    # reached_main recorded on only one side is not comparable -> ignored even
    # under strict (outcome_fields=None), since only shared markers are compared.
    a = _make_trace_db(str(tmp_path / "a.sqlite"), ROWS)
    b = _make_trace_db(str(tmp_path / "b.sqlite"), ROWS)
    RunOutcome().mark_completed(True).record_reached_main(True).persist(a)
    RunOutcome().mark_completed(True).persist(b)   # no reached_main (unwatched)
    assert compare_runs(a, b, region="mmio").equal                          # portable
    assert compare_runs(a, b, region="mmio", outcome_fields=None).equal      # strict too


def test_compare_runs_strict_catches_shared_marker_disagreement(tmp_path):
    # when BOTH sides recorded reached_main and disagree, strict catches it;
    # the portable default (faulted/completed only) does not.
    a = _make_trace_db(str(tmp_path / "a.sqlite"), ROWS)
    c = _make_trace_db(str(tmp_path / "c.sqlite"), ROWS)
    RunOutcome().mark_completed(True).record_reached_main(True).persist(a)
    RunOutcome().mark_completed(True).record_reached_main(False).persist(c)
    assert compare_runs(a, c, region="mmio").equal                          # portable ignores it
    assert not compare_runs(a, c, region="mmio", outcome_fields=None).equal   # strict catches it


def test_cli_check_portable_outcome(tmp_path):
    base = _make_trace_db(str(tmp_path / "base.sqlite"), ROWS)
    RunOutcome.from_backend_fault(
        type("E", (Exception,), {"errno": 6})(), pc=0x100).persist(base)
    golden = str(tmp_path / "golden.json")
    freeze_golden(base, golden, region="mmio")
    fresh = _make_trace_db(str(tmp_path / "fresh.sqlite"), ROWS)
    RunOutcome.from_backend_fault(
        type("E", (Exception,), {"errno": 9})(), pc=0x200).persist(fresh)
    assert main(["--region", "mmio", "check", fresh, golden]) == 1               # strict default
    assert main(["--region", "mmio", "check", fresh, golden, "--portable-outcome"]) == 0
