# Copyright 2026 Christopher Wright
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Canonical, deterministic MMIO traces for conformance checking.

A rehosting run's behaviour is observable as the sequence of MMIO accesses the
firmware makes. ``halucinator.peripheral_models.auto_model.RecordingPeripheral``
already records every access as ``(seq, pc, addr, size, value, rw)`` -- to memory
and, when a db path is configured, to a SQLite ``mmio_trace`` table. That raw
record is the substrate for two correctness oracles that need no physical device:

  * **run-vs-golden** -- diff a fresh run against a previously blessed trace to
    catch behavioural drift (the regression oracle; the PR-#87 class of bug).
  * **backend-vs-backend** -- diff the same firmware+model under two independent
    emulators; where they disagree one of them is wrong (the differential
    oracle). Agreement between independent engines is evidence of correctness,
    not proof -- but it is real evidence, and it is available without the device.

Neither oracle works on the raw table directly: rows carry an auto-increment
``id``, a per-instance ``seq``, and fields that may legitimately differ between
runs. This module turns the raw record into a :class:`CanonicalTrace` -- a
stable, ordered, versioned, hashable value two runs can be compared on
field-by-field (see :mod:`halucinator.util.trace_diff`).

What a read "value" means. ``RecordingPeripheral`` logs ``0`` for every read (it
records the access, not the modelled return value), so a canonical trace captures
the firmware's *access pattern* -- which addresses it touched, in what order,
with what written values -- not the values handed back. That is exactly what the
differential oracle needs: given the same deterministic model, two correct
emulators must drive the firmware through the same access sequence. It follows
that a canonical trace is only meaningful for a run made in a deterministic
"conformance mode" (free-running counters and other nondeterministic knobs
pinned); recording that is a separate concern from comparing it.

Firmware-observable outcome. The access sequence is necessary but not sufficient.
The strongest device-free signal is the firmware's own reaction: did it reach its
main loop, or did it fault / assert / reset? The firmware was written and tested
against the real device, so its error paths are a built-in spec of expected
peripheral behaviour. That signal lives in :attr:`CanonicalTrace.outcome` and is
populated from run markers elsewhere; this module defines the slot and leaves it
empty when markers are unavailable, so a trace is comparable on its access
sequence today and gains the outcome dimension without a schema break.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# Bump when the on-disk shape changes incompatibly. A trace records the version
# it was written with so a stale golden baseline is detected, not misread.
SCHEMA_VERSION = 1

# The comparable fields of an MMIO event, in order. A module constant so the
# diff layer and the digest agree on what "the event" is. ``pc`` is included by
# default but callers may project it out (see ``trace_diff``) when comparing
# across backends whose instruction accounting differs.
EVENT_FIELDS: Tuple[str, ...] = ("pc", "addr", "size", "value", "rw")


@dataclass(frozen=True)
class MmioEvent:
    """One MMIO access: a read or write of ``size`` bytes at ``addr`` from ``pc``.

    ``value`` is the written value for a write and ``0`` for a read (the recorder
    does not log the modelled return). Values are masked to ``size`` so a write
    that carried a wider raw word compares equal to the bytes that actually land.
    """

    pc: int
    addr: int
    size: int
    value: int
    rw: str  # "r" or "w"

    def masked(self) -> "MmioEvent":
        mask = (1 << (8 * self.size)) - 1 if self.size > 0 else 0
        if self.value == (self.value & mask):
            return self
        return MmioEvent(self.pc, self.addr, self.size, self.value & mask, self.rw)

    def project(self, fields: Sequence[str]) -> Tuple[Any, ...]:
        """The tuple of the named fields -- the unit of comparison."""
        return tuple(getattr(self, f) for f in fields)


@dataclass
class CanonicalTrace:
    """An ordered, versioned, hashable MMIO access sequence plus run outcome.

    Build one from raw recorder rows (:meth:`from_rows`) or straight from a
    ``mmio_trace`` database (:meth:`from_sqlite`), serialise it as JSON for a
    checked-in golden baseline (:meth:`to_json`), and compare two with
    :mod:`halucinator.util.trace_diff`.
    """

    events: List[MmioEvent]
    region: Optional[str] = None
    outcome: Dict[str, Any] = field(default_factory=dict)
    version: int = SCHEMA_VERSION

    # -- construction --------------------------------------------------------

    @classmethod
    def from_rows(
        cls,
        rows: Iterable[Sequence[Any]],
        region: Optional[str] = None,
        outcome: Optional[Dict[str, Any]] = None,
    ) -> "CanonicalTrace":
        """Build from ``(seq, pc, addr, size, value, rw)`` rows.

        Rows are ordered by ``seq`` (the recorder's access counter) so the result
        is independent of iteration order; ``value`` is masked to ``size``.
        """
        ordered = sorted(rows, key=lambda r: r[0])
        events = [
            MmioEvent(int(pc), int(addr), int(size), int(value), str(rw)).masked()
            for (_seq, pc, addr, size, value, rw) in ordered
        ]
        return cls(events=events, region=region, outcome=dict(outcome or {}))

    @classmethod
    def from_sqlite(
        cls,
        db_path: str,
        region: Optional[str] = None,
        outcome: Optional[Dict[str, Any]] = None,
    ) -> "CanonicalTrace":
        """Read a ``mmio_trace`` table (read-only) into a canonical trace.

        With ``region`` given, only that catch-all region's rows are read; without
        it, every region is read in global insertion order. The table is opened
        read-only so reading a baseline can never mutate it.
        """
        uri = f"file:{db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            if region is None:
                # ``id`` is the AUTOINCREMENT insertion order -- the true global
                # temporal order across regions. ``seq`` is per-instance, so it
                # only coincides with ``id`` for a single-region (catch-all) run.
                cur = conn.execute(
                    "SELECT seq, pc, addr, size, value, rw FROM mmio_trace "
                    "ORDER BY id"
                )
            else:
                cur = conn.execute(
                    "SELECT seq, pc, addr, size, value, rw FROM mmio_trace "
                    "WHERE region = ? ORDER BY seq, id",
                    (region,),
                )
            rows = cur.fetchall()
        finally:
            conn.close()
        # ``from_rows`` re-sorts by seq; for the all-region case we want insertion
        # order preserved, so events are built directly here instead.
        if region is None:
            events = [
                MmioEvent(int(pc), int(addr), int(size), int(value), str(rw)).masked()
                for (_seq, pc, addr, size, value, rw) in rows
            ]
            return cls(events=events, region=None, outcome=dict(outcome or {}))
        return cls.from_rows(rows, region=region, outcome=outcome)

    # -- serialisation -------------------------------------------------------

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "region": self.region,
            "outcome": self.outcome,
            "events": [list(e.project(EVENT_FIELDS)) for e in self.events],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "CanonicalTrace":
        version = int(d.get("version", SCHEMA_VERSION))
        if version != SCHEMA_VERSION:
            raise ValueError(
                f"canonical trace schema v{version} != supported v{SCHEMA_VERSION}"
            )
        events = [
            MmioEvent(int(pc), int(addr), int(size), int(value), str(rw))
            for (pc, addr, size, value, rw) in d.get("events", [])
        ]
        return cls(
            events=events,
            region=d.get("region"),
            outcome=dict(d.get("outcome") or {}),
            version=version,
        )

    @classmethod
    def from_json(cls, s: str) -> "CanonicalTrace":
        return cls.from_dict(json.loads(s))

    # -- identity ------------------------------------------------------------

    def digest(
        self,
        fields: Sequence[str] = EVENT_FIELDS,
        include_outcome: bool = True,
    ) -> str:
        """A stable SHA-256 over the chosen event fields (and, by default, the
        outcome). Two traces with the same digest are equal under that projection;
        a cheap gate before a full :func:`trace_diff.diff_traces`."""
        payload: Dict[str, Any] = {
            "version": self.version,
            "fields": list(fields),
            "events": [list(e.project(fields)) for e in self.events],
        }
        if include_outcome:
            payload["outcome"] = self.outcome
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def __len__(self) -> int:
        return len(self.events)
