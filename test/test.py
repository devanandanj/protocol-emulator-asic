# SPDX-License-Identifier: Apache-2.0
import os
import subprocess
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge, ReadOnly, NextTimeStep


PROGRAM = [
    0xC001, 0x1001, 0x1100, 0x2200, 0x4310,
    0xC281, 0x3281, 0xC381, 0xD381, 0x6003,
    0x5385, 0x5305, 0xC403, 0x840D, 0xC5AA,
    0x9500, 0xB300, 0xC701, 0xE570, 0xC700,
    0xE570, 0xA600, 0x7000,
]

# ----------------------------------------------------------------------------
def ensure_clock(dut):
    """Start a 10ns clock for this test.

    cocotb 2.x cancels background tasks at test end, so the Clock started in
    one @cocotb.test() does not survive into the next — every test must start
    its own.
    """
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())


# Host port commands and pins (see docs/architecture.md).
CMD_CTRL, CMD_PROG, CMD_TX, CMD_RX, CMD_IRQ = 1, 2, 3, 4, 5
SCK, MOSI, CS_N = 0b001, 0b010, 0b100
SCK_HALF = 4        # clocks per SCK half period: the port's clk/8 limit
STATUS_RUN, STATUS_IRQ, STATUS_TX_FULL, STATUS_RX_COUNT = 0x80, 0x40, 0x20, 0x1F


async def spi_xfer(dut, data):
    """One host-port frame, SPI mode 0. Returns the bytes seen on MISO."""
    dut.ui_in.value = 0
    await ClockCycles(dut.clk, SCK_HALF)
    received = []
    for byte in data:
        got = 0
        for i in range(7, -1, -1):
            mosi = MOSI if (byte >> i) & 1 else 0
            dut.ui_in.value = mosi
            await ClockCycles(dut.clk, SCK_HALF)
            got = (got << 1) | (int(dut.uo_out.value) & 1)
            dut.ui_in.value = mosi | SCK
            await ClockCycles(dut.clk, SCK_HALF)
        received.append(got)
    dut.ui_in.value = 0
    await ClockCycles(dut.clk, SCK_HALF)
    dut.ui_in.value = CS_N
    await ClockCycles(dut.clk, 4)
    return received


async def read_status(dut):
    return (await spi_xfer(dut, [0]))[0]


async def load_program(dut, words, addr=0):
    """Write program words through the host port. Core must be halted."""
    data = [CMD_PROG, addr]
    for w in words:
        data += [w & 0xFF, w >> 8]
    await spi_xfer(dut, data)


async def start_core(dut):
    """Set run, returning in the cycle run rises so cycle 1 is the next edge.

    The CTRL frame finishes in the background: run rises mid-frame, and
    waiting for the frame's end would miss the program's first cycles.
    """
    cocotb.start_soon(spi_xfer(dut, [CMD_CTRL, 1]))
    while True:
        await RisingEdge(dut.clk)
        await ReadOnly()
        if int(dut.user_project.core.run.value):
            return


@cocotb.test(skip=os.environ.get("GATES") != "yes")
async def test_gl_smoke(dut):
    """Gate-level smoke: load and run a program through the host port.

    Runs GL-only. The RTL introspection tests can't run against the
    flattened netlist, so this checks only the chip's pins: the program
    drives pin 0 high, and the status byte reports the core running.
    """
    ensure_clock(dut)
    await _do_reset(dut)
    await load_program(dut, [0x1001, 0x7001])   # SET pin 0, 1; JMP 1
    await spi_xfer(dut, [CMD_CTRL, 1])
    await ClockCycles(dut.clk, 20)
    assert int(dut.uio_oe.value) & 1
    assert int(dut.uio_out.value) & 1
    assert await read_status(dut) & STATUS_RUN


