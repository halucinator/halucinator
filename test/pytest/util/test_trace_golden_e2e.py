# Copyright 2026 Christopher Wright
# SPDX-License-Identifier: AGPL-3.0-or-later
"""End-to-end proof of the conformance oracle on a REAL emulated run.

Everything else in this suite feeds the canonicaliser/diff synthetic rows. This
test closes the loop on genuine execution: it boots the real
``multi_arch_irq/arm32`` firmware under a live :class:`UnicornBackend`, wires a
real :class:`RecordingPeripheral` into unicorn's MMIO hook over the GIC window so
the firmware's ``gic_init`` register traffic is recorded exactly as a production
run would record it, then:

  * runs twice and asserts the two canonical traces are byte-identical (the
    determinism precondition actually holds on a real run), and
  * freezes run #1 as a golden and asserts run #2 passes ``check`` against it
    (the regression oracle works end to end).

The peripheral returns 0 on reads (the recorder's catch-all policy), so this is
not a semantically faithful GIC -- it does not need to be. The point is that the
same firmware+backend drives the same MMIO access sequence every time, which is
exactly what a golden depends on. The run is bounded by instruction ``count`` so
it can never hang.
"""
from __future__ import annotations

import os

import pytest

try:
    import unicorn  # noqa: F401
    _HAVE_UNICORN = True
except ImportError:
    _HAVE_UNICORN = False

from halucinator.util.trace_canon import CanonicalTrace
from halucinator.util.trace_capture import check_against_golden, freeze_golden
from halucinator.util.trace_diff import diff_traces

pytestmark = pytest.mark.skipif(not _HAVE_UNICORN,
                                reason="unicorn-engine not installed")

_FW = os.path.join(
    os.path.dirname(__file__),
    "../../backends/irq/../../multi_arch_irq/arm32/firmware/test_irq.bin",
)
_FW = os.path.normpath(_FW)

_GIC_BASE = 0x08000000
_GIC_SIZE = 0x11000
_RAM_BASE = 0x40000000
_RUN_COUNT = 20000


def _run_and_record(db_path: str) -> None:
    """Boot the firmware once with the GIC window served by a recording
    peripheral, and persist the MMIO trace to ``db_path``."""
    from halucinator.backends.hal_backend import MemoryRegion
    from halucinator.backends.unicorn_backend import UnicornBackend
    from halucinator.peripheral_models.auto_model import RecordingPeripheral

    fw = open(_FW, "rb").read()
    b = UnicornBackend(arch="arm")
    b.add_memory_region(MemoryRegion("flash", 0x0, 0x10000, "rwx"))
    b.add_memory_region(MemoryRegion("ram", _RAM_BASE, 0x10000, "rw"))

    periph = RecordingPeripheral("gic", _GIC_BASE, _GIC_SIZE, db_path=db_path)
    gic = MemoryRegion("gic", _GIC_BASE, _GIC_SIZE, "rw")
    # Wire exactly as halucinator.main does: capture the real pc at each access.
    gic.read_hook = lambda off, sz, _p=periph, _b=b: _p.hw_read(off, sz, pc=_b.regs.pc)
    gic.write_hook = lambda off, sz, val, _p=periph, _b=b: _p.hw_write(
        off, sz, val, pc=_b.regs.pc)
    b.add_memory_region(gic)

    b.init()
    b._uc.mem_write(0x0, fw)
    b.set_vtor(0x0)
    try:
        b._uc.emu_start(0x0, 0xFFFFFFFF, count=_RUN_COUNT)
    except unicorn.UcError:
        # a fault is fine: we only need the deterministic prefix of accesses up
        # to that point, and a fault reproduces at the same place every run.
        pass
    periph.shutdown()   # flush + close the sqlite connection


@pytest.fixture(autouse=True)
def _cortex_a9(monkeypatch):
    # The firmware's _reset uses `cps` (ARMv6+); model a cortex-a9 and pin
    # conformance mode so this doubles as a check that recording works under it.
    monkeypatch.setenv("HAL_ARM_CPU_MODEL", "UC_CPU_ARM_CORTEX_A9")
    monkeypatch.setenv("HAL_CONFORMANCE", "1")


@pytest.mark.skipif(not os.path.exists(_FW), reason="arm32 test_irq.bin missing")
def test_recorded_trace_is_reproducible_across_runs(tmp_path):
    db1 = str(tmp_path / "run1.sqlite")
    db2 = str(tmp_path / "run2.sqlite")
    _run_and_record(db1)
    _run_and_record(db2)

    t1 = CanonicalTrace.from_sqlite(db1)
    t2 = CanonicalTrace.from_sqlite(db2)

    # the run must actually exercise the peripheral, or the test proves nothing
    assert len(t1) > 5, f"trace too short to be meaningful ({len(t1)} events)"
    # byte-for-byte reproducible -> a golden frozen from it is stable
    assert t1.digest() == t2.digest()
    assert diff_traces(t1, t2).equal


@pytest.mark.skipif(not os.path.exists(_FW), reason="arm32 test_irq.bin missing")
def test_golden_freeze_then_check_on_real_run(tmp_path):
    db1 = str(tmp_path / "run1.sqlite")
    db2 = str(tmp_path / "run2.sqlite")
    golden = str(tmp_path / "golden.json")

    _run_and_record(db1)
    frozen = freeze_golden(db1, golden)     # bless run #1
    assert len(frozen) > 5

    _run_and_record(db2)                    # a fresh run
    diff = check_against_golden(db2, golden)
    assert diff.equal, diff.summary()       # regression oracle: no drift
