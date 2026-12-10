# Copyright 2026 Christopher Wright
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Firmware-observable outcome: the side table, the collector, and its effect on
the diff (see :mod:`halucinator.util.run_outcome` and the outcome plumbing in
:mod:`halucinator.util.trace_canon`)."""
from __future__ import annotations

import sqlite3

from halucinator.util.run_outcome import RunOutcome
from halucinator.util.trace_canon import CanonicalTrace, write_outcome
from halucinator.util.trace_diff import diff_traces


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
    (0, 0x8000, 0x40001000, 4, 0,   "r"),
    (1, 0x8004, 0x40001004, 4, 0x1, "w"),
]


# -- side table round-trip ---------------------------------------------------

def test_write_outcome_round_trips_through_from_sqlite(tmp_path):
    db = _make_trace_db(str(tmp_path / "t.sqlite"), ROWS)
    write_outcome(db, {"reached_main": True, "faulted": False, "fault_pc": None})
    t = CanonicalTrace.from_sqlite(db, region="mmio")
    assert t.outcome == {"reached_main": True, "faulted": False, "fault_pc": None}
    assert len(t) == 2                      # accesses still read correctly


def test_missing_outcome_table_reads_as_empty(tmp_path):
    # a trace recorded before outcomes existed has no side table -> empty, no error
    db = _make_trace_db(str(tmp_path / "t.sqlite"), ROWS)
    t = CanonicalTrace.from_sqlite(db, region="mmio")
    assert t.outcome == {}


def test_explicit_outcome_overrides_stored(tmp_path):
    db = _make_trace_db(str(tmp_path / "t.sqlite"), ROWS)
    write_outcome(db, {"faulted": False, "reached_main": True})
    t = CanonicalTrace.from_sqlite(db, region="mmio", outcome={"faulted": True})
    assert t.outcome["faulted"] is True         # argument wins
    assert t.outcome["reached_main"] is True     # stored value kept


def test_write_outcome_is_upsert(tmp_path):
    db = _make_trace_db(str(tmp_path / "t.sqlite"), ROWS)
    write_outcome(db, {"faulted": False})
    write_outcome(db, {"faulted": True, "fault_pc": 0x1234})  # replace + add
    t = CanonicalTrace.from_sqlite(db, region="mmio")
    assert t.outcome == {"faulted": True, "fault_pc": 0x1234}


def test_from_sqlite_stays_read_only_with_outcome(tmp_path):
    db = _make_trace_db(str(tmp_path / "t.sqlite"), ROWS)
    write_outcome(db, {"faulted": False})
    before = sqlite3.connect(db).execute(
        "select count(*) from run_outcome").fetchone()[0]
    CanonicalTrace.from_sqlite(db, region="mmio")
    after = sqlite3.connect(db).execute(
        "select count(*) from run_outcome").fetchone()[0]
    assert before == after == 1


# -- collector ---------------------------------------------------------------

def test_record_fault_sets_markers():
    o = RunOutcome().record_fault(pc=0xDEAD, reason="errno=7")
    m = o.as_markers()
    assert m["faulted"] is True and m["fault_pc"] == 0xDEAD and m["fault_reason"] == "errno=7"


def test_from_backend_fault_uses_stable_errno_not_message():
    class FakeUcError(Exception):
        def __init__(self):
            super().__init__("Invalid memory read (UC_ERR_READ_UNMAPPED) @0x4001abcd")
            self.errno = 6
    o = RunOutcome.from_backend_fault(FakeUcError(), pc=0x1000)
    m = o.as_markers()
    assert m["faulted"] is True and m["fault_pc"] == 0x1000
    assert m["fault_reason"] == "errno=6"       # stable; no run-specific address text


def test_from_backend_fault_without_errno_uses_type_name():
    o = RunOutcome.from_backend_fault(ValueError("boom @0x1234"))
    assert o.as_markers()["fault_reason"] == "ValueError"


def test_from_backend_fault_bool_errno_is_not_treated_as_int():
    # isinstance(True, int) is True; a bool errno is not a real error number.
    class E(Exception):
        pass
    e = E()
    e.errno = True
    assert RunOutcome.from_backend_fault(e).as_markers()["fault_reason"] == "E"


def test_as_markers_emits_core_always_and_fault_detail_when_faulted():
    assert set(RunOutcome().as_markers()) == {"faulted"}                # bare: faulted only
    assert set(RunOutcome().mark_completed(True).as_markers()) == {"faulted", "completed"}
    faulted = RunOutcome().record_fault(pc=1, reason="errno=1").as_markers()
    assert set(faulted) == {"faulted", "completed", "fault_pc", "fault_reason"}
    assert faulted["completed"] is False     # a fault is definitively a non-completion


def test_faulted_without_pc_omits_fault_pc():
    # a faulted run that never captured a pc must not emit fault_pc=None (a
    # sentinel that would false-diff against a run that did capture one).
    m = RunOutcome().record_fault().as_markers()
    assert m["faulted"] is True and "fault_pc" not in m and "fault_reason" not in m


def test_optional_markers_absent_until_observed():
    # reached_main / reset_requested are omitted (not a sentinel) until recorded,
    # so a strict comparison never mistakes "not instrumented" for a value.
    m = RunOutcome().mark_completed(True).as_markers()
    assert "reached_main" not in m and "reset_requested" not in m
    assert RunOutcome().record_reached_main(False).as_markers()["reached_main"] is False
    assert RunOutcome().record_reset_request().as_markers()["reset_requested"] is True


# -- integration: outcome drives the oracle ----------------------------------

def test_outcome_fields_projection_drops_backend_specific(tmp_path):
    # same firmware faulted on two backends at different pcs/errnos; the portable
    # projection must treat that as agreement, strict comparison as divergence.
    a = CanonicalTrace.from_rows(ROWS)
    b = CanonicalTrace.from_rows(ROWS)
    a.outcome = RunOutcome.from_backend_fault(
        type("E", (Exception,), {"errno": 6})(), pc=0x100).as_markers()
    b.outcome = RunOutcome.from_backend_fault(
        type("E", (Exception,), {"errno": 9})(), pc=0x200).as_markers()
    from halucinator.util.run_outcome import PORTABLE_MARKERS
    assert not diff_traces(a, b).equal                               # fault_pc/reason differ
    assert diff_traces(a, b, outcome_fields=PORTABLE_MARKERS).equal   # both just "faulted"


def test_persist_to_missing_db_raises_rather_than_orphaning(tmp_path):
    # persisting into a path with no trace db must fail loudly, not silently
    # create an outcome-only database that masks a run that recorded nothing.
    import pytest
    with pytest.raises(FileNotFoundError):
        RunOutcome().mark_completed(True).persist(str(tmp_path / "no-such.sqlite"))


def test_persist_into_non_trace_db_raises(tmp_path):
    # a file that exists but has no mmio_trace table is not a trace db; writing
    # an outcome into it would create exactly the orphan the guard prevents.
    import pytest
    p = str(tmp_path / "stray.sqlite")
    sqlite3.connect(p).close()   # exists, but no mmio_trace table
    with pytest.raises(ValueError, match="not a trace database"):
        RunOutcome().mark_completed(True).persist(p)


def test_corrupt_outcome_value_raises(tmp_path):
    db = _make_trace_db(str(tmp_path / "t.sqlite"), ROWS)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE run_outcome (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO run_outcome(key, value) VALUES ('faulted', 'not-json')")
    conn.commit()
    conn.close()
    import pytest
    with pytest.raises(ValueError, match="not valid JSON"):
        CanonicalTrace.from_sqlite(db, region="mmio")


def test_persisted_outcome_divergence_fails_the_diff(tmp_path):
    # identical MMIO sequences, but one run reached main and one faulted ->
    # the oracle must flag it (firmware-as-its-own-oracle).
    good = _make_trace_db(str(tmp_path / "good.sqlite"), ROWS)
    bad = _make_trace_db(str(tmp_path / "bad.sqlite"), ROWS)
    RunOutcome().mark_completed(True).record_reached_main(True).persist(good)
    RunOutcome.from_backend_fault(
        type("E", (Exception,), {})(), pc=0x8004).persist(bad)

    tg = CanonicalTrace.from_sqlite(good, region="mmio")
    tb = CanonicalTrace.from_sqlite(bad, region="mmio")
    d = diff_traces(tg, tb)
    assert d.first_divergence is None       # access sequences match
    assert not d.equal                       # ...but outcomes diverge
    assert "faulted" in d.outcome_diff