@cocotb.test(skip=os.environ.get("GATES") == "yes")
async def test_step3(dut):
    """SET drives pins, OUT drives from reg bit 0, IN samples pin_in into reg.

    Skipped in GATES=yes (gate-level sim): all assertions peek at internal
    signals (dut.user_project.core.pc, .regs, .rx_fifo, ...) that flatten
    away in the synthesized netlist. The GL smoke test above covers the
    netlist-executes signal.
    """
    ensure_clock(dut)
    await _do_reset(dut)

    # halted state
    assert int(dut.user_project.core.pc.value) == 0

    # Load program while halted, then set pin_in[3]=1 for IN/WAIT.
    await load_program(dut, PROGRAM)
    dut.uio_in.value = 0x08
    await start_core(dut)

    pc      = dut.user_project.core.pc
    regs    = dut.user_project.core.regs
    uio_out = dut.uio_out
    uio_oe  = dut.uio_oe

    # cycle 1: LDI r0, 0x01
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 1
    assert int(regs[0].value) == 0x01

    # cycle 2: SET pin 0, val 1  → uio_out[0]=1, uio_oe[0]=1
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 2
    assert  int(uio_out.value) & 0x01
    assert  int(uio_oe.value)  & 0x01

    # cycle 3: SET pin 1, val 0  → uio_out[1]=0, uio_oe[1]=1
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 3
    assert (int(uio_out.value) >> 1) & 0x01 == 0
    assert (int(uio_oe.value)  >> 1) & 0x01 == 1

    # cycle 4: OUT pin 2, r0  → uio_out[2]=1 (r0 bit 0), uio_oe[2]=1
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 4
    assert (int(uio_out.value) >> 2) & 0x01 == 1
    assert (int(uio_oe.value)  >> 2) & 0x01 == 1

    # cycle 5: IN pin 3, r1  → r1 bit 0 = pin_in[3] = uio_in[3] = 1
    #                          uio_oe[3] released (=0)
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 5
    assert int(regs[1].value) & 0x01 == 1
    assert (int(uio_oe.value) >> 3) & 0x01 == 0

    # cycle 6: LDI r2, 0x81
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 6
    assert int(regs[2].value) == 0x81

    # cycle 7: SHIFT r2, right, 1  → 0x81 >> 1 = 0x40 (bit 0 falls off)
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 7
    assert int(regs[2].value) == 0x40

    # cycle 8: LDI r3, 0x81
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 8
    assert int(regs[3].value) == 0x81

    # cycle 9: ROT r3, right, 1   → 0x81 rot-right 1 = 0xC0 (bit 0 wraps to bit 7)
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 9
    assert int(regs[3].value) == 0xC0

    # cycle 10: DELAY 3 issues. pc advances to 10, then 2 stall cycles follow.
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 10

    # cycles 11, 12: DELAY stalls — pc frozen at 10.
    for _ in range(2):
        await RisingEdge(dut.clk); await ReadOnly()
        assert int(pc.value) == 10

    # cycle 13: WAIT (val=1) — pin_in[3]=1 matches immediately, no stall.
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 11

    # cycle 14: WAIT (val=0) — no match; timeout=5 starts 4 more stall cycles.
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 12

    # cycles 15..18: WAIT stalls — pc frozen at 12.
    for _ in range(4):
        await RisingEdge(dut.clk); await ReadOnly()
        assert int(pc.value) == 12

    # cycle 19: LDI r4, 3
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 13
    assert int(regs[4].value) == 3

    # cycles 20, 21, 22: JCND r4, 13 — decrement-and-branch back to self.
    #   r4 walks 3→2→1→0. Each iteration pc stays at 13.
    for expected_r4 in [2, 1, 0]:
        await RisingEdge(dut.clk); await ReadOnly()
        assert int(pc.value) == 13
        assert int(regs[4].value) == expected_r4

    # cycle 23: JCND r4=0 falls through, pc → 14.
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 14

    core = dut.user_project.core

    # cycle 24: LDI r5, 0xAA
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 15
    assert int(regs[5].value) == 0xAA

    # cycle 25: PUSH r5 → rx_fifo[0]=0xAA, rx_count=1
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 16
    assert int(core.rx_count.value) == 1
    assert int(core.rx_fifo[0].value) == 0xAA

    # cycle 26: IRQ 3 → irq_lines bit 3 set
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 17
    assert int(core.irq_lines.value) & (1 << 3)

    # cycle 27: LDI r7, 1
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 18
    assert int(regs[7].value) == 1

    # cycle 28: OUT_OD pin 5, r7  (bit=1 → release pin 5)
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 19
    assert (int(uio_oe.value) >> 5) & 1 == 0

    # cycle 29: LDI r7, 0
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 20
    assert int(regs[7].value) == 0

    # cycle 30: OUT_OD pin 5, r7  (bit=0 → drive pin 5 low)
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 21
    assert (int(uio_out.value) >> 5) & 1 == 0
    assert (int(uio_oe.value)  >> 5) & 1 == 1

    # cycle 31: PULL r6 — TX FIFO empty, enters stall
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 22
    assert int(core.waiting_for_pull.value) == 1

    # cycle 32: still stalling
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 22
    assert int(core.waiting_for_pull.value) == 1

    # Host pushes a byte over SPI. Leave ReadOnly before driving signals.
    await NextTimeStep()
    cocotb.start_soon(spi_xfer(dut, [CMD_TX, 0xBE]))
    while True:
        await RisingEdge(dut.clk); await ReadOnly()
        if int(core.waiting_for_pull.value) == 0:
            break

    # PULL stall service loaded r6 = 0xBE
    assert int(pc.value) == 22
    assert int(regs[6].value) == 0xBE

    # Next cycle: JMP 0 executes — wrap back
    await RisingEdge(dut.clk); await ReadOnly()
    assert int(pc.value) == 0

    # The second pass pushes 0xAA again and parks at PULL. Drain over SPI,
    # one byte per frame: ending a frame must not pop a byte nobody read.
    await NextTimeStep()
    await ClockCycles(dut.clk, 60)
    assert int(core.waiting_for_pull.value) == 1
    status, byte = await spi_xfer(dut, [CMD_RX, 0])
    assert status & STATUS_RX_COUNT == 2
    assert status & STATUS_IRQ
    assert int(dut.uo_out.value) & 0b10
    assert byte == 0xAA
    status, byte = await spi_xfer(dut, [CMD_RX, 0])
    assert status & STATUS_RX_COUNT == 1
    assert byte == 0xAA
    assert await read_status(dut) & STATUS_RX_COUNT == 0

    # IRQ 3 reads back and clears.
    _, lo, hi = await spi_xfer(dut, [CMD_IRQ, 0, 0])
    assert (lo, hi) == (1 << 3, 0)
    assert not await read_status(dut) & STATUS_IRQ
    assert not int(dut.uo_out.value) & 0b10


@cocotb.test(skip=os.environ.get("GATES") == "yes")
async def test_sram_prog_mem(dut):
    """Code above the old 64-word limit, and PROG refused while running."""
    await NextTimeStep()
    ensure_clock(dut)
    await _do_reset(dut)
    core = dut.user_project.core

    # JMP 200; LDI r0,0x5A at 200; JMP 201 at 201.
    await load_program(dut, [0x70C8])
    await load_program(dut, [0xC05A, 0x70C9], addr=200)

    async def check_run():
        await start_core(dut)
        await RisingEdge(dut.clk); await ReadOnly()     # JMP 200
        assert int(core.pc.value) == 200
        await RisingEdge(dut.clk); await ReadOnly()     # LDI r0, 0x5A
        assert int(core.pc.value) == 201
        assert int(core.regs[0].value) == 0x5A
        for _ in range(2):                              # JMP 201 spins
            await RisingEdge(dut.clk); await ReadOnly()
            assert int(core.pc.value) == 201

    await check_run()

    # A write while running must be dropped: it would corrupt the fetch.
    await NextTimeStep()
    await ClockCycles(dut.clk, 20)      # let the CTRL frame finish
    await load_program(dut, [0xC011], addr=200)

    # Halt clears the core; restart must run the original program.
    await spi_xfer(dut, [CMD_CTRL, 0])
    assert int(core.pc.value) == 0
    assert int(core.regs[0].value) == 0
    await check_run()


