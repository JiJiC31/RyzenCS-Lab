"""Safe built-in controllable CPU workload generator (replicates CpuStres duty-cycle + Page 11 5s pulse).

Uses isolated multiprocessing workers with Win32 SetProcessAffinityMask.
Zero system setting modifications, guaranteed clean termination on stop/exit.
"""

from __future__ import annotations

import ctypes
import math
import multiprocessing
import time
from typing import List, Optional


def _pin_current_process(logical_cpu_index: Optional[int]) -> None:
    if logical_cpu_index is None or not hasattr(ctypes, "windll"):
        return
    try:
        k32 = ctypes.windll.kernel32
        handle = k32.GetCurrentProcess()
        mask = ctypes.c_size_t(1 << logical_cpu_index)
        k32.SetProcessAffinityMask(handle, mask)
    except Exception:
        pass


def _worker_loop(duty: float, pulse_sec: float, logical_cpu: Optional[int], stop_evt) -> None:
    """Run controlled arithmetic loop with smooth 25ms duty-cycle slice or 5s-on/5s-off pulse."""
    _pin_current_process(logical_cpu)
    slice_sec = 0.025
    busy_sec = slice_sec * max(0.05, min(1.0, duty))
    idle_sec = max(0.0, slice_sec - busy_sec)
    t_start = time.monotonic()
    acc = 1.0001

    while not stop_evt.is_set():
        if pulse_sec > 0.0:
            # 第 11 页脉冲模式：前 pulse_sec 秒满载/工作，后 pulse_sec 秒休眠降温
            phase = (time.monotonic() - t_start) % (pulse_sec * 2.0)
            if phase >= pulse_sec:
                time.sleep(0.08)
                continue

        t0 = time.monotonic()
        while (time.monotonic() - t0) < busy_sec:
            acc = math.sqrt(acc * 1.000001 + 0.5)
            if acc > 1e6:
                acc = 1.0001
        if idle_sec > 0.001:
            time.sleep(idle_sec)


class WorkloadController:
    """Manage background CPU load processes safely (100% cleaned up on stop/exit)."""

    DUTY_PRESETS = {
        "Low (25%)": 0.25,
        "Medium (50%)": 0.50,
        "Busy (80%)": 0.80,
        "Maximum (100%)": 1.00,
    }

    def __init__(self) -> None:
        self._procs: List[multiprocessing.Process] = []
        self._stop_evt = None
        self.active_desc: str = "空闲"

    @property
    def is_running(self) -> bool:
        return any(p.is_alive() for p in self._procs)

    def start(
        self,
        threads: int,
        duty: float,
        pulse_sec: float = 0.0,
        pin_single_core: Optional[int] = None,
        pin_cores: Optional[List[int]] = None,
    ) -> None:
        self.stop()
        n = max(1, min(16, int(threads)))
        self._stop_evt = multiprocessing.Event()
        for i in range(n):
            if pin_cores:
                cpu_idx = pin_cores[i % len(pin_cores)]
            elif pin_single_core is not None:
                cpu_idx = pin_single_core
            else:
                cpu_idx = None
            p = multiprocessing.Process(
                target=_worker_loop,
                args=(duty, pulse_sec, cpu_idx, self._stop_evt),
                daemon=True,
            )
            p.start()
            self._procs.append(p)
        mode = f"脉冲 {pulse_sec:.0f}s 跑/停" if pulse_sec > 0 else f"占空比 {int(duty*100)}%"
        self.active_desc = f"运行中 ({n} 线程 · {mode})"

    def stop(self) -> None:
        if self._stop_evt is not None:
            self._stop_evt.set()
        for p in self._procs:
            p.join(timeout=0.5)
            if p.is_alive():
                p.terminate()
                p.join(timeout=0.3)
        self._procs.clear()
        self._stop_evt = None
        self.active_desc = "空闲"
