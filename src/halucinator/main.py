# Copyright 2019 National Technology & Engineering Solutions of Sandia, LLC (NTESS).
# Under the terms of Contract DE-NA0003525 with NTESS, the U.S. Government retains
# certain rights in this software.
"""
This is the halucinator entry point
"""
from __future__ import annotations

from argparse import ArgumentParser
import inspect
import logging
from multiprocessing import Lock
import threading
import os
import sys
import argparse
import signal
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

# avatar2 is imported best-effort. The pluggable-backend refactor means
# the unicorn/ghidra/renode paths don't touch avatar2 at all, and avatar2
# drags in a native keystone-engine that isn't importable on every host
# (e.g. Apple Silicon). Catching the import error lets those backends run
# where avatar2 can't load; the avatar2/qemu/renode paths use these names
# and require a working avatar2. The names stay at module scope so they
# remain patchable by the test-suite and resolvable for the avatar2 path.
try:
    from avatar2 import Avatar
    from avatar2.peripherals.avatar_peripheral import AvatarPeripheral
    _AVATAR2_AVAILABLE = True
except Exception:  # noqa: BLE001  (keystone/native-lib load can fail)
    Avatar = None  # type: ignore[assignment,misc]
    AvatarPeripheral = None  # type: ignore[assignment,misc]
    _AVATAR2_AVAILABLE = False
from .peripheral_models import generic as peripheral_emulators

from .bp_handlers import intercepts
from .peripheral_models import peripheral_server as periph_server
from .util.profile_hals import State_Recorder
from .util import cortex_m_helpers as CM_helpers
from . import hal_stats
from . import hal_log, hal_config

if TYPE_CHECKING:
    from halucinator.backends.hal_backend import HalBackend


log = logging.getLogger(__name__)
hal_log.setLogConfig()


PATCH_MEMORY_SIZE = 4096
INTERCEPT_RETURN_INSTR_ADDR = 0x20000000 - PATCH_MEMORY_SIZE
__HAL_EXIT_CODE = 0


def get_qemu_target(
    name: str,
    config: Any,
    firmware: Optional[str] = None,
    log_basic_blocks: Optional[str] = None,
    gdb_port: int = 1234,
    singlestep: bool = False,
    qemu_args: Optional[str] = None,
) -> Tuple[Avatar, Any]:  # pylint: disable=too-many-arguments
    """
    Instantiates QEMU instance that is used to run firmware using Avatar
    """
    outdir = os.path.join("tmp", name)
    os.makedirs(os.path.join(outdir, "logs"), exist_ok=True)
    hal_stats.set_filename(outdir + "/stats.yaml")

    # Get info from config
    avatar_arch = config.machine.get_avatar_arch()

    avatar = Avatar(arch=avatar_arch, output_directory=outdir)
    avatar.config = config
    avatar.cpu_model = config.machine.cpu_model

    qemu_path = config.machine.get_qemu_path()
    log.info("GDB_PORT: %s", gdb_port)
    log.info("QEMU Path: %s", qemu_path)

    qemu_target = config.machine.get_qemu_target()
    qemu = avatar.add_target(
        qemu_target,
        machine=config.machine.machine,
        cpu_model=config.machine.cpu_model,
        gdb_executable=config.machine.gdb_exe,
        gdb_port=gdb_port,
        qmp_port=gdb_port + 1,
        firmware=firmware,
        executable=qemu_path,
        entry_address=config.machine.entry_addr,
        name=name,
        # Default gdb + qmp to Unix sockets (faster than loopback TCP);
        # HALUCINATOR_QEMU_TCP=1 forces TCP. The direct QEMUBackend path
        # overrides these paths below; the avatar2 path uses them as-is.
        gdb_unix_socket_path=(None if os.environ.get("HALUCINATOR_QEMU_TCP")
                              else f"/tmp/{name}-gdb"),
        qmp_unix_socket=(None if os.environ.get("HALUCINATOR_QEMU_TCP")
                         else f"/tmp/{name}-qmp"),
    )

    if log_basic_blocks == "irq":
        qemu.additional_args = [
            "-d",
            "in_asm,exec,int,cpu,guest_errors,avatar,trace:nvic*",
            "-D",
            os.path.join(outdir, "logs", "qemu_asm.log"),
        ]
    elif log_basic_blocks == "regs":
        qemu.additional_args = [
            "-d",
            "in_asm,exec,cpu",
            "-D",
            os.path.join(outdir, "logs", "qemu_asm.log"),
        ]
    elif log_basic_blocks == "regs-nochain":
        qemu.additional_args = [
            "-d",
            "in_asm,exec,cpu,nochain",
            "-D",
            os.path.join(outdir, "logs", "qemu_asm.log"),
        ]
    elif log_basic_blocks == "exec":
        qemu.additional_args = [
            "-d",
            "exec",
            "-D",
            os.path.join(outdir, "logs", "qemu_asm.log"),
        ]
    elif log_basic_blocks == "trace-nochain":
        qemu.additional_args = [
            "-d",
            "in_asm,exec,nochain",
            "-D",
            os.path.join(outdir, "logs", "qemu_asm.log"),
        ]
    elif log_basic_blocks == "trace":
        qemu.additional_args = [
            "-d",
            "in_asm,exec",
            "-D",
            os.path.join(outdir, "logs", "qemu_asm.log"),
        ]
    elif log_basic_blocks:
        qemu.additional_args = [
            "-d",
            "in_asm",
            "-D",
            os.path.join(outdir, "logs", "qemu_asm.log"),
        ]

    if singlestep:
        qemu.additional_args.append("-singlestep")
    if qemu_args is not None:
        qemu.additional_args.extend(qemu_args.split())

    return avatar, qemu


def setup_memory(
    avatar: Avatar,
    memory: Any,
    record_memories: Optional[List[Tuple[int, int]]] = None,
) -> None:
    """
    Sets up memory regions for the emualted devices
    Args:
        avatar(Avatar):
        name(str):    Name for the memory
        memory(HALMemoryConfigdict):
    """
    if memory.emulate is not None:
        if "." in memory.emulate:
            # Fully-qualified class path (module.path.ClassName) — lets a
            # device-specific peripheral model live in its own subpackage
            # (e.g. peripheral_models.bpv5.*) without polluting the generic
            # module's namespace. Mirrors how `class:` resolves bp_handlers.
            import importlib
            mod_path, _, cls_name = memory.emulate.rpartition(".")
            emulate = getattr(importlib.import_module(mod_path), cls_name)
        else:
            # Bare name: resolve on the generic peripheral_models module, then
            # the auto_model module (so `emulate: AutoPeripheral` works without
            # the fully-qualified path). Backward-compatible with existing configs.
            from .peripheral_models import auto_model as _auto_model
            emulate = (getattr(peripheral_emulators, memory.emulate, None)
                       or getattr(_auto_model, memory.emulate, None))
            if emulate is None:
                raise AttributeError(
                    "unknown emulate peripheral %r" % memory.emulate)
    else:
        emulate = None
    log.info(
        "Adding Memory: %s Addr: 0x%08x Size: 0x%08x",
        memory.name,
        memory.base_addr,
        memory.size,
    )
    extra: Dict[str, Any] = {}
    if memory.alias_at is not None:
        extra["alias_at"] = int(memory.alias_at)
    avatar.add_memory_range(
        memory.base_addr,
        memory.size,
        name=memory.name,
        file=memory.file,
        permissions=memory.permissions,
        emulate=emulate,
        qemu_name=memory.qemu_name,
        irq=memory.irq_config,
        qemu_properties=memory.properties,
        regions=memory.regions,
        **extra,
    )

    if record_memories is not None:
        if "w" in memory.permissions:
            record_memories.append((memory.base_addr, memory.size))


def fix_cortex_m_thumb_bit(config: Any) -> None:
    """
    Fixes and bug in QEMU that makes so thumb bit doesn't get set on CPSR. Manually set it up
    """

    # Bug in QEMU about init stack pointer/entry point this works around
    if config.machine.arch == "cortex-m3":
        mem = (
            config.memories["init_mem"]
            if "init_mem" in config.memories
            else config.memories["flash"]
        )
        if mem is not None and mem.file is not None:
            config.machine.init_sp, entry_addr = CM_helpers.get_sp_and_entry(mem.file)
        # Only use the discoved entry point if one not explicitly set
        if config.machine.entry_addr is None:
            config.machine.entry_addr = entry_addr


def register_intercepts(config: Any, avatar: Avatar, qemu: Any) -> None:
    """
    Create and registers the intercepts, must be called after avatar.init_targets()
    """
    # Instantiate the BP Handler Classes
    added_classes = []
    for intercept in config.intercepts:
        bp_cls = intercepts.get_bp_handler(intercept)
        if issubclass(bp_cls.__class__, AvatarPeripheral):
            name, addr, size, per = bp_cls.get_mmio_info()
            if bp_cls not in added_classes:
                log.info(
                    "Adding Memory Region for %s, (Name: %s, Addr: %s, Size:%s)",
                    bp_cls.__class__.__name__,
                    name,
                    hex(addr),
                    hex(size),
                )
                avatar.add_memory_range(
                    addr,
                    size,
                    name=name,
                    permissions=per,
                    forwarded=True,
                    forwarded_to=bp_cls,
                )
                added_classes.append(bp_cls)

    # Register Avatar watchman for Break points and watch points
    avatar.watchmen.add_watchman(
        "BreakpointHit", "before", intercepts.interceptor, is_async=True
    )
    avatar.watchmen.add_watchman(
        "WatchpointHit", "before", intercepts.interceptor, is_async=True
    )

    # Register the BP handlers
    for intercept in config.intercepts:
        if intercept.bp_addr is not None:
            log.info("Registering Intercept: %s", intercept)
            intercepts.register_bp_handler(qemu, intercept)