@cocotb.test(skip=os.environ.get("GATES") == "yes")
async def test_host_port(dut):
    """TX full flag, overflow drop, and unknown commands."""
    await NextTimeStep()
    ensure_clock(dut)
    await _do_reset(dut)
    core = dut.user_project.core

    assert await read_status(dut) == 0

    # Unknown commands are NOPs: their data must not reach the TX FIFO.
    await spi_xfer(dut, [0xFB, 0x12])
    assert int(core.tx_count.value) == 0

    # 17 pushes: the 16th fills the FIFO, the 17th is dropped.
    replies = await spi_xfer(dut, [CMD_TX] + list(range(1, 18)))
    assert not replies[16] & STATUS_TX_FULL
    assert replies[17] & STATUS_TX_FULL
    assert int(core.tx_count.value) == 16

    # A frame cut short mid-byte must not commit anything.
    dut.ui_in.value = 0
    await ClockCycles(dut.clk, SCK_HALF)
    dut.ui_in.value = SCK
    await ClockCycles(dut.clk, SCK_HALF)
    dut.ui_in.value = CS_N
    await ClockCycles(dut.clk, 4)
    assert await read_status(dut) & STATUS_TX_FULL

    # The core pops what the host queued, in order, over a real run.
    # PULL r0; PUSH r0; JMP 0
    await load_program(dut, [0xA000, 0x9000, 0x7000])
    await spi_xfer(dut, [CMD_CTRL, 1])
    await ClockCycles(dut.clk, 60)
    replies = await spi_xfer(dut, [CMD_RX] + [0] * 16)
    assert replies[0] & STATUS_RX_COUNT == 16
    assert replies[1:] == list(range(1, 17))


# ============================================================================
# Lock-cracker demo. The chip runs lockprobe.hex: it forwards a guess to a
# target lock and times, to the cycle, how long the target takes to answer.
# The target bails at the first wrong byte, so a correct byte makes the answer
# arrive later. The host search below recovers the secret one byte at a time
# from that timing alone -- a side channel only the chip's cycle-exact stopwatch
# can see. GCLK = pin 0, GDAT = pin 1, DONE = pin 2.

_LOCK_GCLK, _LOCK_GDAT, _LOCK_DONE = 0, 1, 2


async def _lock_target(dut, secret, base, step):
    """Far-end lock. Reads guesses off the chip's pins and answers after a
    delay that grows with the number of correct leading bytes."""
    L = len(secret)
    prev_gclk = 0
    while True:
        # Collect one guess: L bytes, 8 bits each, LSB first, sampled on GCLK.
        got, cur, nbits = [], 0, 0
        while len(got) < L:
            await RisingEdge(dut.clk)
            await ReadOnly()
            out = int(dut.uio_out.value)
            gclk = (out >> _LOCK_GCLK) & 1
            if gclk and not prev_gclk:
                cur = (cur >> 1) | (((out >> _LOCK_GDAT) & 1) << 7)
                nbits += 1
                if nbits == 8:
                    got.append(cur)
                    cur, nbits = 0, 0
            prev_gclk = gclk

        correct = 0
        for g, s in zip(got, secret):
            if g != s:
                break
            correct += 1

        await ClockCycles(dut.clk, base + step * correct)
        await NextTimeStep()
        dut.uio_in.value = 1 << _LOCK_DONE          # DONE high
        await ClockCycles(dut.clk, 8)               # hold long enough to sample
        await NextTimeStep()
        dut.uio_in.value = 0                        # drop before the next guess
        prev_gclk = 0


async def _probe_once(dut, guess):
    """Send one guess, wait for the chip's two timing bytes, return elapsed."""
    await spi_xfer(dut, [CMD_TX, len(guess)] + list(guess))
    for _ in range(4000):                           # bounded wait for the answer
        if ((await read_status(dut)) & STATUS_RX_COUNT) >= 2:
            break
        await ClockCycles(dut.clk, 20)
    _, t0, t1 = await spi_xfer(dut, [CMD_RX, 0, 0])
    return (t1 - t0) & 0xFF


@cocotb.test(skip=os.environ.get("GATES") == "yes")
async def test_lockcrack(dut):
    """The chip's timing leak lets the host recover an unknown secret."""
    await NextTimeStep()
    ensure_clock(dut)
    await _do_reset(dut)

    secret = [0x53, 0x45, 0x43]                     # "SEC"
    alphabet = [0x00, 0x43, 0x45, 0x53]             # candidates tried per byte
    base, step = 10, 6

    await load_program(dut, _load_hex(_REPO_ROOT / "programs" / "lockprobe.hex"))
    cocotb.start_soon(_lock_target(dut, secret, base, step))
    await start_core(dut)
    await NextTimeStep()                            # leave the ReadOnly phase

    recovered = []
    for pos in range(len(secret)):
        best_c, best_t = None, -1
        for c in alphabet:
            guess = recovered + [c] + [0] * (len(secret) - pos - 1)
            t = await _probe_once(dut, guess)
            if t > best_t:
                best_t, best_c = t, c
        recovered.append(best_c)
        dut._log.info(f"lockcrack: recovered {bytes(recovered)!r} "
                      f"(byte {pos} = 0x{best_c:02x}, {best_t} cycles)")

    assert recovered == secret, f"recovered {recovered}, secret {secret}"
    dut._log.info(f"lockcrack: cracked the lock -> {bytes(recovered)!r}")


# ============================================================================
# Phase 3 — per-protocol RTL vs C++ golden-trace verification.
# ============================================================================

_TEST_DIR   = Path(__file__).resolve().parent
_REPO_ROOT  = _TEST_DIR.parent
_TRACE_DIR  = _TEST_DIR / "traces"


def _find_pemu_sim():
    """Locate the built pemu_sim binary. Container build first, then CLion.

    Filter .exe on POSIX: the Windows workspace is often bind-mounted into the
    Linux container, so a CLion-built `pemu_sim.exe` looks present but fails
    to exec (FileNotFoundError from the ELF loader hitting a PE file).
    """
    env = os.environ.get("PEMU_SIM")
    if env and Path(env).exists():
        return Path(env)
    candidates = [
        _REPO_ROOT / "build" / "pemu_sim",
        _REPO_ROOT / "build" / "model" / "pemu_sim",
        _REPO_ROOT / "cmake-build-debug" / "model" / "pemu_sim",
        _REPO_ROOT / "cmake-build-debug" / "model" / "pemu_sim.exe",
    ]
    if os.name != "nt":
        candidates = [c for c in candidates if not str(c).endswith(".exe")]
    for p in candidates:
        if p.exists():
            return p
    return None


def _load_hex(path):
    words = []
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            words.append(int(line, 16))
    return words


def _load_trace(path):
    """Parse pemu_sim's TSV trace into a list of dicts, one per cycle row."""
    rows = []
    for line in Path(path).read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        p = line.split("\t")
        rows.append({
            "cycle":   int(p[0]),
            "pc":      int(p[1]),
            "regs":    [int(p[2 + i]) for i in range(8)],
            "pin_out": int(p[10]),
            "pin_oe":  int(p[11]),
        })
    return rows


