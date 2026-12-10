# Copyright 2026 Christopher Wright
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Conformance mode: pin the nondeterministic inputs so a run is reproducible.

A canonical MMIO trace (see :mod:`halucinator.util.trace_canon`) is only a usable
golden if the same firmware+backend produces the *same* trace every run. A
rehosting run has four sources of run-to-run nondeterminism that reach the
firmware and so perturb its control flow -- and therefore its MMIO accesses:

  1. **host wall-clock returned as guest time** -- e.g. a Contiki ``clock_time``
     handler returning ``time.time() - start``; the firmware schedules on it;
  2. **host entropy in guest state** -- e.g. an unseeded stack-canary cookie;
  3. **asynchronous interrupt delivery** -- an IRQ injected from a worker thread
     lands at a timing-dependent program counter;
  4. **live external I/O** -- a real socket's bytes and timing are not
     reproducible at all.

This module is the single seam those sources route through. It is **off by
default**: every accessor delegates to the real source (real clock, process-wide
``random``, async IRQ, I/O allowed) unless ``HAL_CONFORMANCE=1`` -- so importing
or calling it changes nothing in a normal run, and only a run explicitly asked to
be reproducible pays the cost or the constraint. Enable it per run::

    HAL_CONFORMANCE=1 PYTHONHASHSEED=0 halucinator -c conformance_target.yaml ...

Knobs (read once, at first use):

  * ``HAL_CONFORMANCE``        -- "1" turns conformance mode on.
  * ``HAL_CONFORMANCE_SEED``   -- RNG seed (default 0).
  * ``HAL_CONFORMANCE_TICK``   -- virtual-clock advance per call, in seconds
                                  (default 1e-3). See the clock note below.

The virtual clock. In conformance mode :func:`monotonic` / :func:`time` return a
deterministic value that advances a fixed step **per call** from a fixed epoch,
so a run that makes the same sequence of clock reads sees the same times every
time. This is reproducible but *call-count* based: if two runs differ in how many
times they read the clock (e.g. a different log level adds a timestamp call), the
clocks diverge. The robust long-term source is emulated progress (instruction
count); :func:`set_progress_source` lets a backend supply that, and when one is
set the clock derives from it instead of the call counter. The per-call counter
is the backend-independent default so firmware that only reads a coarse tick is
reproducible out of the box.

``PYTHONHASHSEED`` cannot be set from inside a running interpreter (it is read at
startup), so conformance mode cannot pin it itself; :func:`warn_if_unpinned`
flags a run that forgot to, since set iteration order could otherwise vary.
"""
from __future__ import annotations

import os
import random
import threading
from typing import Any, Callable, Optional

ENABLE_ENV = "HAL_CONFORMANCE"
SEED_ENV = "HAL_CONFORMANCE_SEED"
TICK_ENV = "HAL_CONFORMANCE_TICK"

DEFAULT_SEED = 0
DEFAULT_TICK_SECONDS = 1e-3
EPOCH = 0.0  # the virtual clock starts here, so times are small and stable


class ConformanceViolation(RuntimeError):
    """Raised when conformance mode forbids an action that would be
    nondeterministic -- e.g. opening a live socket. The message names what was
    attempted so a target config can be fixed to not need it."""


class _State:
    """All mutable conformance state behind one lock.

    A single instance (:data:`_STATE`) holds it; tests call :func:`reset` to get
    a clean one. The lock matters because the IRQ worker thread and the
    emulation thread may both touch the clock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loaded = False
        self._enabled = False
        self._seed = DEFAULT_SEED
        self._tick = DEFAULT_TICK_SECONDS
        self._clock_calls = 0
        self._progress: Optional[Callable[[], int]] = None
        self._rng: Optional[random.Random] = None

    def _load(self) -> None:
        if self._loaded:
            return
        self._enabled = os.environ.get(ENABLE_ENV) == "1"
        self._seed = _int_env(SEED_ENV, DEFAULT_SEED)
        self._tick = _float_env(TICK_ENV, DEFAULT_TICK_SECONDS)
        if self._enabled:
            self._rng = random.Random(self._seed)
            # Seed the process-wide RNG too, so any model that reached for
            # ``random.*`` directly (rather than through this seam) is at least
            # reproducible within a run.
            random.seed(self._seed)
        self._loaded = True

    # -- enable / config --
    def enabled(self) -> bool:
        with self._lock:
            self._load()
            return self._enabled

    def seed(self) -> int:
        with self._lock:
            self._load()
            return self._seed

    # -- clock --
    def clock(self) -> float:
        with self._lock:
            self._load()
            if not self._enabled:
                # the caller should not reach here (accessors short-circuit when
                # disabled), but keep it correct if it does.
                import time as _t
                return _t.monotonic()
            if self._progress is not None:
                return EPOCH + self._progress() * self._tick
            self._clock_calls += 1
            return EPOCH + self._clock_calls * self._tick

    def set_progress_source(self, fn: Optional[Callable[[], int]]) -> None:
        with self._lock:
            self._load()
            self._progress = fn

    # -- rng --
    def rng(self) -> random.Random:
        with self._lock:
            self._load()
            if self._rng is None:
                self._rng = random.Random(self._seed)
            return self._rng

    def reset(self) -> None:
        with self._lock:
            self._loaded = False
            self._enabled = False
            self._clock_calls = 0
            self._progress = None
            self._rng = None