def emulate_binary(
    config: Any,
    target_name: Optional[str] = None,
    log_basic_blocks: Optional[str] = None,
    rx_port: int = 5555,
    tx_port: int = 5556,
    gdb_port: int = 1234,
    elf_file: Optional[str] = None,
    db_name: Optional[str] = None,
    singlestep: bool = False,
    qemu_args: Optional[str] = None,
    gdb_server_port: Optional[int] = None,
    dap_port: Optional[int] = None,
    dap_bind: str = "127.0.0.1",
    print_qemu_command: Optional[bool] = None,
    emulator: str = "avatar2",
    snapshot_at: Optional[str] = None,
    snapshot_out: Optional[str] = None,
    snapshot_include_devices: bool = False,
    restore: Optional[str] = None,
) -> None:  # pylint: disable=too-many-arguments,too-many-locals
    """
    Start emulation of the firmware.

    emulator: backend to use - "avatar2" (default), "qemu", or "unicorn".
    snapshot_at/snapshot_out/restore: whole-machine checkpointing, in-process
    backends only (see doc/snapshot_restore.md).
    """

    if (snapshot_at or restore) and emulator != "unicorn":
        log.error("--snapshot-at/--restore need the in-process unicorn "
                  "backend (--emulator unicorn); %r can't snapshot yet",
                  emulator)
        sys.exit(-1)

    # Non-avatar2 backends go through the new HalBackend factory path.
    if emulator != "avatar2":
        if dap_port is not None:
            # The DAP server drives bp_handlers.debugger.Debugger, which is
            # built on avatar2's QemuTarget/TargetStates. Fail loudly rather
            # than silently ignoring --dap and leaving a client hanging on a
            # port that will never be bound.
            log.error(
                "--dap requires the avatar2 backend (got %r). Re-run with "
                "--emulator avatar2, or use --gdb-server for an in-process "
                "backend.", emulator,
            )
            sys.exit(-1)
        return _emulate_with_backend(
            config=config,
            emulator=emulator,
            target_name=target_name,
            log_basic_blocks=log_basic_blocks,
            rx_port=rx_port,
            tx_port=tx_port,
            gdb_port=gdb_port,
            elf_file=elf_file,
            db_name=db_name,
            singlestep=singlestep,
            qemu_args=qemu_args,
            gdb_server_port=gdb_server_port,
            print_qemu_command=print_qemu_command,
            snapshot_at=snapshot_at,
            snapshot_out=snapshot_out,
            snapshot_include_devices=snapshot_include_devices,
            restore=restore,
        )

    # Legacy avatar2 path - unchanged behaviour.
    avatar, qemu = get_qemu_target(
        target_name,
        config,
        log_basic_blocks=log_basic_blocks,
        gdb_port=gdb_port,
        singlestep=singlestep,
        qemu_args=qemu_args,
    )
    if print_qemu_command:
        print("QEMU Command")
        print(" ".join(qemu.assemble_cmd_line()))
        sys.exit(0)

    if "remove_bitband" in config.options and config.options["remove_bitband"]:
        log.info("Removing Bitband")
        qemu.remove_bitband = True

    # Setup Memory Regions
    record_memories: List[Tuple[int, int]] = []
    for memory in config.memories.values():
        setup_memory(avatar, memory, record_memories)

    # Add recorder to avatar
    # Used for debugging peripherals
    if elf_file is not None:
        if db_name is None:
            db_name = ".".join(
                (os.path.splitext(elf_file)[0], str(target_name), "sqlite")
            )

        avatar.recorder = State_Recorder(db_name, qemu, record_memories, elf_file)
    else:
        avatar.recorder = None

    qemu.gdb_port = gdb_port
    avatar.config = config
    log.info("Initializing Avatar Targets")
    avatar.init_targets()

    if gdb_server_port is not None and gdb_server_port >= 0:
        avatar.load_plugin("gdbserver")
        # pylint: disable=no-member
        # stop_filter tells the RSP server which stops belong to HALucinator's
        # own HAL intercepts rather than to a client breakpoint, so it can
        # resume them instead of reporting them to the attached debugger.
        avatar.spawn_gdb_server(
            qemu,
            gdb_server_port,
            do_forwarding=False,
            stop_filter=lambda target, pc: intercepts.check_hal_bp(pc),
        )

    register_intercepts(config, avatar, qemu)

    # Do post qemu creation initialization
    config.initialize_target(qemu)

    # Work around Avatar-QEMU's improper init of Cortex-M3
    if config.machine.arch == "cortex-m3":
        qemu.regs.cpsr |= 0x20  # Make sure the thumb bit is set
        qemu.regs.sp = config.machine.init_sp  # Set SP as Qemu doesn't init correctly
        qemu.set_vector_table_base(config.machine.vector_base)
    elif config.machine.init_sp is not None:
        # Other archs (arm64/mips/ppc/ppc64) need SP set manually - the
        # firmware's _start prologue assumes a valid stack.
        qemu.regs.sp = config.machine.init_sp

    # Attach the IrqController to the QemuTarget so per-arch
    # inject_irq overrides (powerpc_qemu, mips_qemu, ...) can read
    # shadow-state addresses (irq_fired_addr / irq_number_addr) when
    # they fall back to the shadow-write delivery path.
    try:
        qemu._irq_controller = config.machine.build_irq_controller()
    except Exception:  # noqa: BLE001
        qemu._irq_controller = None

    if dap_port is not None:
        _start_dap_server(avatar, qemu, dap_port, dap_bind)

    _start_execution(avatar, qemu, rx_port, tx_port, gdb_server_port,
                     dap_port=dap_port)


def _start_dap_server(
    avatar: Avatar, qemu: Any, dap_port: int, dap_bind: str,
) -> None:
    """
    Start the Debug Adapter Protocol server so an IDE (the halucinator-vscode
    extension, or any DAP client) can attach.

    Imported lazily: halucinator.debug_adapter pulls in bp_handlers.debugger,
    which imports avatar2 at module scope. A module-level import here would
    make avatar2 a hard dependency of main.py again and break the
    avatar2-optional install that the unicorn/ghidra/renode backends rely on.
    """
    # pylint: disable=import-outside-toplevel
    from .debug_adapter.debug_adapter import DAPServer
    from .bp_handlers.debugger import Debugger

    debugger = Debugger(qemu, avatar, None)
    # Tell the intercept machinery we're in a debug session. HAL intercept
    # handlers then wait for the monitor thread's emulation_detected ack
    # before calling target.cont(), which removes the race where
    # monitor_running observes STOPPED, takes the post-loop branch, and then
    # finds the target RUNNING again by the time it reads the PC.
    intercepts.debug_session = True
    # Start the monitor thread now so request_queue is always being serviced.
    # Without this, send_request from a DAP handler blocks forever waiting on
    # a queue nobody is draining.
    debugger.start_monitoring(add_shell_callback=False)
    dap_thread = threading.Thread(
        target=DAPServer(debugger, dap_port, bind_addr=dap_bind),
        daemon=True,
    )
    dap_thread.start()
    log.info(
        "DAP server listening on %s:%d%s",
        dap_bind,
        dap_port,
        "" if dap_bind == "127.0.0.1" else " (EXPOSED: no authentication)",
    )


def _start_execution(
    avatar: Avatar,
    qemu: Any,
    rx_addr: int,
    tx_addr: int,
    gdb_server_port: Optional[int],
    dap_port: Optional[int] = None,
) -> None:
    """
    Starts the actual execution of qemu,
    peripheral server with handlers to enable clean
    exiting
    """
    # Emulate the Binary
    periph_server.start(rx_addr, tx_addr, qemu)

    # Removed because of issues in python 3.10 which is default in ubuntu 22.04
    # exit_code_lock = Lock()

    def halucinator_shutdown(exit_code: int) -> None:
        """
        Perform a clean shutdown of halucinator
        """
        global __HAL_EXIT_CODE  # pylint: disable=global-statement
        # with exit_code_lock:

        if threading.current_thread() != threading.main_thread():
            # Main thread must kill everything
            signal.raise_signal(signal.SIGINT)
        else:
            __HAL_EXIT_CODE = exit_code
            avatar.stop()
            avatar.shutdown()
            periph_server.stop()
            sys.exit(__HAL_EXIT_CODE)

    def int_signal_handler(sig: int, frame: Any) -> None:  # pylint: disable=unused-argument
        print(f"Halucinator Exiting with status {__HAL_EXIT_CODE}!")
        halucinator_shutdown(__HAL_EXIT_CODE)

    signal.signal(signal.SIGINT, int_signal_handler)
    qemu.halucinator_shutdown = halucinator_shutdown

    if gdb_server_port is not None or dap_port is not None:
        # With a debug server enabled, leave QEMU paused at the entry point so
        # the client can attach and set breakpoints before anything runs.
        # Resuming here would race the client past the code it wants to stop on.
        if gdb_server_port is not None:
            print(f"GDB Server Running on localhost:{gdb_server_port}")
        if dap_port is not None:
            print(f"DAP Server Running on localhost:{dap_port}")
        print("QEMU paused at entry - connect a debug client to start execution")
    else:
        log.info("Letting QEMU Run")
        qemu.cont()
    try:
        periph_server.run_server()  # Blocks Forever
    except KeyboardInterrupt:
        pass
    halucinator_shutdown(0)


