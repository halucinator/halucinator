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
    from halucinator.util.run_outcome import RunOutcome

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
    outcome = RunOutcome()
    try:
        b._uc.emu_start(0x0, 0xFFFFFFFF, count=_RUN_COUNT)
        outcome.mark_completed(True)   # reached the instruction budget, no fault
    except unicorn.UcError as exc:
        # a fault is fine: we only need the deterministic prefix of accesses up
        # to that point, and a fault reproduces at the same place every run. Its
        # pc and (stable) reason become firmware-observable outcome markers.
        outcome = RunOutcome.from_backend_fault(exc, pc=b.read_register("pc"))
    periph.shutdown()          # flush + close the mmio_trace connection
    outcome.persist(db_path)   # write the outcome side table into the same db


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
    # The ACCESS SEQUENCE is byte-for-byte reproducible -- asserted on its own
    # (outcome excluded) so this claim stands independent of the outcome dimension.
    assert t1.digest(include_outcome=False) == t2.digest(include_outcome=False)
    assert diff_traces(t1, t2, compare_outcome=False).equal
    # The firmware-observable OUTCOME was captured and its backend-invariant
    # (portable) markers are reproducible. Asserted on the portable markers
    # rather than the whole dict because the backend-specific fault_pc is the
    # environment-sensitive dimension -- which is exactly why a checked-in golden
    # leans on the access sequence and the portable outcome, not fault_pc.
    from halucinator.util.run_outcome import PORTABLE_MARKERS
    assert t1.outcome, "run outcome was not recorded"
    assert ({k: t1.outcome.get(k) for k in PORTABLE_MARKERS}
            == {k: t2.outcome.get(k) for k in PORTABLE_MARKERS})


@pytest.mark.skipif(not os.path.exists(_FW), reason="arm32 test_irq.bin missing")
def test_golden_freeze_then_check_on_real_run(tmp_path):
    db1 = str(tmp_path / "run1.sqlite")
    db2 = str(tmp_path / "run2.sqlite")
    golden = str(tmp_path / "golden.json")

    from halucinator.util.run_outcome import PORTABLE_MARKERS
    _run_and_record(db1)
    frozen = freeze_golden(db1, golden)     # bless run #1
    assert len(frozen) > 5

    _run_and_record(db2)                    # a fresh run
    # Compare on portable outcome markers so the check does not couple to the
    # environment-sensitive fault_pc (the access sequence carries the weight).
    diff = check_against_golden(db2, golden, outcome_fields=PORTABLE_MARKERS)
    assert diff.equal, diff.summary()       # regression oracle: no drift
