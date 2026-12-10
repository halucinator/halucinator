"""A Cortex-M exception return must restore xPSR without banking registers.

The return path used to restore the stacked xPSR with
``write_register("cpsr", frame[7])``. On unicorn's M-profile core a CPSR write
goes through QEMU's A-profile ``cpsr_write``, which reads the low five bits of
the value as a processor MODE. In a stacked xPSR those bits are the exception
number being returned to. For a return into a preempted handler whose exception
number has low bits 0x10, 0x11, 0x12, 0x17, 0x1b or 0x1f (exceptions 16, 17,
18, 23, 27, 31, 48, 49, ...), unicorn switched SP and LR, and r8-r12 for 0x11
("FIQ"), to that mode's banked copies, which are zero. This happened just after
the return had restored them.

Firmware that runs a ``svc`` inside an interrupt handler (exception 17, say)
and lets higher-priority interrupts nest there went on with SP = 0 and
LR = 0. It pushed onto address 0 and later returned to PC 0.

Restoring through APSR does not bank either, but it drops the IT/ICI state: an
exception taken inside an ``it`` block would resume with the rest of the block
executed unconditionally. The return now writes the stacked xPSR through
UC_ARM_REG_XPSR (its _NZCVQG form, so the DSP GE bits come back too), which
restores NZCVQ, GE, T and IT/ICI and banks nothing.
"""
from __future__ import annotations

import struct

import pytest

try:
    import unicorn  # noqa: F401
    from unicorn import arm_const as _A
    _HAVE_UNICORN = True
except ImportError:
    _HAVE_UNICORN = False

pytestmark = pytest.mark.skipif(not _HAVE_UNICORN,
                                reason="unicorn-engine not installed")

_FLASH = 0x08000000
_RAM = 0x20000000
_VTOR = _FLASH
_SP0 = _RAM + 0x1000
_RESULTS = _RAM + 0x100         # where the outer handler stores what it sees
_IT_RESULTS = _RAM + 0x140      # where the IT-block code stores r1-r3

_INNER_IRQ = 3                  # exception 19: preempts the outer handler

# Exception numbers whose low five bits are an A-profile mode that banks SP and
# LR (0x11 banks r8-r12 as well). 21 (0x15) is not a mode: a control.
_BANKING_EXCEPTIONS = (16, 17, 18, 23, 27, 31, 48, 49)
_CONTROL_EXCEPTION = 21

# Thumb-2, assembled with arm-none-eabi-as -mthumb -mcpu=cortex-m4.
#
# _OUTER (an interrupt handler; r4-r7 hold markers set up by the test):
#   0x00  push  {r4, lr}
#         mov   r8, r4 ; mov r9, r5 ; mov r10, r6 ; mov r11, r7 ; mov r12, r7
#         movs  r0, #0
#         cmp   r0, #1          N=1 Z=0 C=0 V=0
#   0x10  nop                   <-- the nested exception is taken here
#   0x12  mrs   r0, apsr
#         mov   r1, sp
#         mov   r2, lr
#         ldr   r3, =_RESULTS
#         stmia r3!, {r0, r1, r2}
#         mov r0, r8 ; mov r1, r9 ; mov r2, r10
#         stmia r3!, {r0, r1, r2}
#         mov r0, r11 ; mov r1, r12
#         stmia r3!, {r0, r1}
#         pop   {r4, pc}        returns through EXC_RETURN
_OUTER = bytes.fromhex(
    "10b5a046a946b246bb46bc460020012800bfeff3008069467246054b07c34046"
    "4946524607c35846614603c310bd000000010020")