def _emulate_with_backend(
    config: Any,
    emulator: str,
    target_name: Optional[str] = None,
    log_basic_blocks: Optional[str] = None,
    rx_port: int = 5555,
    tx_port: int = 5556,
    gdb_port: int = 1234,
    elf_file: Optional[str] = None,
    db_name: Optional[str] = None,
    singlestep: bool = False,
    qemu_args: Optional[str] = None,
    gdb_server_port: Optional[int] = None,
    print_qemu_command: Optional[bool] = None,
    snapshot_at: Optional[str] = None,
    snapshot_out: Optional[str] = None,
    snapshot_include_devices: bool = False,
    restore: Optional[str] = None,
) -> None:
    """
    Non-avatar2 emulation entry point using the HalBackend abstraction.
    """
    if emulator == "qemu":
        return _emulate_with_qemu_backend(
            config, target_name=target_name,
            log_basic_blocks=log_basic_blocks, rx_port=rx_port,
            tx_port=tx_port, gdb_port=gdb_port, elf_file=elf_file,
            singlestep=singlestep, qemu_args=qemu_args,
            print_qemu_command=print_qemu_command,
            gdb_server_port=gdb_server_port,
        )
    if emulator == "libafl-qemu":
        # libafl-qemu-bridge is a drop-in QEMU replacement (newer
        # base, plus LibAFL fuzzing hooks). Reuses the qemu backend
        # path; only the binary resolution differs, which the
        # backend class handles itself via HALUCINATOR_QEMU_LIBAFL_*.
        return _emulate_with_qemu_backend(
            config, target_name=target_name,
            log_basic_blocks=log_basic_blocks, rx_port=rx_port,
            tx_port=tx_port, gdb_port=gdb_port, elf_file=elf_file,
            singlestep=singlestep, qemu_args=qemu_args,
            print_qemu_command=print_qemu_command,
            gdb_server_port=gdb_server_port,
            backend_variant="libafl-qemu",
        )
    if emulator == "unicorn":
        return _emulate_with_unicorn_backend(
            config, target_name=target_name, rx_port=rx_port, tx_port=tx_port,
            snapshot_at=snapshot_at, snapshot_out=snapshot_out,
            snapshot_include_devices=snapshot_include_devices,
            restore=restore,
        )
    if emulator == "renode":
        return _emulate_with_renode_backend(
            config, target_name=target_name, rx_port=rx_port, tx_port=tx_port,
            gdb_server_port=gdb_server_port,
        )
    if emulator == "ghidra":
        return _emulate_with_ghidra_backend(
            config, target_name=target_name, rx_port=rx_port, tx_port=tx_port,
        )
    raise NotImplementedError(
        f"Backend {emulator!r} not yet wired into main.py. "
        f"Supported: 'avatar2' (default), 'qemu', 'libafl-qemu', "
        f"'unicorn', 'renode', 'ghidra'."
    )


def _preregister_avatar_peripherals(config: Any, avatar: Avatar) -> List[AvatarPeripheral]:
    """Walk the intercepts list, instantiate each AvatarPeripheral
    subclass, and register a forwarded memory range for it. Must run
    before the QEMU config JSON is generated so avatar-rmemory regions
    land in the config file."""
    added: List[AvatarPeripheral] = []
    for intercept in config.intercepts:
        bp_cls = intercepts.get_bp_handler(intercept)
        if not issubclass(bp_cls.__class__, AvatarPeripheral):
            continue
        if bp_cls in added:
            continue
        name, addr, size, per = bp_cls.get_mmio_info()
        log.info(
            "Adding MMIO forwarding for %s (name=%s addr=0x%x size=0x%x)",
            bp_cls.__class__.__name__, name, addr, size,
        )
        avatar.add_memory_range(
            addr, size, name=name, permissions=per,
            forwarded=True, forwarded_to=bp_cls,
        )
        added.append(bp_cls)
    return added


class _MMIOForwardingDispatcher(threading.Thread):
    """Pulls RemoteMemoryReadMessage/WriteMessage off the avatar.queue and
    dispatches them to the appropriate AvatarPeripheral's read_memory /
    write_memory, then sends the response back via the protocol's send_response.

    This replaces avatar2's normal event loop (which we don't run in the
    direct-QEMU path) for the specific job of handling MMIO forwarding."""

    def __init__(self, avatar: Avatar, rmp: Any) -> None:
        super().__init__(daemon=True, name="mmio_forwarding")
        self.avatar: Avatar = avatar
        self.rmp: Any = rmp
        self._stop_evt: threading.Event = threading.Event()

    def run(self) -> None:
        from avatar2.message import (
            RemoteMemoryReadMessage, RemoteMemoryWriteMessage,
        )
        import queue as _queue
        while not self._stop_evt.is_set():
            try:
                msg = self.avatar.queue.get(timeout=0.2)
            except _queue.Empty:
                continue
            try:
                if isinstance(msg, RemoteMemoryReadMessage):
                    self._handle_read(msg)
                elif isinstance(msg, RemoteMemoryWriteMessage):
                    self._handle_write(msg)
                else:
                    # Unknown message type - log and drop
                    log.debug("MMIO dispatcher: ignoring %r", type(msg).__name__)
            except Exception:
                log.exception("MMIO forwarding dispatcher error")

    def _handle_read(self, msg: Any) -> None:
        rng = self.avatar.get_memory_range(msg.address)
        if rng is None or not rng.forwarded or rng.forwarded_to is None:
            self.rmp.send_response(msg.id, 0, False)
            return
        try:
            val = rng.forwarded_to.read_memory(
                msg.address, msg.size, num_words=msg.num_words, raw=msg.raw,
            )
            if isinstance(val, (bytes, bytearray)):
                val = int.from_bytes(val[:msg.size], "little")
            self.rmp.send_response(msg.id, int(val), True)
        except Exception:
            log.exception("AvatarPeripheral read failed")
            self.rmp.send_response(msg.id, 0, False)

    def _handle_write(self, msg: Any) -> None:
        rng = self.avatar.get_memory_range(msg.address)
        if rng is None or not rng.forwarded or rng.forwarded_to is None:
            self.rmp.send_response(msg.id, 0, False)
            return
        try:
            rng.forwarded_to.write_memory(
                msg.address, msg.size, msg.value,
            )
            self.rmp.send_response(msg.id, 0, True)
        except Exception:
            log.exception("AvatarPeripheral write failed")
            self.rmp.send_response(msg.id, 0, False)

    def stop(self) -> None:
        self._stop_evt.set()


def _start_mmio_forwarding(
    avatar: Avatar, qemu_target: Any
) -> Optional[_MMIOForwardingDispatcher]:
    """If any memory range is forwarded, create a RemoteMemoryProtocol on
    the mqueue pair QEMU opened for avatar-rmemory and start the
    dispatcher thread. Returns the dispatcher (for shutdown) or None if
    there's nothing to forward."""
    forwarded = [m for (_, _, m) in avatar.memory_ranges.iter()
                 if getattr(m, "forwarded", False)]
    if not forwarded:
        return None
    try:
        from avatar2.protocols.remote_memory import RemoteMemoryProtocol
    except ImportError:
        log.warning("RemoteMemoryProtocol unavailable; MMIO forwarding disabled")
        return None
    rmp = RemoteMemoryProtocol(
        qemu_target._rmem_tx_queue_name,  # QEMU's tx = our rx
        qemu_target._rmem_rx_queue_name,  # QEMU's rx = our tx
        avatar.queue,
        origin=qemu_target,
    )
    # Avatar2's main thread (started by Avatar.__init__) races our dispatcher
    # for the same queue; whichever picks up a RemoteMemory{Read,Write}Message
    # first, the avatar2 handler does `message.origin.protocols.remote_memory
    # .send_response(...)`. Register the protocol so that path doesn't crash.
    qemu_target.protocols.remote_memory = rmp
    if not rmp.connect():
        log.error("RemoteMemoryProtocol failed to connect; MMIO forwarding off")
        return None
    log.info("MMIO forwarding listener attached (rx=%s tx=%s)",
             qemu_target._rmem_tx_queue_name, qemu_target._rmem_rx_queue_name)
    dispatcher = _MMIOForwardingDispatcher(avatar, rmp)
    dispatcher.start()
    return dispatcher


def _wire_irq(backend: "HalBackend", config: Any) -> None:
    """Attach the IRQ controller and, when configured, the CPU-exception
    delivery plan + deliverer.

    The controller (make-pending) is always attached. The DeliveryPlan
    (take-the-exception) is only set when the config implies one — an
    explicit `machine.irq_delivery` block or legacy synth fields on the
    controller block; it's None for QEMU/avatar targets whose CPU model
    takes exceptions natively. The deliverer is None for arches not yet
    migrated, so those keep using the backend's per-arch fallback."""
    backend.set_irq_controller(config.machine.build_irq_controller())
    plan = config.machine.build_delivery_plan()
    if plan is not None:
        from halucinator.backends.irq.delivery import build_exception_deliverer
        backend.set_delivery_plan(plan)
        deliverer = build_exception_deliverer(config.machine.arch)
        if deliverer is not None:
            backend.set_exception_deliverer(deliverer)