_STATE = _State()


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw, 0)
    except (TypeError, ValueError):
        return default


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


# -- public API --------------------------------------------------------------

def enabled() -> bool:
    """True when this run is in conformance mode (``HAL_CONFORMANCE=1``)."""
    return _STATE.enabled()


def monotonic() -> float:
    """A monotonic clock: the virtual clock in conformance mode, else the real
    ``time.monotonic()``. Use this wherever a handler returns elapsed time to
    firmware or measures a modelled delay."""
    if not _STATE.enabled():
        import time as _t
        return _t.monotonic()
    return _STATE.clock()


def time() -> float:
    """Wall-clock-ish reads for handlers. The virtual clock in conformance mode
    (so it is reproducible and still monotonic), else the real ``time.time()``.
    Not a real epoch time under conformance -- callers that need a true date
    should not be in a conformance target."""
    if not _STATE.enabled():
        import time as _t
        return _t.time()
    return _STATE.clock()


def set_progress_source(fn: Optional[Callable[[], int]]) -> None:
    """Drive the virtual clock from emulated progress (e.g. an instruction
    counter) instead of the per-call counter. ``fn`` returns a monotonically
    non-decreasing integer; pass ``None`` to revert to the call counter. A
    backend wires this once at start for instruction-count-stable timing."""
    _STATE.set_progress_source(fn)


def rng() -> random.Random:
    """A random source for models. In conformance mode a ``random.Random`` seeded
    from ``HAL_CONFORMANCE_SEED`` (reproducible); otherwise the process-wide
    ``random`` module, so behaviour is unchanged off conformance."""
    if not _STATE.enabled():
        return random  # type: ignore[return-value]  # module exposes the same API
    return _STATE.rng()


def sync_irq() -> bool:
    """True when interrupts must be delivered synchronously on the calling
    thread rather than via the async worker, so injection lands at a
    deterministic program counter. Only meaningful for an in-process backend
    (unicorn); the async path exists to avoid a QMP/GDB deadlock that an
    in-process run does not have."""
    return _STATE.enabled()


def check_external_io(what: str) -> None:
    """Forbid a nondeterministic external I/O operation in conformance mode.

    A model about to open a live socket / talk to a real peer calls this first;
    in conformance mode it raises :class:`ConformanceViolation` so the run fails
    loudly (a conformance target must not depend on uncontrolled input) instead
    of silently recording an irreproducible trace. A no-op off conformance.
    """
    if _STATE.enabled():
        raise ConformanceViolation(
            f"conformance mode forbids external I/O: {what}. A conformance "
            f"target must not depend on live/uncontrolled input."
        )


def warn_if_unpinned(log: Any = None) -> bool:
    """In conformance mode, warn when ``PYTHONHASHSEED`` is not pinned.

    Returns True if a warning condition holds (unpinned). ``PYTHONHASHSEED`` is
    read at interpreter start, so this module cannot set it; a run wanting fully
    reproducible set-iteration order must export ``PYTHONHASHSEED=0`` itself.
    """
    if not _STATE.enabled():
        return False
    hs = os.environ.get("PYTHONHASHSEED")
    unpinned = hs is None or hs == "random"
    if unpinned and log is not None:
        log.warning(
            "HAL_CONFORMANCE=1 but PYTHONHASHSEED=%r; export PYTHONHASHSEED=0 for "
            "reproducible set/dict-hash iteration order.", hs)
    return unpinned


def reset() -> None:
    """Drop cached state so the next call re-reads the environment. For tests."""
    _STATE.reset()