_OUTER_SITE = 0x10
# _INNER (the preempting handler): clobbers r0-r3, r12 and the flags.
#         movs r1, #0 ; movs r2, #0 ; movs r3, #0 ; mov r12, r3
#         movs r0, #1           N=0 Z=0
#         bx   lr
_INNER = bytes.fromhex("0021002200239c4601207047")
# _ITBLOCK (a function or an interrupt handler):
#   0x00  push  {r4, lr}
#         movs r1, #0 ; movs r2, #0 ; movs r3, #0
#         cmp   r1, r1          Z=1
#         itte  eq
#         addeq r1, #1
#   0x0e  addeq r2, #1          <-- the exception is taken here, inside the block
#         addne r3, #1
#         ldr   r0, =_IT_RESULTS
#         stmia r0!, {r1, r2, r3}
#         pop   {r4, pc}
# On silicon it stores r1, r2, r3 = 1, 1, 0.
_ITBLOCK = bytes.fromhex(
    "10b5002100220023894206bf01310132013301480ec010bd40010020")
_IT_SITE = 0x0e

_OUTER_AT = _FLASH + 0x400
_INNER_AT = _FLASH + 0x500
_IT_AT = _FLASH + 0x600
_THREAD_AT = _FLASH + 0x700     # `b .`: where thread mode waits

_MARKERS = (0x88888888, 0x99999999, 0xAAAAAAAA, 0xBBBBBBBB)   # r4-r7


def _backend(outer_exc: int = 17, outer_code: bytes = _OUTER):
    from halucinator.backends.hal_backend import MemoryRegion
    from halucinator.backends.unicorn_backend import UnicornBackend
    b = UnicornBackend(arch="cortex-m3")
    b.add_memory_region(MemoryRegion("flash", _FLASH, 0x10000, "rwx"))
    b.add_memory_region(MemoryRegion("ram", _RAM, 0x10000, "rw"))
    b.init()
    b.set_vtor(_VTOR)
    uc = b._uc
    uc.mem_write(_OUTER_AT, outer_code)
    uc.mem_write(_INNER_AT, _INNER)
    uc.mem_write(_THREAD_AT, b"\xfe\xe7")                       # b .
    uc.mem_write(_VTOR + outer_exc * 4, struct.pack("<I", _OUTER_AT | 1))
    for exc in (11, 16 + _INNER_IRQ):                           # SVCall, IRQ3
        uc.mem_write(_VTOR + exc * 4, struct.pack("<I", _INNER_AT | 1))
    b.write_register("sp", _SP0)
    uc.reg_write(_A.UC_ARM_REG_IPSR, 0)
    for i, v in enumerate(_MARKERS):
        b.write_register("r%d" % (4 + i), v)
    b.write_register("pc", _THREAD_AT)
    return b


def _words(b, addr: int, n: int):
    return struct.unpack("<%dI" % n, bytes(b._uc.mem_read(addr, 4 * n)))


def _ipsr(b) -> int:
    return b._uc.reg_read(_A.UC_ARM_REG_IPSR) & 0x1FF


# --- the return itself ------------------------------------------------------
@pytest.mark.parametrize("inner", ["irq", "svc"])
@pytest.mark.parametrize("outer_exc",
                         _BANKING_EXCEPTIONS + (_CONTROL_EXCEPTION,))
def test_nested_return_keeps_sp_lr_and_r8_r12(outer_exc, inner):
    """Handler for exception N preempted by an interrupt or by its own `svc`:
    the return into it must leave its SP, LR and r8-r12 as they were."""
    b = _backend(outer_exc)
    uc = b._uc
    b._apply_pending_irq(outer_exc - 16)
    assert _ipsr(b) == outer_exc
    # Inside the outer handler: what it has in its registers.
    outer_sp = uc.reg_read(_A.UC_ARM_REG_SP)
    outer_lr = 0x08000A11
    b.write_register("lr", outer_lr)
    high = {"r%d" % i: 0x11110000 * (i - 7) + i for i in range(8, 13)}
    for name, v in high.items():
        b.write_register(name, v)

    if inner == "svc":
        b._apply_pending_irq(b._SVCALL_IRQ)
        assert _ipsr(b) == 11
    else:
        b._apply_pending_irq(_INNER_IRQ)
        assert _ipsr(b) == 16 + _INNER_IRQ
    exc_ret = b.read_register("lr")
    assert exc_ret & 0xF == 0x1, "a nested entry must return to handler mode"
    # The inner handler uses the scratch registers.
    for name in ("r0", "r1", "r2", "r3", "r12"):
        b.write_register(name, 0xDEAD0000)

    assert b._maybe_handle_exc_return(exc_ret) is True
    assert _ipsr(b) == outer_exc
    assert uc.reg_read(_A.UC_ARM_REG_SP) == outer_sp
    assert uc.reg_read(_A.UC_ARM_REG_MSP) == outer_sp
    assert b.read_register("lr") == outer_lr
    for name, v in high.items():
        assert b.read_register(name) == v, name


