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
