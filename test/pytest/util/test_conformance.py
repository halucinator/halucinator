# Copyright 2026 Christopher Wright
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Conformance mode: the seam that pins nondeterministic inputs for reproducible
runs (see :mod:`halucinator.util.conformance`)."""
from __future__ import annotations

import random

import pytest

from halucinator.util import conformance


@pytest.fixture
def conf(monkeypatch):
    """Yield the module with a clean state, and reset after so one test's env
    never leaks into the next."""
    conformance.reset()
    yield conformance
    conformance.reset()


def _enable(monkeypatch, **env):
    monkeypatch.setenv(conformance.ENABLE_ENV, "1")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    conformance.reset()


# -- off by default ----------------------------------------------------------

def test_disabled_by_default(conf, monkeypatch):
    monkeypatch.delenv(conformance.ENABLE_ENV, raising=False)
    conformance.reset()
    assert conf.enabled() is False
    assert conf.rng() is random          # process-wide module, unchanged
    assert conf.sync_irq() is False
    conf.check_external_io("open socket")  # no-op, must not raise


def test_disabled_clock_is_real_wallish(conf, monkeypatch):
    monkeypatch.delenv(conformance.ENABLE_ENV, raising=False)
    conformance.reset()
    # real clock is a large epoch value, nothing like the tiny virtual epoch
    assert conf.time() > 1_000_000_000


# -- enabled -----------------------------------------------------------------

def test_enabled_flag(conf, monkeypatch):
    _enable(monkeypatch)
    assert conf.enabled() is True
    assert conf.sync_irq() is True


def test_virtual_clock_advances_deterministically(conf, monkeypatch):
    _enable(monkeypatch, HAL_CONFORMANCE_TICK="0.5")
    seq = [conf.monotonic() for _ in range(4)]
    assert seq == [0.5, 1.0, 1.5, 2.0]          # epoch 0 + n*tick, per call


def test_virtual_clock_is_identical_across_runs(conf, monkeypatch):
    _enable(monkeypatch, HAL_CONFORMANCE_TICK="0.001")
    run_a = [conf.monotonic() for _ in range(10)]
    conformance.reset()                          # a fresh "run"
    monkeypatch.setenv(conformance.ENABLE_ENV, "1")
    monkeypatch.setenv("HAL_CONFORMANCE_TICK", "0.001")
    run_b = [conf.monotonic() for _ in range(10)]
    assert run_a == run_b


def test_progress_source_overrides_call_counter(conf, monkeypatch):
    _enable(monkeypatch, HAL_CONFORMANCE_TICK="1.0")
    instret = {"n": 0}
    conf.set_progress_source(lambda: instret["n"])
    assert conf.monotonic() == 0.0               # progress 0 -> epoch
    instret["n"] = 42
    assert conf.monotonic() == 42.0              # derived from progress, not calls
    instret["n"] = 42                            # same progress -> same time
    assert conf.monotonic() == 42.0


def test_seeded_rng_is_reproducible(conf, monkeypatch):
    _enable(monkeypatch, HAL_CONFORMANCE_SEED="1234")
    a = [conf.rng().randint(0, 2**32) for _ in range(5)]
    conformance.reset()
    monkeypatch.setenv(conformance.ENABLE_ENV, "1")
    monkeypatch.setenv("HAL_CONFORMANCE_SEED", "1234")
    b = [conf.rng().randint(0, 2**32) for _ in range(5)]
    assert a == b
    assert a != list(range(5))                   # sanity: actually random-ish


def test_different_seeds_differ(conf, monkeypatch):
    _enable(monkeypatch, HAL_CONFORMANCE_SEED="1")
    a = conf.rng().randint(0, 2**60)
    conformance.reset()
    monkeypatch.setenv(conformance.ENABLE_ENV, "1")
    monkeypatch.setenv("HAL_CONFORMANCE_SEED", "2")
    b = conf.rng().randint(0, 2**60)
    assert a != b


def test_external_io_forbidden_when_enabled(conf, monkeypatch):
    _enable(monkeypatch)
    with pytest.raises(conformance.ConformanceViolation) as ei:
        conf.check_external_io("connect to 10.0.0.1:80")
    assert "10.0.0.1:80" in str(ei.value)


# -- hashseed warning --------------------------------------------------------

class _CapLog:
    def __init__(self):
        self.msgs = []

    def warning(self, fmt, *args):
        self.msgs.append(fmt % args if args else fmt)


def test_warns_when_hashseed_unpinned(conf, monkeypatch):
    _enable(monkeypatch)
    monkeypatch.delenv("PYTHONHASHSEED", raising=False)
    log = _CapLog()
    assert conf.warn_if_unpinned(log) is True
    assert log.msgs and "PYTHONHASHSEED" in log.msgs[0]


def test_no_warn_when_hashseed_pinned(conf, monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setenv("PYTHONHASHSEED", "0")
    log = _CapLog()
    assert conf.warn_if_unpinned(log) is False
    assert log.msgs == []


def test_no_warn_when_disabled(conf, monkeypatch):
    monkeypatch.delenv(conformance.ENABLE_ENV, raising=False)
    monkeypatch.delenv("PYTHONHASHSEED", raising=False)
    conformance.reset()
    assert conf.warn_if_unpinned(_CapLog()) is False
