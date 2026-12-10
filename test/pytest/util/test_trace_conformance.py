# Copyright 2026 Christopher Wright
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Canonical MMIO traces and the diff that compares them.

These tests use a synthetic ``mmio_trace`` table built to the exact schema
``RecordingPeripheral.flush`` writes (see
``halucinator.peripheral_models.auto_model``), so they exercise the real read path
without needing avatar2, unicorn, or a booting firmware.
"""
from __future__ import annotations

import sqlite3

from halucinator.util.trace_canon import (EVENT_FIELDS, CanonicalTrace,
                                          MmioEvent)
from halucinator.util.trace_diff import diff_traces


# -- helpers -----------------------------------------------------------------

def _make_trace_db(path, rows, region="mmio"):
    """Write ``rows`` of (seq, pc, addr, size, value, rw) to a mmio_trace db
    identical in shape to what RecordingPeripheral.flush creates."""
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


# a tiny but representative access sequence: a status poll (read), then a
# config write, then a data write.
ROWS = [
    (0, 0x8000, 0x40001000, 4, 0,          "r"),
    (1, 0x8004, 0x40001004, 4, 0x1,        "w"),
    (2, 0x8008, 0x40001008, 1, ord("H"),   "w"),
]


# -- canonicalisation --------------------------------------------------------

def test_from_rows_orders_by_seq_regardless_of_input_order():
    shuffled = [ROWS[2], ROWS[0], ROWS[1]]
    t = CanonicalTrace.from_rows(shuffled)
    assert [e.addr for e in t.events] == [0x40001000, 0x40001004, 0x40001008]


def test_from_rows_masks_write_value_to_size():
    # a 1-byte write carrying a wider raw word must canonicalise to the low byte
    t = CanonicalTrace.from_rows([(0, 0x8000, 0x40000000, 1, 0xDEADBE41, "w")])
    assert t.events[0].value == 0x41


def test_from_sqlite_reads_the_real_schema(tmp_path):
    db = _make_trace_db(str(tmp_path / "trace.sqlite"), ROWS)
    t = CanonicalTrace.from_sqlite(db, region="mmio")
    assert len(t) == 3
    assert t.region == "mmio"
    assert t.events[0].rw == "r" and t.events[1].rw == "w"


def test_from_sqlite_is_read_only(tmp_path):
    # reading a baseline must never mutate it
    db = _make_trace_db(str(tmp_path / "trace.sqlite"), ROWS)
    before = sqlite3.connect(db).execute(
        "select count(*) from mmio_trace").fetchone()[0]
    CanonicalTrace.from_sqlite(db)
    after = sqlite3.connect(db).execute(
        "select count(*) from mmio_trace").fetchone()[0]
    assert before == after == 3


def test_json_round_trip_is_faithful(tmp_path):
    db = _make_trace_db(str(tmp_path / "trace.sqlite"), ROWS)
    t = CanonicalTrace.from_sqlite(db, region="mmio")
    t.outcome = {"reached_main": True, "faulted": False}
    again = CanonicalTrace.from_json(t.to_json())
    assert again.to_dict() == t.to_dict()
    assert again.outcome == {"reached_main": True, "faulted": False}


# -- digest ------------------------------------------------------------------

def test_digest_is_stable_across_equal_traces():
    a = CanonicalTrace.from_rows(ROWS)
    b = CanonicalTrace.from_rows(list(reversed(ROWS)))  # re-sorted on build
    assert a.digest() == b.digest()


def test_digest_changes_when_an_access_changes():
    a = CanonicalTrace.from_rows(ROWS)
    changed = ROWS[:]
    changed[1] = (1, 0x8004, 0x40001004, 4, 0x2, "w")  # value 0x1 -> 0x2
    b = CanonicalTrace.from_rows(changed)
    assert a.digest() != b.digest()


def test_digest_can_ignore_pc():
    a = CanonicalTrace.from_rows(ROWS)
    moved = [(s, pc + 0x100, addr, sz, v, rw)
             for (s, pc, addr, sz, v, rw) in ROWS]  # same accesses, shifted pc
    b = CanonicalTrace.from_rows(moved)
    assert a.digest() != b.digest()                       # pc included by default
    fields = tuple(f for f in EVENT_FIELDS if f != "pc")
    assert a.digest(fields=fields) == b.digest(fields=fields)


# -- diff --------------------------------------------------------------------

def test_diff_equal_traces():
    d = diff_traces(CanonicalTrace.from_rows(ROWS), CanonicalTrace.from_rows(ROWS))
    assert d.equal
    assert d.first_divergence is None
    assert "agree" in d.summary()


def test_diff_finds_first_value_divergence():
    changed = ROWS[:]
    changed[1] = (1, 0x8004, 0x40001004, 4, 0x2, "w")
    d = diff_traces(CanonicalTrace.from_rows(ROWS),
                    CanonicalTrace.from_rows(changed))
    assert not d.equal
    idx, ea, eb = d.first_divergence
    assert idx == 1
    assert ea.value == 0x1 and eb.value == 0x2


def test_diff_reports_length_mismatch():
    short = CanonicalTrace.from_rows(ROWS[:2])
    d = diff_traces(CanonicalTrace.from_rows(ROWS), short)
    assert not d.equal
    idx, ea, eb = d.first_divergence
    assert idx == 2
    assert ea is not None and eb is None   # A has a 3rd event, B ran out


def test_diff_can_ignore_pc_for_cross_backend():
    moved = [(s, pc + 0x100, addr, sz, v, rw)
             for (s, pc, addr, sz, v, rw) in ROWS]
    a = CanonicalTrace.from_rows(ROWS)
    b = CanonicalTrace.from_rows(moved)
    assert not diff_traces(a, b).equal                      # pc differs
    fields = tuple(f for f in EVENT_FIELDS if f != "pc")
    assert diff_traces(a, b, fields=fields).equal           # accesses identical


def test_diff_flags_outcome_divergence_on_identical_accesses():
    # the firmware-as-its-own-oracle signal: same MMIO sequence, but one run
    # faulted and the other reached main -> not equal.
    a = CanonicalTrace.from_rows(ROWS)
    a.outcome = {"reached_main": True, "faulted": False}
    b = CanonicalTrace.from_rows(ROWS)
    b.outcome = {"reached_main": False, "faulted": True}
    d = diff_traces(a, b)
    assert not d.equal
    assert d.first_divergence is None       # accesses matched
    assert "faulted" in d.outcome_diff and "reached_main" in d.outcome_diff
    assert "outcome differs" in d.summary()
