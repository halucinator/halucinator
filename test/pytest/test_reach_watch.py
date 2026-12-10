"""The reached_main watch: arming (HAL_REACHED_MAIN) and the dispatch loop's
one-shot observe-and-resume, on a fake backend and on real unicorn."""
import struct
from types import SimpleNamespace

import pytest

from halucinator import main as hal_main
from halucinator.util.run_outcome import RunOutcome


@pytest.fixture(autouse=True)
def _no_intercepts(monkeypatch):
    monkeypatch.setattr(hal_main.intercepts, "addr2bp_lut", {})
    monkeypatch.delenv("HAL_REACHED_MAIN", raising=False)


class _Config:
    def __init__(self, symbols):
        self._symbols = symbols

    def get_addr_for_symbol(self, name):
        return self._symbols.get(name)


class _FakeBackend:
    """cont() advances through a scripted list of halt PCs; an exhausted script
    (or a removed breakpoint's halt) means the run went on and stopped elsewhere."""

    def __init__(self, halts):
        self.halts = list(halts)
        self.pc = None
        self.bps = {}
        self.next_id = 1
        self.removed = []

    def set_breakpoint(self, addr, hardware=False, temporary=False):
        bid = self.next_id
        self.next_id += 1
        self.bps[bid] = addr
        return bid

    def remove_breakpoint(self, bp_id):
        self.removed.append(bp_id)
        del self.bps[bp_id]

    def cont(self):
        self.pc = self.halts.pop(0) if self.halts else 0xDEAD

    def read_register(self, name):
        return self.pc

    def execute_return(self, value):
        self.cont()


# -- arming ----------------------------------------------------------------

def test_unset_env_does_not_instrument():
    b = _FakeBackend([])
    assert hal_main._arm_reach_watch(b, _Config({"main": 0x100}), None) is None
    assert b.bps == {}


def test_env_1_watches_the_main_symbol(monkeypatch):
    monkeypatch.setenv("HAL_REACHED_MAIN", "1")
    b = _FakeBackend([])
    w = hal_main._arm_reach_watch(b, _Config({"main": 0x101}), None)
    assert w.addr == 0x100                     # Thumb bit masked
    assert b.bps == {w.bp_id: 0x101}


def test_env_accepts_symbol_or_address(monkeypatch):
    b = _FakeBackend([])
    monkeypatch.setenv("HAL_REACHED_MAIN", "app_start")
    assert hal_main._arm_reach_watch(b, _Config({"app_start": 0x200}), None).addr == 0x200
    monkeypatch.setenv("HAL_REACHED_MAIN", "0x300")
    assert hal_main._arm_reach_watch(b, _Config({}), None).addr == 0x300


def test_unresolvable_target_leaves_it_unobserved(monkeypatch):
    monkeypatch.setenv("HAL_REACHED_MAIN", "1")
    b = _FakeBackend([])
    assert hal_main._arm_reach_watch(b, _Config({}), None) is None
    assert b.bps == {}


def test_shared_with_intercept_does_not_arm_its_own_bp(monkeypatch):
    # breakpoints are keyed by address: arming (then removing) a second one
    # would delete the intercept's.
    monkeypatch.setenv("HAL_REACHED_MAIN", "0x100")
    monkeypatch.setattr(hal_main.intercepts, "addr2bp_lut", {0x100: 7})
    b = _FakeBackend([])
    w = hal_main._arm_reach_watch(b, _Config({}), None)
    assert w.bp_id is None and b.bps == {}


def test_x86_keeps_bit0_distinct(monkeypatch):
    # on x86 odd addresses are real: an intercept at 0x1000 is NOT main@0x1001,
    # so the watch arms its own bp, and a halt at 0x1000 does not count.
    monkeypatch.setenv("HAL_REACHED_MAIN", "0x1001")
    monkeypatch.setattr(hal_main.intercepts, "addr2bp_lut", {0x1000: 7})
    b = _FakeBackend([0x1000])
    b._bp_addr_mask = 0xFFFFFFFF
    w = hal_main._arm_reach_watch(b, _Config({}), None)
    assert w.bp_id is not None and w.addr == 0x1001
    monkeypatch.setattr(hal_main.intercepts, "addr2bp_lut", {})   # derail at 0x1000
    assert _run(b, w).reached_main is False


def test_restore_leaves_it_unobserved(monkeypatch):
    monkeypatch.setenv("HAL_REACHED_MAIN", "0x100")
    b = _FakeBackend([])
    assert hal_main._arm_reach_watch(b, _Config({}), None,
                                     restore="snap.halsnap") is None
    assert b.bps == {}


