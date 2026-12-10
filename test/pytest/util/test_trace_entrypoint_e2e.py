"""End-to-end through the real unicorn entry point: a YAML config run by
``_emulate_with_unicorn_backend`` under HAL_MMIO_TRACE=1 writes an MMIO trace
*and* its firmware-observable outcome (fault + reached_main), which then
freezes to a golden and checks clean against a second, identical run.

The firmware is hand-assembled so it terminates on its own -- the in-process
dispatch loop has no instruction budget:

    0x00  mov r2, #0x08000000     ; MMIO base
    0x04  mov r3, #0x5a
    0x08  str r3, [r2]            ; MMIO write
    0x0c  ldr r4, [r2, #4]        ; MMIO read
  main:
    0x10  str r4, [r2, #8]        ; MMIO write
    0x14  mov pc, #0x0F000000     ; fetch from unmapped memory -> fault
"""
import signal
import socket
import struct

import pytest

pytest.importorskip("unicorn")

from halucinator import main as hal_main
from halucinator.hal_config import HalucinatorConfig
from halucinator.util.trace_canon import CanonicalTrace
from halucinator.util.trace_capture import check_against_golden, freeze_golden

_MMIO = 0x08000000
_MAIN = 0x10
_FAULT_PC = 0x0F000000
_CODE = struct.pack("<6I", 0xE3A02302, 0xE3A0305A, 0xE5823000,
                    0xE5924004, 0xE5824008, 0xE3A0F6F0)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _config(tmp_path):
    fw = tmp_path / "fw.bin"
    fw.write_bytes(_CODE)
    yml = tmp_path / "cfg.yaml"
    yml.write_text(f"""
machine:
  arch: arm
  cpu_model: arm
  entry_addr: 0x0
  init_sp: 0x20001000
memories:
  flash: {{base_addr: 0x0, size: 0x1000, permissions: rwx, file: {fw}}}
  ram: {{base_addr: 0x20000000, size: 0x1000, permissions: rw-}}
peripherals:
  mmio: {{base_addr: {_MMIO:#x}, size: 0x1000, emulate: RecordingPeripheral}}
symbols:
  {_MAIN:#x}: main
""")
    cfg = HalucinatorConfig()
    cfg.add_yaml(str(yml))
    assert cfg.prepare_and_validate()
    return cfg


def _run(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(hal_main.intercepts, "addr2bp_lut", {})
    with pytest.raises(Exception) as exc:
        hal_main._emulate_with_unicorn_backend(
            _config(tmp_path), target_name=name,
            rx_port=_free_port(), tx_port=_free_port())
    assert type(exc.value).__name__ == "UcError"   # the firmware's own fault
    return str(tmp_path / "tmp" / name / "mmio_trace.sqlite")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("HAL_MMIO_TRACE", "1")
    monkeypatch.setenv("HAL_REACHED_MAIN", "1")
    monkeypatch.setenv("HAL_CONFORMANCE", "1")
    # the entry point installs its own SIGINT handler; don't leak it
    prev = signal.getsignal(signal.SIGINT)
    yield
    signal.signal(signal.SIGINT, prev)


def test_entrypoint_persists_trace_and_outcome(tmp_path, monkeypatch):
    db = _run(tmp_path, monkeypatch, "run1")
    t = CanonicalTrace.from_sqlite(db)
    rw = [e["rw"] if isinstance(e, dict) else e.rw for e in t.events]
    assert len(rw) == 3, t.events                   # write, read, write
    assert t.outcome["faulted"] is True
    assert t.outcome["completed"] is False
    assert t.outcome["reached_main"] is True        # survived the fault
    assert t.outcome["fault_pc"] == _FAULT_PC


def test_entrypoint_outcome_without_watch_omits_reached_main(tmp_path, monkeypatch):
    monkeypatch.delenv("HAL_REACHED_MAIN")
    t = CanonicalTrace.from_sqlite(_run(tmp_path, monkeypatch, "nowatch"))
    assert "reached_main" not in t.outcome and t.outcome["faulted"] is True


def test_entrypoint_golden_freezes_and_checks_clean(tmp_path, monkeypatch):
    golden = str(tmp_path / "golden.json")
    freeze_golden(_run(tmp_path, monkeypatch, "a"), golden)
    diff = check_against_golden(_run(tmp_path, monkeypatch, "b"), golden)
    assert diff.equal, diff.summary()               # full strict check


def test_entrypoint_check_catches_main_not_reached(tmp_path, monkeypatch):
    golden = str(tmp_path / "golden.json")
    freeze_golden(_run(tmp_path, monkeypatch, "a"), golden)
    # same firmware, but watch an address it never executes: identical access
    # sequence, different firmware-observable outcome -> the oracle must fail.
    monkeypatch.setenv("HAL_REACHED_MAIN", "0x800")
    diff = check_against_golden(_run(tmp_path, monkeypatch, "b"), golden)
    assert not diff.equal
    assert "reached_main" in diff.outcome_diff