def _gen_golden(hex_path, trace_path, cycles, tx_bytes=None, pin_events=None):
    binary = _find_pemu_sim()
    if binary is None:
        raise RuntimeError(
            "pemu_sim not found. Build the C++ model first (cmake --build build "
            "or set $PEMU_SIM to its path)."
        )
    cmd = [str(binary), str(hex_path), str(trace_path), str(cycles)]
    if tx_bytes:
        cmd.append("--tx=" + ",".join(f"0x{b:02x}" for b in tx_bytes))
    if pin_events:
        cmd.append("--pin-events=" +
                   ",".join(f"{c}:0x{m:x}" for c, m in pin_events))
    subprocess.check_call(cmd)


async def _do_reset(dut, initial_pin_mask=0):
    # Previous test/protocol may have left us in the ReadOnly phase (signal
    # writes are forbidden there); step out before touching any inputs.
    await NextTimeStep()
    dut.ena.value = 1
    dut.ui_in.value = CS_N
    dut.uio_in.value = initial_pin_mask & 0xFF
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 2)


async def _run_protocol(dut, name, hex_path, cycles,
                        tx_bytes=None, pin_events=None, rx_expect=None,
                        irq_expect=None):
    """Diff RTL against pemu_sim's golden trace cycle-for-cycle."""
    dut._log.info(f"=== protocol: {name} ({cycles} cycles) ===")

    words = _load_hex(hex_path)
    events = {c: m for c, m in (pin_events or [])}
    initial_mask = events.pop(0, 0)

    # Golden trace was pre-generated at import time. Reading only — no subprocess
    # here, because a blocking Python call inside a cocotb coroutine causes
    # icarus to exit ("Simulator shut down prematurely").
    trace_path = _TRACE_DIR / f"{name}.trace.tsv"
    if not trace_path.exists():
        raise RuntimeError(
            f"Missing golden trace {trace_path}. Check that pemu_sim is built "
            f"and _PROTOCOLS at the bottom of test.py names {name!r}."
        )
    golden = _load_trace(trace_path)

    await _do_reset(dut, initial_pin_mask=initial_mask)
    await load_program(dut, words)
    if tx_bytes:
        await spi_xfer(dut, [CMD_TX] + tx_bytes)

    core = dut.user_project.core
    await start_core(dut)

    for i in range(cycles):
        cyc = i + 1
        if cyc in events:
            # Prior iter's `await ReadOnly()` leaves us in the ReadOnly phase;
            # step out before writing signals.
            await NextTimeStep()
            dut.uio_in.value = events[cyc] & 0xFF
        await RisingEdge(dut.clk)
        await ReadOnly()

        g = golden[cyc]
        rtl_pc      = int(core.pc.value)
        rtl_out8    = int(dut.uio_out.value)
        rtl_oe8     = int(dut.uio_oe.value)
        rtl_regs    = [int(core.regs[j].value) for j in range(8)]
        exp_out8    = g["pin_out"] & 0xFF
        exp_oe8     = g["pin_oe"]  & 0xFF
        if (rtl_pc != g["pc"] or rtl_out8 != exp_out8
                or rtl_oe8 != exp_oe8 or rtl_regs != g["regs"]):
            raise AssertionError(
                f"{name} mismatch at cycle {cyc}:\n"
                f"  golden pc={g['pc']:3d} regs={g['regs']} "
                f"out=0x{exp_out8:02x} oe=0x{exp_oe8:02x}\n"
                f"  rtl    pc={rtl_pc:3d} regs={rtl_regs} "
                f"out=0x{rtl_out8:02x} oe=0x{rtl_oe8:02x}"
            )

    if rx_expect:
        # The byte must reach the host through the pins, IRQ line included.
        await NextTimeStep()
        assert int(dut.uo_out.value) & 0b10
        replies = await spi_xfer(dut, [CMD_RX] + [0] * len(rx_expect))
        assert replies[1:] == rx_expect, f"{name}: host read {replies[1:]}"
    if irq_expect is not None:
        await NextTimeStep()
        _, lo, hi = await spi_xfer(dut, [CMD_IRQ, 0, 0])
        assert lo | hi << 8 == irq_expect, f"{name}: irq {lo | hi << 8:#x}"

    dut._log.info(f"{name}: {cycles} cycles match")


def _uart_rx_events(byte, start_cycle=10, bit_period=434, rx_pin=3):
    """Schedule pin_in transitions for one 8N1 UART frame on rx_pin.

    Idle high at cycle 0, start bit (low) at start_cycle, then 8 data bits
    LSB-first spaced bit_period apart, then a stop bit (high).
    """
    idle = 1 << rx_pin
    events = [(0, idle), (start_cycle, 0)]
    for i in range(8):
        bit = (byte >> i) & 1
        events.append((start_cycle + bit_period * (i + 1), idle if bit else 0))
    events.append((start_cycle + bit_period * 9, idle))
    return events

