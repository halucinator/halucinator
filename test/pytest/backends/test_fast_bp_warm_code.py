"""HAL_FAST_BP: a breakpoint set on code that has already run is hit.

Fast-breakpoint mode installs one range-bounded code hook per breakpoint.
unicorn compiles a hook into a translated block only when it translates it,
so a breakpoint added after its block ran was never hit: the block ran from
the translation cache without the hook. Setting the breakpoint now drops the
translations of the blocks that contain it.
"""
from __future__ import annotations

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
# 0x00 loop: adds r0, #1 ; adds r1, #1 ; cmp r0, #100 ; bne loop
# 0x08 done: b done
_LOOP = bytes.fromhex("013001316428fbd1fee7")
_DONE = 0x08


@pytest.mark.parametrize("fast_bp", ["0", "1"])
def test_a_breakpoint_on_code_that_already_ran_is_hit(monkeypatch, fast_bp):
    monkeypatch.setenv("HAL_FAST_BP", fast_bp)
    from halucinator.backends.hal_backend import MemoryRegion
    from halucinator.backends.unicorn_backend import UnicornBackend
    b = UnicornBackend(arch="cortex-m3")
    b.add_memory_region(MemoryRegion("flash", _FLASH, 0x1000, "rwx"))
    b.add_memory_region(MemoryRegion("ram", _RAM, 0x1000, "rw"))
    b.init()
    b._uc.mem_write(_FLASH, _LOOP)
    b.write_register("sp", _RAM + 0x800)
    b.write_register("pc", _FLASH)
    b.set_breakpoint(_FLASH + _DONE)
    b.cont()                                      # the loop is translated
    assert b.read_register("pc") == _FLASH + _DONE
    b.write_register("r0", 0)
    b.write_register("pc", _FLASH)
    b.set_breakpoint(_FLASH + 2)                  # `adds r1, #1`, added late
    b.cont()
    assert b.read_register("pc") == _FLASH + 2
