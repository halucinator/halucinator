# Rehosting determinism audit

**Question.** A canonical MMIO trace (`halucinator.util.trace_canon`) is only a
usable golden if the same firmware under the same backend produces the *same*
trace every run. Which inputs can make it differ run-to-run, and how do we pin
them?

**Verdict.** The recording substrate and the register-level run path are already
deterministic. Every remaining source of run-to-run nondeterminism lives in HLE
handlers, and all of the controllable ones now route through one seam
(`halucinator.util.conformance`) that is off by default and pins them under
`HAL_CONFORMANCE=1`. Proven end to end on a real emulated run (below).

---

## What is already deterministic

| Layer | Why it reproduces |
|---|---|
| **`RecordingPeripheral` / `AutoPeripheral`** (`peripheral_models/auto_model.py`) | The busy-wait breaker keys purely on `(pc, addr)` repeat/window counts; free-running counters step a fixed amount from the first read. No wall-clock input. `time.monotonic()` is used *only* to decide when to flush rows to SQLite — it never affects trace content or order. |
| **Register-level runs with counters pinned** | `HAL_AUTO_COUNTER_ADDRS` / `HAL_AUTO_COUNTER64_ADDRS` / `HAL_AUTO_STALL_*` already pin the one source that would otherwise vary in a pure MMIO run. |

## Sources of nondeterminism that reach the firmware

Each of these feeds a value into the firmware, so it changes control flow and
therefore the recorded MMIO sequence.

1. **Host wall-clock returned as guest time.**
   `bp_handlers/atmel_asf_v3/contiki.py` `clock_time()` returned
   `int((time.time() - start) * 128)` straight to firmware; same class in
   `generic/timer.py` and the ethernet/radio inter-frame timing in
   `atmel_asf_v3/*` and `peripheral_models/ieee802_15_4.py`. **High impact** for
   any time-scheduled firmware.
2. **Host entropy in guest state.**
   `bp_handlers/generic/heap_tracking.py` wrote a stack/heap canary cookie from
   an **unseeded** `random.randint(...)` into guest memory.
3. **Asynchronous interrupt delivery.**
   `peripheral_models/peripheral_server.py` drains IRQs on a daemon thread
   (`hal-irq-delivery`, via `inject_irq_deferred`); the injection lands at a
   **timing-dependent program counter**. **High impact** for interrupt-driven
   firmware. (The async path exists to dodge a QMP/GDB deadlock that an
   in-process backend does not have — see issue #31.)
4. **Live external I/O.** `bp_handlers/generic/socket_bridge.py`,
   `peripheral_models/tcp_stack.py` — real sockets are not reproducible at all.
5. **Set/dict-hash iteration order.** Any model iterating an unordered `set`
   varies with `PYTHONHASHSEED` unless pinned.

No conformance/virtual-time seam existed before this work: the existing knobs
covered only the `AutoPeripheral` counters, which is exactly why register-level
runs already reproduced and HLE runs did not.

## The seam: `halucinator.util.conformance`

Off by default; `HAL_CONFORMANCE=1` turns it on. Every accessor delegates to the
real source when off, so a normal run is byte-for-byte unchanged.

| Accessor | Off (default) | On (`HAL_CONFORMANCE=1`) |
|---|---|---|
| `time()` / `monotonic()` | real `time.*` | virtual clock: fixed step per call from a fixed epoch (or driven by `set_progress_source`, e.g. an instruction counter) |
| `rng()` | process-wide `random` | `random.Random` seeded from `HAL_CONFORMANCE_SEED` (default 0) |
| `sync_irq()` | `False` (async worker) | `True` — deliver on the calling thread at a deterministic PC |
| `check_external_io(what)` | no-op | raises `ConformanceViolation` — a conformance target must not depend on live input |
| `warn_if_unpinned(log)` | no-op | warns if `PYTHONHASHSEED` is not pinned (it is read at interpreter start, so cannot be set from inside) |

Knobs: `HAL_CONFORMANCE`, `HAL_CONFORMANCE_SEED`, `HAL_CONFORMANCE_TICK`. Run a
conformance target as:

```
HAL_CONFORMANCE=1 PYTHONHASHSEED=0 halucinator -c <target>.yaml ...
```

### Call sites wired through the seam

- `contiki.py` — `clock_time`/`clock_seconds` and `start_time` use
  `conformance.time()`.
- `heap_tracking.py` — canary cookie uses `conformance.rng()`.
- `peripheral_server.py` — `inject_irq_deferred` delivers synchronously when
  `conformance.sync_irq()`.

### Virtual-clock limitation

The default virtual clock advances **per clock-read call**. Two runs that read
the clock a different number of times (e.g. a different log level adds a
timestamp call) would diverge. The robust source is emulated progress;
`set_progress_source(fn)` lets a backend drive the clock from an instruction
counter instead. Wiring that into the backends is the one remaining follow-up
before HLE goldens on heavily time-dependent firmware.

## End-to-end proof

`test/pytest/util/test_trace_golden_e2e.py` boots the real
`multi_arch_irq/arm32` firmware under a live `UnicornBackend` with a real
`RecordingPeripheral` on the GIC window, under `HAL_CONFORMANCE=1`:

- two runs produce **byte-identical** canonical traces (11 events: 9 writes,
  2 reads from `gic_init`); and
- run #1 frozen as a golden, run #2 passes `check_against_golden` — the
  regression oracle, green on a real run.

## Remaining debt (named, not blocking)

- Drive the virtual clock from an instruction counter (`set_progress_source`) in
  the unicorn/qemu backends, for time-heavy firmware.
- `socket_bridge` / `tcp_stack` should call `check_external_io` at their connect
  points so a conformance target fails loudly rather than recording an
  irreproducible trace.
- Audit threaded peripheral models (`uart`, `at91`, `timer_model`) for off-thread
  `seq` assignment once they are used in a conformance target.
