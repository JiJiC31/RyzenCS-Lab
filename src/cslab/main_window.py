"""Native Qt6 desktop UI for RyzenCS-Lab (Apple / Material 3 / Process Lasso aesthetic).

Architecture:
- View 1 (V/F 调校): Real-time HWiNFO64 + CPPC/SMU dual-pass V/F sweep, frequency-scaled Curve Shaper
  constrained joint solver, live hardware sync tracking, and MSI BIOS 15-state export.
- View 2 (稳定性验证): Bundled y-cruncher v0.8.x automation (Per-Core Cycling via Win32 Job Object affinity,
  Thermal Pulse, All-Core Stress), 8-core real-time monitor, 2D Temp × Mult coverage matrix, and WHEA log.
"""

from __future__ import annotations

import atexit
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

SUB_PROCESSOR_GUID = "54533251-82be-4824-96c1-47b60b740d00"
PROCFREQMAX_GUID = "75b0ae3f-bce0-45a7-8c89-c9611c25e100"
_PROCFREQMAX_TOUCHED = False


def _set_procfreqmax(mhz: int) -> bool:
    """Temporarily cap Windows CPPC max frequency (0 = unlimited). Strictly restored on exit."""
    global _PROCFREQMAX_TOUCHED
    if mhz > 0:
        _PROCFREQMAX_TOUCHED = True
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r1 = subprocess.run(
            ["powercfg", "/setacvalueindex", "SCHEME_CURRENT", SUB_PROCESSOR_GUID, PROCFREQMAX_GUID, str(int(mhz))],
            capture_output=True, timeout=3, check=False, creationflags=flags,
        )
        r2 = subprocess.run(
            ["powercfg", "/setactive", "SCHEME_CURRENT"],
            capture_output=True, timeout=3, check=False, creationflags=flags,
        )
        if mhz == 0 and r1.returncode == 0 and r2.returncode == 0:
            _PROCFREQMAX_TOUCHED = False
        return r1.returncode == 0 and r2.returncode == 0
    except Exception:
        return False


def _atexit_restore_procfreqmax() -> None:
    if _PROCFREQMAX_TOUCHED:
        _set_procfreqmax(0)


atexit.register(_atexit_restore_procfreqmax)

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .smu_bridge import SmuReadResult, ZenStatesSmuBridge
from .telemetry import HWiNFOReader, MockZen5Telemetry, TelemetryFrame
from .vf_analyzer import (
    ANCHOR_PRESETS,
    CHART_TIER_META,
    STRATEGY_STRAIGHTEN,
    TEMP_FILTER_OPTIONS,
    RealVfAnalyzer,
    VfAnalysisResult,
)
from .vf_chart import VfCurveWidget
from .whea_and_store import (
    AtomicSessionStore,
    CoverageSession,
    GridCellStat,
    StabilityEvent,
    query_recent_stability_events,
)
from .stability_advisor import (
    THERMAL_WALL_TEMP_C,
    VALID_CELL_MIN_SEC,
    DiagnosisItem,
    RunErrorRecord,
    analyze_stability_findings,
    is_in_daily_envelope,
)
from .workload import WorkloadController
from .ycruncher_runner import (
    DEFAULT_ZEN5_TESTS,
    MODE_ALL_CORE,
    MODE_CORE_CYCLE,
    MODE_MONITOR_ONLY,
    MODE_STANDARD,
    MODE_TRANSIENT,
    THREAD_MODE_1T,
    THREAD_MODE_2T,
    THREAD_MODE_ALT,
    StabilityConfig,
    YCruncherWorker,
    detect_physical_core_count,
    find_ycruncher_exe,
)

TEMP_BINS = list(range(20, 100, 5))   # 20..95 °C
MULT_BINS = list(range(36, 59))       # 36x..58x

_ASSETS_DIR = (Path(__file__).resolve().parent / "assets").as_posix()
_ICON_DOWN = f"{_ASSETS_DIR}/chevron_down.svg"
_ICON_UP = f"{_ASSETS_DIR}/chevron_up.svg"
_ICON_CHECK = f"{_ASSETS_DIR}/check.svg"

QSS = f"""
QMainWindow, QWidget {{
    background-color: #FFFFFF;
    color: #0F172A;
    font-family: "Segoe UI Variable Text", "Noto Sans SC", "Microsoft YaHei UI", sans-serif;
    font-size: 10.5pt;
}}
QLabel {{ background-color: transparent; }}

/* Unified Top Chrome (Antigravity / Codex / Linear Precision) */
QFrame#TopBar {{
    background-color: #F8FAFC;
    border-bottom: 1px solid #E2E8F0;
}}
QLabel#AppTitle {{
    font-family: "Segoe UI Variable Display", "Noto Sans SC", "Microsoft YaHei UI", sans-serif;
    font-size: 14.5pt;
    font-weight: 700;
    color: #0F172A;
    letter-spacing: -0.4px;
}}
QFrame#SegWrap {{
    background-color: #E2E8F0;
    border-radius: 8px;
    padding: 3px;
}}
QPushButton.SegBtn {{
    background-color: transparent;
    color: #475569;
    border: none;
    border-radius: 6px;
    min-height: 32px;
    padding: 0 20px;
    font-weight: 600;
    font-size: 10.5pt;
}}
QPushButton.SegBtn:checked {{
    background-color: #FFFFFF;
    color: #0F172A;
}}
QPushButton.SegBtn:hover:!checked {{
    color: #0F172A;
}}

/* Understated Native Hardware Status Indicators */
QLabel.StatusOk {{
    color: #0F172A;
    font-size: 9.8pt;
    font-weight: 600;
    padding: 0 6px;
}}
QLabel.StatusWarn {{
    color: #B45309;
    font-size: 9.8pt;
    font-weight: 600;
    padding: 0 6px;
}}
QLabel.StatusMuted {{
    color: #475569;
    font-size: 9.8pt;
    padding: 0 6px;
}}
QFrame.VDiv {{
    background-color: #CBD5E1;
    max-width: 1px;
    min-width: 1px;
    margin: 14px 2px;
}}

/* Flat Seamless Command Bar & Workspace Surfaces */
QFrame.Toolbar {{
    background-color: #FFFFFF;
    border-bottom: 1px solid #E2E8F0;
}}
QFrame.Pane {{
    background-color: #FFFFFF;
    border: none;
}}
QFrame#TelemetryBar {{
    background-color: #F8FAFC;
    border-top: 1px solid #E2E8F0;
}}
QLabel.PaneTitle {{
    font-family: "Segoe UI Variable Display", "Noto Sans SC", "Microsoft YaHei UI", sans-serif;
    font-size: 11.5pt;
    font-weight: 700;
    color: #0F172A;
}}
QLabel.Muted {{
    color: #475569;
    font-size: 9.8pt;
}}
QLabel.Mono {{
    font-family: "Cascadia Mono", "Consolas", monospace;
    font-size: 9.8pt;
    color: #1E293B;
}}

/* Single Conditional Inline Strip */
QLabel.StripErr {{
    background-color: #FEF2F2; color: #991B1B; border-bottom: 1px solid #FECACA;
    padding: 9px 18px; font-size: 10pt; font-weight: 600;
}}
QLabel.StripWarn {{
    background-color: #FFFBEB; color: #92400E; border-bottom: 1px solid #FDE68A;
    padding: 9px 18px; font-size: 10pt; font-weight: 500;
}}
QLabel.StripOk {{
    background-color: #F0FDF4; color: #166534; border-bottom: 1px solid #BBF7D0;
    padding: 9px 18px; font-size: 10pt; font-weight: 600;
}}

/* Confident High-DPI Native Buttons (36px height) */
QPushButton {{
    background-color: #F8FAFC;
    color: #0F172A;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    min-height: 36px;
    padding: 0 16px;
    font-weight: 500;
    font-size: 10.2pt;
}}
QPushButton:hover {{ background-color: #F1F5F9; border-color: #94A3B8; }}
QPushButton:pressed {{ background-color: #E2E8F0; }}
QPushButton:disabled {{ background-color: #F8FAFC; color: #94A3B8; border-color: #E2E8F0; }}
QPushButton#Primary {{
    background-color: #0F6CBD; color: #FFFFFF; border: 1px solid #0F6CBD; font-weight: 600;
}}
QPushButton#Primary:hover {{ background-color: #115EA3; border-color: #115EA3; }}
QPushButton#Primary:checked {{ background-color: #C42B1C; border-color: #C42B1C; }}
QPushButton#Danger {{
    color: #B91C1C; border: 1px solid #FCA5A5; background-color: #FFFFFF; font-weight: 500;
}}
QPushButton#Danger:hover {{ background-color: #FEF2F2; border-color: #F87171; }}
QPushButton.SubBtn {{
    background-color: #FFFFFF;
    min-height: 30px;
    padding: 0 12px;
    font-size: 9.5pt;
}}
QPushButton.SubBtn:hover {{ background-color: #F1F5F9; }}

/* Unified Vector-Styled ComboBox & SpinBox (DPI-Safe Padding) */
QComboBox {{
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    padding: 0 30px 0 12px;
    color: #0F172A;
    min-height: 36px;
    font-size: 10.2pt;
    font-weight: 500;
}}
QComboBox:hover {{ border-color: #94A3B8; background-color: #F8FAFC; }}
QComboBox:focus {{ border-color: #0F6CBD; }}
QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 28px;
    border: none;
    background: transparent;
}}
QComboBox::down-arrow {{
    image: url("{_ICON_DOWN}");
    width: 12px;
    height: 12px;
}}
QComboBox QAbstractItemView {{
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    selection-background-color: #EBF3FC;
    selection-color: #0F172A;
    padding: 4px;
    outline: none;
    font-size: 10pt;
}}

QSpinBox, QDoubleSpinBox {{
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 7px;
    padding: 0 24px 0 8px;
    color: #0F172A;
    min-height: 34px;
    font-family: "Cascadia Mono", "Consolas", monospace;
    font-size: 10.2pt;
    font-weight: 600;
}}
QSpinBox:hover, QDoubleSpinBox:hover {{ border-color: #94A3B8; }}
QSpinBox:focus, QDoubleSpinBox:focus {{ border-color: #0F6CBD; }}
QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 22px;
    border-left: 1px solid #E2E8F0;
    border-bottom: 1px solid #E2E8F0;
    border-top-right-radius: 6px;
    background-color: #F8FAFC;
}}
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 22px;
    border-left: 1px solid #E2E8F0;
    border-bottom-right-radius: 6px;
    background-color: #F8FAFC;
}}
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,
QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{
    background-color: #E2E8F0;
}}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
    image: url("{_ICON_UP}");
    width: 10px;
    height: 10px;
}}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
    image: url("{_ICON_DOWN}");
    width: 10px;
    height: 10px;
}}

/* Crisp Fluent CheckBox */
QCheckBox {{
    spacing: 8px;
    color: #0F172A;
    font-size: 10pt;
    font-weight: 500;
}}
QCheckBox::indicator {{
    width: 17px;
    height: 17px;
    border-radius: 4px;
    border: 1.5px solid #94A3B8;
    background-color: #FFFFFF;
}}
QCheckBox::indicator:hover {{ border-color: #0F6CBD; }}
QCheckBox::indicator:checked {{
    background-color: #0F6CBD;
    border-color: #0F6CBD;
    image: url("{_ICON_CHECK}");
}}

/* Clean Modern Tables */
QTableWidget {{
    background-color: #FFFFFF;
    gridline-color: #E2E8F0;
    border: 1px solid #E2E8F0;
    border-radius: 7px;
    selection-background-color: #EBF3FC;
    selection-color: #0F172A;
    font-size: 9.8pt;
}}
QHeaderView::section {{
    background-color: #F8FAFC;
    color: #334155;
    padding: 6px 8px;
    border: none;
    border-right: 1px solid #E2E8F0;
    border-bottom: 1px solid #E2E8F0;
    font-weight: 600;
    font-size: 9.6pt;
}}

/* Sleek Modern 8px ScrollBars */
QScrollBar:vertical {{
    background: transparent;
    width: 8px;
    margin: 2px 1px;
}}
QScrollBar::handle:vertical {{
    background: #CBD5E1;
    border-radius: 4px;
    min-height: 28px;
}}
QScrollBar::handle:vertical:hover {{ background: #94A3B8; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; width: 0px; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}

QScrollBar:horizontal {{
    background: transparent;
    height: 8px;
    margin: 1px 2px;
}}
QScrollBar::handle:horizontal {{
    background: #CBD5E1;
    border-radius: 4px;
    min-width: 28px;
}}
QScrollBar::handle:horizontal:hover {{ background: #94A3B8; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0px; height: 0px; }}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: transparent; }}

/* Sub-tabs */
QTabWidget::pane {{ border: none; background-color: transparent; }}
QTabBar::tab {{
    background-color: transparent; color: #475569; padding: 7px 16px;
    border-bottom: 2px solid transparent; font-weight: 600; font-size: 10pt;
}}
QTabBar::tab:selected {{ color: #0F6CBD; border-bottom: 2px solid #0F6CBD; }}

QPlainTextEdit#ConsoleLog {{
    background-color: #0F172A;
    color: #E2E8F0;
    border: 1px solid #1E293B;
    border-radius: 7px;
    padding: 10px;
    font-family: "Cascadia Mono", "Consolas", monospace;
    font-size: 9.5pt;
}}
QSplitter::handle {{ background-color: #E2E8F0; width: 1px; height: 1px; }}
"""