def test_shared_with_snapshot_does_not_arm_its_own_bp(monkeypatch):
    monkeypatch.setenv("HAL_REACHED_MAIN", "0x101")
    b = _FakeBackend([])
    w = hal_main._arm_reach_watch(b, _Config({}), snapshot_addr=0x100)
    assert w.bp_id is None and b.bps == {}


# -- the loop --------------------------------------------------------------

def _run(backend, watch, **kw):
    outcome = RunOutcome().record_reached_main(False)
    hal_main._in_process_dispatch_loop(
        backend, reach=watch,
        on_reach=lambda _b: outcome.record_reached_main(True), **kw)
    return outcome


def test_hit_records_removes_bp_and_resumes():
    b = _FakeBackend([0x100])                  # halts at main, then runs off
    w = hal_main._ReachWatch(0x100, b.set_breakpoint(0x100))
    out = _run(b, w)
    assert out.reached_main is True
    assert b.removed == [w.bp_id]
    assert b.halts == [] and b.pc == 0xDEAD     # it resumed past main


def test_never_hit_stays_false():
    b = _FakeBackend([0x400])
    w = hal_main._ReachWatch(0x100, b.set_breakpoint(0x100))
    assert _run(b, w).reached_main is False
    assert b.removed == []


def test_shared_intercept_still_runs_and_watch_is_one_shot(monkeypatch):
    # main is also an intercept and is halted at twice: the watch fires once,
    # never removes the intercept's bp, and the handler runs on both halts.
    from collections import defaultdict
    handled = []
    handler = SimpleNamespace(
        cls=None, handler=lambda _c, _b, pc: (handled.append(pc), (True, 0))[1])
    monkeypatch.setattr(hal_main.intercepts, "addr2bp_lut", {0x100: 7})
    monkeypatch.setattr(hal_main.intercepts, "bp2handler_lut", {7: handler})
    monkeypatch.setattr(hal_main, "hal_stats", SimpleNamespace(
        stats=defaultdict(lambda: {"count": 0, "function": "main"}),
        write_on_update=lambda *a: None))
    calls = []
    b = _FakeBackend([0x100, 0x100])
    w = hal_main._ReachWatch(0x100, None)
    hal_main._in_process_dispatch_loop(b, reach=w, on_reach=calls.append)
    assert calls == [b]                         # one-shot
    assert handled == [0x100, 0x100]            # intercept ran both times
    assert b.removed == []


def test_snapshot_at_main_still_counts_as_reached():
    snaps = []
    b = _FakeBackend([0x100])
    w = hal_main._ReachWatch(0x100, None)
    out = _run(b, w, snapshot_at=0x100, on_snapshot=snaps.append)
    assert out.reached_main is True and snaps == [b]


# -- real unicorn ----------------------------------------------------------

def test_unicorn_resumes_past_removed_watch_then_faults():
    """On the real backend: halt at the watched pc, remove, resume, and keep
    executing to the firmware's own fault -- the fault keeps reached_main."""
    unicorn = pytest.importorskip("unicorn")
    from halucinator.backends.hal_backend import MemoryRegion
    from halucinator.backends.unicorn_backend import UnicornBackend

    code = struct.pack("<3I",
                       0xE3A00001,    # 0x0: mov r0, #1
                       0xE3A01002,    # 0x4: mov r1, #2   <- watched
                       0xE3A0F6F0)    # 0x8: mov pc, #0x0F000000 (unmapped)

    def run(watch_addr):
        b = UnicornBackend(arch="arm")
        b.add_memory_region(MemoryRegion("flash", 0x0, 0x1000, "rwx"))
        b.init()
        b._uc.mem_write(0x0, code)
        b.regs.pc = 0x0
        w = None
        if watch_addr is not None:
            w = hal_main._ReachWatch(watch_addr, b.set_breakpoint(watch_addr),
                                     b._bp_addr_mask)
        outcome = RunOutcome().record_reached_main(False)
        with pytest.raises(unicorn.UcError):
            hal_main._in_process_dispatch_loop(
                b, reach=w,
                on_reach=lambda _b: outcome.record_reached_main(True))
        return outcome, [b.read_register(r) for r in ("r0", "r1", "pc")]

    watched, state = run(0x4)
    _, baseline = run(None)
    assert watched.reached_main is True
    assert state == baseline                    # observing changed nothing
    assert state[1] == 2                        # the watched insn really ran
