"""HAL_TRACK_READS reports the value each untracked read returns.

On UC_HOOK_MEM_READ unicorn passes ``value = 0`` to the callback for every
read, so the diagnostic used to report every first read as 0x0 whatever the
memory contained. The hook runs before the load, so the backend now reads the
datum itself, in the target's byte order.
"""
from __future__ import annotations

import logging

import pytest

try:
    import unicorn  # noqa: F401
    _HAVE_UNICORN = True
except ImportError:
    _HAVE_UNICORN = False

pytestmark = pytest.mark.skipif(not _HAVE_UNICORN,
                                reason="unicorn-engine not installed")

_FLASH = 0x08000000
_RAM = 0x20000000
# ldr r0, [r1] ; ldrh r2, [r1, #4] ; ldrb r3, [r1, #8] ; b .
_CODE_ARM = bytes.fromhex("0868" "8a88" "0b7a" "fee7")
# PowerPC (big-endian): lwz r3, 0(r4) ; lhz r5, 4(r4) ; lbz r6, 8(r4) ; nop
_CODE_PPC = bytes.fromhex("80640000" "a0a40004" "88c40008" "60000000")


def _run(monkeypatch, arch, text, data, code, image, base_reg, entry):
    monkeypatch.setenv("HAL_TRACK_READS", "1")
    monkeypatch.setenv("HAL_BSS_START", "%x" % data)
    monkeypatch.setenv("HAL_BSS_END", "%x" % (data + 0x1000))
    from halucinator.backends.hal_backend import MemoryRegion
    from halucinator.backends.unicorn_backend import UnicornBackend
    b = UnicornBackend(arch=arch)
    b.add_memory_region(MemoryRegion("flash", text, 0x1000, "rwx"))
    b.add_memory_region(MemoryRegion("ram", data, 0x1000, "rw"))
    b.init()
    b._uc.mem_write(text, code)
    # loaded, never stored by the guest: what an image's .data looks like
    b._uc.mem_write(data, image)
    b.write_register(base_reg, data)
    b.write_register("sp", data + 0x800)
    b.write_register("pc", entry)
    for _ in range(3):
        b.step()
    return {addr: (size, value)
            for addr, (_pc, _lr, size, value) in b._read_uninit.items()}


def test_reported_value_is_the_datum_read(monkeypatch, caplog):
    with caplog.at_level(logging.ERROR):
        got = _run(monkeypatch, "cortex-m3", _FLASH, _RAM, _CODE_ARM,
                   bytes.fromhex("efbeadde" "3412" "0000" "a5"), "r1",
                   _FLASH | 1)
    assert got == {_RAM: (4, 0xDEADBEEF), _RAM + 4: (2, 0x1234),
                   _RAM + 8: (1, 0xA5)}
    assert "value=0xdeadbeef" in caplog.text


def test_big_endian_target_reports_the_value_the_guest_sees(monkeypatch):
    got = _run(monkeypatch, "powerpc", _FLASH, _RAM, _CODE_PPC,
               bytes.fromhex("deadbeef" "1234" "0000" "a5"), "r4", _FLASH)
    assert got == {_RAM: (4, 0xDEADBEEF), _RAM + 4: (2, 0x1234),
                   _RAM + 8: (1, 0xA5)}

