"""Hardcore Zen 5 stability engine built on bundled y-cruncher v0.8.x (Komari AVX-512),
SMU/CPPC frequency locking, and transient load-step shock cycling.

Scientific methodology (aligned with CoreCycler / Overclock.net / 复读坤 Page 11 / OCCT Variable):
1. Zen 5 killer default algorithm suite: BKT + VT3 + N63 + FFTv4 (strict math redundancy checks).
2. True 1T single-logical-core cycling (`LogicalCores : [2*c]`) to force peak boost + lowest current
   margin, plus optional 1T/2T alternation (`CoreCycler` Auto mode).
3. Transient start/stop shock cycles (`1T -> 2T -> 4T -> All-Core` compute bursts alternating with
   C6 idle drops) to expose PBO Vdroop & idle-to-boost wake crashes that steady all-core loads miss.
4. All-core thermal saturation with Windows Job Object (`KILL_ON_JOB_CLOSE`) atomic cleanup.
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import tempfile
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from PySide6.QtCore import QThread, Signal

from .stability_advisor import RunErrorRecord
from .workload import WorkloadController

AVAILABLE_YC_TESTS: List[Tuple[str, str]] = [
    ("BKT", "BKT"),
    ("BBP", "BBP"),
    ("SFTv4", "SFTv4"),
    ("SNT", "SNT"),
    ("SVT", "SVT"),
    ("VT3", "VT3"),
    ("N63", "N63"),
    ("FFTv4", "FFTv4"),
]

DEFAULT_ZEN5_TESTS: List[str] = ["BKT", "VT3", "N63", "FFTv4"]

MODE_STANDARD = "standard"        # 快速排雷：1T逐核 + 瞬态启停冲击 + 全核热饱和
MODE_CORE_CYCLE = "core_cycle"    # 深度逐核轮巡 (CoreCycler 1T/2T)
MODE_TRANSIENT = "transient"      # 瞬态启停冲击 (复读坤第11页 + OCCT动态原理)
MODE_ALL_CORE = "all_core"        # 全核热饱和烤机
MODE_MONITOR_ONLY = "monitor_only"  # 外部烤机监控 (AIDA64 CPU+FPU+Cache / R23 / OCCT)

THREAD_MODE_1T = "1T"
THREAD_MODE_2T = "2T"
THREAD_MODE_ALT = "1T+2T"

_RE_PASS = re.compile(r"Running\s+([A-Za-z0-9_]+):\s+Passed(?:\s+Test Speed:\s+(.+))?", re.I)
_RE_RUNNING_FAIL = re.compile(r"Running\s+([A-Za-z0-9_]+):\s+Failed", re.I)
_RE_LOGICAL_CORE_ERR = re.compile(r"Error\(s\)\s+encountered\s+on\s+logical\s+core\s+(\d+)", re.I)
_RE_REAL_ERR = re.compile(
    r"(?:"
    r"Coefficient\s+is\s+too\s+large|"
    r"Redundancy\s+Check\s+Failed|"
    r"Bottom\s+word\s+mismatch|"
    r"AlgorithmFailedException|"
    r"Error\(s\)\s+encountered\s+on\s+logical\s+core|"
    r"Rounding\s+(?:error|failed)|"
    r"Hardware\s+error|"
    r"Computation\s+halted|"
    r"Exception\s+Encountered|"
    r"ParseException|"
    r"y-cruncher\s+has\s+crashed|"
    r"Mismatch\s+detected"
    r")",
    re.I,
)
_RE_RUN_PHASE_START = re.compile(r"(?:Allocating\s+Memory|Iteration:\s*\d+|Start\s+Stress-Testing)", re.I)


def find_ycruncher_exe(project_root: Path) -> Optional[Path]:
    """Locate bundled y-cruncher.exe inside project_root."""
    root = Path(project_root)
    for cand in sorted(root.glob("y-cruncher*/y-cruncher.exe"), reverse=True):
        if cand.is_file():
            return cand
    direct = root / "y-cruncher.exe"
    return direct if direct.is_file() else None


def detect_physical_core_count() -> int:
    logical = os.cpu_count() or 8
    return max(1, logical // 2) if logical >= 4 else logical


def parse_mem_spec_bytes(mem_spec: str) -> int:
    s = mem_spec.strip().upper()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([MG])?B?$", s)
    if not m:
        return 1024 * 1024 * 1024
    val = float(m.group(1))
    unit = m.group(2) or "M"
    mult = 1024 * 1024 * 1024 if unit == "G" else 1024 * 1024
    return max(128 * 1024 * 1024, int(val * mult))


def build_anchor_freq_steps(fmax_mhz: int) -> List[int]:
    """Return the 3 key sub-FMax Curve Shaper anchor frequencies (38x, 42x, 48x)."""
    hi = max(4600, int(fmax_mhz))
    return [f for f in (3750, 4200, 4800) if f < hi - 150]


def logical_cores_for_slice(core_idx: int, thread_mode: str, round_idx: int = 1) -> List[int]:
    """Return y-cruncher LogicalCores list for a physical core under 1T / 2T / 1T+2T modes."""
    if thread_mode == THREAD_MODE_1T:
        return [core_idx * 2]
    if thread_mode == THREAD_MODE_2T:
        return [core_idx * 2, core_idx * 2 + 1]
    # 1T+2T alternation: odd rounds = 1T (peak boost / lowest current), even rounds = 2T (SMT heavy)
    return [core_idx * 2] if (round_idx % 2 == 1) else [core_idx * 2, core_idx * 2 + 1]


def build_transient_shock_plan(physical_cores: int) -> List[Tuple[str, Optional[List[int]], int]]:
    """Build OCCT-Variable / 复读坤 Page 11 start-stop burst sequence: (label, logical_cores, core_idx)."""
    n = max(1, int(physical_cores))
    plan: List[Tuple[str, Optional[List[int]], int]] = []
    # 1T bursts on spread physical cores (peak boost <-> C6 sleep)
    sample_1t = sorted({0, n // 4, n // 2, max(0, n - 1)})
    for cid in sample_1t:
        plan.append((f"启停冲击 1T · Core {cid}", [cid * 2], cid))
    # 2T & 4T mid-load bursts
    if n >= 2:
        plan.append(("启停冲击 2T · 双核", [0, 2], -1))
    if n >= 4:
        plan.append(("启停冲击 4T · 半核", [0, 2, 4, 6], -1))
    # All-core heavy burst (Vdroop slam)
    plan.append(("启停冲击 全核 · 满载", None, -1))
    return plan


def build_ycruncher_cfg_text(
    tests: List[str],
    per_test_sec: int,
    total_sec: int,
    mem_spec: str = "2G",
    logical_cores: Optional[List[int]] = None,
) -> str:
    """Build official y-cruncher v0.8.x StressTest .cfg text (whitespace-separated arrays, no commas)."""
    valid_tags = {t for t, _ in AVAILABLE_YC_TESTS}
    chosen = [t for t in tests if t in valid_tags] or list(DEFAULT_ZEN5_TESTS)
    mem_bytes = parse_mem_spec_bytes(mem_spec)
    per_t = max(8, int(per_test_sec))
    tot_t = max(per_t, int(total_sec))

    lines = [
        "{",
        '    Action : "StressTest"',
        "    StressTest : {",
        '        AllocateLocally : "true"',
    ]
    if logical_cores:
        cores_str = " ".join(str(int(c)) for c in logical_cores)
        lines.append(f"        LogicalCores : [{cores_str}]")
    lines.extend([
        f"        TotalMemory : {mem_bytes}",
        f"        SecondsPerTest : {per_t}",
        f"        SecondsTotal : {tot_t}",
        '        StopOnError : "true"',
        "        Tests : [",
    ])
    for t in chosen:
        lines.append(f'            "{t}"')
    lines.extend([
        "        ]",
        "    }",
        "}",
    ])
    return "\n".join(lines) + "\n"


def build_ycruncher_cmd(
    exe_path: Path,
    tests: List[str],
    per_test_sec: int,
    total_sec: int,
    mem_spec: str = "2G",
    cfg_path: Optional[Path] = None,
) -> List[str]:
    """Construct non-interactive y-cruncher v0.8.x command."""
    base = [
        str(exe_path),
        "skip-warnings",
        "pause:-2",
        "colors:0",
        "status:none",
    ]
    if cfg_path is not None:
        return [*base, "config", str(cfg_path)]
    valid_tags = {t for t, _ in AVAILABLE_YC_TESTS}
    chosen = [t for t in tests if t in valid_tags] or list(DEFAULT_ZEN5_TESTS)
    return [
        *base,
        "stress",
        f"-M:{mem_spec}",
        f"-D:{max(8, int(per_test_sec))}",
        f"-TL:{max(8, int(total_sec))}",
        *chosen,
    ]


def parse_ycruncher_line(line: str, in_run_phase: bool = True) -> Tuple[str, str, Optional[int]]:
    """Classify a y-cruncher stdout line into (kind, summary, failed_physical_core)."""
    s = line.strip()
    if not s:
        return ("empty", "", None)

    if _RE_RUN_PHASE_START.search(s):
        return ("phase_start", s, None)

    if "Stop on Error:" in s or "Failed to set core affinity" in s:
        return ("info", s, None)

    m_pass = _RE_PASS.search(s)
    if m_pass:
        tag = m_pass.group(1)
        spd = (m_pass.group(2) or "").strip()
        return ("pass", f"{tag} 通过" + (f" · {spd}" if spd else ""), None)

    m_lcore = _RE_LOGICAL_CORE_ERR.search(s)
    if m_lcore:
        phys = int(m_lcore.group(1)) // 2
        return ("error", s, phys)

    if _RE_RUNNING_FAIL.search(s) or _RE_REAL_ERR.search(s):
        if in_run_phase or "Exception" in s or "crashed" in s:
            return ("error", s, None)

    return ("info", s, None)


# ---------------- Windows Job Object (Atomic Tree-Kill) ----------------

class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_JOB_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_EXTENDED_LIMIT_CLASS = 9


class _WindowsJobHandle:
    """Binds a spawned y-cruncher tree to a Job Object for atomic termination."""

    def __init__(self) -> None:
        self._handle: Optional[int] = None
        if not hasattr(ctypes, "windll"):
            return
        k32 = ctypes.windll.kernel32
        k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        h = k32.CreateJobObjectW(None, None)
        if not h:
            return
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_LIMIT_KILL_ON_JOB_CLOSE
        ok = k32.SetInformationJobObject(h, _JOB_EXTENDED_LIMIT_CLASS, ctypes.byref(info), ctypes.sizeof(info))
        if not ok:
            k32.CloseHandle(h)
            return
        self._handle = h

    def assign_pid(self, pid: int) -> bool:
        if not self._handle or not hasattr(ctypes, "windll"):
            return False
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        hp = k32.OpenProcess(0x0301, False, int(pid))
        if not hp:
            return False
        try:
            return bool(k32.AssignProcessToJobObject(self._handle, hp))
        finally:
            k32.CloseHandle(hp)

    def terminate_and_close(self) -> None:
        if not self._handle or not hasattr(ctypes, "windll"):
            return
        k32 = ctypes.windll.kernel32
        try:
            k32.TerminateJobObject(self._handle, 1)
        except Exception:
            pass
        try:
            k32.CloseHandle(self._handle)
        except Exception:
            pass
        self._handle = None


def _kill_pid_tree(pid: int) -> None:
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(int(pid))],
            capture_output=True,
            timeout=3,
            check=False,
            creationflags=flags,
        )
    except Exception:
        pass


@dataclass
class StabilityConfig:
    mode: str = MODE_STANDARD
    tests: List[str] = field(default_factory=lambda: list(DEFAULT_ZEN5_TESTS))
    duration_sec: int = 60          # Per-core / per-stage duration (s)
    rounds: int = 1
    mem_spec: str = "2G"
    max_temp_c: float = 92.0
    physical_cores: int = 8
    fmax_mhz: int = 5500
    freq_limit_mhz: int = 0         # 0 = unlimited (FMax); >0 = SMU/CPPC locked ceiling
    thread_mode: str = THREAD_MODE_1T   # 1T / 2T / 1T+2T for per-core cycling
    enable_light_transient: bool = True


class YCruncherWorker(QThread):
    """Non-blocking Zen 5 stability orchestrator (Quick Gauntlet, CoreCycler 1T/2T, Transient Shocks, All-Core)."""

    log_line = Signal(str)
    # core_idx (-1=all), state ('running'|'pass'|'fail'|'idle'), pass_delta, scope ('single'|'all'), note
    core_state = Signal(int, str, int, str, str)
    progress_text = Signal(str)
    error_record = Signal(object)   # RunErrorRecord
    finished_summary = Signal(bool, str)

    def __init__(
        self,
        exe_path: Path,
        config: StabilityConfig,
        temp_provider: Callable[[], Optional[float]],
        freq_cap_fn: Optional[Callable[[int], int]] = None,
        freq_restore_fn: Optional[Callable[[], None]] = None,
        workload: Optional[WorkloadController] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.exe_path = Path(exe_path)
        self.cfg = config
        self._temp_provider = temp_provider
        self._freq_cap_fn = freq_cap_fn
        self._freq_restore_fn = freq_restore_fn
        self._workload = workload or WorkloadController()
        self._abort = False
        self._active_job: Optional[_WindowsJobHandle] = None
        self._active_proc: Optional[subprocess.Popen] = None

    def request_abort(self) -> None:
        self._abort = True
        self._workload.stop()
        self._kill_active()

    def _kill_active(self) -> None:
        job = self._active_job
        self._active_job = None
        if job is not None:
            job.terminate_and_close()
        proc = self._active_proc
        self._active_proc = None
        if proc is not None and proc.poll() is None:
            _kill_pid_tree(proc.pid)

    def _sleep_abortable(self, seconds: float) -> bool:
        steps = max(1, int(round(seconds / 0.15)))
        for _ in range(steps):
            if self._abort:
                return False
            time.sleep(0.15)
        return not self._abort

    def _run_one_slice(
        self,
        label: str,
        core_idx: int,
        logical_cores: Optional[List[int]],
        tests: List[str],
        duration_sec: int,
        mem_spec: str,
        min_per_test_sec: int = 15,
    ) -> Tuple[bool, int, str, int]:
        """Run one y-cruncher slice. Returns (passed, pass_iterations, detail, failed_core_idx)."""
        n_tests = max(1, len(tests))
        per_t = max(min_per_test_sec, duration_sec // n_tests)
        tot_t = max(duration_sec, per_t * n_tests)
        cfg_file: Optional[Path] = None
        try:
            if logical_cores:
                fd, tmp_name = tempfile.mkstemp(prefix="cslab_yc_", suffix=".cfg")
                os.close(fd)
                cfg_file = Path(tmp_name)
                cfg_file.write_text(
                    build_ycruncher_cfg_text(tests, per_t, tot_t, mem_spec, logical_cores),
                    encoding="ascii",
                )
            cmd = build_ycruncher_cmd(self.exe_path, tests, per_t, tot_t, mem_spec, cfg_path=cfg_file)
            core_desc = f"逻辑核 {logical_cores}" if logical_cores else "全核"
            self.log_line.emit(f"[{label}] 启动 ({core_desc}) · {' '.join(tests)} · {tot_t}s (单项 {per_t}s) · {mem_spec}")

            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            job = _WindowsJobHandle()
            self._active_job = job

            pass_count = 0
            in_run_phase = False
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.exe_path.parent),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=flags,
            )
            self._active_proc = proc
            job.assign_pid(proc.pid)

            t_start = time.monotonic()
            assert proc.stdout is not None
            while True:
                if self._abort:
                    self._kill_active()
                    return (False, pass_count, "已手动中止", core_idx)

                cur_t = self._temp_provider()
                if cur_t is not None and cur_t >= self.cfg.max_temp_c:
                    reason = f"触发温度上限 ({cur_t:.1f}°C >= {self.cfg.max_temp_c:.0f}°C)"
                    self.log_line.emit(f"[{label}] {reason}")
                    self._kill_active()
                    return (False, pass_count, reason, core_idx)

                line = proc.stdout.readline()
                if line == "" and proc.poll() is not None:
                    break
                if not line:
                    continue

                kind, summary, failed_core = parse_ycruncher_line(line, in_run_phase=in_run_phase)
                if kind == "phase_start":
                    in_run_phase = True
                    if "Iteration:" in summary:
                        self.log_line.emit(f"[{label}] {summary}")
                elif kind == "pass":
                    in_run_phase = True
                    pass_count += 1
                    self.log_line.emit(f"[{label}] PASS #{pass_count} · {summary}")
                elif kind == "error":
                    self.log_line.emit(f"[{label}] ERROR · {summary}")
                    self._kill_active()
                    err_core = failed_core if failed_core is not None else core_idx
                    return (False, pass_count, summary, err_core)
                elif kind == "info" and any(k in summary for k in ("Auto-Selecting:", "Test Finished")):
                    self.log_line.emit(f"[{label}] {summary}")

                if time.monotonic() - t_start > tot_t + 45:
                    self.log_line.emit(f"[{label}] 超时强制结束")
                    self._kill_active()
                    break

            rc = proc.wait(timeout=3) if proc.poll() is None else proc.returncode
            if self._abort:
                return (False, pass_count, "已手动中止", core_idx)
            if rc != 0:
                return (False, pass_count, f"进程异常退出 (code={rc})", core_idx)
            return (True, pass_count, f"通过 {pass_count} 轮", core_idx)
        except Exception as exc:
            return (False, 0, f"执行异常: {exc}", core_idx)
        finally:
            self._kill_active()
            if cfg_file is not None and cfg_file.exists():
                try:
                    cfg_file.unlink()
                except Exception:
                    pass

    def _emit_error(self, core_idx: int, freq_mhz: int, stage: str, detail: str) -> None:
        self.error_record.emit(
            RunErrorRecord(
                core_idx=core_idx,
                freq_mhz=freq_mhz,
                temp_c=self._temp_provider(),
                stage=stage,
                detail=detail,
            )
        )

    def _run_transient_shocks(
        self,
        total_budget_sec: int,
        progress_prefix: str,
    ) -> Tuple[bool, int, int, Optional[str]]:
        """Execute real start/stop y-cruncher compute bursts alternating with C6 idle drops (Vdroop shock)."""
        shock_tests = [t for t in ("BKT", "VT3") if t in self.cfg.tests] or self.cfg.tests[:2] or ["BKT", "VT3"]
        plan = build_transient_shock_plan(self.cfg.physical_cores)
        t_end = time.monotonic() + max(25, total_budget_sec)
        s_passes, a_passes = 0, 0
        cycle = 0

        while not self._abort and time.monotonic() < t_end:
            cycle += 1
            for step_i, (lbl, lcores, cid) in enumerate(plan, start=1):
                if self._abort or time.monotonic() >= t_end:
                    break
                scope = "single" if cid >= 0 else "all"
                self.progress_text.emit(f"{progress_prefix} · 第 {cycle} 轮 {lbl} ({step_i}/{len(plan)})")
                self.core_state.emit(cid, "running", 0, scope, f"{lbl} 冲击")
                ok, cnt, detail, err_core = self._run_one_slice(
                    label=f"{lbl}#C{cycle}",
                    core_idx=cid,
                    logical_cores=lcores,
                    tests=shock_tests,
                    duration_sec=16,
                    mem_spec="1G" if lcores else self.cfg.mem_spec,
                    min_per_test_sec=8,
                )
                if cid >= 0:
                    s_passes += cnt
                else:
                    a_passes += cnt
                if self._abort:
                    return (True, s_passes, a_passes, None)
                if not ok:
                    self.core_state.emit(err_core, "fail", 0, scope, detail)
                    self._emit_error(err_core, self.cfg.fmax_mhz, "transient", detail)
                    return (False, s_passes, a_passes, f"{lbl}: {detail}")
                self.core_state.emit(cid, "pass", cnt, scope, "启停冲击通过")

                # 3s complete C6 idle drop to force voltage/current collapse before next spike
                self.log_line.emit(f"[{lbl}#C{cycle}] 骤停休眠 3s (诱发 Vdroop / C-State 切换)")
                if not self._sleep_abortable(3.0):
                    return (True, s_passes, a_passes, None)
        return (True, s_passes, a_passes, None)

    def run(self) -> None:
        if not self.exe_path.is_file():
            self.finished_summary.emit(False, f"未找到 y-cruncher.exe: {self.exe_path}")
            return

        single_passes = 0
        all_passes = 0
        errors: List[str] = []

        try:
            if self.cfg.mode == MODE_STANDARD:
                # 快速排雷三阶段：1T 单核极限轮巡 -> 轻重载启停冲击 -> 全核热饱和
                n_cores = max(1, self.cfg.physical_cores)
                for rnd in range(1, self.cfg.rounds + 1):
                    if self._abort:
                        break
                    if self._freq_restore_fn is not None:
                        self._freq_restore_fn()

                    # 阶段 1：逐核 1T/2T 极限高频验证（CoreCycler 核心逻辑）
                    for core_idx in range(n_cores):
                        if self._abort:
                            break
                        lcores = logical_cores_for_slice(core_idx, self.cfg.thread_mode, rnd)
                        t_tag = f"{len(lcores)}T"
                        lbl = f"Core {core_idx} ({t_tag}) · {self.cfg.fmax_mhz}MHz"
                        self.progress_text.emit(
                            f"第 {rnd}/{self.cfg.rounds} 轮 · [1/3] 逐核 {t_tag} · Core {core_idx}/{n_cores - 1} ({self.cfg.duration_sec}s)"
                        )
                        self.core_state.emit(core_idx, "running", 0, "single", f"{t_tag} 轮巡中")
                        ok, cnt, detail, err_core = self._run_one_slice(
                            label=lbl,
                            core_idx=core_idx,
                            logical_cores=lcores,
                            tests=self.cfg.tests,
                            duration_sec=self.cfg.duration_sec,
                            mem_spec=self.cfg.mem_spec,
                        )
                        single_passes += cnt
                        if self._abort:
                            self.core_state.emit(core_idx, "idle", 0, "single", "已中止")
                            break
                        if not ok:
                            self.core_state.emit(err_core, "fail", 0, "single", detail)
                            self._emit_error(err_core, self.cfg.fmax_mhz, "single_core", detail)
                            errors.append(f"Core {err_core} ({t_tag}): {detail}")
                            self._abort = True
                            break
                        self.core_state.emit(core_idx, "pass", cnt, "single", f"{t_tag} 通过 ({cnt} 项)")

                    if self._abort:
                        break

                    # 阶段 2：轻重载启停瞬态冲击（1T/2T/4T/全核交替骤启骤停，抓 Vdroop 与待机重启）
                    shock_sec = max(60, min(180, self.cfg.duration_sec * 2))
                    ok_s, sp_d, ap_d, err_s = self._run_transient_shocks(
                        total_budget_sec=shock_sec,
                        progress_prefix=f"第 {rnd}/{self.cfg.rounds} 轮 · [2/3] 启停瞬态冲击",
                    )
                    single_passes += sp_d
                    all_passes += ap_d
                    if not ok_s and err_s:
                        errors.append(err_s)
                        self._abort = True
                        break
                    if self._abort:
                        break

                    # 阶段 3：全核高温热饱和重算（持续压榨高温 CS 与有效频率）
                    all_sec = max(120, self.cfg.duration_sec * 2)
                    all_mem = "4G" if parse_mem_spec_bytes(self.cfg.mem_spec) < 4 * 1024**3 else self.cfg.mem_spec
                    self.progress_text.emit(f"第 {rnd}/{self.cfg.rounds} 轮 · [3/3] 全核热饱和 ({all_sec}s · {all_mem})")
                    self.core_state.emit(-1, "running", 0, "all", "全核热饱和烤机")
                    ok, cnt, detail, err_core = self._run_one_slice(
                        label="全核热饱和",
                        core_idx=-1,
                        logical_cores=None,
                        tests=self.cfg.tests,
                        duration_sec=all_sec,
                        mem_spec=all_mem,
                    )
                    all_passes += cnt
                    if not self._abort:
                        if ok:
                            self.core_state.emit(-1, "pass", cnt, "all", f"全核通过 ({cnt} 项)")
                        else:
                            self.core_state.emit(err_core, "fail", 0, "all", detail)
                            self._emit_error(err_core, self.cfg.fmax_mhz, "all_core", detail)
                            errors.append(f"全核: {detail}")
                            self._abort = True
                            break

            elif self.cfg.mode == MODE_CORE_CYCLE:
                n_cores = max(1, self.cfg.physical_cores)
                target_mhz = self.cfg.freq_limit_mhz if self.cfg.freq_limit_mhz > 0 else self.cfg.fmax_mhz
                actual_mhz = (
                    self._freq_cap_fn(self.cfg.freq_limit_mhz)
                    if (self.cfg.freq_limit_mhz > 0 and self._freq_cap_fn)
                    else target_mhz
                )
                for rnd in range(1, self.cfg.rounds + 1):
                    if self._abort:
                        break
                    for core_idx in range(n_cores):
                        if self._abort:
                            break
                        lcores = logical_cores_for_slice(core_idx, self.cfg.thread_mode, rnd)
                        t_tag = f"{len(lcores)}T"
                        lbl = f"Core {core_idx} ({t_tag}) · {actual_mhz}MHz · R{rnd}/{self.cfg.rounds}"
                        self.progress_text.emit(f"深度逐核轮巡 {lbl} ({self.cfg.duration_sec}s)")
                        self.core_state.emit(core_idx, "running", 0, "single", f"{t_tag} @ {actual_mhz}MHz")
                        ok, cnt, detail, err_core = self._run_one_slice(
                            label=lbl,
                            core_idx=core_idx,
                            logical_cores=lcores,
                            tests=self.cfg.tests,
                            duration_sec=self.cfg.duration_sec,
                            mem_spec=self.cfg.mem_spec,
                        )
                        single_passes += cnt
                        if self._abort:
                            self.core_state.emit(core_idx, "idle", 0, "single", "已中止")
                            break
                        if not ok:
                            self.core_state.emit(err_core, "fail", 0, "single", detail)
                            self._emit_error(err_core, actual_mhz, "single_core", detail)
                            errors.append(f"Core {err_core} ({t_tag}) @ {actual_mhz}MHz: {detail}")
                            self._abort = True
                            break
                        self.core_state.emit(core_idx, "pass", cnt, "single", f"{t_tag} R{rnd} 通过")
                        # Brief 2s idle drop between cores so C-state sleep transition is also exercised
                        if not self._sleep_abortable(2.0):
                            break

            elif self.cfg.mode == MODE_TRANSIENT:
                for rnd in range(1, self.cfg.rounds + 1):
                    if self._abort:
                        break
                    ok_s, sp_d, ap_d, err_s = self._run_transient_shocks(
                        total_budget_sec=max(60, self.cfg.duration_sec),
                        progress_prefix=f"瞬态启停冲击 · 第 {rnd}/{self.cfg.rounds} 轮",
                    )
                    single_passes += sp_d
                    all_passes += ap_d
                    if not ok_s and err_s:
                        errors.append(err_s)
                        self._abort = True
                        break

            elif self.cfg.mode == MODE_ALL_CORE:
                target_mhz = self.cfg.freq_limit_mhz if self.cfg.freq_limit_mhz > 0 else self.cfg.fmax_mhz
                actual_mhz = (
                    self._freq_cap_fn(self.cfg.freq_limit_mhz)
                    if (self.cfg.freq_limit_mhz > 0 and self._freq_cap_fn)
                    else target_mhz
                )
                for rnd in range(1, self.cfg.rounds + 1):
                    if self._abort:
                        break
                    lbl = f"全核 {actual_mhz}MHz · R{rnd}/{self.cfg.rounds}"
                    self.progress_text.emit(f"全核热饱和烤机 · {lbl} ({self.cfg.duration_sec}s)")
                    self.core_state.emit(-1, "running", 0, "all", f"全核 {actual_mhz} MHz")
                    ok, cnt, detail, err_core = self._run_one_slice(
                        label=lbl,
                        core_idx=-1,
                        logical_cores=None,
                        tests=self.cfg.tests,
                        duration_sec=self.cfg.duration_sec,
                        mem_spec=self.cfg.mem_spec,
                    )
                    all_passes += cnt
                    if self._abort:
                        break
                    if ok:
                        self.core_state.emit(-1, "pass", cnt, "all", f"全核 R{rnd} 通过")
                    else:
                        self.core_state.emit(err_core, "fail", 0, "all", detail)
                        self._emit_error(err_core, actual_mhz, "all_core", detail)
                        errors.append(detail)
                        self._abort = True
                        break
        finally:
            self._workload.stop()
            self._kill_active()
            if self._freq_restore_fn is not None:
                try:
                    self._freq_restore_fn()
                except Exception:
                    pass

        if errors:
            self.finished_summary.emit(False, f"检测到异常: {errors[0]}")
        elif self._abort:
            self.finished_summary.emit(True, f"已停止 · 单核通过 {single_passes} 项 · 全核通过 {all_passes} 项")
        else:
            self.finished_summary.emit(True, f"测试完成 · 单核通过 {single_passes} 项 · 全核通过 {all_passes} 项 · 0 报错")
