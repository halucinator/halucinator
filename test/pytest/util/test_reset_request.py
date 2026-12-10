"""The reset_requested outcome marker: the unicorn backend's AIRCR hook, and
HAL_STOP_ON_RESET turning a firmware reset request into a terminal, goldenable
run through the real entry point.

Thumb image (cortex-m3), entered at 0x41:

    0x40  ldr  r0, =0xE000ED0C    ; SCB->AIRCR
    0x42  ldr  r1, =AIRCR_VALUE   ; patched per test
    0x44  ldr  r2, =0x40000000    ; MMIO
    0x46  str  r1, [r2]           ; MMIO write (so the run has a trace)
    0x48  str  r1, [r0]           ; AIRCR write
    0x4a  b    .                  ; what NVIC_SystemReset does next: spin
"""
import signal
import socket
import struct

import pytest

unicorn = pytest.importorskip("unicorn")

from halucinator import main as hal_main
from halucinator.hal_config import HalucinatorConfig
from halucinator.util.trace_canon import CanonicalTrace
from halucinator.util.trace_capture import check_against_golden, freeze_golden

_RESET = 0x05FA0004          # VECTKEY | SYSRESETREQ
_PRIGROUP = 0x05FA0300       # VECTKEY | PRIGROUP=3: keyed, but not a reset
_UNKEYED = 0x00000004        # SYSRESETREQ without the key: ignored by hardware
_SPIN = 0x4A


def _image(aircr_value):
    code = struct.pack("<8H", 0x4803, 0x4904, 0x4A04, 0x6011, 0x6001, 0xE7FE,
                       0xBF00, 0xBF00)
    pool = struct.pack("<3I", 0xE000ED0C, aircr_value, 0x40000000)
    vectors = struct.pack("<2I", 0x20001000, 0x41).ljust(0x40, b"\0")
    return vectors + code + pool


def _backend(monkeypatch, aircr_value, arch="cortex-m3", stop=False):
    from halucinator.backends.hal_backend import MemoryRegion
    from halucinator.backends.unicorn_backend import UnicornBackend
    if stop:
        monkeypatch.setenv("HAL_STOP_ON_RESET", "1")
    else:
        monkeypatch.delenv("HAL_STOP_ON_RESET", raising=False)
    b = UnicornBackend(arch=arch)
    b.add_memory_region(MemoryRegion("flash", 0x0, 0x1000, "rwx"))
    b.add_memory_region(MemoryRegion("mmio", 0x40000000, 0x1000, "rw"))
    b.init()
    b._uc.mem_write(0x0, _image(aircr_value))
    return b


@pytest.mark.parametrize("value, expected", [
    (_RESET, True), (0x05FA0001, True),            # SYSRESETREQ, VECTRESET
    (_PRIGROUP, False), (_UNKEYED, False)])
def test_aircr_hook_records_only_keyed_reset_writes(monkeypatch, value, expected):
    b = _backend(monkeypatch, value)
    assert b.reset_requested is False               # observed, not yet requested
    b._uc.emu_start(0x41, 0xFFFFFFFF, count=8)      # through the store, into the spin
    assert b.reset_requested is expected


def test_not_observed_off_cortex_m(monkeypatch):
    b = _backend(monkeypatch, _RESET, arch="arm")
    assert b.reset_requested is None                # no hook: marker stays absent


def test_stop_on_reset_ends_cont_at_the_request(monkeypatch):
    b = _backend(monkeypatch, _RESET, stop=True)
    b.regs.pc = 0x41
    b.cont()                                        # returns instead of spinning
    assert b.reset_requested is True
    assert b.read_register("pc") & ~1 <= _SPIN      # stopped at/just past the store


def test_stop_on_reset_does_not_deliver_an_irq_queued_meanwhile(monkeypatch):
    # an IRQ queued mid-run (as a timer thread would) must not be delivered
    # after the reset stop -- its ISR's MMIO would land in the trace after the
    # reset, timing-dependently.
    b = _backend(monkeypatch, _RESET, stop=True)
    b.set_vtor(0x0)
    b.regs.pc = 0x41
    b._uc.hook_add(unicorn.UC_HOOK_MEM_WRITE,
                   lambda *a: b._pending_irqs.append(0),
                   begin=0x40000000, end=0x40000003)   # on the MMIO store
    b.cont()
    assert b.reset_requested is True
    assert b._pending_irqs == [0]                   # still queued, not taken
    assert b.read_register("pc") & ~1 <= _SPIN


# -- through the real entry point -------------------------------------------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run(tmp_path, monkeypatch, name):
    fw = tmp_path / "fw.bin"
    fw.write_bytes(_image(_RESET))
    yml = tmp_path / "cfg.yaml"
    yml.write_text(f"""
machine:
  arch: cortex-m3
  entry_addr: 0x41
  init_sp: 0x20001000
  vector_base: 0x0
memories:
  flash: {{base_addr: 0x0, size: 0x1000, permissions: rwx, file: {fw}}}
  ram: {{base_addr: 0x20000000, size: 0x1000, permissions: rw-}}
peripherals:
  mmio: {{base_addr: 0x40000000, size: 0x1000, emulate: RecordingPeripheral}}
""")
    cfg = HalucinatorConfig()
    cfg.add_yaml(str(yml))
    assert cfg.prepare_and_validate()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(hal_main.intercepts, "addr2bp_lut", {})
    hal_main._emulate_with_unicorn_backend(          # returns: no fault, no hang
        cfg, target_name=name, rx_port=_free_port(), tx_port=_free_port())
    return str(tmp_path / "tmp" / name / "mmio_trace.sqlite")


@pytest.fixture
def _entry_env(monkeypatch):
    monkeypatch.setenv("HAL_MMIO_TRACE", "1")
    monkeypatch.setenv("HAL_CONFORMANCE", "1")
    monkeypatch.setenv("HAL_STOP_ON_RESET", "1")
    prev = signal.getsignal(signal.SIGINT)
    yield
    signal.signal(signal.SIGINT, prev)


def test_entrypoint_reset_request_is_a_terminal_outcome(tmp_path, monkeypatch,
                                                        _entry_env):
    t = CanonicalTrace.from_sqlite(_run(tmp_path, monkeypatch, "r1"))
    assert len(t.events) == 1                       # the MMIO write
    assert t.outcome["reset_requested"] is True
    assert t.outcome["faulted"] is False


def test_entrypoint_reset_golden_checks_clean(tmp_path, monkeypatch, _entry_env):
    golden = str(tmp_path / "golden.json")
    freeze_golden(_run(tmp_path, monkeypatch, "a"), golden)
    diff = check_against_golden(_run(tmp_path, monkeypatch, "b"), golden)
    assert diff.equal, diff.summary()
