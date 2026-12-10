# Copyright 2026 Christopher Wright
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Freeze and check golden MMIO traces -- the regression/differential oracle.

:mod:`halucinator.util.trace_canon` turns a run's ``mmio_trace`` database into a
stable :class:`~halucinator.util.trace_canon.CanonicalTrace`, and
:mod:`halucinator.util.trace_diff` compares two of them. This module is the thin
operational layer that wires those into the two device-free oracles as things a
CI job or a developer can actually run:

  * **freeze** a blessed run's trace to a checked-in JSON golden
    (:func:`freeze_golden`);
  * **check** a fresh run's database against that golden and fail on drift
    (:func:`check_against_golden`) -- the *run-vs-golden* regression oracle;
  * **compare** two runs' databases directly (:func:`compare_runs`) -- the
    *backend-vs-backend* differential oracle, with ``pc`` projected out by
    default since two engines legitimately account for the originating
    instruction pointer differently.

A run writes its database to ``tmp/<target>/mmio_trace.sqlite`` when started with
``HAL_MMIO_TRACE=1`` (see ``halucinator.main``); that database is this module's
input. The determinism precondition lives on the run side, not here: a golden is
only meaningful for a run made with the nondeterministic knobs pinned (the
``HAL_AUTO_COUNTER*`` free-running counters and similar). This layer reads what a
run produced; it does not make a run deterministic.

The ``outcome`` dimension (did the firmware reach main / fault / reset -- the
firmware-as-its-own-oracle signal) rides along in the golden JSON when the run
recorded it, and is left out of the comparison only when a caller asks, so a
golden frozen before outcome markers existed still checks on its access sequence.

CLI::

    python -m halucinator.util.trace_capture freeze RUN.sqlite GOLDEN.json
    python -m halucinator.util.trace_capture check  RUN.sqlite GOLDEN.json
    python -m halucinator.util.trace_capture compare A.sqlite B.sqlite --ignore-pc

``check`` and ``compare`` exit non-zero on divergence so they drop straight into a
CI gate; both print the first-divergence summary on failure.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, Optional, Sequence

from halucinator.util.trace_canon import EVENT_FIELDS, CanonicalTrace
from halucinator.util.trace_diff import TraceDiff, diff_traces


def freeze_golden(
    db_path: str,
    golden_path: str,
    region: Optional[str] = None,
    outcome: Optional[Dict[str, Any]] = None,
) -> CanonicalTrace:
    """Read ``db_path`` into a canonical trace and write it to ``golden_path``.

    The golden is written atomically (temp file + replace) so an interrupted
    freeze never leaves a half-written baseline that a later ``check`` would
    silently compare against. Returns the trace that was frozen.
    """
    trace = CanonicalTrace.from_sqlite(db_path, region=region, outcome=outcome)
    _write_json_atomic(golden_path, trace.to_json())
    return trace


def check_against_golden(
    db_path: str,
    golden_path: str,
    region: Optional[str] = None,
    fields: Sequence[str] = EVENT_FIELDS,
    compare_outcome: bool = True,
) -> TraceDiff:
    """Diff a fresh run's database against a blessed golden (regression oracle).

    ``db_path`` is a run just produced; ``golden_path`` is the checked-in
    baseline. A non-``equal`` result is a regression. The golden is the second
    operand so ``first_divergence`` reads as "the run has X where the golden has
    Y".
    """
    fresh = CanonicalTrace.from_sqlite(db_path, region=region)
    golden = CanonicalTrace.from_json(_read_text(golden_path))
    return diff_traces(fresh, golden, fields=fields, compare_outcome=compare_outcome)


def compare_runs(
    db_a: str,
    db_b: str,
    region: Optional[str] = None,
    fields: Sequence[str] = EVENT_FIELDS,
    compare_outcome: bool = True,
) -> TraceDiff:
    """Diff two runs' databases directly (differential oracle).

    Typically the same firmware+model under two independent backends. Callers
    comparing across backends usually project ``pc`` out (pass ``fields`` without
    it) because two engines account for the originating instruction pointer
    differently even when the MMIO access sequence is identical.
    """
    a = CanonicalTrace.from_sqlite(db_a, region=region)
    b = CanonicalTrace.from_sqlite(db_b, region=region)
    return diff_traces(a, b, fields=fields, compare_outcome=compare_outcome)


# -- internals ---------------------------------------------------------------

def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _write_json_atomic(path: str, text: str) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# -- CLI ---------------------------------------------------------------------

def _fields_from_args(ignore_pc: bool) -> Sequence[str]:
    if not ignore_pc:
        return EVENT_FIELDS
    return tuple(f for f in EVENT_FIELDS if f != "pc")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="trace_capture",
        description="Freeze and check golden MMIO traces for rehosting conformance.",
    )
    parser.add_argument(
        "--region",
        default=None,
        help="restrict to one mmio_trace region (default: all, in insertion order)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_freeze = sub.add_parser("freeze", help="write a run's trace to a golden JSON")
    p_freeze.add_argument("db")
    p_freeze.add_argument("golden")
    p_freeze.add_argument(
        "--outcome",
        default=None,
        help="JSON object of firmware-observable markers to record (e.g. "
        "'{\"reached_main\": true, \"faulted\": false}')",
    )

    for name, helptext in (
        ("check", "diff a fresh run against a golden (regression oracle)"),
        ("compare", "diff two runs directly (differential oracle)"),
    ):
        p = sub.add_parser(name, help=helptext)
        if name == "check":
            p.add_argument("db")
            p.add_argument("golden")
        else:
            p.add_argument("db_a")
            p.add_argument("db_b")
        p.add_argument(
            "--ignore-pc",
            action="store_true",
            help="project the instruction pointer out (usual for cross-backend)",
        )
        p.add_argument(
            "--ignore-outcome",
            action="store_true",
            help="compare access sequences only, not firmware outcome markers",
        )

    args = parser.parse_args(argv)

    if args.cmd == "freeze":
        outcome = json.loads(args.outcome) if args.outcome else None
        trace = freeze_golden(args.db, args.golden, region=args.region, outcome=outcome)
        print(f"froze {len(trace)} events -> {args.golden}")
        return 0

    fields = _fields_from_args(args.ignore_pc)
    compare_outcome = not args.ignore_outcome
    if args.cmd == "check":
        diff = check_against_golden(
            args.db, args.golden, region=args.region,
            fields=fields, compare_outcome=compare_outcome)
    else:
        diff = compare_runs(
            args.db_a, args.db_b, region=args.region,
            fields=fields, compare_outcome=compare_outcome)

    print(diff.summary())
    return 0 if diff.equal else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