class AsyncTaskThread(QThread):
    """Generic one-shot background worker so SMU / WHEA I/O never blocks the UI thread."""

    finished_with = Signal(object)

    def __init__(self, fn: Callable[[], object], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._fn = fn

    def run(self) -> None:
        try:
            res = self._fn()
        except Exception as exc:
            res = exc
        self.finished_with.emit(res)


class AutoSweepWorker(QThread):
    """Dual-pass V/F sweep (Mid-Temp 30-59.5°C & High-Temp 60-78°C) with steady-state gating."""

    progress = Signal(str)
    sample_ready = Signal(object)
    sweep_done = Signal(bool, int, str)

    def __init__(
        self,
        is_mock: bool,
        smu: ZenStatesSmuBridge,
        hwinfo: HWiNFOReader,
        mock_tel: MockZen5Telemetry,
        workload: WorkloadController,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.is_mock = is_mock
        self.smu = smu
        self.hwinfo = hwinfo
        self.mock_tel = mock_tel
        self.workload = workload
        self._abort = False

    def request_abort(self) -> None:
        self._abort = True

    def _read_frame(self) -> Optional[TelemetryFrame]:
        if self.is_mock:
            return self.mock_tel.read_frame(sweep_mode=False)
        frame, _ = self.hwinfo.read_frame()
        return frame

    def _sleep_abortable(self, seconds: float) -> bool:
        steps = max(1, int(round(seconds / 0.1)))
        for _ in range(steps):
            if self._abort:
                return False
            time.sleep(0.1)
        return not self._abort

    def _apply_freq_cap(self, target_mhz: int, orig_fmax: int, sim_load: float) -> int:
        if self.is_mock:
            self.mock_tel.set_sim_load(sim_load, target_mult=target_mhz / 100.0)
            return target_mhz
        if target_mhz < 4600:
            self.smu.set_fmax(orig_fmax)
            _set_procfreqmax(target_mhz)
            return target_mhz
        _set_procfreqmax(0)
        ok_s, actual_mhz, _ = self.smu.set_fmax(target_mhz)
        return actual_mhz if ok_s else target_mhz

    @staticmethod
    def _pass2_pin_cores() -> List[int]:
        logical = max(2, min(16, os.cpu_count() or 8))
        return list(range(0, logical, 2))

    @staticmethod
    def _pass2_duty_for_mhz(target_mhz: int) -> float:
        if target_mhz >= 5000:
            return 0.35
        if target_mhz >= 4400:
            return 0.60
        return 0.92

    @staticmethod
    def _is_steady_frame(
        fr: TelemetryFrame,
        actual_mhz: int,
        t_min: float,
        t_max: float,
        is_mock: bool,
    ) -> bool:
        if is_mock:
            return True
        if fr.tctl_c < t_min or fr.tctl_c > t_max:
            return False
        if actual_mhz >= 3900:
            return abs(fr.core_clock_mhz - actual_mhz) <= 180.0
        return 3500.0 <= fr.core_clock_mhz <= 4050.0

    def _reheat_if_needed(self, orig_fmax: int, pin_cores: List[int], min_temp_c: float = 61.5) -> bool:
        if self.is_mock:
            return False
        fr = self._read_frame()
        if fr is not None and fr.tctl_c >= min_temp_c:
            return False
        _set_procfreqmax(0)
        self.smu.set_fmax(orig_fmax)
        self.workload.start(threads=len(pin_cores), duty=0.70, pin_cores=pin_cores)
        for _ in range(20):
            if self._abort:
                return True
            fr2 = self._read_frame()
            if fr2 is not None:
                self.progress.emit(f"高温程 · 补热 {fr2.tctl_c:.1f}°C")
                if fr2.tctl_c >= 66.0:
                    return True
            time.sleep(0.2)
        return True

    def _cooldown_if_too_hot(self, max_temp_c: float = 76.0, target_temp_c: float = 71.0) -> bool:
        if self.is_mock:
            return False
        fr = self._read_frame()
        if fr is None or fr.tctl_c < max_temp_c:
            return False
        self.workload.stop()
        for _ in range(25):
            if self._abort:
                return True
            fr2 = self._read_frame()
            if fr2 is not None:
                self.progress.emit(f"高温程 · 回落 {fr2.tctl_c:.1f}°C")
                if fr2.tctl_c <= target_temp_c:
                    return True
            time.sleep(0.2)
        return True

    @staticmethod
    def build_sweep_steps(orig_fmax: int) -> List[int]:
        """Low/mid steps via CPPC (<4600 MHz) + 100 MHz fine stepping across high-freq Shaper Field."""
        low_steps = [f for f in (3450, 3800, 4000, 4200, 4400) if f < orig_fmax - 80]
        high_steps = list(range(4600, orig_fmax, 100)) if orig_fmax > 4600 else []
        steps = low_steps + high_steps
        if not steps or steps[-1] != orig_fmax:
            steps.append(orig_fmax)
        return steps

    def run(self) -> None:
        orig_fmax = 5500
        if not self.is_mock:
            ok, fmax_val, msg = self.smu.get_fmax()
            if not ok or fmax_val < 3500:
                self.sweep_done.emit(True, 0, f"SMU FMax 读取失败: {msg}")
                return
            orig_fmax = fmax_val

        steps = self.build_sweep_steps(orig_fmax)

        try:
            # Pass 1: Mid-Temp (30-59.5°C)
            self.progress.emit("中温程 · 初始化")
            if not self.is_mock:
                self.workload.start(threads=1, duty=0.65, pin_single_core=0)
            for idx, target_mhz in enumerate(steps, start=1):
                if self._abort:
                    break
                actual_mhz = self._apply_freq_cap(target_mhz, orig_fmax, sim_load=0.20)
                f_chk = self._read_frame()
                if f_chk is not None and f_chk.tctl_c >= 59.5 and not self.is_mock:
                    self.workload.stop()
                    for _ in range(25):
                        if self._abort:
                            break
                        time.sleep(0.2)
                        fc = self._read_frame()
                        if fc is not None:
                            self.progress.emit(f"中温程 · 降温 {fc.tctl_c:.0f}°C")
                            if fc.tctl_c <= 56.5:
                                break
                    self.workload.start(threads=1, duty=0.65, pin_single_core=0)

                self.progress.emit(f"中温程 · {actual_mhz} MHz ({idx}/{len(steps)})")
                if not self._sleep_abortable(0.50):
                    break
                emitted = 0
                fallback_fr: Optional[TelemetryFrame] = None
                for _ in range(4):
                    if self._abort or emitted >= 2:
                        break
                    fr = self._read_frame()
                    if fr is not None:
                        if self._is_steady_frame(fr, actual_mhz, 30.0, 59.5, self.is_mock):
                            self.sample_ready.emit(fr)
                            emitted += 1
                        elif fr.tctl_c < 60.0 and (actual_mhz < 3900 or abs(fr.core_clock_mhz - actual_mhz) <= 220.0):
                            fallback_fr = fr
                    if not self._sleep_abortable(0.18):
                        break
                if emitted == 0 and fallback_fr is not None:
                    self.sample_ready.emit(fallback_fr)

            # Pass 2: High-Temp (60-78°C, constant physical-core footprint)
            if not self._abort:
                pin_cores = self._pass2_pin_cores()
                cur_duty: Optional[float] = None
                if not self.is_mock:
                    _set_procfreqmax(0)
                    self.smu.set_fmax(orig_fmax)
                    self.workload.start(threads=len(pin_cores), duty=0.65, pin_cores=pin_cores)
                    cur_duty = 0.65
                else:
                    self.mock_tel.set_sim_load(0.75, target_mult=orig_fmax / 100.0)

                for _ in range(40):
                    if self._abort:
                        break
                    fr = self._read_frame()
                    if fr is not None:
                        self.progress.emit(f"高温程 · 预热 {fr.tctl_c:.1f}°C")
                        if fr.tctl_c >= 64.5:
                            break
                    time.sleep(0.20)

                rev_steps = list(reversed(steps))
                for idx, target_mhz in enumerate(rev_steps, start=1):
                    if self._abort:
                        break
                    if self._cooldown_if_too_hot(max_temp_c=76.0, target_temp_c=71.0):
                        cur_duty = None
                    if self._abort:
                        break
                    if self._reheat_if_needed(orig_fmax, pin_cores=pin_cores, min_temp_c=61.5):
                        cur_duty = None
                    if self._abort:
                        break

                    want_duty = self._pass2_duty_for_mhz(target_mhz)
                    if not self.is_mock and cur_duty != want_duty:
                        self.workload.start(threads=len(pin_cores), duty=want_duty, pin_cores=pin_cores)
                        cur_duty = want_duty

                    actual_mhz = self._apply_freq_cap(target_mhz, orig_fmax, sim_load=0.75)
                    self.progress.emit(f"高温程 · {actual_mhz} MHz ({idx}/{len(rev_steps)})")
                    if not self._sleep_abortable(0.55):
                        break
                    emitted = 0
                    fallback_fr = None
                    for _ in range(4):
                        if self._abort or emitted >= 2:
                            break
                        fr = self._read_frame()
                        if fr is not None:
                            if self._is_steady_frame(fr, actual_mhz, 60.0, 78.0, self.is_mock):
                                self.sample_ready.emit(fr)
                                emitted += 1
                            elif 60.0 <= fr.tctl_c <= 80.0 and (actual_mhz < 3900 or abs(fr.core_clock_mhz - actual_mhz) <= 220.0):
                                fallback_fr = fr
                        if not self._sleep_abortable(0.18):
                            break
                    if emitted == 0 and fallback_fr is not None:
                        self.sample_ready.emit(fallback_fr)

            # Pass 3: Heavy All-Core R23-like Thermal Zone (75-86°C across key high clocks 48x..FMax)
            if not self._abort and orig_fmax >= 4800:
                pin_cores = self._pass2_pin_cores()
                hot_steps = sorted(
                    {f for f in (orig_fmax, orig_fmax - 100, orig_fmax - 300, orig_fmax - 500, 4800) if 4600 <= f <= orig_fmax},
                    reverse=True,
                )
                if not self.is_mock:
                    _set_procfreqmax(0)
                    self.smu.set_fmax(orig_fmax)
                    self.workload.start(threads=len(pin_cores), duty=0.98, pin_cores=pin_cores)
                else:
                    self.mock_tel.set_sim_load(0.95, target_mult=orig_fmax / 100.0)

                for _ in range(30):
                    if self._abort:
                        break
                    fr = self._read_frame()
                    if fr is not None:
                        self.progress.emit(f"重载程 · 升温 {fr.tctl_c:.1f}°C")
                        if fr.tctl_c >= 75.5:
                            break
                    time.sleep(0.20)

                for idx, target_mhz in enumerate(hot_steps, start=1):
                    if self._abort:
                        break
                    fr_chk = self._read_frame()
                    if fr_chk is not None and fr_chk.tctl_c >= 87.5 and not self.is_mock:
                        self.progress.emit(f"重载程 · 触及 88°C 保护跳过 {target_mhz} MHz")
                        break
                    actual_mhz = self._apply_freq_cap(target_mhz, orig_fmax, sim_load=0.95)
                    self.progress.emit(f"重载程 (R23区) · {actual_mhz} MHz ({idx}/{len(hot_steps)})")
                    if not self._sleep_abortable(0.55):
                        break
                    emitted = 0
                    for _ in range(4):
                        if self._abort or emitted >= 2:
                            break
                        fr = self._read_frame()
                        if fr is not None and (self.is_mock or (74.0 <= fr.tctl_c <= 88.0 and abs(fr.core_clock_mhz - actual_mhz) <= 240.0)):
                            self.sample_ready.emit(fr)
                            emitted += 1
                        if not self._sleep_abortable(0.18):
                            break
        finally:
            self.workload.stop()
            if not self.is_mock:
                _set_procfreqmax(0)
                self.smu.set_fmax(orig_fmax)

        if self._abort:
            self.sweep_done.emit(True, orig_fmax, f"扫频已中止 · FMax 已还原为 {orig_fmax} MHz")
        else:
            self.sweep_done.emit(False, orig_fmax, f"三温程扫频完成 · 38×–{orig_fmax//100}× (高频 100 MHz 步进) · FMax {orig_fmax} MHz")


def _pane() -> tuple[QFrame, QVBoxLayout]:
    f = QFrame()
    f.setProperty("class", "Pane")
    lay = QVBoxLayout(f)
    lay.setContentsMargins(16, 12, 16, 12)
    lay.setSpacing(10)
    return f, lay


def _vdiv() -> QFrame:
    d = QFrame()
    d.setProperty("class", "VDiv")
    return d


def _bin_temp(t: float) -> Optional[int]:
    if t < 18.0 or t > 98.0:
        return None
    return max(20, min(95, int(round(t / 5.0) * 5)))


def _bin_mult(freq_mhz: float) -> Optional[int]:
    m = int(round(freq_mhz / 100.0))
    return m if 36 <= m <= 58 else None


_PRESET_SHORT_LABELS: List[tuple[str, str]] = [
    ("9700X", "Ryzen 7 9700X (36/42/48/55/57)"),
    ("9800X3D", "Ryzen 7 9800X3D (36/42/48/52/54)"),
    ("9950X", "Ryzen 9 9950X (36/42/48/57/59)"),
]

_TEMP_SHORT_OPTIONS: List[tuple[str, str]] = [
    ("ALL", "全部温区对比"),
    ("MED", "中温 (30–59°C)"),
    ("HIGH", "高温 (≥60°C)"),
    ("LOW", "低温 (<30°C)"),
]


class MainWindow(QMainWindow):
    def __init__(self, data_dir: Path, demo_mode: bool = False, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("RyzenCS-Lab")
        self.setMinimumSize(1180, 740)
        scr = QGuiApplication.primaryScreen()
        if scr is not None:
            avail = scr.availableGeometry()
            self.resize(min(1560, int(avail.width() * 0.90)), min(940, int(avail.height() * 0.90)))
        else:
            self.resize(1480, 900)

        self.data_dir = Path(data_dir)
        self.project_root = self.data_dir.parent
        self._demo_mode = bool(demo_mode)
        self._mv_per_count: float = 3.10
        self.hwinfo = HWiNFOReader()
        self.smu = ZenStatesSmuBridge(self.project_root)
        self.mock_tel = MockZen5Telemetry()
        self.analyzer = RealVfAnalyzer()
        self.workload = WorkloadController()
        self.store = AtomicSessionStore(self.data_dir)
        # Auto-clear previous stability records on normal startup; preserve ONLY unclean crash markers!
        prev_session = self.store.load()
        crashed_key = self.store.detect_and_mark_unclean_crash(prev_session)
        if crashed_key:
            self.session: CoverageSession = prev_session
        else:
            self.session = CoverageSession(running=False)
            self.store.save(self.session)
        self.yc_exe = find_ycruncher_exe(self.project_root)
        self.phys_cores = detect_physical_core_count()

        self.sampling_vf = False
        self.monitoring_grid = False
        self._tick_counter = 0
        self._whea_baseline_count = 0
        self._bg_threads: List[AsyncTaskThread] = []
        self._sweep_worker: Optional[AutoSweepWorker] = None
        self._yc_worker: Optional[YCruncherWorker] = None
        self._managed_hwinfo_proc: Optional[subprocess.Popen] = None
        self._latest_temp_c: Optional[float] = None

        self._cs_spins: Dict[str, List[QSpinBox]] = {"LOW": [], "MED": [], "HIGH": []}
        self._applied_cs: Dict[str, List[int]] = {"LOW": [0] * 5, "MED": [0] * 5, "HIGH": [0] * 5}
        self._cs_hw_synced: bool = False
        self._round_num = 0
        self._detected_fmax_mhz = 5500
        self._band_results: Dict[str, VfAnalysisResult] = {}
        self._last_analysis: Optional[VfAnalysisResult] = None

        # Per-core runtime tracker (strictly separates single-core passes vs all-core passes!)
        self._core_status: Dict[int, Dict[str, object]] = {
            i: {"state": "待测", "single_passes": 0, "all_passes": 0, "max_mhz": 0.0, "note": ""}
            for i in range(self.phys_cores)
        }
        self._run_errors: List[RunErrorRecord] = []
        self._latest_whea_events: List[StabilityEvent] = []

        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._on_tick)

        # Never silently preload stale CS cache into UI — start cleanly at 0 unless SMU reads live!
        self._build_ui()
        self._reanalyze_vf()

        self._ensure_embedded_hwinfo_started()
        self._refresh_whea_async()
        if self.smu.is_available:
            self._warmup_smu_async()

        self._render_coverage_grid()
        self._refresh_diagnosis()
        if crashed_key:
            self._set_stab_strip("err", f"上次运行异常中断，已标记断点温频格 [{crashed_key}]（点「清空记录」可清除）")

        self._timer.start()

    # =========================================================================
    # Async & Style Helpers
    # =========================================================================
    def _run_async(self, fn: Callable[[], object], on_done: Callable[[object], None]) -> None:
        th = AsyncTaskThread(fn, self)

        def _cleanup_and_cb(res: object) -> None:
            if th in self._bg_threads:
                self._bg_threads.remove(th)
            on_done(res)

        th.finished_with.connect(_cleanup_and_cb)
        self._bg_threads.append(th)
        th.start()

    @staticmethod
    def _repolish(widget: QWidget) -> None:
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    @staticmethod
    def _set_status_dot(lbl: QLabel, state: str, text: str) -> None:
        dot_col = {"ok": "#16A34A", "warn": "#D97706", "err": "#DC2626"}.get(state, "#9CA3AF")
        cls = {"ok": "StatusOk", "warn": "StatusWarn", "err": "StatusWarn"}.get(state, "StatusMuted")
        lbl.setText(f"<span style='color:{dot_col};'>●</span>&nbsp;{text}")
        lbl.setProperty("class", cls)
        MainWindow._repolish(lbl)

    def _warmup_smu_async(self) -> None:
        self._set_status_dot(self.smu_pill, "muted", "SMU")

        def _on_smu(res: object) -> None:
            if isinstance(res, SmuReadResult) and res.ok:
                if res.fmax_mhz > 0:
                    self._detected_fmax_mhz = res.fmax_mhz
                if res.cpu_name:
                    clean_cpu = res.cpu_name.replace("Processor", "").replace("AMD ", "").strip()
                    self.cpu_subtitle_lbl.setText(clean_cpu)
                    # Auto-match CPU anchor preset
                    for idx, (short_n, _full_k) in enumerate(_PRESET_SHORT_LABELS):
                        if short_n.lower() in res.cpu_name.lower():
                            self.anchor_combo.setCurrentIndex(idx)
                            break
                if res.cs_matrix is not None:
                    self._applied_cs = {k: list(v) for k, v in res.cs_matrix.items()}
                    self._cs_hw_synced = True
                    self._set_ui_cs_matrix(res.cs_matrix)
                self._set_status_dot(self.smu_pill, "ok", f"SMU {res.fmax_mhz} MHz")
                self.smu_pill.setToolTip(res.message)
                self._reanalyze_vf()
            else:
                msg = res.message if isinstance(res, SmuReadResult) else str(res)
                self._set_status_dot(self.smu_pill, "warn", "SMU 未连")
                self.smu_pill.setToolTip(msg)

        self._run_async(self.smu.read_cs, _on_smu)

    def _current_preset_key(self) -> str:
        return str(self.anchor_combo.currentData() or _PRESET_SHORT_LABELS[0][1])

    # =========================================================================
    # Root Chrome (Unified Fluent/macOS Topbar + Flat Workspace + Status Bar)
    # =========================================================================
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- Top Bar (58px) ----
        top = QFrame()
        top.setObjectName("TopBar")
        top.setFixedHeight(58)
        tlay = QHBoxLayout(top)
        tlay.setContentsMargins(20, 0, 20, 0)
        tlay.setSpacing(14)

        title = QLabel("RyzenCS-Lab")
        title.setObjectName("AppTitle")
        self.cpu_subtitle_lbl = QLabel("离线演示" if self._demo_mode else "")
        self.cpu_subtitle_lbl.setProperty("class", "Muted")
        tlay.addWidget(title)
        tlay.addWidget(self.cpu_subtitle_lbl)
        tlay.addSpacing(8)

        seg_wrap = QFrame()
        seg_wrap.setObjectName("SegWrap")
        slay = QHBoxLayout(seg_wrap)
        slay.setContentsMargins(3, 3, 3, 3)
        slay.setSpacing(3)
        self.btn_nav_vf = QPushButton("电压曲线")
        self.btn_nav_vf.setProperty("class", "SegBtn")
        self.btn_nav_vf.setCheckable(True)
        self.btn_nav_vf.setChecked(True)
        self.btn_nav_stab = QPushButton("稳定性测试")
        self.btn_nav_stab.setProperty("class", "SegBtn")
        self.btn_nav_stab.setCheckable(True)
        nav_grp = QButtonGroup(self)
        nav_grp.setExclusive(True)
        nav_grp.addButton(self.btn_nav_vf, 0)
        nav_grp.addButton(self.btn_nav_stab, 1)
        nav_grp.idClicked.connect(self._switch_page)
        slay.addWidget(self.btn_nav_vf)
        slay.addWidget(self.btn_nav_stab)
        tlay.addWidget(seg_wrap)

        tlay.addStretch()

        self.hw_pill = QLabel("")
        self.hw_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.hw_pill.setToolTip("点击启动或重连内置 HWiNFO64")
        self.hw_pill.mousePressEvent = lambda _ev: self._launch_portable_hwinfo()  # type: ignore[method-assign]
        self._set_status_dot(self.hw_pill, "muted", "HWiNFO64")

        self.smu_pill = QLabel("")
        self._set_status_dot(self.smu_pill, "muted", "SMU")

        self.yc_pill = QLabel("")
        self._set_status_dot(self.yc_pill, "ok" if self.yc_exe else "warn", "y-cruncher" if self.yc_exe else "未找到 y-cruncher")
        if self.yc_exe:
            self.yc_pill.setToolTip(str(self.yc_exe))

        btn_guide = QPushButton("操作指南")
        btn_guide.setToolTip("查看 4 步 Curve Shaper 曲线拉直调校说明与注意事项")
        btn_guide.clicked.connect(self._show_guide_dialog)

        btn_export_bios = QPushButton("导出 BIOS")
        btn_export_bios.clicked.connect(self._show_bios_copy_dialog)

        tlay.addWidget(self.hw_pill)
        tlay.addWidget(_vdiv())
        tlay.addWidget(self.smu_pill)
        tlay.addWidget(_vdiv())
        tlay.addWidget(self.yc_pill)
        tlay.addSpacing(8)
        tlay.addWidget(btn_guide)
        tlay.addWidget(btn_export_bios)
        root.addWidget(top)

        # ---- Main Content Stack (Seamless Full-Bleed Workspace) ----
        self.pages = QStackedWidget()
        self.pages.addWidget(self._build_vf_page())
        self.pages.addWidget(self._build_stability_page())
        root.addWidget(self.pages, 1)

        # ---- Bottom Telemetry Bar (36px) ----
        tbar = QFrame()
        tbar.setObjectName("TelemetryBar")
        tbar.setFixedHeight(36)
        tbl = QHBoxLayout(tbar)
        tbl.setContentsMargins(20, 0, 20, 0)
        tbl.setSpacing(22)
        self.tel_tctl = QLabel("Tctl --")
        self.tel_clk = QLabel("Core -- MHz")
        self.tel_eff = QLabel("Eff -- MHz")
        self.tel_vid = QLabel("VID -- V")
        self.tel_ppt = QLabel("PPT -- W")
        self.tel_msg = QLabel("就绪")
        for lbl in (self.tel_tctl, self.tel_clk, self.tel_eff, self.tel_vid, self.tel_ppt):
            lbl.setProperty("class", "Mono")
            tbl.addWidget(lbl)
        tbl.addStretch()
        self.tel_msg.setProperty("class", "Muted")
        tbl.addWidget(self.tel_msg)
        root.addWidget(tbar)

    def _switch_page(self, idx: int) -> None:
        self.pages.setCurrentIndex(idx)

    def _set_footer_msg(self, text: str) -> None:
        self.tel_msg.setText(text)

    # =========================================================================
    # VIEW 1: V/F Calibration & Curve Shaper
    # =========================================================================
    def _build_vf_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # Clean 3-Step Workflow Command Bar (Self-Explanatory, DPI-Safe)
        bar = QFrame()
        bar.setProperty("class", "Toolbar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(20, 12, 20, 12)
        bl.setSpacing(10)

        self.btn_sweep = QPushButton("1. 开始扫频")
        self.btn_sweep.setObjectName("Primary")
        self.btn_sweep.setCheckable(True)
        self.btn_sweep.setToolTip("自动执行中温 / 高温 / 重载三程扫频（约 40 秒），采集实测 V/F 曲线后自动还原 FMax")
        self.btn_sweep.clicked.connect(self._toggle_vf_sampling)

        self.btn_fill_sug = QPushButton("2. 填入拉直建议")
        self.btn_fill_sug.setToolTip("把防倒挂的直线拟合建议值填入右侧 15 格，并在左侧实时预览绿色预期曲线")
        self.btn_fill_sug.clicked.connect(self._apply_suggested_to_ui)

        self.btn_apply_sug = QPushButton("3. 应用到 CPU")
        self.btn_apply_sug.setToolTip("将右侧 15 格数值通过 SMU 临时写入 CPU（不改 BIOS，重启自动恢复）")
        self.btn_apply_sug.clicked.connect(self._write_current_table_to_smu)

        self.btn_zero = QPushButton("归零对齐")
        self.btn_zero.setObjectName("Danger")
        self.btn_zero.setToolTip("将 CPU 的 15 格 Curve Shaper 全部清零，解决 Zen 5 固件不支持回读导致的未知初始状态")
        self.btn_zero.clicked.connect(self._zero_all_15_cs)

        for b in (
            self.btn_sweep,
            self.btn_fill_sug,
            self.btn_apply_sug,
            self.btn_zero,
        ):
            bl.addWidget(b)

        bl.addStretch()

        self.temp_filter_combo = QComboBox()
        self.temp_filter_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        for code, label in _TEMP_SHORT_OPTIONS:
            self.temp_filter_combo.addItem(label, code)
        self.temp_filter_combo.setMinimumWidth(160)
        self.temp_filter_combo.setToolTip("切换左图显示：全部温区对比，或单看某个温度点的直线拟合与预期绿线")
        self.temp_filter_combo.currentIndexChanged.connect(self._reanalyze_vf)

        self.anchor_combo = QComboBox()
        self.anchor_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        for short_n, full_k in _PRESET_SHORT_LABELS:
            self.anchor_combo.addItem(short_n, full_k)
        self.anchor_combo.setMinimumWidth(118)
        self.anchor_combo.currentIndexChanged.connect(self._reanalyze_vf)

        btn_clr = QPushButton("清空样本")
        btn_clr.setToolTip("清空当前轮次的扫频样本（保留第 0 轮基准线）")
        btn_clr.clicked.connect(self._clear_vf_samples)

        bl.addWidget(self.temp_filter_combo)
        bl.addWidget(self.anchor_combo)
        bl.addWidget(btn_clr)
        lay.addWidget(bar)

        # Single conditional status strip
        self.vf_strip = QLabel("")
        self.vf_strip.setWordWrap(True)
        self.vf_strip.setVisible(False)
        lay.addWidget(self.vf_strip)

        # Main Split: Left Interactive V/F Canvas, Right Curve Shaper + Live Cores
        split = QSplitter(Qt.Orientation.Horizontal)

        chart_pane, chart_lay = _pane()
        ch_hd = QHBoxLayout()
        ch_t = QLabel("电压 / 频率曲线")
        ch_t.setProperty("class", "PaneTitle")
        self.vf_stats_lbl = QLabel("未采样")
        self.vf_stats_lbl.setProperty("class", "Mono")
        ch_hd.addWidget(ch_t)
        ch_hd.addStretch()
        ch_hd.addWidget(self.vf_stats_lbl)
        chart_lay.addLayout(ch_hd)

        self.vf_chart = VfCurveWidget()
        chart_lay.addWidget(self.vf_chart, 1)
        split.addWidget(chart_pane)

        tbl_pane, tbl_lay = _pane()
        t_hd = QHBoxLayout()
        t_hd.setSpacing(10)
        t_t = QLabel("Curve Shaper (15 格)")
        t_t.setProperty("class", "PaneTitle")
        self.btn_load_saved_cs = QPushButton("载入上次")
        self.btn_load_saved_cs.setProperty("class", "SubBtn")
        self.btn_load_saved_cs.setEnabled(self._saved_cs_path().is_file())
        self.btn_load_saved_cs.setToolTip("仅从本地记录载入上次写入的 15 格方案到界面（不会自动写入 CPU，需手动点「3. 应用到 CPU」）")
        self.btn_load_saved_cs.clicked.connect(self._load_last_applied_cs_clicked)
        self.cs_sync_pill = QLabel("")
        self._set_status_dot(self.cs_sync_pill, "warn", "固件不支持回读")
        self.cs_sync_pill.setToolTip("Zen 5 固件不开放读取当前 CS 数值，点「归零对齐」或「3. 应用到 CPU」后即完成同步")
        t_hd.addWidget(t_t)
        t_hd.addStretch()
        t_hd.addWidget(self.btn_load_saved_cs)
        t_hd.addWidget(self.cs_sync_pill)
        tbl_lay.addLayout(t_hd)

        self.cs_table = QTableWidget(5, 7)
        self.cs_table.setHorizontalHeaderLabels([
            "频点",
            "低温 0°C", "CS",
            "中温 30°C", "CS",
            "高温 60°C", "CS",
        ])
        self.cs_table.verticalHeader().setVisible(False)
        self.cs_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.cs_table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.cs_table.horizontalHeader().setFixedHeight(34)
        self.cs_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.cs_table.setColumnWidth(0, 76)
        for info_col, spin_col in ((1, 2), (3, 4), (5, 6)):
            self.cs_table.horizontalHeader().setSectionResizeMode(info_col, QHeaderView.ResizeMode.Stretch)
            self.cs_table.horizontalHeader().setSectionResizeMode(spin_col, QHeaderView.ResizeMode.Fixed)
            self.cs_table.setColumnWidth(spin_col, 80)

        self._cs_spins = {"LOW": [], "MED": [], "HIGH": []}
        for r in range(5):
            self.cs_table.setRowHeight(r, 56)
            for b_code, col_idx in (("LOW", 2), ("MED", 4), ("HIGH", 6)):
                sp = QSpinBox()
                sp.setRange(-30, 30)
                sp.setSingleStep(1)
                sp.setValue(0)
                sp.setAlignment(Qt.AlignmentFlag.AlignCenter)
                sp.setToolTip("修改后左图绿色「实时预期」曲线将按 2D 温频权重立即联动预览")
                sp.valueChanged.connect(self._reanalyze_vf)
                self._cs_spins[b_code].append(sp)
                self.cs_table.setCellWidget(r, col_idx, sp)
        self.cs_table.setFixedHeight(36 + 5 * 56)
        tbl_lay.addWidget(self.cs_table)

        # Tabbed Telemetry Summary Table (SkatterBencher-style) + Live Per-Core Monitor
        sub_hd = QHBoxLayout()
        sub_hd.setSpacing(8)
        self.fmax_note_lbl = QLabel("")
        self.fmax_note_lbl.setProperty("class", "Muted")
        self.btn_export_csv = QPushButton("导出 CSV")
        self.btn_export_csv.setProperty("class", "SubBtn")
        self.btn_export_csv.setToolTip("将多温区电压 / 频率 / 有效频率 / 拉伸 / 温度汇总表导出为 CSV")
        self.btn_export_csv.clicked.connect(self._export_summary_csv)
        sub_hd.addWidget(self.fmax_note_lbl)
        sub_hd.addStretch()
        sub_hd.addWidget(self.btn_export_csv)
        tbl_lay.addLayout(sub_hd)

        self.vf_sub_tabs = QTabWidget()

        self.vf_summary_table = QTableWidget(0, 9)
        self.vf_summary_table.setHorizontalHeaderLabels([
            "温区", "倍频", "核心频率", "有效频率", "拉伸", "均温", "VID", "PPT", "样本",
        ])
        self.vf_summary_table.verticalHeader().setVisible(False)
        self.vf_summary_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.vf_summary_table.horizontalHeader().setFixedHeight(28)
        for col, w in ((0, 108), (1, 52), (4, 68), (5, 62), (7, 62), (8, 48)):
            self.vf_summary_table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
            self.vf_summary_table.setColumnWidth(col, w)
        for col in (2, 3, 6):
            self.vf_summary_table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)

        self.vf_core_table = QTableWidget(self.phys_cores, 4)
        self.vf_core_table.setHorizontalHeaderLabels(["核心", "核心频率", "有效频率", "Core VID"])
        self.vf_core_table.verticalHeader().setVisible(False)
        self.vf_core_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.vf_core_table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.vf_core_table.horizontalHeader().setFixedHeight(28)
        for col in range(4):
            self.vf_core_table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        for r in range(self.phys_cores):
            self.vf_core_table.setRowHeight(r, 26)
        self._render_vf_core_table()

        self.vf_sub_tabs.addTab(self.vf_summary_table, "温频压数据汇总表")
        self.vf_sub_tabs.addTab(self.vf_core_table, "各核实时")
        tbl_lay.addWidget(self.vf_sub_tabs, 1)

        split.addWidget(tbl_pane)
        split.setSizes([660, 780])
        lay.addWidget(split, 1)
        return page

    # =========================================================================
    # VIEW 2: Stability Testing (y-cruncher + Core Table + Coverage + System Log)
    # =========================================================================
    def _build_stability_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # ---- Top Command Bar ----
        bar = QFrame()
        bar.setProperty("class", "Toolbar")
        bv = QVBoxLayout(bar)
        bv.setContentsMargins(16, 10, 16, 10)
        bv.setSpacing(10)

        r1 = QHBoxLayout()
        r1.setSpacing(10)
        r1.addWidget(QLabel("模式"))
        self.stab_mode_combo = QComboBox()
        self.stab_mode_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.stab_mode_combo.addItem("快速排雷 (1T+启停+全核)", MODE_STANDARD)
        self.stab_mode_combo.addItem("深度逐核 (CoreCycler)", MODE_CORE_CYCLE)
        self.stab_mode_combo.addItem("瞬态启停冲击", MODE_TRANSIENT)
        self.stab_mode_combo.addItem("全核热饱和烤机", MODE_ALL_CORE)
        self.stab_mode_combo.addItem("外部监控 (AIDA64/R23)", MODE_MONITOR_ONLY)
        self.stab_mode_combo.setMinimumWidth(236)
        self.stab_mode_combo.currentIndexChanged.connect(self._on_stab_mode_changed)
        r1.addWidget(self.stab_mode_combo)

        r1.addWidget(QLabel("线程"))
        self.yc_thread_combo = QComboBox()
        self.yc_thread_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.yc_thread_combo.addItem("1T", THREAD_MODE_1T)
        self.yc_thread_combo.addItem("1T+2T", THREAD_MODE_ALT)
        self.yc_thread_combo.addItem("2T", THREAD_MODE_2T)
        self.yc_thread_combo.setMinimumWidth(104)
        self.yc_thread_combo.setToolTip("1T 单线程仅绑单个逻辑核，逼出最高单核睿频与最薄电压余量（CoreCycler 核心抓错方式）")
        r1.addWidget(self.yc_thread_combo)

        r1.addWidget(QLabel("锁频"))
        self.yc_freq_limit_combo = QComboBox()
        self.yc_freq_limit_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.yc_freq_limit_combo.addItem("不限", 0)
        for m in (42, 46, 48, 50, 52, 54, 55):
            self.yc_freq_limit_combo.addItem(f"{m}×", m * 100)
        self.yc_freq_limit_combo.setMinimumWidth(104)
        self.yc_freq_limit_combo.setEnabled(False)
        self.yc_freq_limit_combo.setToolTip("逐核/全核烤机时通过 SMU (≥46×) 或 CPPC (<46×) 锁定最高倍频")
        r1.addWidget(self.yc_freq_limit_combo)

        r1.addWidget(QLabel("时长"))
        self.yc_dur_spin = QSpinBox()
        self.yc_dur_spin.setRange(15, 1800)
        self.yc_dur_spin.setValue(60)
        self.yc_dur_spin.setSuffix(" s")
        self.yc_dur_spin.setMinimumWidth(96)
        r1.addWidget(self.yc_dur_spin)

        r1.addWidget(QLabel("轮数"))
        self.yc_rounds_spin = QSpinBox()
        self.yc_rounds_spin.setRange(1, 20)
        self.yc_rounds_spin.setValue(1)
        self.yc_rounds_spin.setMinimumWidth(70)
        r1.addWidget(self.yc_rounds_spin)

        r1.addWidget(QLabel("内存"))
        self.yc_mem_combo = QComboBox()
        self.yc_mem_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.yc_mem_combo.addItems(["1G", "2G", "4G", "8G"])
        self.yc_mem_combo.setCurrentText("2G")
        self.yc_mem_combo.setMinimumWidth(96)
        r1.addWidget(self.yc_mem_combo)

        r1.addWidget(QLabel("温控"))
        self.yc_max_temp_spin = QSpinBox()
        self.yc_max_temp_spin.setRange(75, 98)
        self.yc_max_temp_spin.setValue(92)
        self.yc_max_temp_spin.setSuffix(" °C")
        self.yc_max_temp_spin.setMinimumWidth(92)
        r1.addWidget(self.yc_max_temp_spin)

        r1.addStretch()

        self.btn_stab_toggle = QPushButton("开始测试")
        self.btn_stab_toggle.setObjectName("Primary")
        self.btn_stab_toggle.setCheckable(True)
        self.btn_stab_toggle.clicked.connect(self._toggle_stability_run)

        btn_whea = QPushButton("刷新日志")
        btn_whea.clicked.connect(self._refresh_whea_async)

        btn_clr_grid = QPushButton("清空记录")
        btn_clr_grid.setObjectName("Danger")
        btn_clr_grid.clicked.connect(self._clear_grid)

        for b in (self.btn_stab_toggle, btn_whea, btn_clr_grid):
            r1.addWidget(b)
        bv.addLayout(r1)

        # Row 2: Algorithm checkboxes + coverage summary
        r2 = QHBoxLayout()
        r2.setSpacing(14)
        lbl_alg = QLabel("算法")
        lbl_alg.setProperty("class", "Muted")
        r2.addWidget(lbl_alg)
        self._yc_test_checks: Dict[str, QCheckBox] = {}
        default_on = set(DEFAULT_ZEN5_TESTS)
        for tag in ("BKT", "BBP", "SFTv4", "SNT", "SVT", "VT3", "N63", "FFTv4"):
            cb = QCheckBox(tag)
            cb.setChecked(tag in default_on)
            self._yc_test_checks[tag] = cb
            r2.addWidget(cb)
        r2.addStretch()

        self.stab_kpi_lbl = QLabel("日常区 0/180 (0%) · 异常 0")
        self.stab_kpi_lbl.setProperty("class", "Mono")
        r2.addWidget(self.stab_kpi_lbl)
        bv.addLayout(r2)
        lay.addWidget(bar)

        # Conditional status strip
        self.stab_strip = QLabel("")
        self.stab_strip.setVisible(False)
        lay.addWidget(self.stab_strip)

        # ---- Upper Pane: 8-Core Status ----
        core_pane, core_lay = _pane()
        c_hd = QHBoxLayout()
        c_t = QLabel("核心状态")
        c_t.setProperty("class", "PaneTitle")
        self.stab_progress_lbl = QLabel("空闲")
        self.stab_progress_lbl.setProperty("class", "Muted")
        c_hd.addWidget(c_t)
        c_hd.addStretch()
        c_hd.addWidget(self.stab_progress_lbl)
        core_lay.addLayout(c_hd)

        self.core_table = QTableWidget(self.phys_cores, 8)
        self.core_table.setHorizontalHeaderLabels(["核心", "状态", "单核通过", "全核通过", "实时频率", "峰值频率", "Core VID", "结果"])
        self.core_table.verticalHeader().setVisible(False)
        self.core_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.core_table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.core_table.horizontalHeader().setFixedHeight(30)
        self.core_table.horizontalHeader().setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        for col, w in ((0, 76), (1, 82), (2, 78), (3, 78), (4, 100), (5, 100), (6, 94)):
            self.core_table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
            self.core_table.setColumnWidth(col, w)
        for r in range(self.phys_cores):
            self.core_table.setRowHeight(r, 28)
        self.core_table.setFixedHeight(32 + self.phys_cores * 28)
        core_lay.addWidget(self.core_table)
        self._render_core_table()
        lay.addWidget(core_pane)

        hdiv = QFrame()
        hdiv.setFixedHeight(1)
        hdiv.setStyleSheet("background-color: #E4E7EC;")
        lay.addWidget(hdiv)

        # ---- Lower Split: Left 2D Coverage, Right Console + System Log ----
        split = QSplitter(Qt.Orientation.Horizontal)

        grid_pane, grid_lay = _pane()
        g_hd = QHBoxLayout()
        g_t = QLabel("温频记录")
        g_t.setProperty("class", "PaneTitle")
        g_leg = QLabel(
            "<span style='color:#16A34A;'>●</span> 正常 &nbsp;&nbsp;"
            "<span style='color:#D97706;'>●</span> 拉伸 &nbsp;&nbsp;"
            "<span style='color:#DC2626;'>●</span> 报错"
        )
        g_leg.setProperty("class", "Muted")
        g_hd.addWidget(g_t)
        g_hd.addStretch()
        g_hd.addWidget(g_leg)
        grid_lay.addLayout(g_hd)

        self.cov_table = QTableWidget(len(TEMP_BINS), len(MULT_BINS) + 1)
        self.cov_table.setHorizontalHeaderLabels(["°C"] + [f"{m}×" for m in MULT_BINS])
        self.cov_table.verticalHeader().setVisible(False)
        self.cov_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.cov_table.setColumnWidth(0, 44)
        for c in range(1, len(MULT_BINS) + 1):
            self.cov_table.setColumnWidth(c, 38)
        for r in range(len(TEMP_BINS)):
            self.cov_table.setRowHeight(r, 20)
        grid_lay.addWidget(self.cov_table, 1)
        split.addWidget(grid_pane)

        insp_pane, insp_lay = _pane()
        self.insp_tabs = QTabWidget()

        self.yc_console = QPlainTextEdit()
        self.yc_console.setObjectName("ConsoleLog")
        self.yc_console.setReadOnly(True)
        self.yc_console.setMaximumBlockCount(400)
        self.yc_console.setPlainText(
            f"y-cruncher 已就绪: {self.yc_exe}" if self.yc_exe else "未检测到 y-cruncher.exe"
        )

        self.whea_table = QTableWidget(0, 5)
        self.whea_table.setHorizontalHeaderLabels(["时间", "来源", "ID", "核心", "摘要"])
        self.whea_table.verticalHeader().setVisible(False)
        self.whea_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.whea_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        for c, w in ((0, 148), (1, 130), (2, 46), (3, 78)):
            self.whea_table.horizontalHeader().setSectionResizeMode(c, QHeaderView.ResizeMode.Fixed)
            self.whea_table.setColumnWidth(c, w)

        self.diag_table = QTableWidget(0, 2)
        self.diag_table.setHorizontalHeaderLabels(["定位目标", "依据与修复建议"])
        self.diag_table.verticalHeader().setVisible(False)
        self.diag_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.diag_table.setWordWrap(True)
        self.diag_table.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.diag_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.diag_table.setColumnWidth(0, 168)
        self.diag_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)

        self.insp_tabs.addTab(self.diag_table, "诊断建议")
        self.insp_tabs.addTab(self.yc_console, "运行日志")
        self.insp_tabs.addTab(self.whea_table, "系统日志 (WHEA)")
        insp_lay.addWidget(self.insp_tabs, 1)
        split.addWidget(insp_pane)

        split.setSizes([880, 540])
        lay.addWidget(split, 1)
        return page

    # =========================================================================
    # Polling & Telemetry Updates
    # =========================================================================
    def _poll_frame(self) -> Optional[TelemetryFrame]:
        if not self._demo_mode:
            frame, _ = self.hwinfo.read_frame()
            if frame is None:
                self._set_status_dot(self.hw_pill, "warn", "HWiNFO64 未连")
                return None
            self._set_status_dot(self.hw_pill, "ok", "HWiNFO64")
            return frame
        self._set_status_dot(self.hw_pill, "muted", "离线演示")
        return self.mock_tel.read_frame(sweep_mode=self.sampling_vf or self.monitoring_grid)

    def _on_tick(self) -> None:
        self._tick_counter += 1
        frame = self._poll_frame()
        if frame is None:
            return

        self._latest_temp_c = frame.tctl_c
        # 仅在未撞 86°C 温度墙时记为缺压时钟拉伸，避免将 90°C 热/功耗墙降频误报为缺压拉伸
        stretch_flag = (frame.stretch_mhz > 50.0) and (frame.tctl_c < THERMAL_WALL_TEMP_C)
        self.tel_tctl.setText(f"Tctl {frame.tctl_c:.1f}°C")
        self.tel_clk.setText(f"Core {frame.core_clock_mhz:.0f} MHz")
        eff_pct = (frame.effective_clock_mhz / frame.core_clock_mhz * 100.0) if frame.core_clock_mhz > 500 else 0.0
        eff_suffix = f" ({eff_pct:.1f}%)" if eff_pct >= 80.0 else ""
        self.tel_eff.setText(f"Eff {frame.effective_clock_mhz:.0f} MHz{eff_suffix}" + (" ⚠" if stretch_flag else ""))
        self.tel_vid.setText(f"VID {frame.vid_v:.4f} V")
        self.tel_ppt.setText(f"PPT {frame.ppt_w:.1f} W")

        # Update per-core live tables
        self._update_core_telemetry(frame)

        if self.sampling_vf and (self._sweep_worker is None or not self._sweep_worker.isRunning()):
            self.analyzer.add_sample(
                frame.core_clock_mhz,
                frame.vid_v,
                frame.tctl_c,
                frame.stretch_mhz,
                effective_clock_mhz=frame.effective_clock_mhz,
                ppt_w=frame.ppt_w,
            )
            self._reanalyze_vf()

        if self.monitoring_grid:
            tb = _bin_temp(frame.tctl_c)
            mb = _bin_mult(frame.core_clock_mhz)
            if tb is not None and mb is not None:
                key = f"{tb}:{mb}"
                cell = self.session.cells.setdefault(key, GridCellStat())
                cell.seconds = round(cell.seconds + 0.5, 1)
                cell.last_vid = frame.vid_v
                if stretch_flag:
                    cell.stretch_hits += 1
                self.session.last_active_key = key
                self._render_coverage_grid()

            if self._tick_counter % 4 == 0:
                self.store.save(self.session)
            if self._tick_counter % 20 == 0:
                self._check_new_whea_async()

    def _update_core_telemetry(self, frame: TelemetryFrame) -> None:
        by_id = {c.core_id: c for c in frame.cores}
        for cid in range(self.phys_cores):
            cs = by_id.get(cid)
            st = self._core_status[cid]
            if cs is not None:
                if cs.core_clock_mhz > float(st["max_mhz"]):
                    st["max_mhz"] = cs.core_clock_mhz
                st["cur_mhz"] = cs.core_clock_mhz
                st["cur_eff"] = cs.effective_clock_mhz
                st["cur_vid"] = cs.vid_v
        if self.pages.currentIndex() == 0:
            self._render_vf_core_table()
        if self.pages.currentIndex() == 1 or self.monitoring_grid:
            self._render_core_table()

    def _render_vf_core_table(self) -> None:
        mono = QFont("Cascadia Mono", 9.6)
        bold = QFont("Segoe UI Variable Text", 9.8, QFont.Weight.Bold)
        for cid in range(self.phys_cores):
            st = self._core_status[cid]
            cur_mhz = float(st.get("cur_mhz", 0.0))
            cur_eff = float(st.get("cur_eff", 0.0))
            cur_vid = float(st.get("cur_vid", 0.0))
            row_vals = [
                f"Core {cid}",
                f"{cur_mhz:.0f} MHz" if cur_mhz > 0 else "--",
                f"{cur_eff:.0f} MHz" if cur_eff > 0 else "--",
                f"{cur_vid:.4f} V" if cur_vid > 0 else "--",
            ]
            for col, txt in enumerate(row_vals):
                it = QTableWidgetItem(txt)
                it.setFont(bold if col == 0 else mono)
                it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.vf_core_table.setItem(cid, col, it)

    def _render_vf_summary_table(self) -> None:
        rows = self.analyzer.get_summary_rows()
        color_map = {code: col for code, _lbl, col in CHART_TIER_META}
        mono = QFont("Cascadia Mono", 9.4)
        bold = QFont("Segoe UI Variable Text", 9.5, QFont.Weight.Bold)
        self.vf_summary_table.setRowCount(len(rows))
        for r_idx, row in enumerate(rows):
            vals = [
                row.tier_label,
                f"{row.mult}×",
                f"{row.avg_clock_mhz:.0f} MHz",
                f"{row.avg_eff_clock_mhz:.0f} MHz",
                f"{row.avg_stretch_mhz:.0f} MHz",
                f"{row.avg_temp_c:.1f}°C",
                f"{row.avg_vid_v:.4f} V",
                f"{row.avg_ppt_w:.0f} W" if row.avg_ppt_w > 0 else "--",
                str(row.sample_count),
            ]
            for col, txt in enumerate(vals):
                it = QTableWidgetItem(txt)
                it.setFont(bold if col in (0, 1) else mono)
                it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if col == 0:
                    it.setForeground(QBrush(QColor(color_map.get(row.tier_code, "#374151"))))
                elif col == 4 and row.avg_stretch_mhz >= 20.0:
                    it.setForeground(QBrush(QColor("#B45309")))
                    it.setBackground(QBrush(QColor("#FFFBEB")))
                self.vf_summary_table.setItem(r_idx, col, it)
            self.vf_summary_table.setRowHeight(r_idx, 28)

    def _export_summary_csv(self) -> None:
        if not self.analyzer.get_summary_rows():
            QMessageBox.information(self, "无数据", "请先点击「开始扫频」采集多温区 V/F 数据后再导出 CSV。")
            return
        default_p = str(self.data_dir / "RyzenCS_VF_Summary.csv")
        out_p, _ = QFileDialog.getSaveFileName(self, "导出温频压汇总表", default_p, "CSV Files (*.csv)")
        if not out_p:
            return
        cnt = self.analyzer.export_summary_csv(Path(out_p))
        self._set_footer_msg(f"已导出 {cnt} 条汇总记录至 {out_p}")

    def _render_core_table(self) -> None:
        mono = QFont("Cascadia Mono", 9.6)
        bold = QFont("Segoe UI Variable Text", 9.8, QFont.Weight.Bold)
        for cid in range(self.phys_cores):
            st = self._core_status[cid]
            state_str = str(st["state"])
            cur_mhz = float(st.get("cur_mhz", 0.0))
            max_mhz = float(st["max_mhz"])
            cur_vid = float(st.get("cur_vid", 0.0))

            vals = [
                f"Core {cid}",
                state_str,
                str(st["single_passes"]),
                str(st["all_passes"]),
                f"{cur_mhz:.0f} MHz" if cur_mhz > 0 else "--",
                f"{max_mhz:.0f} MHz" if max_mhz > 0 else "--",
                f"{cur_vid:.4f} V" if cur_vid > 0 else "--",
                str(st["note"]),
            ]
            for col, txt in enumerate(vals):
                it = QTableWidgetItem(txt)
                it.setFont(bold if col == 0 else mono)
                if col in (0, 1, 2, 3, 4, 5, 6):
                    it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if col == 1:
                    if state_str == "运行中":
                        it.setBackground(QBrush(QColor("#EFF6FF")))
                        it.setForeground(QBrush(QColor("#0066CC")))
                    elif state_str == "通过":
                        it.setBackground(QBrush(QColor("#F0FDF4")))
                        it.setForeground(QBrush(QColor("#166534")))
                    elif state_str == "报错":
                        it.setBackground(QBrush(QColor("#FEF2F2")))
                        it.setForeground(QBrush(QColor("#991B1B")))
                    else:
                        it.setForeground(QBrush(QColor("#6B7280")))
                self.core_table.setItem(cid, col, it)

    # =========================================================================
    # HWiNFO64 & V/F Sweep Handlers
    # =========================================================================
    def _ensure_embedded_hwinfo_started(self, force: bool = False) -> None:
        if not force:
            frame, _ = self.hwinfo.read_frame()
            if frame is not None:
                return
        if self._managed_hwinfo_proc is not None and self._managed_hwinfo_proc.poll() is None:
            return
        exe = self.project_root / "hwinfo" / "HWiNFO64.exe"
        if not exe.is_file():
            return
        try:
            self._managed_hwinfo_proc = subprocess.Popen([str(exe)], cwd=str(exe.parent))
            self._set_footer_msg("正在启动内置 HWiNFO64...")
        except OSError:
            try:
                os.startfile(str(exe))
            except Exception:
                pass

    def _launch_portable_hwinfo(self) -> None:
        exe = self.project_root / "hwinfo" / "HWiNFO64.exe"
        if not exe.is_file():
            QMessageBox.information(self, "传感器", f"未找到 {exe}")
            return
        self._ensure_embedded_hwinfo_started(force=True)

    def _toggle_vf_sampling(self, checked: bool) -> None:
        if checked:
            is_mock = self._demo_mode
            if not is_mock:
                f, _ = self.hwinfo.read_frame()
                if f is None:
                    self.btn_sweep.setChecked(False)
                    QMessageBox.information(self, "传感器未连接", "请等待 HWiNFO64 连接后再扫频（可点击右上角 HWiNFO64 状态启动）。")
                    return
                if not self.smu.is_available:
                    self.btn_sweep.setChecked(False)
                    QMessageBox.warning(self, "未找到 SMU", "缺少 SMUDebugTool*/ZenStates-Core.dll。")
                    return

            self.sampling_vf = True
            self.btn_sweep.setText("停止扫频")
            self._sweep_worker = AutoSweepWorker(
                is_mock=is_mock,
                smu=self.smu,
                hwinfo=self.hwinfo,
                mock_tel=self.mock_tel,
                workload=self.workload,
                parent=self,
            )
            self._sweep_worker.progress.connect(self._set_footer_msg)
            self._sweep_worker.sample_ready.connect(self._on_sweep_sample)
            self._sweep_worker.sweep_done.connect(self._on_sweep_done)
            self._sweep_worker.start()
        else:
            if self._sweep_worker is not None and self._sweep_worker.isRunning():
                self._sweep_worker.request_abort()
                self.btn_sweep.setText("中止中...")

    def _on_sweep_sample(self, frame: TelemetryFrame) -> None:
        self.analyzer.add_sample(
            frame.core_clock_mhz,
            frame.vid_v,
            frame.tctl_c,
            frame.stretch_mhz,
            effective_clock_mhz=frame.effective_clock_mhz,
            ppt_w=frame.ppt_w,
        )
        self._reanalyze_vf()

    def _on_sweep_done(self, aborted: bool, restored_fmax: int, msg: str) -> None:
        self.sampling_vf = False
        self.workload.stop()
        if restored_fmax > 0:
            self._detected_fmax_mhz = restored_fmax
        self.btn_sweep.blockSignals(True)
        self.btn_sweep.setChecked(False)
        self.btn_sweep.setText("1. 开始扫频")
        self.btn_sweep.blockSignals(False)

        extra = ""
        if not aborted:
            if not self.analyzer.has_baseline():
                cnt = self.analyzer.lock_baseline(self._applied_cs)
                if cnt >= 2:
                    self._reanalyze_vf()
                    extra = " · 已锁定基准线"
            else:
                est = self.analyzer.estimate_real_mv_per_count(self._current_preset_key(), self._applied_cs)
                if est is not None:
                    self._mv_per_count = est
                    self._reanalyze_vf()
                    extra = f" · 灵敏度 {est:.2f} mV/格"
        self._set_footer_msg(msg + extra)

    # =========================================================================
    # Curve Shaper Matrix & BIOS Export
    # =========================================================================
    def _current_ui_cs_matrix(self) -> Dict[str, List[int]]:
        return {b: [sp.value() for sp in self._cs_spins[b]] for b in ("LOW", "MED", "HIGH")}

    def _set_ui_cs_matrix(self, mat: Dict[str, List[int]]) -> None:
        for b in ("LOW", "MED", "HIGH"):
            vals = mat.get(b, [0] * 5)
            for r in range(5):
                sp = self._cs_spins[b][r]
                sp.blockSignals(True)
                sp.setValue(int(vals[r]))
                sp.blockSignals(False)
        self._reanalyze_vf()

    def _apply_suggested_to_ui(self) -> None:
        if not self._band_results:
            return
        for b_code in ("LOW", "MED", "HIGH"):
            b_res = self._band_results.get(b_code)
            if not b_res:
                continue
            for r, rec in enumerate(b_res.recommendations):
                sp = self._cs_spins[b_code][r]
                sp.blockSignals(True)
                sp.setValue(rec.suggested_cs)
                sp.blockSignals(False)
        self._reanalyze_vf()
        self._set_footer_msg("已填入建议值，左图绿线已实时预览预期曲线；确认无倒挂后点「3. 应用到 CPU」")

    def _saved_cs_path(self) -> Path:
        return self.data_dir / "last_applied_cs.json"

    def _save_applied_cs_matrix(self, mat: Dict[str, List[int]]) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self._saved_cs_path().write_text(json.dumps(mat, ensure_ascii=False, indent=2), encoding="utf-8")
            if hasattr(self, "btn_load_saved_cs"):
                self.btn_load_saved_cs.setEnabled(True)
        except Exception:
            pass

    def _load_last_applied_cs_clicked(self) -> None:
        p = self._saved_cs_path()
        if not p.is_file():
            QMessageBox.information(self, "无历史方案", "尚未保存过已应用的 Curve Shaper 方案。")
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if all(k in data and isinstance(data[k], list) and len(data[k]) == 5 for k in ("LOW", "MED", "HIGH")):
                mat = {k: [int(x) for x in data[k]] for k in ("LOW", "MED", "HIGH")}
                self._set_ui_cs_matrix(mat)
                self._set_footer_msg("已将上次保存的 15 格方案载入表格（尚未写入 CPU，如需生效请点「3. 应用到 CPU」）")
        except Exception as exc:
            QMessageBox.warning(self, "载入失败", f"读取历史方案失败：{exc}")

    def _show_guide_dialog(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("RyzenCS-Lab 操作指南")
        dlg.resize(660, 520)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(22, 18, 22, 18)
        lay.setSpacing(14)

        body = QLabel(
            "<h3 style='margin:0 0 8px 0; color:#0F172A;'>四步完成 Curve Shaper 曲线拉直（稳如定频定压）</h3>"
            "<p style='line-height:1.65; color:#1E293B;'>"
            "<b>第 1 步 · 先点「归零对齐」：</b><br>"
            "锐龙 9000 主板固件不支持回读当前硬件里的 Curve Shaper 数值（软件启动时表格默认显示 0，不会拿旧缓存冒充实时硬件值）。"
            "首次调校前先点一次「归零对齐」，确保 CPU 当前基准干净。<br><br>"
            "<b>第 2 步 · 点「1. 开始扫频」采集实测曲线：</b><br>"
            "工具会自动跑完中温（30–59°C）、高温（60–74°C）和重载（75–86°C）三段，高频按 100 MHz 步进采集真实频率、有效频率、温度和 VID，完成后自动还原原厂 FMax。<br><br>"
            "<b>第 3 步 · 点「2. 填入拉直建议」或手动微调（实时绿线预览）：</b><br>"
            "算法按高温→中温耦合防倒挂求解，自动垫平中低频凹陷，给 BIOS 深负压 CO 兜底。<br>"
            "你在右侧任意修改 15 格中的任意数值，左侧<b>绿色「实时预期」曲线</b>都会按 2D 温频权重立即联动变化；若出现<b>电压倒挂（低倍频高于高倍频）</b>，图上会立刻标红拦截。<br><br>"
            "<b>第 4 步 · 点「3. 应用到 CPU」→ 复扫验证 → 导出 BIOS：</b><br>"
            "写入 SMU 属于临时生效（重启自动还原 BIOS，零变砖风险）。应用后再点一次「1. 开始扫频」确认实测曲线已贴合直线，日常游戏和烤机稳定后点右上角「导出 BIOS」抄入主板永久生效。"
            "</p>"
            "<p style='color:#475569; font-size:9.5pt;'>提示：关于「稳定性测试」页，每次打开软件都会自动清空上次正常结束的旧记录（仅保留异常蓝屏断点）；极限稳定性建议搭配外部 AIDA64 (CPU+FPU+Cache) 或过夜 CoreCycler 复验。</p>"
        )
        body.setWordWrap(True)
        body.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(body, 1)

        row = QHBoxLayout()
        row.addStretch()
        b_ok = QPushButton("知道了")
        b_ok.setObjectName("Primary")
        b_ok.clicked.connect(dlg.accept)
        row.addWidget(b_ok)
        lay.addLayout(row)
        dlg.exec()

    def _build_msi_bios_sheet_text(self) -> str:
        mat = self._current_ui_cs_matrix()
        freq_names = [
            ("Min Frequency", "36×"),
            ("Low Frequency", "42×"),
            ("Med Frequency", "48×"),
            ("High Frequency", f"{self._detected_fmax_mhz // 100}×"),
            ("Max Frequency", "57×"),
        ]
        temp_names = [
            ("LOW", "Low Temp (0°C)"),
            ("MED", "Med Temp (30°C)"),
            ("HIGH", "High Temp (60°C)"),
        ]
        lines = [
            "MSI X670E BIOS · Curve Shaper 参数清单",
            "路径: OC -> Advanced CPU Configuration -> AMD Overclocking -> PBO (Advanced) -> Curve Shaper",
            "-" * 72,
        ]
        for r, (fname, fhint) in enumerate(freq_names):
            lines.append(f"{fname} ({fhint})")
            for b_code, tname in temp_names:
                val = int(mat[b_code][r])
                if val == 0:
                    entry = "Disable (0)"
                elif val > 0:
                    entry = f"Enable | Positive | Magnitude {val}"
                else:
                    entry = f"Enable | Negative | Magnitude {abs(val)}"
                lines.append(f"  {tname:18s} : {entry}")
        lines.append("-" * 72)
        lines.append("注: 本工具仅调试 Curve Shaper，不改动 BIOS Curve Optimizer；0 值项保持 Disable 即可。")
        return "\n".join(lines)

    def _show_bios_copy_dialog(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("BIOS 抄写清单")
        dlg.resize(620, 480)
        lay = QVBoxLayout(dlg)
        txt = QPlainTextEdit()
        txt.setReadOnly(True)
        txt.setFont(QFont("Cascadia Mono", 9))
        content = self._build_msi_bios_sheet_text()
        txt.setPlainText(content)
        lay.addWidget(txt, 1)

        btns = QHBoxLayout()
        b_copy = QPushButton("复制")
        b_copy.setObjectName("Primary")
        b_copy.clicked.connect(lambda: (QApplication.clipboard().setText(content), self._set_footer_msg("已复制到剪贴板")))
        b_save = QPushButton("导出 .txt")
        b_save.clicked.connect(self._export_report)
        b_close = QPushButton("关闭")
        b_close.clicked.connect(dlg.accept)
        btns.addWidget(b_copy)
        btns.addWidget(b_save)
        btns.addStretch()
        btns.addWidget(b_close)
        lay.addLayout(btns)
        dlg.exec()

    def _write_current_table_to_smu(self) -> None:
        if self._last_analysis and self._last_analysis.inversion_warning:
            ans = QMessageBox.warning(
                self,
                "倒反天罡拦截",
                f"{self._last_analysis.inversion_warning}\n\n确认仍要写入？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

        mat = self._current_ui_cs_matrix()
        if self._demo_mode:
            if not self.analyzer.has_baseline():
                self.analyzer.lock_baseline(self._applied_cs)
            self._applied_cs = {k: list(v) for k, v in mat.items()}
            self._cs_hw_synced = True
            self._round_num += 1
            self.analyzer.clear(keep_baseline=True)
            self._reanalyze_vf()
            self._set_footer_msg(f"离线演示 · 已应用第 {self._round_num} 轮")
            return

        if not self.analyzer.has_baseline():
            self.analyzer.lock_baseline(self._applied_cs)

        self.btn_apply_sug.setEnabled(False)
        self._set_footer_msg("正在写入 SMU...")

        def _done(res: object) -> None:
            self.btn_apply_sug.setEnabled(True)
            if isinstance(res, tuple) and res[0]:
                self._applied_cs = {k: list(v) for k, v in mat.items()}
                self._cs_hw_synced = True
                self._save_applied_cs_matrix(mat)
                self._round_num += 1
                self.analyzer.clear(keep_baseline=True)
                self._reanalyze_vf()
                self._set_footer_msg(f"第 {self._round_num} 轮已绝对覆写至 SMU · 可重新扫频验证")
            else:
                msg = res[1] if isinstance(res, tuple) else str(res)
                QMessageBox.warning(self, "写入失败", msg)

        self._run_async(lambda: self.smu.apply_cs(mat), _done)

    def _zero_all_15_cs(self) -> None:
        zeros = {"LOW": [0] * 5, "MED": [0] * 5, "HIGH": [0] * 5}
        self._round_num = 0
        self.analyzer.clear(keep_baseline=False)
        self._set_ui_cs_matrix(zeros)
        if self._demo_mode or not self.smu.is_available:
            self._applied_cs = {k: list(v) for k, v in zeros.items()}
            self._cs_hw_synced = True
            self._reanalyze_vf()
            self._set_footer_msg("已重置为 0")
            return

        self.btn_zero.setEnabled(False)
        self._set_footer_msg("正在归零 SMU...")

        def _done(res: object) -> None:
            self.btn_zero.setEnabled(True)
            if isinstance(res, tuple) and res[0]:
                self._applied_cs = {k: list(v) for k, v in zeros.items()}
                self._cs_hw_synced = True
                self._save_applied_cs_matrix(zeros)
                self._reanalyze_vf()
                self._set_footer_msg("SMU 15 格已全部归零并同步")
            else:
                msg = res[1] if isinstance(res, tuple) else str(res)
                self._set_footer_msg(f"归零异常: {msg}")

        self._run_async(lambda: self.smu.apply_cs(zeros), _done)

    def _clear_vf_samples(self) -> None:
        self.analyzer.clear(keep_baseline=True)
        self._reanalyze_vf()
        self._set_footer_msg("已清空当前样本（保留基准线）")

    def _set_vf_strip(self, level: str, text: str) -> None:
        if not text:
            self.vf_strip.setVisible(False)
            return
        cls = {"err": "StripErr", "warn": "StripWarn", "ok": "StripOk"}.get(level, "StripWarn")
        self.vf_strip.setText(text)
        self.vf_strip.setProperty("class", cls)
        self._repolish(self.vf_strip)
        self.vf_strip.setVisible(True)

    def _set_stab_strip(self, level: str, text: str) -> None:
        if not text:
            self.stab_strip.setVisible(False)
            return
        cls = {"err": "StripErr", "warn": "StripWarn", "ok": "StripOk"}.get(level, "StripWarn")
        self.stab_strip.setText(text)
        self.stab_strip.setProperty("class", cls)
        self._repolish(self.stab_strip)
        self.stab_strip.setVisible(True)

    def _reanalyze_vf(self) -> None:
        preset = self._current_preset_key()
        mv_pc = self._mv_per_count
        anchors = ANCHOR_PRESETS.get(preset, next(iter(ANCHOR_PRESETS.values())))
        ui_mat = self._current_ui_cs_matrix()

        if self._cs_hw_synced:
            self._set_status_dot(self.cs_sync_pill, "ok", "已同步 (本次写入)")
        else:
            self._set_status_dot(self.cs_sync_pill, "warn", "固件不支持回读")

        # Coupled multi-band solving: solve HIGH (60°C, 100% pure weight) FIRST,
        # then pass HIGH's thermal bleed-through into MED (30–59°C) so both curves straighten accurately!
        self._band_results = {}
        warnings: List[str] = []

        hi_res = self.analyzer.analyze(
            anchor_preset_name=preset,
            user_cs_offsets=ui_mat["HIGH"],
            applied_cs_offsets=self._applied_cs["HIGH"],
            mv_per_count=mv_pc,
            temp_band="HIGH",
            strategy=STRATEGY_STRAIGHTEN,
            user_cs_matrix=ui_mat,
            applied_cs_matrix=self._applied_cs,
        )
        self._band_results["HIGH"] = hi_res
        if hi_res.inversion_warning:
            warnings.append(f"[高温 60°C] {hi_res.inversion_warning}")

        hi_deltas = [
            hi_res.recommendations[i].suggested_cs - self._applied_cs["HIGH"][i]
            for i in range(5)
        ]
        med_res = self.analyzer.analyze(
            anchor_preset_name=preset,
            user_cs_offsets=ui_mat["MED"],
            applied_cs_offsets=self._applied_cs["MED"],
            mv_per_count=mv_pc,
            temp_band="MED",
            strategy=STRATEGY_STRAIGHTEN,
            user_cs_matrix=ui_mat,
            applied_cs_matrix=self._applied_cs,
            coupled_high_deltas=hi_deltas,
        )
        self._band_results["MED"] = med_res
        if med_res.inversion_warning:
            warnings.append(f"[中温 30°C] {med_res.inversion_warning}")

        low_res = self.analyzer.analyze(
            anchor_preset_name=preset,
            user_cs_offsets=ui_mat["LOW"],
            applied_cs_offsets=self._applied_cs["LOW"],
            mv_per_count=mv_pc,
            temp_band="LOW",
            strategy=STRATEGY_STRAIGHTEN,
            user_cs_matrix=ui_mat,
            applied_cs_matrix=self._applied_cs,
        )
        self._band_results["LOW"] = low_res
        if low_res.inversion_warning:
            warnings.append(f"[低温 0°C] {low_res.inversion_warning}")

        band_info = [("LOW", "0°C", 1), ("MED", "30°C", 3), ("HIGH", "60°C", 5)]
        t_band = self.temp_filter_combo.currentData() or "ALL"
        if t_band in self._band_results:
            view_res = self._band_results[t_band]
        else:
            view_res = self.analyzer.analyze(
                anchor_preset_name=preset,
                user_cs_offsets=ui_mat["HIGH"],
                applied_cs_offsets=self._applied_cs["HIGH"],
                mv_per_count=mv_pc,
                temp_band="ALL",
                strategy=STRATEGY_STRAIGHTEN,
                user_cs_matrix=ui_mat,
                applied_cs_matrix=self._applied_cs,
            )
            if view_res.inversion_warning and not warnings:
                warnings.append(view_res.inversion_warning)

        self._last_analysis = view_res
        self.vf_chart.set_result(view_res)
        self._render_vf_summary_table()

        e_mhz = int(anchors[-1][1] * 100)
        if not self._demo_mode and self._detected_fmax_mhz < e_mhz - 50:
            f_txt = f"FMax {self._detected_fmax_mhz} MHz (未开 +200)"
        else:
            f_txt = f"FMax {self._detected_fmax_mhz} MHz"
        if view_res.thermal_drift_mv_per_c is not None:
            f_txt += f" · 温漂 {view_res.thermal_drift_mv_per_c:+.2f} mV/°C"
        if view_res.high_freq_bloat_mv is not None and view_res.high_freq_bloat_mult is not None:
            f_txt += f" · {view_res.high_freq_bloat_mult}× 高温差 {view_res.high_freq_bloat_mv:+.0f} mV"
        self.fmax_note_lbl.setText(f_txt)

        cnts = self.analyzer.band_sample_counts()
        t_part = f" · {view_res.min_temp_c:.0f}–{view_res.max_temp_c:.0f}°C" if view_res.avg_temp_c is not None else ""
        rms_part = ""
        if view_res.rms_error_mv is not None:
            if (
                view_res.preview_rms_error_mv is not None
                and abs(view_res.preview_rms_error_mv - view_res.rms_error_mv) >= 0.3
            ):
                rms_part = f" · RMS {view_res.rms_error_mv:.1f} → 预期 {view_res.preview_rms_error_mv:.1f} mV"
            else:
                rms_part = f" · RMS {view_res.rms_error_mv:.1f} mV"
        self.vf_stats_lbl.setText(f"第 {self._round_num} 轮 · {cnts['ALL']} 样本{t_part}{rms_part} · {mv_pc:.1f} mV/格")

        mono_f = QFont("Cascadia Mono", 9.2)
        bold_f = QFont("Segoe UI Variable Text", 9.6, QFont.Weight.Bold)
        for r, (lbl, am) in enumerate(anchors):
            short_lbl = lbl.split()[0]
            h_item = QTableWidgetItem(f"{short_lbl}\n{am:.0f}×")
            h_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            h_item.setFont(bold_f)
            h_item.setBackground(QBrush(QColor("#F8FAFC")))
            self.cs_table.setItem(r, 0, h_item)

            for b_code, _b_name, info_col in band_info:
                rec = self._band_results[b_code].recommendations[r]
                if rec.measured_vid_v is None:
                    if b_code == "LOW":
                        txt = "未触达"
                    elif am > (self._detected_fmax_mhz / 100.0 + 0.6) and not self._demo_mode:
                        txt = "超出 FMax"
                    else:
                        txt = "--"
                    fg, bg = QColor("#64748B"), QColor("#FFFFFF")
                else:
                    txt = f"{rec.measured_vid_v:.3f}V  {rec.measured_temp_c:.0f}°C\n偏差 {rec.sag_mv:+.0f}mV · 建议 {rec.suggested_cs:+d}"
                    fg = QColor("#0F6CBD") if rec.suggested_cs != 0 else QColor("#1E293B")
                    bg = QColor("#F0F7FF") if rec.suggested_cs != 0 else QColor("#FFFFFF")
                it = QTableWidgetItem(txt)
                it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                it.setFont(mono_f)
                it.setForeground(QBrush(fg))
                it.setBackground(QBrush(bg))
                if rec.measured_vid_v is not None and self._cs_hw_synced:
                    it.setToolTip(f"当前 CPU 已生效 CS: {self._applied_cs[b_code][r]:+d}")
                self.cs_table.setItem(r, info_col, it)

        all_settled = (
            len(view_res.bins) >= 5
            and all(
                abs(rec.suggested_cs - self._applied_cs.get(t_band, [0] * 5)[i]) <= 1
                for i, rec in enumerate(view_res.recommendations)
                if rec.measured_vid_v is not None
            )
        ) if t_band in self._applied_cs else False

        if warnings:
            self._set_vf_strip("err", warnings[0])
        elif not self._demo_mode and not self._cs_hw_synced:
            self._set_vf_strip("warn", "提示：Zen 5 固件不支持回读当前 CS，建议先点「归零对齐」，再点「1. 开始扫频」（可点右上角「操作指南」查看步骤）")
        elif (
            self._round_num >= 1
            and view_res.rms_error_mv is not None
            and len(view_res.bins) >= 5
            and (view_res.rms_error_mv <= 6.0 or (all_settled and view_res.rms_error_mv <= 10.0))
        ):
            self._set_vf_strip("ok", f"曲线已贴合直线（RMS {view_res.rms_error_mv:.1f} mV），无倒挂风险；可点右上角「导出 BIOS」")
        else:
            self._set_vf_strip("", "")

    # =========================================================================
    # VIEW 2 Handlers: y-cruncher Stability Runner + 2D Grid + WHEA
    # =========================================================================
    def _selected_yc_tests(self) -> List[str]:
        return [tag for tag, cb in self._yc_test_checks.items() if cb.isChecked()]

    def _on_stab_mode_changed(self) -> None:
        mode = str(self.stab_mode_combo.currentData())
        self.yc_freq_limit_combo.setEnabled(mode in (MODE_CORE_CYCLE, MODE_ALL_CORE))
        self.yc_thread_combo.setEnabled(mode in (MODE_STANDARD, MODE_CORE_CYCLE))
        presets = {
            MODE_STANDARD: (60, 1, "2G", THREAD_MODE_1T),
            MODE_CORE_CYCLE: (180, 2, "2G", THREAD_MODE_ALT),
            MODE_TRANSIENT: (180, 1, "2G", THREAD_MODE_1T),
            MODE_ALL_CORE: (300, 1, "4G", THREAD_MODE_2T),
        }
        if mode in presets:
            dur, rnds, mem, tmode = presets[mode]
            self.yc_dur_spin.setValue(dur)
            self.yc_rounds_spin.setValue(rnds)
            self.yc_mem_combo.setCurrentText(mem)
            idx_t = self.yc_thread_combo.findData(tmode)
            if idx_t >= 0:
                self.yc_thread_combo.setCurrentIndex(idx_t)

    def _toggle_stability_run(self, checked: bool) -> None:
        mode = str(self.stab_mode_combo.currentData())
        if checked:
            if mode != MODE_MONITOR_ONLY and (self.yc_exe is None or not self.yc_exe.is_file()):
                self.btn_stab_toggle.setChecked(False)
                QMessageBox.warning(self, "缺少 y-cruncher", "未在项目目录找到 y-cruncher*/y-cruncher.exe。")
                return

            self.monitoring_grid = True
            self.session.running = True
            self.store.save(self.session)
            self.btn_stab_toggle.setText("停止测试")
            self._set_stab_strip("", "")
            self._run_errors = []

            for cid in range(self.phys_cores):
                self._core_status[cid].update(
                    {"state": "待测", "single_passes": 0, "all_passes": 0, "max_mhz": 0.0, "note": ""}
                )
            self._render_core_table()

            self._run_async(
                lambda: len(query_recent_stability_events(hours_back=24, max_events=25)),
                lambda cnt: setattr(self, "_whea_baseline_count", int(cnt)) if isinstance(cnt, int) else None,
            )

            if mode == MODE_MONITOR_ONLY:
                self.stab_progress_lbl.setText("外部负载监控中")
                self._set_footer_msg("温频覆盖与 WHEA 监控运行中")
                return

            orig_fmax = self._detected_fmax_mhz if self._detected_fmax_mhz >= 4500 else 5500
            is_mock = self._demo_mode
            freq_limit = int(self.yc_freq_limit_combo.currentData() or 0) if mode in (MODE_CORE_CYCLE, MODE_ALL_CORE) else 0
            need_freq_ctrl = (mode == MODE_STANDARD) or (freq_limit > 0)
            freq_cap_fn = None
            freq_restore_fn = None

            if need_freq_ctrl:
                if not is_mock and self.smu.is_available:
                    ok_f, fv, _ = self.smu.get_fmax()
                    if ok_f and fv >= 4500:
                        orig_fmax = fv
                        self._detected_fmax_mhz = fv

                def _cap_freq(target_mhz: int) -> int:
                    if is_mock:
                        self.mock_tel.set_sim_load(0.65, target_mult=target_mhz / 100.0)
                        return target_mhz
                    if target_mhz < 4600:
                        if self.smu.is_available:
                            self.smu.set_fmax(orig_fmax)
                        _set_procfreqmax(target_mhz)
                        return target_mhz
                    _set_procfreqmax(0)
                    if self.smu.is_available:
                        ok_s, actual, _ = self.smu.set_fmax(target_mhz)
                        return actual if ok_s else target_mhz
                    return target_mhz

                def _restore_freq() -> None:
                    if not is_mock:
                        _set_procfreqmax(0)
                        if self.smu.is_available:
                            self.smu.set_fmax(orig_fmax)

                freq_cap_fn = _cap_freq
                freq_restore_fn = _restore_freq

            tests = self._selected_yc_tests() or list(DEFAULT_ZEN5_TESTS)
            cfg = StabilityConfig(
                mode=mode,
                tests=tests,
                duration_sec=self.yc_dur_spin.value(),
                rounds=self.yc_rounds_spin.value(),
                mem_spec=self.yc_mem_combo.currentText(),
                max_temp_c=float(self.yc_max_temp_spin.value()),
                physical_cores=self.phys_cores,
                fmax_mhz=orig_fmax,
                freq_limit_mhz=freq_limit,
                thread_mode=str(self.yc_thread_combo.currentData() or THREAD_MODE_1T),
                enable_light_transient=True,
            )
            self.yc_console.clear()
            self.insp_tabs.setCurrentWidget(self.yc_console)
            self._yc_worker = YCruncherWorker(
                exe_path=self.yc_exe,  # type: ignore[arg-type]
                config=cfg,
                temp_provider=lambda: self._latest_temp_c,
                freq_cap_fn=freq_cap_fn,
                freq_restore_fn=freq_restore_fn,
                workload=self.workload,
                parent=self,
            )
            self._yc_worker.log_line.connect(self.yc_console.appendPlainText)
            self._yc_worker.progress_text.connect(self.stab_progress_lbl.setText)
            self._yc_worker.core_state.connect(self._on_yc_core_state)
            self._yc_worker.error_record.connect(self._on_yc_error_record)
            self._yc_worker.finished_summary.connect(self._on_yc_finished)
            self._yc_worker.start()
        else:
            self._stop_stability_run()

    def _stop_stability_run(self) -> None:
        if self._yc_worker is not None and self._yc_worker.isRunning():
            self._yc_worker.request_abort()
        self.monitoring_grid = False
        self.session.running = False
        self.store.save(self.session)
        self.btn_stab_toggle.blockSignals(True)
        self.btn_stab_toggle.setChecked(False)
        self.btn_stab_toggle.setText("开始测试")
        self.btn_stab_toggle.blockSignals(False)
        self.stab_progress_lbl.setText("已停止")
        self._refresh_diagnosis()

    def _on_yc_core_state(self, core_idx: int, state: str, pass_cnt: int, scope: str, note: str) -> None:
        label_map = {"running": "运行中", "pass": "通过", "fail": "报错", "idle": "已中止"}
        s_txt = label_map.get(state, state)
        targets = range(self.phys_cores) if core_idx < 0 else [core_idx]
        count_key = "single_passes" if scope == "single" else "all_passes"
        for cid in targets:
            if cid in self._core_status:
                self._core_status[cid]["state"] = s_txt
                if pass_cnt > 0:
                    self._core_status[cid][count_key] = int(self._core_status[cid][count_key]) + pass_cnt
                self._core_status[cid]["note"] = note
        self._render_core_table()

    def _on_yc_error_record(self, rec: RunErrorRecord) -> None:
        self._run_errors.append(rec)
        tag = f"Core {rec.core_idx}" if rec.core_idx >= 0 else "全核"
        self._set_stab_strip("err", f"稳定性异常 [{tag} · {rec.freq_mhz} MHz]: {rec.detail}")
        if self.session.last_active_key:
            cell = self.session.cells.setdefault(self.session.last_active_key, GridCellStat())
            cell.error_hits += 1
            cell.error_note = f"{tag} {rec.detail}"
            self.store.save(self.session)
            self._render_coverage_grid()
        self._refresh_diagnosis()
        self.insp_tabs.setCurrentWidget(self.diag_table)

    def _on_yc_finished(self, ok: bool, summary: str) -> None:
        self.monitoring_grid = False
        self.session.running = False
        self.store.save(self.session)
        self.btn_stab_toggle.blockSignals(True)
        self.btn_stab_toggle.setChecked(False)
        self.btn_stab_toggle.setText("开始测试")
        self.btn_stab_toggle.blockSignals(False)
        self.stab_progress_lbl.setText(summary)
        self._set_footer_msg(summary)
        self._set_stab_strip("ok" if ok else "err", summary)
        self._refresh_diagnosis()
        self.insp_tabs.setCurrentWidget(self.diag_table)
        self._refresh_whea_async()

    def _refresh_diagnosis(self) -> List[DiagnosisItem]:
        per_core_single = {cid: int(self._core_status[cid]["single_passes"]) for cid in range(self.phys_cores)}
        items = analyze_stability_findings(
            session=self.session,
            run_errors=self._run_errors,
            whea_events=self._latest_whea_events,
            preset_key=self._current_preset_key(),
            fmax_mhz=self._detected_fmax_mhz,
            per_core_single_passes=per_core_single,
            duration_sec=self.yc_dur_spin.value(),
        )
        sev_map = {
            "error": ("修复", "#FEF2F2", "#991B1B"),
            "warn": ("注意", "#FFFBEB", "#92400E"),
            "ok": ("通过", "#F0FDF4", "#166534"),
            "info": ("提示", "#F7F8FA", "#374151"),
        }
        self.diag_table.setRowCount(len(items))
        for r, item in enumerate(items):
            badge, bg_hex, fg_hex = sev_map.get(item.severity, sev_map["info"])
            it0 = QTableWidgetItem(f"[{badge}] {item.target}")
            it0.setBackground(QBrush(QColor(bg_hex)))
            it0.setForeground(QBrush(QColor(fg_hex)))
            it0.setFont(QFont("Microsoft YaHei UI", 8.8, QFont.Weight.Bold))
            it1 = QTableWidgetItem(f"依据：{item.evidence}\n建议：{item.action}")
            self.diag_table.setItem(r, 0, it0)
            self.diag_table.setItem(r, 1, it1)
        self.diag_table.resizeRowsToContents()
        for r, item in enumerate(items):
            est_h = max(96, 52 + ((len(item.evidence) + len(item.action)) // 22) * 20)
            if self.diag_table.rowHeight(r) < est_h:
                self.diag_table.setRowHeight(r, est_h)
        return items

    def _clear_grid(self) -> None:
        self.session = CoverageSession(running=self.monitoring_grid)
        self._run_errors = []
        self.store.save(self.session)
        self._render_coverage_grid()
        self._refresh_diagnosis()

    def _check_new_whea_async(self) -> None:
        def _done(evs: object) -> None:
            if not isinstance(evs, list):
                return
            if len(evs) > self._whea_baseline_count and self.session.last_active_key:
                self._whea_baseline_count = len(evs)
                cell = self.session.cells.setdefault(self.session.last_active_key, GridCellStat())
                cell.error_hits += 1
                cell.error_note = evs[0].summary
                self.store.save(self.session)
                self._render_coverage_grid()
                self._populate_whea_table(evs)
                self._set_stab_strip("err", f"检测到新 WHEA 日志: {evs[0].summary}")

        self._run_async(lambda: query_recent_stability_events(hours_back=24, max_events=25), _done)

    def _refresh_whea_async(self) -> None:
        self._run_async(
            lambda: query_recent_stability_events(hours_back=168, max_events=20),
            lambda evs: self._populate_whea_table(evs) if isinstance(evs, list) else None,
        )

    def _populate_whea_table(self, evs: List[StabilityEvent]) -> None:
        self._latest_whea_events = list(evs)
        if not evs:
            self.whea_table.setRowCount(1)
            it = QTableWidgetItem("近 7 天无 WHEA 18/19 或 Kernel-Power 41 记录")
            it.setForeground(QBrush(QColor("#166534")))
            self.whea_table.setItem(0, 4, it)
            self._refresh_diagnosis()
            return
        self.whea_table.setRowCount(len(evs))
        for r, ev in enumerate(evs):
            core_s = f"Core {ev.physical_core}" if ev.physical_core is not None else "-"
            for c, txt in enumerate((ev.time_created, ev.provider, str(ev.event_id), core_s, ev.summary)):
                it = QTableWidgetItem(txt)
                if c in (2, 3):
                    it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.whea_table.setItem(r, c, it)
            self.whea_table.setRowHeight(r, 22)
        self._refresh_diagnosis()

    def _render_coverage_grid(self) -> None:
        daily_valid, daily_total, stretch_count, err_count = 0, 0, 0, 0
        bold_f = QFont("Cascadia Mono", 8.0, QFont.Weight.Bold)
        cell_f = QFont("Cascadia Mono", 7.8)
        max_m = max(50, self._detected_fmax_mhz // 100)

        for r, tb in enumerate(TEMP_BINS):
            ti = QTableWidgetItem(f"{tb}")
            ti.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            ti.setFont(bold_f)
            ti.setBackground(QBrush(QColor("#F7F8FA")))
            self.cov_table.setItem(r, 0, ti)

            for c_idx, mb in enumerate(MULT_BINS, start=1):
                in_daily_zone = is_in_daily_envelope(tb, mb, max_m)
                if in_daily_zone:
                    daily_total += 1
                st = self.session.cells.get(f"{tb}:{mb}")
                if st is None or (st.seconds <= 0 and st.error_hits == 0):
                    if in_daily_zone:
                        it = QTableWidgetItem("")
                        it.setBackground(QBrush(QColor("#FFFFFF")))
                    else:
                        it = QTableWidgetItem("")
                        it.setBackground(QBrush(QColor("#F3F4F6")))
                else:
                    if st.error_hits > 0:
                        err_count += 1
                        it = QTableWidgetItem("ERR")
                        it.setBackground(QBrush(QColor("#FCA5A5")))
                        it.setForeground(QBrush(QColor("#7F1D1D")))
                        it.setToolTip(st.error_note or "计算报错/WHEA/重启")
                    elif st.stretch_hits > 0 and tb < THERMAL_WALL_TEMP_C:
                        stretch_count += 1
                        if in_daily_zone and st.seconds >= VALID_CELL_MIN_SEC:
                            daily_valid += 1
                        sec_txt = "<1!" if st.seconds < 1.0 else f"{st.seconds:.0f}!"
                        it = QTableWidgetItem(sec_txt)
                        it.setBackground(QBrush(QColor("#FDE68A")))
                        it.setForeground(QBrush(QColor("#92400E")))
                        it.setToolTip(f"{tb}°C · {mb}× · 非撞墙拉伸 {st.stretch_hits} 次 · 累计 {st.seconds:.1f}s")
                    elif st.seconds < VALID_CELL_MIN_SEC:
                        # 停留不足 5s 仅灰字记录，不计入有效覆盖、不涂假绿！
                        sec_txt = "<1" if st.seconds < 1.0 else f"{int(st.seconds)}"
                        it = QTableWidgetItem(sec_txt)
                        it.setBackground(QBrush(QColor("#FFFFFF" if in_daily_zone else "#F3F4F6")))
                        it.setForeground(QBrush(QColor("#9CA3AF")))
                        it.setToolTip(f"{tb}°C · {mb}× · 仅停留 {st.seconds:.1f}s（≥5s 计为有效覆盖）")
                    else:
                        if in_daily_zone:
                            daily_valid += 1
                        it = QTableWidgetItem(f"{int(st.seconds)}")
                        if st.seconds >= 15:
                            bg, fg = QColor("#16A34A"), QColor("#FFFFFF")
                        else:
                            bg, fg = QColor("#86EFAC"), QColor("#14532D")
                        it.setBackground(QBrush(bg))
                        it.setForeground(QBrush(fg))
                        it.setToolTip(f"{tb}°C · {mb}× · 有效停留 {st.seconds:.1f}s · VID {st.last_vid:.4f}V")
                    it.setFont(cell_f)
                    it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.cov_table.setItem(r, c_idx, it)

        pct = int(round(daily_valid * 100.0 / max(1, daily_total)))
        self.stab_kpi_lbl.setText(
            f"有效覆盖(≥5s) {daily_valid}/{daily_total} ({pct}%) · 缺压拉伸 {stretch_count} · 异常 {err_count}"
        )

    def _export_report(self) -> None:
        default_p = str(self.data_dir / "RyzenCS_Report.txt")
        out_p, _ = QFileDialog.getSaveFileName(self, "导出报告", default_p, "Text Files (*.txt)")
        if not out_p:
            return
        diag_items = self._refresh_diagnosis()
        lines = [
            self._build_msi_bios_sheet_text(),
            "",
            "--- 稳定性诊断与修复建议 ---",
        ]
        for d in diag_items:
            lines.append(f"[{d.severity.upper()}] {d.target}")
            lines.append(f"  依据: {d.evidence}")
            lines.append(f"  建议: {d.action}")
        lines.extend([
            "",
            "--- 异常与拉伸温频格明细 ---",
            f"有效覆盖格(>=5s): {sum(1 for s in self.session.cells.values() if s.seconds >= VALID_CELL_MIN_SEC)}",
            f"异常格: {sum(1 for s in self.session.cells.values() if s.error_hits > 0)}",
            f"重启恢复: {self.session.crash_recoveries}",
        ])
        for k, st in sorted(self.session.cells.items()):
            if st.error_hits > 0 or st.stretch_hits > 0:
                lines.append(f"  {k} | {st.seconds:.1f}s | stretch={st.stretch_hits} | err={st.error_hits} | {st.error_note}")
        Path(out_p).write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._set_footer_msg(f"已导出至 {out_p}")

    def closeEvent(self, event) -> None:
        self._timer.stop()
        if self._sweep_worker is not None and self._sweep_worker.isRunning():
            self._sweep_worker.request_abort()
            self._sweep_worker.wait(2000)
        if self._yc_worker is not None and self._yc_worker.isRunning():
            self._yc_worker.request_abort()
            self._yc_worker.wait(2000)
        self.workload.stop()
        _atexit_restore_procfreqmax()
        self.smu.close()
        if self._managed_hwinfo_proc is not None and self._managed_hwinfo_proc.poll() is None:
            try:
                self._managed_hwinfo_proc.terminate()
                self._managed_hwinfo_proc.wait(timeout=2.0)
            except Exception:
                pass
        for th in list(self._bg_threads):
            th.wait(500)
        self.session.running = False
        self.store.save(self.session)
        super().closeEvent(event)