def test_return_restores_flags_ge_and_it_state(monkeypatch):
    """The xPSR fields the frame carries come back: NZCVQ, GE (DSP cores) and
    the IT/ICI bits. The exception number is the outer handler's. (T is not
    compared: the PC write that follows clears unicorn's Thumb flag and every
    resume on an M-profile core sets it again, as before.)"""
    monkeypatch.setenv("HAL_CORTEXM_CPU_MODEL", "UC_CPU_ARM_CORTEX_M4")
    b = _backend(17)
    b._apply_pending_irq(1)
    b._apply_pending_irq(_INNER_IRQ)
    # Stacked xPSR: N Z C V Q, GE = 0b1010, IT = 0x36 (IT[1:0] = 2,
    # IT[7:2] = 0xd), T, exception 17.
    stacked = 0xF8000000 | (0xA << 16) | (2 << 25) | (0xD << 10) | (1 << 24) | 17
    sp = b._uc.reg_read(_A.UC_ARM_REG_MSP)
    b._uc.mem_write(sp + 28, struct.pack("<I", stacked))
    b._uc.reg_write(_A.UC_ARM_REG_XPSR, (1 << 24) | (16 + _INNER_IRQ))

    b._maybe_handle_exc_return(b.read_register("lr"))
    t_bit = 1 << 24
    assert b._uc.reg_read(_A.UC_ARM_REG_XPSR) & ~t_bit == stacked & ~t_bit


# --- the same, executed -----------------------------------------------------
def _run_outer(outer_exc: int, inner: str):
    """Thread mode is interrupted by exception `outer_exc`; its handler is
    preempted at _OUTER_SITE by IRQ3 (inner == "irq") or runs `svc #0` there
    (inner == "svc"), then records what it sees and returns to thread mode."""
    code = bytearray(_OUTER)
    if inner == "svc":
        code[_OUTER_SITE:_OUTER_SITE + 2] = b"\x00\xdf"          # svc #0
    b = _backend(outer_exc, bytes(code))
    b.set_breakpoint(_THREAD_AT)
    b._apply_pending_irq(outer_exc - 16)
    if inner == "irq":
        b.set_breakpoint(_OUTER_AT + _OUTER_SITE)
        b.cont()
        assert b.read_register("pc") == _OUTER_AT + _OUTER_SITE
        b.inject_irq(_INNER_IRQ)
        b.continue_past_breakpoint()
    else:
        b.cont()
    return b


@pytest.mark.parametrize("inner", ["irq", "svc"])
@pytest.mark.parametrize("outer_exc", (17, 18, 49, _CONTROL_EXCEPTION))
def test_preempted_handler_continues_and_returns(outer_exc, inner):
    b = _run_outer(outer_exc, inner)
    assert b.read_register("pc") == _THREAD_AT, (
        "the outer handler did not return to thread mode (pc %#x, sp %#x)"
        % (b.read_register("pc"), b.read_register("sp")))
    assert _ipsr(b) == 0
    assert b.read_register("sp") == _SP0
    apsr, sp, lr, r8, r9, r10, r11, r12 = _words(b, _RESULTS, 8)
    assert apsr & 0xF8000000 == 0x80000000, "flags not restored: %#x" % apsr
    assert sp == _SP0 - 32 - 8          # the frame, then push {r4, lr}
    assert lr == 0xFFFFFFF9
    assert (r8, r9, r10, r11) == _MARKERS
    assert r12 == _MARKERS[3]