def _ps2_events(frames, half=250, clk_pin=5, data_pin=6):
    """Far-end PS/2 device. Returns (pin events, end cycle).

    frames is a list of (byte, parity_ok, stop_ok). DATA changes while CLK is
    high and CLK falls mid-bit. half is the CLK half period in core cycles,
    far below a real device's ~2000: the program is paced by CLK, so a faster
    clock exercises the same logic in a shorter simulation.
    """
    clk, data = 1 << clk_pin, 1 << data_pin
    idle = clk | data
    events = [(0, idle)]
    t = 10
    for byte, parity_ok, stop_ok in frames:
        parity = (bin(byte).count("1") + 1) & 1
        if not parity_ok:
            parity ^= 1
        bits = [0] + [(byte >> i) & 1 for i in range(8)] + [parity, int(stop_ok)]
        for bit in bits:
            level = data if bit else 0
            events.append((t, clk | level))
            events.append((t + half // 2, level))
            events.append((t + half // 2 + half, clk | level))
            t += 2 * half
        events.append((t, idle))
        t += 4 * half
    return events, t


_PS2_EVENTS, _PS2_CYCLES = _ps2_events([
    (0xA5, True, True),
    (0x3C, False, True),    # bad parity: dropped, IRQ 1
    (0x00, True, True),
    (0xFF, True, False),    # bad stop bit: dropped, IRQ 1
    (0x5A, True, True),
])

# IEEE 1149.1 TAP state machine: state -> (next if TMS=0, next if TMS=1).
_TAP_NEXT = {
    "RESET":    ("IDLE",     "RESET"),
    "IDLE":     ("IDLE",     "SEL_DR"),
    "SEL_DR":   ("CAP_DR",   "SEL_IR"),
    "CAP_DR":   ("SH_DR",    "EX1_DR"),
    "SH_DR":    ("SH_DR",    "EX1_DR"),
    "EX1_DR":   ("PAUSE_DR", "UPD_DR"),
    "PAUSE_DR": ("PAUSE_DR", "EX2_DR"),
    "EX2_DR":   ("SH_DR",    "UPD_DR"),
    "UPD_DR":   ("IDLE",     "SEL_DR"),
    "SEL_IR":   ("CAP_IR",   "RESET"),
    "CAP_IR":   ("SH_IR",    "EX1_IR"),
    "SH_IR":    ("SH_IR",    "EX1_IR"),
    "EX1_IR":   ("PAUSE_IR", "UPD_IR"),
    "PAUSE_IR": ("PAUSE_IR", "EX2_IR"),
    "EX2_IR":   ("SH_IR",    "UPD_IR"),
    "UPD_IR":   ("IDLE",     "SEL_DR"),
}
_JTAG_IDCODE = 0x1BEEF0A3
_IR_IDCODE, _IR_BYPASS, _IR_LEN = 0b1110, 0b1111, 4


class _Tap:
    """Far-end JTAG device with IDCODE and BYPASS instructions."""

    def __init__(self):
        self.state = "IDLE"     # not RESET: the host must get it there with TMS
        self.ir = _IR_IDCODE
        self.ir_sr = 0
        self.dr = 0
        self.dr_len = 1

    def rising(self, tms, tdi):
        st = self.state
        if st == "RESET":
            self.ir = _IR_IDCODE
        elif st == "CAP_DR":
            idcode = self.ir == _IR_IDCODE
            self.dr, self.dr_len = (_JTAG_IDCODE, 32) if idcode else (0, 1)
        elif st == "SH_DR":
            self.dr = (self.dr >> 1) | (tdi << (self.dr_len - 1))
        elif st == "CAP_IR":
            self.ir_sr = 0b0001
        elif st == "SH_IR":
            self.ir_sr = (self.ir_sr >> 1) | (tdi << (_IR_LEN - 1))
        elif st == "UPD_IR":
            self.ir = self.ir_sr
        self.state = _TAP_NEXT[st][tms]

    def tdo(self):
        if self.state == "SH_DR":
            return self.dr & 1
        if self.state == "SH_IR":
            return self.ir_sr & 1
        return 0


def _jtag_events(trace, tck=0, tms=1, tdi=2, tdo=3):
    """Run a TAP against a trace's pin waveform. Returns TDO pin events.

    TCK does not depend on TDO, so a run with no pin events gives the real
    waveform. TDO changes on the falling edge, seen by the chip a cycle later.
    """
    tap = _Tap()
    events = []
    level = 0
    prev = 0
    for row in trace:
        out = row["pin_out"]
        clk = (out >> tck) & 1
        if clk and not prev:
            tap.rising((out >> tms) & 1, (out >> tdi) & 1)
        elif prev and not clk and tap.tdo() != level:
            level = tap.tdo()
            events.append((row["cycle"] + 1, level << tdo))
        prev = clk
    return events


def _jtag_chunks(bits):
    """Pack (tms, tdi) pairs into the program's {TMS, TDI} chunk stream."""
    bits = bits + [(0, 0)] * (-len(bits) % 8)
    stream = []
    for i in range(0, len(bits), 8):
        stream.append(sum(b[0] << k for k, b in enumerate(bits[i:i + 8])))
        stream.append(sum(b[1] << k for k, b in enumerate(bits[i:i + 8])))
    return stream


def _tms(*seq):
    return [(t, 0) for t in seq]


_JTAG_TO_SHIFT_DR = _tms(1, 0, 0)
_JTAG_RESET_TO_IDLE = _tms(1, 1, 1, 1, 1, 0)

# Read IDCODE: the first bit returns on TCK 9, right after reaching Shift-DR.
_JTAG_IDCODE_BITS = (_JTAG_RESET_TO_IDLE + _JTAG_TO_SHIFT_DR +
                     _tms(*[0] * 31, 1) + _tms(1, 0))
_JTAG_IDCODE_RX = list((_JTAG_IDCODE << 9).to_bytes(6, "little"))

# Load BYPASS, then shift a pattern through its one-bit register. The IR
# capture value's 1 returns on TCK 10; the pattern returns from TCK 20, one
# clock late, and its top bit is left behind in the register.
_JTAG_PATTERN = 0xA5
_JTAG_BYPASS_BITS = (
    _JTAG_RESET_TO_IDLE + _tms(1, 1, 0, 0) +
    [(0, 1), (0, 1), (0, 1), (1, 1)] + _tms(1, 0) + _JTAG_TO_SHIFT_DR +
    [(int(i == 7), (_JTAG_PATTERN >> i) & 1) for i in range(8)] + _tms(1, 0))
_JTAG_BYPASS_RX = list(((1 << 10) | ((_JTAG_PATTERN & 0x7F) << 20)).to_bytes(4, "little"))


def _jtag_protocol(name, bits, rx_expect):
    """Build a _PROTOCOLS entry, using a first model run to drive the TAP."""
    hex_path = _REPO_ROOT / "programs" / "jtag.hex"
    cycles = 60 * len(bits) + 200
    tx_bytes = _jtag_chunks(bits)
    probe = _TRACE_DIR / f"{name}.probe.tsv"
    _gen_golden(hex_path, probe, cycles, tx_bytes=tx_bytes)
    events = _jtag_events(_load_trace(probe))
    return (name, hex_path, cycles, tx_bytes, events, rx_expect, 0b1)


_SWD_IDCODE = 0x2BA01477
_SWD_ACK_OK, _SWD_ACK_WAIT = 0b001, 0b010


def _swd_request(ap, rnw, addr):
    a2, a3 = (addr >> 2) & 1, (addr >> 3) & 1
    bits = [1, ap, rnw, a2, a3, ap ^ rnw ^ a2 ^ a3, 0, 1]
    return sum(b << i for i, b in enumerate(bits))


def _parity(value):
    return bin(value).count("1") & 1


class _SwdTarget:
    """Far-end SWD target: DP registers, line reset, WAIT and bad parity.

    script holds what to do on each coming SWCLK rising edge: a bit to drive,
    None to release SWDIO, "skip" for a turnaround, or "sample" for write data.
    """

    def __init__(self, waits=0, bad_read_parity=False):
        self.regs = {0x0: _SWD_IDCODE}
        self.waits = waits
        self.bad_read_parity = bad_read_parity
        self.errors = []
        self.ones = 0
        self.active = False     # needs a line reset first
        self.armed = False      # needs a low bit after the reset
        self.request = []
        self.script = []
        self.write_bits = []
        self.write_addr = 0
        self.drive = None

    def rising(self, host):
        """host is the SWDIO bit the chip drives, or None if released."""
        if self.script:
            step = self.script.pop(0)
            if step != "sample" and host is not None:
                self.errors.append("chip drove SWDIO during the target's turn")
            if step == "sample":
                self.write_bits.append(host)
                if len(self.write_bits) == 33:
                    self._finish_write()
            elif step != "skip":
                self.drive = step
            return

        self.ones = self.ones + 1 if host == 1 else 0
        if self.ones >= 50:
            self.active, self.armed, self.request = True, False, []
            return
        if not self.active:
            return
        if not self.armed:
            self.armed = host == 0
            return
        if self.request or host == 1:
            self.request.append(host)
        if len(self.request) == 8:
            self._decode(self.request)
            self.request = []

    def _decode(self, bits):
        start, ap, rnw, a2, a3, parity, stop, park = bits
        if None in bits or (start, stop, park) != (1, 0, 1):
            self.errors.append(f"bad request framing {bits}")
            return
        if ap ^ rnw ^ a2 ^ a3 != parity:
            self.errors.append(f"bad request parity {bits}")
            return
        addr = a2 << 2 | a3 << 3
        if self.waits:
            self.waits -= 1
            ack = _SWD_ACK_WAIT
        else:
            ack = _SWD_ACK_OK
        steps = [(ack >> i) & 1 for i in range(3)]
        if ack != _SWD_ACK_OK:
            steps += [None, "skip"]
        elif rnw:
            value = self.regs.get(addr, 0)
            parity = _parity(value) ^ int(self.bad_read_parity)
            steps += [(value >> i) & 1 for i in range(32)]
            steps += [parity, None, "skip"]
        else:
            self.write_bits = []
            self.write_addr = addr
            steps += [None, "skip"] + ["sample"] * 33
        self.script = steps

    def _finish_write(self):
        bits = self.write_bits
        if None in bits:
            self.errors.append("host released SWDIO during write data")
            return
        value = sum(b << i for i, b in enumerate(bits[:32]))
        if _parity(value) != bits[32]:
            self.errors.append("bad write parity")
        self.regs[self.write_addr] = value

    def events(self, trace, swclk=0, swdio=1):
        """Replay a trace. Returns the SWDIO pin events the target causes."""
        pullup = 1 << swdio
        result = [(0, pullup)]
        level = 1
        prev = 0
        for row in trace:
            clk = (row["pin_out"] >> swclk) & 1
            if clk and not prev:
                driven = (row["pin_oe"] >> swdio) & 1
                self.rising((row["pin_out"] >> swdio) & 1 if driven else None)
                now = 1 if self.drive is None else self.drive
                if now != level:
                    level = now
                    result.append((row["cycle"] + 1, level << swdio))
            prev = clk
        return result


def _swd_protocol(name, tx_bytes, cycles, rx_expect, irq_expect, **target_args):
    """Build a _PROTOCOLS entry. The target's replies steer the chip's path,
    so run the model and replay the target until the pin events settle. Each
    pass is right up to one more decision: replies depend only on the past.
    """
    hex_path = _REPO_ROOT / "programs" / "swd.hex"
    probe = _TRACE_DIR / f"{name}.probe.tsv"
    events = [(0, 1 << 1)]
    for _ in range(20):
        _gen_golden(hex_path, probe, cycles, tx_bytes=tx_bytes, pin_events=events)
        target = _SwdTarget(**target_args)
        settled = target.events(_load_trace(probe))
        if settled == events:
            break
        events = settled
    else:
        raise RuntimeError(f"{name}: SWD target replay did not settle")
    if target.errors:
        raise AssertionError(f"{name}: SWD target saw {target.errors}")
    return (name, hex_path, cycles, tx_bytes, events, rx_expect, irq_expect)


_SWD_LINE_RESET = 0x00
_SWD_READ_ID = _swd_request(0, 1, 0x0)
_SWD_WRITE_SEL = _swd_request(0, 0, 0x8)
_SWD_READ_SEL = _swd_request(0, 1, 0x8)
_SWD_WORD = 0xCAFE1235     # odd parity: a parity bit stuck at 0 must fail
_SWD_OK, _SWD_WAIT = 0x20, 0x40
_SWD_ID_BYTES = list(_SWD_IDCODE.to_bytes(4, "little"))
_SWD_WORD_BYTES = list(_SWD_WORD.to_bytes(4, "little"))

# ---- CAN 2.0A transmit: the host builds the frame, the chip does the bit layer.
# The host computes CRC-15 and the logical SOF..CRC bit sequence; the chip adds
# cycle-exact timing, the open-drain wired-AND bus, bit-stuffing, the un-stuffed
# trailer, and senses the ACK bit. An independent receiver here de-stuffs the
# chip's waveform and checks the CRC, so the program isn't graded against itself.
_CAN_BUS = 0
_CAN_IN_ADDR = 56        # 'in 0, r3' samples the ACK slot in can_tx.hex


def _can_crc15(bits):
    c = 0
    for b in bits:
        n = b ^ ((c >> 14) & 1)
        c = (c << 1) & 0x7FFF
        if n:
            c ^= 0x4599
    return c


def _can_frame_bits(can_id, data):
    """Logical (un-stuffed) SOF..CRC bit sequence of a standard data frame."""
    bits = [0]                                              # SOF
    bits += [(can_id >> i) & 1 for i in range(10, -1, -1)]  # 11-bit identifier
    bits += [0, 0, 0]                                       # RTR, IDE, r0
    bits += [(len(data) >> i) & 1 for i in range(3, -1, -1)]  # DLC
    for by in data:
        bits += [(by >> i) & 1 for i in range(7, -1, -1)]
    crc = _can_crc15(bits)
    bits += [(crc >> i) & 1 for i in range(14, -1, -1)]     # CRC-15
    return bits


def _can_pack(bits):
    """Pack bits MSB-first into bytes (last byte left-aligned, low-padded)."""
    out = []
    for i in range(0, len(bits), 8):
        chunk = bits[i:i + 8]
        chunk += [0] * (8 - len(chunk))
        out.append(int("".join(map(str, chunk)), 2))
    return len(bits), out


def _can_destuff(bits, n):
    out, run, prev, i = [], 0, None, 0
    while len(out) < n and i < len(bits):
        b = bits[i]
        i += 1
        out.append(b)
        if b == prev:
            run += 1
        else:
            run, prev = 1, b
        if run == 5 and len(out) < n and i < len(bits):
            prev, run = bits[i], 1          # drop the inserted stuff bit
            i += 1
    return out


def _can_decode(trace, nlogical, bus=_CAN_BUS):
    """Far-end CAN receiver: recover the logical frame from the chip's
    open-drain waveform (dominant = driven low) and return (bits, crc_ok)."""
    import statistics
    level = [0 if ((r["pin_oe"] >> bus) & 1 and not (r["pin_out"] >> bus) & 1)
             else 1 for r in trace]
    first = next(i for i, v in enumerate(level) if v == 0)   # SOF edge
    runs, i = [], first
    while i < len(level):
        j = i
        while j < len(level) and level[j] == level[i]:
            j += 1
        runs.append((j - i, level[i]))
        i = j
    base = min(r for r, _ in runs)
    T = statistics.median(r for r, _ in runs if r < 1.5 * base)  # one-bit slot
    stuffed = []
    for length, lvl in runs:
        stuffed += [lvl] * max(1, round(length / T))
    logical = _can_destuff(stuffed, nlogical)
    body, crc_bits = logical[:nlogical - 15], logical[nlogical - 15:nlogical]
    crc_rx = sum(b << (14 - k) for k, b in enumerate(crc_bits))
    return logical, (len(logical) == nlogical and _can_crc15(body) == crc_rx)


_CAN_EXPECT = {}     # name -> (logical bits, nbits) for the decode check


def _can_protocol(name, can_id, data, cycles, ack):
    """Build a _PROTOCOLS entry. The chip samples the ACK slot once (the 'in'
    at _CAN_IN_ADDR); for an ACK the far end pulls the bus dominant across it."""
    hex_path = _REPO_ROOT / "programs" / "can_tx.hex"
    logical = _can_frame_bits(can_id, data)
    nbits, packed = _can_pack(logical)
    tx = [nbits] + packed
    recessive = 1 << _CAN_BUS
    events = [(0, recessive)]                       # bus idle: recessive
    if ack:
        probe = _TRACE_DIR / f"{name}.probe.tsv"
        _gen_golden(hex_path, probe, cycles, tx_bytes=tx, pin_events=events)
        # pc sits at the IN's address through the preceding DELAY stall; the IN
        # samples the bus at the last such cycle (through the 2-flop sync).
        sample = [r["cycle"] for r in _load_trace(probe) if r["pc"] == _CAN_IN_ADDR]
        if not sample:
            raise RuntimeError(f"{name}: never reached the ACK sample")
        c = sample[-1]
        events += [(c - 4, 0), (c + 4, recessive)]  # far end acknowledges
    _CAN_EXPECT[name] = (logical, nbits)
    rx_expect = [0] if ack else [1]                 # ACK bit: 0 = acked
    irq_expect = 0b01 if ack else 0b10              # IRQ0 acked, IRQ1 no ack
    return (name, hex_path, cycles, tx, events, rx_expect, irq_expect)


# ---- Constrained-random programs. A random *valid* program is run on both the
# C++ model and the RTL and compared cycle-for-cycle, closing the gap that every
# program was hand-written. The generator avoids the few instructions that can
# stall forever or throw in the model --- PULL on an empty FIFO, PUSH on a full
# one, WAIT with no timeout, and the reserved 0xF sub-ops --- so every program
# runs cleanly to the cycle budget. A fixed seed makes the set reproducible.
import random as _random

_RAND_SEED, _RAND_COUNT, _RAND_LEN, _RAND_CYCLES = 0x50454D55, 10, 24, 300


def _rand_word(rng, length):
    r = lambda: rng.randint(0, 7)            # register 0..7
    p = lambda: rng.randint(0, 7)            # pin 0..7
    a = lambda: rng.randint(0, length - 1)   # in-range jump target
    builders = [
        lambda: 0x0000,                                         # NOP
        lambda: 0xC000 | (r() << 8) | rng.randint(0, 255),      # LDI
        lambda: 0x1000 | (p() << 8) | rng.randint(0, 255),      # SET
        lambda: 0x2000 | (p() << 8) | (r() << 4),               # OUT
        lambda: 0x4000 | (p() << 8) | (r() << 4),               # IN
        lambda: 0x3000 | (r() << 8) | (rng.randint(0, 1) << 7) | rng.randint(0, 8),  # SHIFT
        lambda: 0xD000 | (r() << 8) | (rng.randint(0, 1) << 7) | rng.randint(0, 8),  # ROT
        lambda: 0xE000 | (p() << 8) | (r() << 4),               # OUT_OD
        lambda: 0xB000 | (rng.randint(0, 15) << 8),             # IRQ
        lambda: 0x6000 | rng.randint(1, 8),                     # DELAY (small)
        lambda: 0xF000 | (rng.randint(0, 7) << 8) | (r() << 4) | r(),  # EXT, sub 0..7
        lambda: 0x8000 | (r() << 8) | (a() & 0xFF),             # JCND
        lambda: 0x7000 | a(),                                   # JMP
    ]
    weights = [2, 4, 3, 3, 3, 3, 3, 2, 1, 2, 4, 1, 1]           # jumps rare
    return rng.choices(builders, weights=weights, k=1)[0]()


def _rand_programs():
    """Write _RAND_COUNT random programs to hex files; return _PROTOCOLS rows."""
    rng = _random.Random(_RAND_SEED)
    rows = []
    for i in range(_RAND_COUNT):
        prog = [_rand_word(rng, _RAND_LEN) for _ in range(_RAND_LEN)]
        prog[-1] = 0x7000 | (_RAND_LEN - 1)   # park: JMP-to-self so pc can't run off the end
        hexp = _TRACE_DIR / f"rand_{i}.hex"
        hexp.write_text("".join(f"{w:04x}\n" for w in prog))
        rows.append((f"rand_{i}", hexp, _RAND_CYCLES, None, None, None, None))
    return rows


# Protocol configs:
# (name, hex-file, cycles, tx-bytes, pin-events, rx-expect, irq-expect)
_PROTOCOLS = [
    ("uart_tx",   _REPO_ROOT / "programs" / "uart_tx.hex",    500, [0x55], None, None, None),
    ("spi",       _REPO_ROOT / "programs" / "spi.hex",        400, [0xA5], None, None, None),
    ("i2c_write", _REPO_ROOT / "programs" / "i2c_write.hex", 1000, [0xA0], [(0, 0x18)], None, None),
    ("ext_test",  _REPO_ROOT / "programs" / "ext_test.hex",     80, None,   [(2, 0x08), (8, 0), (27, 0x08), (44, 0), (56, 0x08), (70, 0)], None, None),
    ("cyctest",   _REPO_ROOT / "programs" / "cyctest.hex",       30, None,   None, None, None),
    ("uart_rx",   _REPO_ROOT / "programs" / "uart_rx.hex",   4400, None,   _uart_rx_events(0x55), [0x55], None),
    ("ps2",       _REPO_ROOT / "programs" / "ps2.hex", _PS2_CYCLES, None, _PS2_EVENTS, [0xA5, 0x00, 0x5A], 0b11),
]


def _pre_generate_all_traces():
    """Run pemu_sim once per protocol at module import time.

    Doing this inside a cocotb coroutine (via subprocess.check_call) makes
    icarus exit with "Simulator shut down prematurely". Running at import
    time keeps the subprocess strictly before cocotb takes over the sim.
    """
    binary = _find_pemu_sim()
    if binary is None:
        return                       # Test will surface a helpful error later.
    _TRACE_DIR.mkdir(exist_ok=True)
    for name, hex_path, cycles, tx_bytes, pin_events, _, _ in _PROTOCOLS:
        trace_path = _TRACE_DIR / f"{name}.trace.tsv"
        cmd = [str(binary), str(hex_path), str(trace_path), str(cycles)]
        if tx_bytes:
            cmd.append("--tx=" + ",".join(f"0x{b:02x}" for b in tx_bytes))
        if pin_events:
            cmd.append("--pin-events=" +
                       ",".join(f"{c}:0x{m:x}" for c, m in pin_events))
        subprocess.check_call(cmd)


if os.environ.get("GATES") != "yes" and _find_pemu_sim() is not None:
    _TRACE_DIR.mkdir(exist_ok=True)
    _PROTOCOLS += [
        _jtag_protocol("jtag_idcode", _JTAG_IDCODE_BITS, _JTAG_IDCODE_RX),
        _jtag_protocol("jtag_bypass", _JTAG_BYPASS_BITS, _JTAG_BYPASS_RX),
        # Read IDCODE, write a register, read it back through the target.
        _swd_protocol("swd_rw",
                      [_SWD_LINE_RESET, _SWD_READ_ID, _SWD_WRITE_SEL] +
                      _SWD_WORD_BYTES + [_SWD_READ_SEL], 6000,
                      [_SWD_OK] + _SWD_ID_BYTES + [_SWD_OK, _SWD_OK] + _SWD_WORD_BYTES,
                      0b001),
        # The target answers WAIT once; the host's retry succeeds.
        _swd_protocol("swd_wait",
                      [_SWD_LINE_RESET, _SWD_READ_ID, _SWD_READ_ID], 4500,
                      [_SWD_WAIT, _SWD_OK] + _SWD_ID_BYTES, 0b101, waits=1),
        # The target sends a wrong parity bit; the chip must flag it.
        _swd_protocol("swd_parity", [_SWD_LINE_RESET, _SWD_READ_ID], 3500,
                      [_SWD_OK] + _SWD_ID_BYTES, 0b011, bad_read_parity=True),
        # CAN: a standard data frame. The far end acknowledges on one, not the
        # other, so both ACK-sense paths are checked.
        _can_protocol("can_tx_ack", 0x123, [0xDE, 0xAD], 4200, ack=True),
        _can_protocol("can_tx_nak", 0x2AA, [0x0F, 0xF0, 0x3C], 4600, ack=False),
    ]
    _PROTOCOLS += _rand_programs()
    _pre_generate_all_traces()


@cocotb.test(skip=os.environ.get("GATES") == "yes")
async def test_protocols(dut):
    """RTL matches C++ golden trace for each protocol program.

    Skipped in gate-level sim: GL is ~100x slower and the gl_test CI job
    doesn't build pemu_sim / assemble .hex, so there'd be nothing to
    compare against anyway. RTL cocotb runs this on every push.
    """
    # Prior test ends in the ReadOnly phase; leave it before touching signals.
    await NextTimeStep()
    ensure_clock(dut)
    for name, hex_path, cycles, tx_bytes, pin_events, rx_expect, irq_expect in _PROTOCOLS:
        await _run_protocol(dut, name, hex_path, cycles, tx_bytes=tx_bytes,
                            pin_events=pin_events, rx_expect=rx_expect,
                            irq_expect=irq_expect)


@cocotb.test(skip=os.environ.get("GATES") == "yes")
async def test_can_frame(dut):
    """The CAN waveform decodes back to the intended frame, CRC and all.

    test_protocols already proves the RTL matches the model cycle-for-cycle, so
    decoding the model's golden trace with an independent receiver proves the
    bits the chip puts on the wire are a valid, correct CAN frame.
    """
    for name, (logical, nbits) in _CAN_EXPECT.items():
        trace = _load_trace(_TRACE_DIR / f"{name}.trace.tsv")
        bits, crc_ok = _can_decode(trace, nbits)
        assert crc_ok, f"{name}: CRC-15 mismatch on the decoded frame"
        assert bits == logical, f"{name}: decoded frame differs from the sent frame"
        dut._log.info(f"{name}: receiver decoded {nbits}-bit frame, CRC ok")