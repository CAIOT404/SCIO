"""I-252, issue #187: a timeout counts only the time the machine was awake.

budgettracker's P4 attempt 1 was mid-call when the machine went down for 355 hours, and the
call failed with "claude -p timed out after 1800s" the moment the machine woke. ``run_tree``
now waits in slices, and a slice whose clock jumped far past its wait counts as the wait.
"""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from scio.proctree import SLEEP_GAP_S, communicate_awake, run_tree


class FakeProc:
    """A process that finishes after ``slices`` timed-out waits; records each call."""

    def __init__(self, slices: int) -> None:
        self.slices = slices
        self.calls: list[tuple[str | None, float | None]] = []

    def communicate(
        self, input: str | None = None, timeout: float | None = None
    ) -> tuple[str, str]:
        self.calls.append((input, timeout))
        if len(self.calls) <= self.slices:
            raise subprocess.TimeoutExpired(["claude"], timeout or 0, output="so far")
        return "done", ""


def clock_of(*readings: float) -> object:
    values = iter(readings)
    return lambda: next(values)


def test_a_machine_sleep_never_counts_toward_a_timeout() -> None:
    """Three slices of a 100 s timeout; the second spans a 355-hour sleep. Only 90 s of awake
    time has passed, so the call goes on and its output comes back."""
    proc = FakeProc(slices=3)
    sleep = 355 * 3600.0
    clock = clock_of(0.0, 30.0, 30.0, 30.0 + sleep, 30.0 + sleep, 60.0 + sleep, 60.0 + sleep)
    out = communicate_awake(proc, "prompt", 100.0, clock=clock, slice_s=30.0)  # type: ignore[arg-type]
    assert out == ("done", "")
    assert [t for _, t in proc.calls] == [30.0, 30.0, 30.0, 10.0]


def test_awake_time_still_times_out_with_the_whole_timeout() -> None:
    """With no sleep, a 65 s timeout waits 30, 30 and 5 s, then raises with timeout 65 and the
    output read so far. The input goes with the first call only."""
    proc = FakeProc(slices=99)
    clock = clock_of(0.0, 30.0, 30.0, 60.0, 60.0, 65.0)
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        communicate_awake(proc, "prompt", 65.0, clock=clock, slice_s=30.0)  # type: ignore[arg-type]
    assert exc.value.timeout == 65.0
    assert exc.value.output == "so far"
    assert [t for _, t in proc.calls] == [30.0, 30.0, 5.0]
    assert [i for i, _ in proc.calls] == ["prompt", None, None]


def test_a_coarse_clock_still_reaches_the_timeout() -> None:
    """A clock that does not move (Windows' 15 ms resolution on short waits) still ends."""
    proc = FakeProc(slices=99)
    with pytest.raises(subprocess.TimeoutExpired):
        communicate_awake(proc, None, 2.0, clock=lambda: 0.0, slice_s=0.5)  # type: ignore[arg-type]
    assert len(proc.calls) == 4


def test_a_slow_slice_short_of_the_sleep_gap_counts_in_full() -> None:
    """A slice that took longer than asked, but less than the sleep gap (a loaded machine),
    is awake time: it counts as measured."""
    proc = FakeProc(slices=99)
    slow = 30.0 + SLEEP_GAP_S - 1.0
    clock = clock_of(0.0, slow)
    with pytest.raises(subprocess.TimeoutExpired):
        communicate_awake(proc, None, 100.0, clock=clock, slice_s=30.0)  # type: ignore[arg-type]
    assert len(proc.calls) == 1


def test_run_tree_returns_output_and_still_times_out_a_real_process() -> None:
    done = run_tree([sys.executable, "-c", "print('hi')"], timeout_s=30.0)
    assert done.stdout.strip() == "hi"
    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        run_tree([sys.executable, "-c", "import time; time.sleep(30)"], timeout_s=1.0)
    assert exc.value.timeout == 1.0
    assert time.monotonic() - t0 < 25.0
