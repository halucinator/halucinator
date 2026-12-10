# Copyright 2026 Christopher Wright
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Firmware-observable run outcome -- "firmware as its own oracle".

The firmware was written and tested against the real device, so its own reaction
to a run is a built-in spec of expected peripheral behaviour: did it reach its
main loop, or did it fault / request a reset / spin? Two runs can make the
*same* MMIO access sequence yet differ here -- one reaches main, the other faults
-- and the access-sequence oracle (:mod:`halucinator.util.trace_canon`) cannot
see that difference. This one can.

A :class:`RunOutcome` collects these markers during a run and persists them into
the trace database's outcome side table
(:func:`halucinator.util.trace_canon.write_outcome`), from which
:meth:`CanonicalTrace.from_sqlite` reads them -- so a golden is self-describing
and :mod:`halucinator.util.trace_diff` compares them for free.

Markers must be **deterministic** facts about the firmware's reaction, not noisy
host detail: a fault program counter is stable across runs, a freeform exception
message is not. :meth:`RunOutcome.from_backend_fault` derives a stable reason
(an error number or exception type, never ``str(exc)``) so a golden does not
flake on host-specific text. :meth:`as_markers` always emits the same fixed set
of keys, so a marker that merely went unobserved never masquerades as a firmware
difference in the diff.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from halucinator.util.trace_canon import write_outcome

# Markers safe to compare in a cross-backend differential: those the run loop
# observes and that mean the same thing on any engine. ``fault_pc``/``fault_reason``
# are backend-specific (one engine's pc/errno need not match another's for the same
# firmware behaviour) and ``reached_main``/``reset_requested`` are optional
# instrumentation, so all four are excluded. The differential oracle projects to
# this set (see trace_capture.compare_runs), the way it projects ``pc`` out of
# events; --strict-outcome drops the projection and compares every *shared* marker.
PORTABLE_MARKERS = ("faulted", "completed")


@dataclass
class RunOutcome:
    """Firmware-observable markers collected over one run.

    ``completed`` means the run reached its instruction budget without faulting;
    a fault sets it ``False`` (a fault is definitively a non-completion), so
    ``completed`` is a definite fact for any run that faulted or finished.
    ``reached_main`` and ``reset_requested`` are optional instrumentation and
    stay ``None`` ("not observed") until recorded; :meth:`as_markers` omits them
    while unobserved rather than emitting a sentinel.
    """

    faulted: bool = False
    fault_pc: Optional[int] = None
    fault_reason: Optional[str] = None
    reached_main: Optional[bool] = None
    # the firmware asked the core to reset (Cortex-M AIRCR SYSRESETREQ/VECTRESET)
    # -- where a software reset and a watchdog-driven NVIC_SystemReset both land.
    # A vendor watchdog's own expiry is not observable without a model of it.
    reset_requested: Optional[bool] = None
    completed: Optional[bool] = None

    # -- collection ----------------------------------------------------------

    def record_fault(self, pc: Optional[int] = None,
                     reason: Optional[str] = None) -> "RunOutcome":
        self.faulted = True
        self.completed = False      # a fault is a non-completion
        if pc is not None:
            self.fault_pc = int(pc)
        if reason is not None:
            self.fault_reason = str(reason)
        return self

    def record_reached_main(self, reached: bool = True) -> "RunOutcome":
        self.reached_main = bool(reached)
        return self

    def record_reset_request(self, requested: bool = True) -> "RunOutcome":
        self.reset_requested = bool(requested)
        return self

    def mark_completed(self, completed: bool = True) -> "RunOutcome":
        self.completed = bool(completed)
        return self

    @classmethod
    def from_backend_fault(cls, exc: BaseException,
                           pc: Optional[int] = None) -> "RunOutcome":
        """A faulted outcome from a backend exception, with a STABLE reason.

        Uses the exception's integer ``errno`` (e.g. a unicorn ``UcError``) when
        present, else the exception type name -- never ``str(exc)``, whose text
        can carry run-specific addresses and would make the golden flake.
        """
        errno = getattr(exc, "errno", None)
        # bool is a subclass of int; a True/False errno is not a real error
        # number, so fall back to the type name rather than "errno=1".
        if isinstance(errno, int) and not isinstance(errno, bool):
            reason = f"errno={errno}"
        else:
            reason = type(exc).__name__
        return cls().record_fault(pc=pc, reason=reason)

    # -- emit ----------------------------------------------------------------

    def as_markers(self) -> Dict[str, Any]:
        """The observed markers, for the db and the diff.

        ``faulted`` is always present. Everything else is emitted only once
        observed: ``completed`` once the harness declares it,
        ``fault_pc``/``fault_reason`` only for a faulted run that captured them,
        and ``reached_main``/``reset_requested`` only when instrumented. An absent
        marker therefore means "not observed", and the diff treats it as unknown
        (compares only the intersection) rather than comparing a sentinel.
        """
        markers: Dict[str, Any] = {"faulted": bool(self.faulted)}
        if self.completed is not None:
            markers["completed"] = bool(self.completed)
        if self.faulted:
            if self.fault_pc is not None:
                markers["fault_pc"] = int(self.fault_pc)
            if self.fault_reason is not None:
                markers["fault_reason"] = self.fault_reason
        if self.reached_main is not None:
            markers["reached_main"] = bool(self.reached_main)
        if self.reset_requested is not None:
            markers["reset_requested"] = bool(self.reset_requested)
        return markers

    def persist(self, db_path: str) -> None:
        """Write these markers into the run's own trace database."""
        write_outcome(db_path, self.as_markers())
