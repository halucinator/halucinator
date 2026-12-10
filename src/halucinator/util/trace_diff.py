# Copyright 2026 Christopher Wright
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Diff two canonical MMIO traces and report the first divergence.

This is the comparison half of the conformance harness. Given two
:class:`~halucinator.util.trace_canon.CanonicalTrace` values it answers one
question -- *do these two runs behave the same?* -- and, when they do not, points
at exactly where they first part ways. That single primitive serves both oracles:

  * **run-vs-golden**: ``a`` is a fresh run, ``b`` a blessed baseline. A non-empty
    diff is a regression.
  * **backend-vs-backend**: ``a`` and ``b`` are the same firmware+model under two
    independent emulators. A non-empty diff means one engine is wrong; the
    first-divergence ``pc`` is where to look.

Comparison is by *projection*: each event is reduced to the tuple of a chosen set
of fields (default :data:`~halucinator.util.trace_canon.EVENT_FIELDS`). Projecting
``pc`` out is useful for the differential oracle when two backends agree on the
MMIO sequence but account for the originating instruction pointer differently;
the regression oracle normally keeps every field.

The report is first-divergence rather than a full edit script on purpose: for a
correctness oracle the first point two runs disagree is the actionable fact, and
computing it is linear and cheap even on million-event traces.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Tuple

from halucinator.util.trace_canon import EVENT_FIELDS, CanonicalTrace, MmioEvent


@dataclass
class TraceDiff:
    """The result of comparing two canonical traces.

    ``equal`` is the headline. When it is false, exactly one of the detail fields
    explains why: ``first_divergence`` (an index where the event projections
    differ, or where one trace ran out), or ``outcome_diff`` (the firmware-observable
    outcomes disagree even though the access sequences matched).
    """

    equal: bool
    len_a: int
    len_b: int
    fields: Tuple[str, ...]
    # (index, event_a_or_None, event_b_or_None); None on a side that ran out.
    first_divergence: Optional[Tuple[int, Optional[MmioEvent], Optional[MmioEvent]]]
    outcome_diff: Dict[str, Tuple[Any, Any]]

    def summary(self) -> str:
        if self.equal:
            return f"traces agree ({self.len_a} events)"
        if self.first_divergence is not None:
            idx, ea, eb = self.first_divergence
            if ea is None:
                return (
                    f"diverge at #{idx}: A ended ({self.len_a} events), "
                    f"B has {_fmt(eb)}"
                )
            if eb is None:
                return (
                    f"diverge at #{idx}: B ended ({self.len_b} events), "
                    f"A has {_fmt(ea)}"
                )
            return (
                f"diverge at #{idx}: A has {_fmt(ea)}, B has {_fmt(eb)} "
                f"(comparing {', '.join(self.fields)})"
            )
        if self.outcome_diff:
            keys = ", ".join(sorted(self.outcome_diff))
            return f"access sequences agree but outcome differs: {keys}"
        return "unequal"


def _fmt(e: Optional[MmioEvent]) -> str:
    if e is None:
        return "<none>"
    return f"{e.rw}@0x{e.addr:x} sz{e.size} val=0x{e.value:x} pc=0x{e.pc:x}"


def diff_traces(
    a: CanonicalTrace,
    b: CanonicalTrace,
    fields: Sequence[str] = EVENT_FIELDS,
    compare_outcome: bool = True,
) -> TraceDiff:
    """Compare ``a`` against ``b`` under the given field projection.

    Walks both event sequences in lockstep and stops at the first index where the
    projected events differ, or where one side is shorter. If the access
    sequences match and ``compare_outcome`` is set, the firmware-observable
    outcome dicts are compared too (keys present in either, values differing).
    """
    fields = tuple(fields)
    ea, eb = a.events, b.events
    n = min(len(ea), len(eb))
    for i in range(n):
        if ea[i].project(fields) != eb[i].project(fields):
            return TraceDiff(
                equal=False,
                len_a=len(ea),
                len_b=len(eb),
                fields=fields,
                first_divergence=(i, ea[i], eb[i]),
                outcome_diff={},
            )
    if len(ea) != len(eb):
        idx = n
        return TraceDiff(
            equal=False,
            len_a=len(ea),
            len_b=len(eb),
            fields=fields,
            first_divergence=(
                idx,
                ea[idx] if idx < len(ea) else None,
                eb[idx] if idx < len(eb) else None,
            ),
            outcome_diff={},
        )

    outcome_diff: Dict[str, Tuple[Any, Any]] = {}
    if compare_outcome:
        for key in set(a.outcome) | set(b.outcome):
            va, vb = a.outcome.get(key), b.outcome.get(key)
            if va != vb:
                outcome_diff[key] = (va, vb)

    return TraceDiff(
        equal=not outcome_diff,
        len_a=len(ea),
        len_b=len(eb),
        fields=fields,
        first_divergence=None,
        outcome_diff=outcome_diff,
    )