def _emulate_with_qemu_backend(
    config: Any,
    target_name: Optional[str],
    log_basic_blocks: Optional[str],
    rx_port: int,
    tx_port: int,
    gdb_port: int,
    elf_file: Optional[str],
    singlestep: bool,
    qemu_args: Optional[str],
    print_qemu_command: Optional[bool],
    gdb_server_port: Optional[int] = None,
    backend_variant: str = "qemu",
) -> None:
    """
    Direct-QEMU path: spawns QEMU ourselves and drives it via GDB RSP + QMP
    through QEMUBackend, without avatar2 in the loop for runtime control.

    We still reuse avatar2's QemuTarget for the configurable-machine JSON
    and command-line assembly - that logic is non-trivial and duplicating
    it here would just create drift.

    *backend_variant* selects the underlying QEMU binary family:
      - ``"qemu"`` (default) — avatar-qemu fork, the existing path.
      - ``"libafl-qemu"`` — halucinator/libafl-qemu-bridge, a newer-base
        QEMU that carries the same avatar hooks plus LibAFL fuzzing
        surface. Drop-in compatible at the GDB+QMP layer.
    """
    import subprocess
    import time
    from halucinator.backends.qemu_backend import QEMUBackend
    from halucinator.backends.libafl_qemu_backend import (
        LibAflQemuBackend, _resolve_libafl_qemu_path,
    )

    # Step 1: build avatar + qemu_target (no init_targets, so no spawn).
    avatar, qemu_target = get_qemu_target(
        target_name, config, log_basic_blocks=log_basic_blocks,
        gdb_port=gdb_port, singlestep=singlestep, qemu_args=qemu_args,
    )
    # Default the internal gdb + qmp control channels to Unix domain sockets
    # (faster than loopback TCP, no delayed-ACK tail latency; we own both
    # ends). avatar's assemble_cmd_line() emits `-gdb unix:…` / `-qmp unix:…`
    # when these are set, and the QEMUBackend's _GDBClient/_QMPClient connect
    # to the same paths below. Set HALUCINATOR_QEMU_TCP=1 to force TCP. Keep
    # paths in /tmp to stay under the AF_UNIX path-length limit (~104 chars).
    _force_tcp = bool(os.environ.get("HALUCINATOR_QEMU_TCP"))
    gdb_sock_path = None if _force_tcp else f"/tmp/hal-{target_name}-{gdb_port}-gdb.sock"
    qmp_sock_path = None if _force_tcp else f"/tmp/hal-{target_name}-{gdb_port}-qmp.sock"
    qemu_target.gdb_unix_socket_path = gdb_sock_path
    qemu_target.qmp_unix_socket = qmp_sock_path
    qemu_target.qmp_port = gdb_port + 1

    # Swap executable to libafl-qemu-bridge build if that variant was
    # requested. avatar2's QemuTarget reads ``executable`` straight into
    # assemble_cmd_line, so this is the only intervention needed.
    if backend_variant == "libafl-qemu":
        libafl_bin = _resolve_libafl_qemu_path(config.machine.arch)
        if libafl_bin is None:
            raise RuntimeError(
                "libafl-qemu backend selected but no libafl-qemu-bridge "
                f"binary found for arch={config.machine.arch!r}. Set "
                "HALUCINATOR_QEMU_LIBAFL_<ARCH> or run "
                "`./build_qemu.sh --source libafl-qemu-bridge`."
            )
        qemu_target.executable = libafl_bin
        log.info("LibAFL QEMU binary: %s", libafl_bin)

    # Step 2: wire memory regions into avatar (same as avatar2 path).
    record_memories: List[Tuple[int, int]] = []
    for memory in config.memories.values():
        setup_memory(avatar, memory, record_memories)

    if "remove_bitband" in config.options and config.options["remove_bitband"]:
        qemu_target.remove_bitband = True

    # Step 2b: pre-register AvatarPeripheral-subclass bp handlers as
    # forwarded memory ranges. This has to happen BEFORE the QEMU config
    # JSON is emitted so the avatar-rmemory hw regions land in the config
    # and QEMU creates the POSIX mqueues we'll listen on after launch.
    _preregister_avatar_peripherals(config, avatar)

    # Step 3: write QEMU configurable-machine JSON and assemble the command.
    os.makedirs(avatar.output_directory, exist_ok=True)
    avatar.save_config(
        file_name=qemu_target.qemu_config_file,
        config=qemu_target.generate_qemu_config(),
    )
    cmd_line = qemu_target.assemble_cmd_line()
    _qdbg = os.environ.get("HAL_QEMU_LOG")
    if _qdbg:
        cmd_line[1:1] = ["-d", "int,cpu_reset,guest_errors", "-D", _qdbg]
    if print_qemu_command:
        print("QEMU Command")
        print(" ".join(cmd_line))
        sys.exit(0)

    # Step 4: spawn QEMU.
    out_path = f"{avatar.output_directory}/{target_name}_out.txt"
    err_path = f"{avatar.output_directory}/{target_name}_err.txt"
    log.info("Spawning QEMU (direct): %s", " ".join(cmd_line))
    qemu_out = open(out_path, "wb")
    qemu_err = open(err_path, "wb")
    qemu_proc = subprocess.Popen(cmd_line, stdout=qemu_out, stderr=qemu_err)

    # Step 5: connect QEMUBackend (GDB + QMP). LibAFL variant reuses
    # the same GDB+QMP control surface; the subclass only changes
    # binary resolution semantics, which the main.py logic above
    # already drove via `qemu_target.executable`.
    backend_cls = (
        LibAflQemuBackend if backend_variant == "libafl-qemu" else QEMUBackend
    )
    backend: "HalBackend" = backend_cls(arch=config.machine.arch, gdb_port=gdb_port,
                          qmp_port=gdb_port + 1,
                          gdb_unix_socket=gdb_sock_path,
                          qmp_unix_socket=qmp_sock_path)
    backend._process = qemu_proc
    # Give QEMU a moment to open its listening sockets.
    time.sleep(0.5)
    backend.launch()

    # periph_server.start() needs qemu.avatar.output_directory; graft it on.
    backend.avatar = avatar
    _wire_irq(backend, config)

    # Step 6: apply PC/SP init (same rules as avatar2 path).
    config.initialize_target(backend)
    if config.machine.arch == "cortex-m3":
        backend.regs.cpsr = backend.regs.cpsr | 0x20
        backend.regs.sp = config.machine.init_sp
        # Set VTOR via avatar-qemu's QMP command so cortex-m's reset
        # behavior reads SP/PC from the correct vector table base.
        try:
            backend._qmp.execute(  # pylint: disable=protected-access
                "avatar-armv7m-set-vector-table-base",
                {"base": config.machine.vector_base, "num_cpu": 0},
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Failed to set VTOR via QMP: %s", exc)
    elif config.machine.init_sp is not None:
        backend.regs.sp = config.machine.init_sp

    # Step 7: register intercepts directly against the backend (no avatar2
    # watchmen - we dispatch stop events ourselves below).
    for intercept in config.intercepts:
        if intercept.bp_addr is not None:
            log.info("Registering Intercept: %s", intercept)
            intercepts.register_bp_handler(backend, intercept)

    # Step 7b: start the avatar-rmemory (MMIO-forwarding) listener in a
    # background thread. It opens the POSIX mqueue pair QEMU created for
    # each avatar-rmemory region and dispatches read/write requests to
    # the AvatarPeripheral instances we registered in step 2b.
    mmio_listener = _start_mmio_forwarding(avatar, qemu_target)

    # Optional: open a user-facing GDB proxy so an external gdb/lldb
    # can attach. When a user connects, the dispatch loop pauses until
    # they disconnect.
    gdb_proxy = None
    if gdb_server_port is not None and gdb_server_port >= 0:
        from halucinator.backends.gdb_proxy import GdbProxy
        backend._gdb_user_paused = threading.Event()
        gdb_proxy = GdbProxy(
            gdb_server_port, backend,
            pause_cb=backend._gdb_user_paused.set,
            resume_cb=backend._gdb_user_paused.clear,
        )
        gdb_proxy.start()
        print(f"GDB proxy listening on :{gdb_server_port} "
              f"(forwards to backend GDB stub)")

    # Step 8: start peripheral server and run its message consumption loop
    # in a background thread - the main thread owns the GDB dispatch loop.
    periph_server.start(rx_port, tx_port, backend)
    periph_thread = threading.Thread(
        target=periph_server.run_server, daemon=True, name="periph_server"
    )
    periph_thread.start()

    def _shutdown() -> None:
        if gdb_proxy is not None:
            gdb_proxy.stop()
        try:
            backend.shutdown()
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass
        if mmio_listener is not None:
            mmio_listener.stop()
        try:
            qemu_proc.terminate()
        except Exception:
            pass
        periph_server.stop()
        qemu_out.close()
        qemu_err.close()

    def _sigint(_sig: int, _frame: Any) -> None:
        print(f"Halucinator Exiting with status {__HAL_EXIT_CODE}!")
        _shutdown()
        sys.exit(__HAL_EXIT_CODE)

    signal.signal(signal.SIGINT, _sigint)

    # Dispatch loop: run QEMU, on each stop dispatch to the matching handler.
    log.info("Letting QEMU Run (direct backend)")
    try:
        _qemu_backend_dispatch_loop(backend)
    except KeyboardInterrupt:
        pass
    finally:
        _shutdown()


def _qemu_backend_dispatch_loop(backend: "HalBackend") -> None:
    """
    Drive QEMU via GDB RSP: continue, wait for stop, dispatch handler.

    Runs until QEMU exits or stop() is called externally. If a GDB
    proxy is open and a user client is attached, pauses until the user
    disconnects - the two can't share the GDB RSP stream.
    """
    pause_evt = getattr(backend, "_gdb_user_paused", None)
    backend.cont()
    while True:
        if pause_evt is not None and pause_evt.is_set():
            # External GDB is driving the stub; idle until it goes away.
            pause_evt.wait()  # returns immediately since set; subtle:
            # actually we want to block *while* set. Invert with a loop.
            while pause_evt.is_set():
                threading.Event().wait(0.1)
            # Re-issue a continue - the user may have left the CPU halted.
            backend.cont()
        stop = backend._gdb.wait_for_stop(timeout=None)  # pylint: disable=protected-access
        if stop is None:
            continue
        raw_pc = backend.read_register("pc")
        pc = raw_pc & ~1  # mask Thumb bit for ARM
        bp_id = intercepts.addr2bp_lut.get(pc)
        if bp_id is None:
            log.debug("Stopped at 0x%x with no registered handler; continuing",
                      pc)
            backend.cont()
            continue

        info = intercepts.bp2handler_lut[bp_id]
        cls, method = info.cls, info.handler
        hal_stats.stats[bp_id]["count"] += 1
        hal_stats.write_on_update(
            "used_intercepts", hal_stats.stats[bp_id]["function"]
        )
        try:
            do_intercept, ret_value = method(cls, backend, pc)
        except Exception:
            log.exception("Error in bp_handler for 0x%x", pc)
            raise
        if do_intercept:
            hal_stats.write_on_update(
                "bypassed_funcs", hal_stats.stats[bp_id]["function"]
            )
            backend.execute_return(ret_value)  # calls backend.cont()
        else:
            backend.cont()


def _instantiate_peripheral(name: str, memory: Any, db_path: str) -> Any:
    """Resolve an `emulate:` peripheral name to an instance. A fully-qualified
    class path (``module.path.ClassName``) is imported directly — letting a
    device-specific model live in its own subpackage (e.g.
    ``peripheral_models.bpv5.*``) without polluting the generic module. A bare
    name searches the at91 module (At91SysCtrl/At91Emac/At91Dbgu), the auto_model
    module (AutoPeripheral/RecordingPeripheral), then the generic module
    (GenericPeripheral/HaltPeripheral). Returns None if unknown (region falls back
    to plain RAM)."""
    if "." in name:
        import importlib
        mod_path, _, cls_name = name.rpartition(".")
        try:
            cls = getattr(importlib.import_module(mod_path), cls_name, None)
        except ImportError:
            cls = None
    else:
        from halucinator.peripheral_models import at91, auto_model, generic
        cls = (getattr(at91, name, None)
               or getattr(auto_model, name, None)
               or getattr(generic, name, None))
    if cls is None:
        log.warning("Unknown emulate peripheral %r; region %s left as RAM",
                    name, memory.name)
        return None
    kwargs: Dict[str, Any] = {}
    # Forward the run's MMIO-trace path to any peripheral that accepts one.
    # This argument was accepted here but never passed on, so the recording
    # peripherals were always built with their default db_path=None and no
    # trace was ever persisted. Gated on the signature: most peripherals take
    # no db_path and would raise TypeError.
    try:
        params = inspect.signature(cls).parameters
        # ONLY an explicitly named db_path parameter counts. A **kwargs
        # constructor is not consent: most peripherals declare one and forward
        # the rest elsewhere, so treating it as "accepts db_path" injects a
        # db_path into peripherals that never asked for one.
        takes_db = "db_path" in params
    except (TypeError, ValueError):  # pragma: no cover
        takes_db = False
    # Opt in with HAL_MMIO_TRACE=1. Recording costs real time inside every MMIO
    # access, so forwarding db_path whenever a peripheral merely *accepts* it
    # turns tracing on for every run of every device.
    if takes_db and db_path is not None and os.environ.get("HAL_MMIO_TRACE") == "1":
        kwargs["db_path"] = db_path
    # Pull peripheral-specific kwargs from the YAML `properties` block
    # (HalMemConfig.properties is the generic per-peripheral dict slot).
    # Applied last so a device can override the default path.
    extra = getattr(memory, "properties", None)
    if isinstance(extra, dict):
        kwargs.update(extra)
    return cls(memory.name, memory.base_addr, memory.size, **kwargs)


def _resolve_snapshot_addr(spec: str, config: Any) -> int:
    """--snapshot-at accepts a hex/decimal address or a symbol name."""
    try:
        return int(spec, 0)
    except ValueError:
        pass
    addr = config.get_addr_for_symbol(spec)
    if addr is None:
        log.error("--snapshot-at: %r is neither an address nor a known "
                  "symbol", spec)
        sys.exit(-1)
    return addr


def _emulate_with_unicorn_backend(
    config: Any,
    target_name: Optional[str],
    rx_port: int,
    tx_port: int,
    snapshot_at: Optional[str] = None,
    snapshot_out: Optional[str] = None,
    snapshot_include_devices: bool = False,
    restore: Optional[str] = None,
) -> None:
    """
    In-process emulation via unicorn-engine. No subprocess, no GDB/QMP -
    firmware runs inside the Python process via UnicornBackend.

    Considerably faster than the QEMU paths for short-running firmware
    that doesn't need full hardware peripheral timing, but only supports
    ARM at the moment (UnicornBackend._ARCH_MAP).

    snapshot_at/snapshot_out: run until PC reaches the given address or
    symbol, write a portable whole-machine snapshot, and exit (the
    boot-once workflow). restore: load a .halsnap before running, so
    execution resumes from the checkpoint instead of the reset vector.
    """
    from halucinator.backends.hal_backend import MemoryRegion
    from halucinator.backends.unicorn_backend import UnicornBackend

    arch = config.machine.arch
    from halucinator.backends.unicorn_backend import _ARCH_MAP
    if arch not in _ARCH_MAP:
        raise NotImplementedError(
            f"UnicornBackend has no mapping for arch={arch!r}. "
            f"Supported: {sorted(_ARCH_MAP.keys())!r}. "
            f"Use --emulator avatar2 or qemu instead."
        )

    outdir = os.path.join("tmp", target_name)
    os.makedirs(os.path.join(outdir, "logs"), exist_ok=True)
    hal_stats.set_filename(outdir + "/stats.yaml")

    backend: "HalBackend" = UnicornBackend(arch=arch)

    # Register memory regions from config, loading any firmware file bytes
    # into the region on add. Regions with an `emulate:` peripheral get
    # their hw_read/hw_write bound to the unicorn MMIO hooks (the avatar2
    # path does this via avatar-rmemory; the in-process path wires it here).
    auto_peripherals: List[Any] = []
    mmio_db = os.path.join(outdir, "mmio_trace.sqlite")
    for memory in config.memories.values():
        region = MemoryRegion(
            name=memory.name,
            base_addr=memory.base_addr,
            size=memory.size,
            permissions=memory.permissions or "rwx",
            file=memory.file,
        )
        emulate_name = getattr(memory, "emulate", None)
        if emulate_name:
            periph = _instantiate_peripheral(emulate_name, memory, mmio_db)
            if periph is not None:
                region.read_hook = (
                    lambda off, sz, _p=periph, _b=backend: _p.hw_read(
                        off, sz, pc=_b.regs.pc))
                region.write_hook = (
                    lambda off, sz, val, _p=periph, _b=backend: _p.hw_write(
                        off, sz, val, pc=_b.regs.pc))
                # Hand the peripheral a handle on the backend. A model that has
                # to reach guest memory (EasyDMA, a DMA descriptor, a ring
                # buffer) or ask the emulator to take an interrupt (a ColdFire
                # INTC's force-interrupt register, an RTOS doorbell) needs one.
                # Until now the only route was to register a breakpoint whose
                # handler passed it along -- a breakpoint existing purely to
                # smuggle a reference, and impossible on a stripped image with
                # no symbol to hang one off, which is exactly when
                # register-level modelling is the only seam available.
                #
                # BOTH forms are offered so a model can use whichever suits:
                #   * `hal_backend` attribute -- always set, no ceremony, and
                #     enough for a model that only needs to read/write memory
                #     or assert a line;
                #   * `set_backend(backend)` -- optional hook for a model that
                #     must REACT to being wired up (cache a region, claim an
                #     x86 port range, start a thread).
                # A model that defines neither is unaffected, and one that
                # already receives the handle from a breakpoint just gets it
                # earlier. Wiring a model must never abort the run, so both
                # failures are logged rather than raised.
                try:
                    periph.hal_backend = backend
                except Exception:  # noqa: BLE001
                    log.debug("peripheral %s: cannot set hal_backend",
                              emulate_name, exc_info=True)
                setter = getattr(periph, "set_backend", None)
                if callable(setter):
                    try:
                        setter(backend)
                    except Exception:  # noqa: BLE001
                        log.exception("peripheral %s: set_backend failed",
                                      emulate_name)
                auto_peripherals.append(periph)
                if periph.__class__.__name__ == "AutoPeripheral":
                    backend.skip_svc = True
                    # NB: backend.auto_recover_loops stays OFF — forcing a
                    # return out of a non-MMIO loop can land on a stale LR and
                    # fault; the MMIO breaker + skip_svc keep firmware running.
        log.info("Adding Memory: %s Addr: 0x%08x Size: 0x%08x%s",
                 memory.name, memory.base_addr, memory.size,
                 f" (emulate={emulate_name})" if emulate_name else "")
        backend.add_memory_region(region)

    backend.init()

    # periph_server references qemu.avatar.output_directory; bp_handlers
    # (e.g. zephyr_uart) reach for qemu.avatar.config to look up symbol
    # addresses. Graft a shim that exposes both.
    from types import SimpleNamespace
    backend.avatar = SimpleNamespace(output_directory=outdir, config=config)
    _wire_irq(backend, config)

    # Apply PC/SP init.
    if config.machine.entry_addr is not None:
        backend.regs.pc = config.machine.entry_addr
    if config.machine.arch == "cortex-m3":
        backend.regs.sp = config.machine.init_sp
        # Tell the backend where the vector table lives so inject_irq
        # can look up ISR addresses for NVIC-delivered interrupts.
        backend.set_vtor(config.machine.vector_base)
    elif config.machine.init_sp is not None:
        backend.regs.sp = config.machine.init_sp

    # Register intercepts - each becomes a UnicornBackend breakpoint.
    for intercept in config.intercepts:
        if intercept.bp_addr is not None:
            log.info("Registering Intercept: %s", intercept)
            intercepts.register_bp_handler(backend, intercept)

    # Start peripheral server on a background thread for zmq consumption.
    periph_server.start(rx_port, tx_port, backend)
    periph_thread = threading.Thread(
        target=periph_server.run_server, daemon=True, name="periph_server"
    )
    periph_thread.start()

    def _shutdown() -> None:
        # Persist any buffered MMIO trace BEFORE tearing the backend down.
        # The recording peripherals only evaluate their flush condition inside
        # an access, so a run that issues fewer than FLUSH_EVERY accesses --
        # or that simply stops touching MMIO after early boot -- never writes
        # its tail, and killing the process loses the trace entirely. That is
        # most of a short bring-up run, which is exactly when the trace is
        # wanted.
        for _p in auto_peripherals:
            _flush = getattr(_p, "flush", None)
            if callable(_flush):
                try:
                    _flush()
                except Exception:  # noqa: BLE001 - never block shutdown
                    log.exception("peripheral %s: trace flush failed",
                                  getattr(_p, "name", _p))
        try:
            backend.shutdown()
        except Exception:  # noqa: BLE001
            pass
        periph_server.stop()

    def _sigint(_sig: int, _frame: Any) -> None:
        _shutdown()
        sys.exit(__HAL_EXIT_CODE)

    signal.signal(signal.SIGINT, _sigint)

    # Snapshot/restore wiring (doc/snapshot_restore.md). Restore runs after
    # intercept registration + peripheral-server start so the restored
    # Layer-2 state lands on the same live objects the run will use.
    if restore:
        from halucinator.backends.hal_backend import Snapshot as _BSnap
        from halucinator.backends.hal_backend import SnapshotError
        from halucinator.snapshot import (DeviceLayer, SystemSnapshot,
                                          load_snapshot_file, system_restore)
        try:
            snap, _header = load_snapshot_file(restore)
            if isinstance(snap, _BSnap):  # backend-only snapshot file
                snap = SystemSnapshot(backend=snap, peripherals={})
            result = system_restore(backend, snap, device_layer=DeviceLayer())
        except SnapshotError as exc:
            # A corrupt/incompatible/wrong-arch file: fail cleanly, don't dump
            # a raw traceback and leak the backend + peripheral server.
            hal_log.getHalLogger().error("--restore %s: %s", restore, exc)
            _shutdown()
            sys.exit(-1)
        if not result.ok:
            hal_log.getHalLogger().error(
                "--restore %s failed at layer %s: %s",
                restore, result.layer, result.message)
            _shutdown()
            sys.exit(-1)
        hal_log.getHalLogger().info(
            "Restored snapshot %s; resuming at pc=0x%08x",
            restore, backend.regs.pc)

    snapshot_addr: Optional[int] = None
    on_snapshot = None
    if snapshot_at:
        snapshot_addr = _resolve_snapshot_addr(snapshot_at, config)
        out_path = snapshot_out or os.path.join(outdir, "snapshot.halsnap")
        backend.set_breakpoint(snapshot_addr)
        log.info("Will snapshot to %s when PC reaches 0x%08x",
                 out_path, snapshot_addr)

        def on_snapshot(b: "HalBackend") -> None:
            from halucinator.snapshot import (DeviceLayer, save_snapshot_file,
                                              system_snapshot)
            # Only poll external devices when asked — the collection window
            # costs a full timeout on every save, wasted if there are none.
            dl = DeviceLayer() if snapshot_include_devices else None
            snap = system_snapshot(b, portable=True, device_layer=dl)
            p = save_snapshot_file(snap, out_path)
            hal_log.getHalLogger().info(
                "Snapshot written: %s (%d bytes) at pc=0x%08x — restore "
                "with --restore %s", p, p.stat().st_size, b.regs.pc, p)

    log.info("Letting Unicorn Run (direct backend)")
    from halucinator.util.run_outcome import RunOutcome
    outcome = RunOutcome()
    record_outcome = False
    reach = _arm_reach_watch(backend, config, snapshot_addr, restore)
    if reach is not None:
        outcome.record_reached_main(False)   # instrumented: False until hit
    snapshot_taken = []
    if on_snapshot is not None:
        _save = on_snapshot

        def on_snapshot(b: "HalBackend") -> None:  # noqa: F811
            snapshot_taken.append(True)
            _save(b)
    try:
        _in_process_dispatch_loop(
            backend, snapshot_at=snapshot_addr, on_snapshot=on_snapshot,
            reach=reach,
            on_reach=lambda _b: outcome.record_reached_main(True))
        if snapshot_taken and reach is not None and not reach.hit:
            # snapshot-then-exit stopped the run on purpose before main: that is
            # "not observed", not "never reached".
            outcome.reached_main = None
        # The loop returned: the firmware stopped without a CPU fault. We do NOT
        # claim `completed` -- this loop has no instruction budget and also
        # returns on a derail/snapshot-exit -- only the reliable fact (faulted is
        # False) that no fault was observed.
        record_outcome = True
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # Record a fault only for a backend/CPU fault (a unicorn UcError from an
        # unmapped fetch etc.), not an ordinary harness/model bug (KeyError,
        # AttributeError, ...). This is a best-effort classification by type: it
        # excludes the common harness bugs but cannot tell a UcError raised
        # inside a bp_handler from one raised by firmware execution, so a
        # handler that itself trips unicorn is still recorded as a fault.
        if _is_backend_fault(exc):
            try:
                fault_pc = backend.read_register("pc")
            except Exception:  # noqa: BLE001
                fault_pc = None
            reached = outcome.reached_main
            outcome = RunOutcome.from_backend_fault(exc, pc=fault_pc)
            outcome.reached_main = reached   # a fault after main still reached it
            record_outcome = True
        raise
    finally:
        # None (not observed) on backends/arches without the AIRCR hook.
        _reset = getattr(backend, "reset_requested", None)
        if _reset is not None:
            outcome.record_reset_request(_reset)
        _shutdown()
        # Persist the firmware-observable outcome next to the MMIO trace, under
        # the same HAL_MMIO_TRACE opt-in as recording (firmware-as-its-own-oracle),
        # but only for a run that reached a definite terminal state -- a clean stop
        # or a backend fault. An abort (SIGINT/SystemExit) or a harness bug leaves
        # record_outcome False, so a misleading marker is never frozen into a
        # golden. _shutdown() flushed the recorder, so the db exists when on.
        if (record_outcome and os.environ.get("HAL_MMIO_TRACE") == "1"
                and os.path.exists(mmio_db)):
            try:
                outcome.persist(mmio_db)
            except Exception:  # noqa: BLE001 - never block shutdown
                log.exception("Failed to persist run outcome")


def _is_backend_fault(exc: BaseException) -> bool:
    """True when *exc* is a genuine CPU/backend fault (firmware-observable),
    not a harness or model bug. unicorn raises ``UcError`` from ``cont()`` on an
    unmapped fetch or bad access -- that is the firmware faulting. Matched by
    type name to avoid a hard unicorn import here; extend as other in-process
    backends surface their own fault types."""
    return type(exc).__name__ == "UcError"


class _ReachWatch:
    """A one-shot "PC reached *addr*" observer for the dispatch loop.

    ``bp_id`` is the breakpoint the watch armed itself, or ``None`` when *addr*
    already halts for another reason (an intercept or --snapshot-at). Breakpoints
    are keyed by address, so arming a second one there would overwrite -- and
    removing it would delete -- the other owner's breakpoint; in that case the
    watch rides on the existing halt instead.
    """

    def __init__(self, addr: int, bp_id: Optional[int],
                 mask: int = ~1) -> None:
        self.mask = mask
        self.addr = addr & mask
        self.bp_id = bp_id
        self.hit = False


def _bp_mask(backend: "HalBackend") -> int:
    # The backend's own breakpoint key mask: clears the ARM Thumb bit, but keeps
    # bit 0 on x86 where odd addresses are real.
    return getattr(backend, "_bp_addr_mask", ~1)


def _arm_reach_watch(backend: "HalBackend", config: Any,
                     snapshot_addr: Optional[int],
                     restore: Optional[str] = None) -> Optional[_ReachWatch]:
    """Arm the ``reached_main`` watch when ``HAL_REACHED_MAIN`` asks for it.

    ``HAL_REACHED_MAIN=1`` watches the ``main`` symbol; any other value is a
    symbol name or address. An unresolvable target, a ``--restore`` run (which
    may resume past main), or a backend that cannot remove a breakpoint leaves
    ``reached_main`` unobserved (omitted) rather than recording a misleading
    ``False``.

    Opt-in, and it must be set the same way for a golden and its replay: the
    watch's extra halt-and-resume restarts the backend's instruction chunk, so
    timer ticks and async IRQ delivery after main can land at different points
    and the MMIO trace itself can differ from an unwatched run.
    """
    spec = os.environ.get("HAL_REACHED_MAIN")
    if not spec:
        return None
    if restore:
        log.warning("HAL_REACHED_MAIN: ignored with --restore (the snapshot may "
                    "resume past main); reached_main not instrumented")
        return None
    if spec == "1":
        spec = "main"
    try:
        addr = int(spec, 0)
    except ValueError:
        addr = config.get_addr_for_symbol(spec)
    if addr is None:
        log.warning("HAL_REACHED_MAIN: %r is neither an address nor a known "
                    "symbol; reached_main not instrumented", spec)
        return None
    mask = _bp_mask(backend)
    key = addr & mask
    shared = (any((k & mask) == key for k in intercepts.addr2bp_lut)
              or (snapshot_addr is not None and (snapshot_addr & mask) == key))
    if shared:
        return _ReachWatch(addr, None, mask)
    if not callable(getattr(backend, "remove_breakpoint", None)):
        log.warning("HAL_REACHED_MAIN: %s cannot remove a breakpoint; "
                    "reached_main not instrumented", type(backend).__name__)
        return None
    return _ReachWatch(addr, backend.set_breakpoint(addr), mask)


def _in_process_dispatch_loop(backend: "HalBackend",
                              snapshot_at: Optional[int] = None,
                              on_snapshot: Optional[Any] = None,
                              reach: Optional[_ReachWatch] = None,
                              on_reach: Optional[Any] = None) -> None:
    """
    Drive any in-process HalBackend (UnicornBackend, GhidraBackend, and
    anything else whose cont() blocks until a breakpoint fires). Read
    PC after each halt, dispatch to the registered bp_handler, and
    resume. Exits cleanly when cont() returns at an address that has
    no registered handler - i.e. the firmware ran off the rails.

    snapshot_at/on_snapshot: --snapshot-at support — when PC first halts at
    *snapshot_at*, call on_snapshot(backend) and return (snapshot-then-exit,
    the boot-once workflow). Checked before intercept dispatch, so a
    snapshot address that is also an intercept snapshots instead of running
    the handler.

    reach/on_reach: a one-shot observer (see _arm_reach_watch). On the first
    halt at reach.addr, call on_reach(backend); if the watch owns its
    breakpoint, remove it and resume, otherwise fall through to whatever else
    halts there (snapshot, intercept). Checked first so a snapshot or intercept
    at the same address still counts as reached.
    """
    backend.cont()  # blocks until first breakpoint
    while True:
        raw_pc = backend.read_register("pc")
        pc = raw_pc & ~1  # mask Thumb bit on ARM
        if (getattr(backend, "stop_on_reset", False)
                and getattr(backend, "reset_requested", None)):
            # HAL_STOP_ON_RESET: the firmware asked to reset; the run ends here
            # (checked before this loop's IRQ re-entry below, which would
            # resume it; cont() likewise skips IRQ delivery on a reset stop).
            log.info("Firmware requested a reset at 0x%x; stopping", pc)
            return
        if (reach is not None and not reach.hit
                and (raw_pc & reach.mask) == reach.addr):
            reach.hit = True
            on_reach(backend)
            if reach.bp_id is not None:
                backend.remove_breakpoint(reach.bp_id)
                backend.cont()   # bp gone: the instruction at pc just runs
                continue
        if snapshot_at is not None and pc == (snapshot_at & ~1):
            on_snapshot(backend)
            return
        bp_id = intercepts.addr2bp_lut.get(pc)
        if bp_id is None:
            # An asynchronous IRQ (e.g. a TimerModel tick injected from a
            # background thread) breaks out of emu_start via a cross-thread
            # emu_stop(). On cortex-m3 the IRQ is applied and the CPU is now
            # mid-ISR at a PC that is not a registered breakpoint — that is
            # NOT "ran off the rails", it is normal interrupt-driven
            # execution. Re-enter cont() so the ISR (and the periodic
            # control loop it drives) keeps running, instead of exiting.
            # We only do this when the backend reports an in-process IRQ is
            # active (an IRQ controller is configured); a genuine runaway
            # (unmapped fetch) still surfaces as a UcError from cont().
            if getattr(backend, "in_process_irq_active", lambda: False)():
                try:
                    backend.cont()
                    continue
                except Exception:  # noqa: BLE001 — real fault: let it surface
                    raise
            log.info("%s stopped at 0x%x with no handler; exiting",
                     type(backend).__name__, pc)
            _lb = getattr(backend, "_last_blocks", None)
            if _lb:
                log.error("DERAIL block path (last %d blocks -> the returning fn is the last "
                          "in-code one): %s", len(_lb),
                          " -> ".join("0x%08x" % p for p in _lb))
            return

        info = intercepts.bp2handler_lut[bp_id]
        cls, method = info.cls, info.handler
        hal_stats.stats[bp_id]["count"] += 1
        hal_stats.write_on_update(
            "used_intercepts", hal_stats.stats[bp_id]["function"]
        )
        try:
            do_intercept, ret_value = method(cls, backend, pc)
        except Exception:
            log.exception("Error in bp_handler for 0x%x", pc)
            raise
        if do_intercept:
            hal_stats.write_on_update(
                "bypassed_funcs", hal_stats.stats[bp_id]["function"]
            )
            backend.execute_return(ret_value)  # sets pc=lr, blocks until
                                                # next breakpoint
        else:
            # Observe/patch-and-continue handler (do_intercept=False): the
            # firmware should keep executing the real instruction at this PC.
            # Step past the breakpoint once, then continue to the next one.
            cont_past = getattr(backend, "continue_past_breakpoint", None)
            if cont_past is None:
                log.warning("Non-intercept bp_handler return not supported on "
                            "%s; stopping.", type(backend).__name__)
                return
            cont_past()


def _renode_mmio_setup(
    config: Any, backend: "HalBackend", outdir: str
) -> Optional[Any]:
    """Instantiate AvatarPeripheral bp handlers and register them with
    a TCP server that Renode's Python peripheral bridge scripts talk
    to. Returns the server (so the caller can stop it on shutdown) or
    None if no peripherals."""
    from halucinator.backends.renode_mmio import (
        RenodeMMIOServer, emit_repl_python_peripherals,
    )
    peripherals: List[Tuple[str, int, int]] = []
    instances: List[Tuple[int, AvatarPeripheral]] = []
    added: set = set()
    for intercept in config.intercepts:
        bp_cls = intercepts.get_bp_handler(intercept)
        if not issubclass(bp_cls.__class__, AvatarPeripheral):
            continue
        if bp_cls in added:
            continue
        added.add(bp_cls)
        name, addr, size, _ = bp_cls.get_mmio_info()
        # .repl identifiers must not start with a digit.
        repl_name = name if name and name[0].isalpha() else f"mmio_{addr:x}"
        peripherals.append((repl_name, addr, size))
        instances.append((addr, bp_cls))
        log.info("Adding Renode MMIO forwarding for %s "
                 "(name=%s addr=0x%x size=0x%x)",
                 bp_cls.__class__.__name__, repl_name, addr, size)
    if not peripherals:
        return None
    server = RenodeMMIOServer()
    port = server.start()
    for addr, bp_cls in instances:
        server.register(addr, bp_cls)
    extra_lines = emit_repl_python_peripherals(peripherals, outdir, port)
    # Attach the lines to the backend so _write_resc_script picks them up.
    backend._extra_repl_lines = extra_lines
    return server


def _emulate_with_renode_backend(
    config: Any,
    target_name: Optional[str],
    rx_port: int,
    tx_port: int,
    gdb_server_port: Optional[int] = None,
) -> None:
    """
    Direct-Renode path: spawn Antmicro Renode, generate a .resc from the
    config memories, drive register/memory/breakpoint access via GDB and
    machine setup via the Monitor TCP socket.
    """
    from halucinator.backends.hal_backend import MemoryRegion
    from halucinator.backends.renode_backend import (
        RenodeBackend, _ARCH_MAP as RENODE_ARCH_MAP,
    )

    arch = config.machine.arch
    if arch not in RENODE_ARCH_MAP:
        raise NotImplementedError(
            f"RenodeBackend has no mapping for arch={arch!r}. "
            f"Supported: {sorted(RENODE_ARCH_MAP.keys())!r}."
        )

    outdir = os.path.join("tmp", target_name)
    os.makedirs(os.path.join(outdir, "logs"), exist_ok=True)
    hal_stats.set_filename(outdir + "/stats.yaml")

    backend: "HalBackend" = RenodeBackend(arch=arch)
    # Stamp initial PC/SP into the .resc so Renode's CPU state matches
    # halucinator's expectation before the first continue - the GDB-level
    # register writes alone sometimes don't propagate to the CPU.
    backend.set_initial_state(
        pc=config.machine.entry_addr,
        sp=config.machine.init_sp,
    )
    # Renode's MappedMemory backs each region with host RAM, so a 512 MB
    # logger sink eats 512 MB of host RAM at startup and a region that
    # overlaps the ARMv7-M private peripheral bus (0xE0000000-0xE00FFFFF
    # where the NVIC lives) silently hangs Renode at platform-load.
    # Halucinator marks Python-emulated regions with
    # `emulate_required=True` (set when the YAML's `peripherals:` block
    # is parsed). For Renode we cap each such region to a stub size that
    # avoids both problems:
    #   * 256 MB if the region sits entirely below the PPB
    #     (covers e.g. STM32F4 peripherals at 0x40023800 RCC, GPIO etc.)
    #   * 4 KB if the original region would extend into / past the PPB
    #     (zephyr's logger2 region at 0xE0000000 - the firmware's data
    #     path is intercept-driven anyway, so 4 KB is enough sink).
    _RENODE_STUB_LARGE = 0x10000000   # 256 MB
    _RENODE_STUB_TINY = 0x1000         # 4 KB
    _PPB_BASE = 0xE0000000
    for memory in config.memories.values():
        size = memory.size
        if getattr(memory, "emulate_required", False):
            base = memory.base_addr
            if base >= _PPB_BASE or base + size > _PPB_BASE > base:
                cap = _RENODE_STUB_TINY
            else:
                cap = _RENODE_STUB_LARGE
            if size > cap:
                log.info(
                    "Capping emulated-peripheral region %s "
                    "(0x%x bytes -> 0x%x for Renode)",
                    memory.name, size, cap,
                )
                size = cap
        region = MemoryRegion(
            name=memory.name,
            base_addr=memory.base_addr,
            size=size,
            permissions=memory.permissions or "rwx",
            file=memory.file,
            qemu_name=memory.qemu_name,
        )
        log.info("Adding Memory: %s Addr: 0x%08x Size: 0x%08x",
                 memory.name, memory.base_addr, size)
        backend.add_memory_region(region)

    # Pre-register AvatarPeripheral-subclass bp handlers as Python
    # peripheral bridge entries so they show up in the generated .repl.
    mmio_server = _renode_mmio_setup(config, backend, outdir)

    backend.launch(script_dir=outdir)

    from types import SimpleNamespace
    backend.avatar = SimpleNamespace(output_directory=outdir, config=config)
    _wire_irq(backend, config)

    # Skip config.initialize_target: PC/SP are already baked into the
    # .resc via cpu PC / cpu SP (set by RenodeBackend.set_initial_state
    # above). Sending an additional GDB 'G' packet at this point writes
    # all registers including ones Renode's cortex-m stub doesn't expose,
    # which seems to silently clear software breakpoints we just set.

    for intercept in config.intercepts:
        if intercept.bp_addr is not None:
            log.info("Registering Intercept: %s", intercept)
            intercepts.register_bp_handler(backend, intercept)

    gdb_proxy = None
    if gdb_server_port is not None and gdb_server_port >= 0:
        from halucinator.backends.gdb_proxy import GdbProxy
        backend._gdb_user_paused = threading.Event()
        gdb_proxy = GdbProxy(
            gdb_server_port, backend,
            pause_cb=backend._gdb_user_paused.set,
            resume_cb=backend._gdb_user_paused.clear,
        )
        gdb_proxy.start()
        print(f"GDB proxy listening on :{gdb_server_port} "
              f"(forwards to Renode GDB stub)")

    periph_server.start(rx_port, tx_port, backend)
    periph_thread = threading.Thread(
        target=periph_server.run_server, daemon=True, name="periph_server"
    )
    periph_thread.start()

    def _shutdown() -> None:
        if gdb_proxy is not None:
            gdb_proxy.stop()
        if mmio_server is not None:
            mmio_server.stop()
        try:
            backend.shutdown()
        except Exception:  # noqa: BLE001
            pass
        periph_server.stop()

    signal.signal(signal.SIGINT, lambda *_: (_shutdown(), sys.exit(0)))
    log.info("Letting Renode Run")
    try:
        _qemu_backend_dispatch_loop(backend)  # same GDB-based loop
    except KeyboardInterrupt:
        pass
    finally:
        _shutdown()


def _emulate_with_ghidra_backend(
    config: Any,
    target_name: Optional[str],
    rx_port: int,
    tx_port: int,
) -> None:
    """
    In-process Ghidra PCode emulation via pyghidra. Slower than Unicorn
    but broader arch coverage since PCode runs any language Ghidra
    supports (ARM, AArch64, MIPS, PPC32/64, RISC-V, ...).
    """
    from halucinator.backends.hal_backend import MemoryRegion
    from halucinator.backends.ghidra_backend import (
        GhidraBackend, _LANGUAGE_MAP as GHIDRA_LANG_MAP,
    )

    arch = config.machine.arch
    if arch not in GHIDRA_LANG_MAP:
        raise NotImplementedError(
            f"GhidraBackend has no language mapping for arch={arch!r}. "
            f"Supported: {sorted(GHIDRA_LANG_MAP.keys())!r}."
        )

    outdir = os.path.join("tmp", target_name)
    os.makedirs(os.path.join(outdir, "logs"), exist_ok=True)
    hal_stats.set_filename(outdir + "/stats.yaml")

    backend: "HalBackend" = GhidraBackend(arch=arch)
    for memory in config.memories.values():
        region = MemoryRegion(
            name=memory.name,
            base_addr=memory.base_addr,
            size=memory.size,
            permissions=memory.permissions or "rwx",
            file=memory.file,
        )
        log.info("Adding Memory: %s Addr: 0x%08x Size: 0x%08x",
                 memory.name, memory.base_addr, memory.size)
        backend.add_memory_region(region)
    backend.init()

    from types import SimpleNamespace
    backend.avatar = SimpleNamespace(output_directory=outdir, config=config)
    _wire_irq(backend, config)

    if config.machine.entry_addr is not None:
        backend.regs.pc = config.machine.entry_addr
    if config.machine.init_sp is not None:
        backend.regs.sp = config.machine.init_sp

    for intercept in config.intercepts:
        if intercept.bp_addr is not None:
            log.info("Registering Intercept: %s", intercept)
            intercepts.register_bp_handler(backend, intercept)

    periph_server.start(rx_port, tx_port, backend)
    periph_thread = threading.Thread(
        target=periph_server.run_server, daemon=True, name="periph_server"
    )
    periph_thread.start()

    def _shutdown() -> None:
        try:
            backend.shutdown()
        except Exception:  # noqa: BLE001
            pass
        periph_server.stop()

    signal.signal(signal.SIGINT, lambda *_: (_shutdown(), sys.exit(0)))
    log.info("Letting Ghidra Run (direct backend)")
    try:
        _in_process_dispatch_loop(backend)  # same blocking-cont loop
    except KeyboardInterrupt:
        pass
    finally:
        _shutdown()


class DebugShell:
    """IPython-based interactive shell for halucinator debugging."""

    def __init__(self, debugger: Any, avatar: Avatar) -> None:
        self.debugger: Any = debugger
        self.avatar: Avatar = avatar

    def start_prompt(self) -> None:
        import IPython
        IPython.embed(header="HALucinator Debug Shell", colors="neutral")


def debug_shell(debugger: Any, avatar: Avatar, shutdown: bool) -> None:
    """
    Launch an interactive debug shell. If shutdown=True, call debugger.shutdown()
    immediately and return. Otherwise, start the peripheral server in a background
    thread and open an IPython shell.
    """
    if shutdown:
        debugger.shutdown()
        return

    t = threading.Thread(target=run_server, args=(avatar,))
    t.daemon = True
    t.start()

    shell = DebugShell(debugger, avatar)
    shell.start_prompt()


def run_server(avatar: Avatar) -> None:
    """Run the peripheral server until KeyboardInterrupt, then shut down avatar."""
    try:
        periph_server.run_server()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            periph_server.stop()
        except Exception:
            pass
        try:
            avatar.stop()
        except Exception:
            pass
        try:
            avatar.shutdown()
        except Exception:
            pass
        raise SystemExit(0)


def main() -> None:
    """
    Halucinator Main
    """
    parser = ArgumentParser()
    parser.add_argument(
        "-c",
        "--config",
        action="append",
        required=True,
        help="Config file(s) used to run emulation files are "
        "appended to each other with later files taking precedence",
    )
    parser.add_argument(
        "-s",
        "--symbols",
        action="append",
        default=[],
        help="CSV file with each row having symbol, first_addr, last_addr",
    )
    parser.add_argument(
        "--log_blocks",
        default=False,
        const=True,
        nargs="?",
        help="Enables QEMU's logging of basic blocks, "
        "options [irq, regs, exec, trace, trace-nochain]",
    )
    parser.add_argument(
        "--singlestep",
        default=False,
        const=True,
        nargs="?",
        help="Enables QEMU single stepping instructions",
    )
    parser.add_argument(
        "-n",
        "--name",
        default="HALucinator",
        help="Name of target for avatar, used for logging",
    )
    parser.add_argument(
        "-r",
        "--rx_port",
        default=5555,
        type=int,
        help="Port number to receive zmq messages for IO on",
    )
    parser.add_argument(
        "-t",
        "--tx_port",
        default=5556,
        type=int,
        help="Port number to send IO messages via zmq",
    )
    parser.add_argument("-p", "--gdb_port", default=1234, type=int, help="GDB_Port")
    parser.add_argument(
        "-d",
        "--gdb_server_port",
        default=None,
        type=int,
        help="Port to run GDB Server port",
    )
    parser.add_argument(
        "--gdb-server",
        type=int,
        nargs="?",
        const=3333,
        default=None,
        metavar="PORT",
        dest="gdb_server",
        help=(
            "Start GDB RSP server for external debuggers (default port: 3333). "
            "Alias for --gdb_server_port, kept for the halucinator-vscode "
            "extension and existing launch configs."
        ),
    )
    parser.add_argument(
        "--dap",
        type=int,
        nargs="?",
        const=34157,
        default=None,
        metavar="PORT",
        help="Start Debug Adapter Protocol server (default port: 34157)",
    )
    parser.add_argument(
        "--dap-bind",
        type=str,
        default="127.0.0.1",
        metavar="ADDR",
        dest="dap_bind",
        help=(
            "Interface for the DAP server to bind. Defaults to 127.0.0.1 "
            "(loopback-only) because no authentication is implemented. "
            "Use 0.0.0.0 to accept remote connections - only on trusted "
            "networks."
        ),
    )
    parser.add_argument(
        "-e", "--elf", default=None, help="Elf file, required to use recorder"
    )
    parser.add_argument(
        "--emulator",
        default=None,
        choices=["avatar2", "qemu", "libafl-qemu", "unicorn", "renode",
                 "ghidra"],
        help="Emulator backend to use (default: avatar2, or value from "
             "config emulator: key). 'libafl-qemu' picks the "
             "halucinator/libafl-qemu-bridge build via "
             "HALUCINATOR_QEMU_LIBAFL_*.",
    )
    parser.add_argument(
        "--print_qemu_command",
        action="store_true",
        default=None,
        help="Just print the QEMU Command",
    )
    parser.add_argument(
        "--snapshot-at",
        default=None,
        metavar="ADDR|SYMBOL",
        help="Run until PC reaches this address (0x… or decimal) or symbol, "
        "write a portable whole-machine snapshot, and exit. In-process "
        "backends only (--emulator unicorn). See doc/snapshot_restore.md",
    )
    parser.add_argument(
        "--snapshot-out",
        default=None,
        metavar="PATH",
        help="Where --snapshot-at writes the snapshot "
        "(default: tmp/<name>/snapshot.halsnap)",
    )
    parser.add_argument(
        "--snapshot-include-devices",
        action="store_true",
        default=False,
        help="Also capture external zmq device state in --snapshot-at "
        "(costs a ~1s collection window; off by default since most "
        "snapshots have no external devices)",
    )
    parser.add_argument(
        "--restore",
        default=None,
        metavar="PATH",
        help="Restore a .halsnap snapshot after setup, so execution resumes "
        "from the checkpoint instead of the reset vector. Use the same "
        "config files the snapshot was taken with",
    )
    parser.add_argument(
        "-q",
        "--qemu_args",
        nargs=argparse.REMAINDER,
        default=[],
        help="Additional arguments for QEMU",
    )

    args = parser.parse_args()

    # Build configuration
    config = hal_config.HalucinatorConfig()
    for conf_file in args.config:
        log.info("Parsing config file: %s", conf_file)
        config.add_yaml(conf_file)

    for csv_file in args.symbols:
        log.info("Parsing csv symbol file: %s", csv_file)
        config.add_csv_symbols(csv_file)

    if not config.prepare_and_validate():
        log.error("Config invalid")
        sys.exit(-1)

    if config.elf_program is not None:
        args.qemu_args.append(f"-device loader,file={config.elf_program.elf_filename}")

    qemu_args = None
    if args.qemu_args:
        qemu_args = " ".join(args.qemu_args)

    # emulator key can come from YAML config options or CLI
    emulator = getattr(args, "emulator", None) or config.options.get("emulator", "avatar2")

    # --gdb-server and -d/--gdb_server_port are two spellings of one setting.
    # --gdb-server wins when both are given; it's the explicit, newer spelling
    # and the one the halucinator-vscode extension emits.
    gdb_server_port = (
        args.gdb_server if args.gdb_server is not None else args.gdb_server_port
    )

    emulate_binary(
        config,
        args.name,
        args.log_blocks,
        args.rx_port,
        args.tx_port,
        elf_file=args.elf,
        gdb_port=args.gdb_port,
        singlestep=args.singlestep,
        qemu_args=qemu_args,
        gdb_server_port=gdb_server_port,
        dap_port=args.dap,
        dap_bind=args.dap_bind,
        print_qemu_command=args.print_qemu_command,
        emulator=emulator,
        snapshot_at=args.snapshot_at,
        snapshot_out=args.snapshot_out,
        snapshot_include_devices=args.snapshot_include_devices,
        restore=args.restore,
    )


if __name__ == "__main__":
    main()