# ITSTATE after the first instruction of `itte eq` (0xbf06): IT[7:0] = 0x0c,
# i.e. IT[7:2] = 3 in xPSR[15:10] and IT[1:0] = 0 in xPSR[26:25].
_IT_AFTER_FIRST = 0x03 << 10
_IT_ITTE = _IT_SITE - 4                     # the `itte eq` instruction


def _run_it(outer_exc: int):
    """Run _ITBLOCK as an interrupt handler (outer_exc) or, with outer_exc 0,
    as a thread-mode function, and take IRQ3 inside its `it` block, after
    `addeq r1` and before `addeq r2`.

    unicorn executes an `it` block as one unit: neither a breakpoint nor an
    instruction count stops inside it. On silicon (and on the QEMU engines) an
    interrupt can arrive there, so the test stops on the `itte` and puts the
    core where it is after `itte; addeq r1`: r1 = 1, PC at `addeq r2`, ITSTATE
    advanced by one. The exception entry then stacks that ITSTATE as hardware
    does, and the return has to bring it back."""
    b = _backend(outer_exc or 17, _ITBLOCK)
    b.set_breakpoint(_THREAD_AT)
    b.set_breakpoint(_OUTER_AT + _IT_ITTE)
    if outer_exc:
        b._apply_pending_irq(outer_exc - 16)
    else:
        b.write_register("lr", _THREAD_AT | 1)
        b.write_register("pc", _OUTER_AT)
    b.cont()
    assert b.read_register("pc") == _OUTER_AT + _IT_ITTE
    xpsr = b._uc.reg_read(_A.UC_ARM_REG_XPSR)
    assert xpsr & (1 << 30), "cmp r1, r1 must leave Z set"
    b.write_register("r1", 1)
    b._uc.reg_write(_A.UC_ARM_REG_XPSR, xpsr | _IT_AFTER_FIRST)
    b.write_register("pc", _OUTER_AT + _IT_SITE)
    b.inject_irq(_INNER_IRQ)
    b.cont()
    assert b.read_register("pc") == _THREAD_AT
    stacked = _words(b, _SP0 - (40 if outer_exc else 8) - 32, 8)[7]
    assert stacked & _IT_AFTER_FIRST == _IT_AFTER_FIRST, (
        "the entry did not stack ITSTATE: %#x" % stacked)
    return _words(b, _IT_RESULTS, 3)


@pytest.mark.parametrize("outer_exc", (0, 17, _CONTROL_EXCEPTION))
def test_return_into_an_it_block_keeps_its_conditions(outer_exc):
    """`itte eq` interrupted before its second instruction: after the return
    `addeq r2` still executes and `addne r3` still does not, as on silicon.
    Restoring through APSR would clear ITSTATE and run both (1, 1, 1)."""
    assert _run_it(outer_exc) == (1, 1, 0)


def test_entry_stacks_itstate_and_clears_it_for_the_handler():
    """The other half of the IT rule: the exception entry stacks ITSTATE in
    the frame and the handler starts with it clear, so its own instructions
    are not run under the interrupted block's conditions."""
    b = _backend(17)
    xpsr = b._uc.reg_read(_A.UC_ARM_REG_XPSR)
    b._uc.reg_write(_A.UC_ARM_REG_XPSR, xpsr | (1 << 30) | _IT_AFTER_FIRST)
    b._apply_pending_irq(_INNER_IRQ)
    frame = _words(b, b._uc.reg_read(_A.UC_ARM_REG_MSP), 8)
    assert frame[7] & _IT_AFTER_FIRST == _IT_AFTER_FIRST
    now = b._uc.reg_read(_A.UC_ARM_REG_XPSR)
    assert now & ((3 << 25) | (0x3F << 10)) == 0
    assert now & (1 << 30), "the entry must not touch the flags"
    assert _ipsr(b) == 16 + _INNER_IRQ
