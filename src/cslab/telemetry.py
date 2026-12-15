"""Read-only HWiNFO64 Shared Memory telemetry reader + realistic Zen 5 9700X mock source."""

from __future__ import annotations

import ctypes
import math
import random
import re
import struct
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

FILE_MAP_READ = 0x0004
SHM_NAMES = ("Global\\HWiNFO_SENS_SM2", "Local\\HWiNFO_SENS_SM2")
HEADER_FMT = "<IIIqIIIIII"
HEADER_SIZE = struct.calcsize(HEADER_FMT)
READING_PREFIX_FMT = "<III128s128s16sdddd"
READING_PREFIX_SIZE = struct.calcsize(READING_PREFIX_FMT)


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _cstr(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("mbcs", errors="ignore").strip()


@dataclass
class CoreSample:
    core_id: int
    core_clock_mhz: float
    effective_clock_mhz: float
    vid_v: float
    temp_c: Optional[float] = None


@dataclass
class TelemetryFrame:
    timestamp: str
    source: str                 # HWINFO_SHM | MOCK
    tctl_c: float
    ppt_w: float
    core_clock_mhz: float       # 当前活跃核最高 Core Clock
    effective_clock_mhz: float  # 当前活跃核最高 Effective Clock
    vid_v: float                # 当前活跃核 VID
    stretch_mhz: float          # Core Clock - Effective Clock（检测时钟拉伸）
    cores: List[CoreSample] = field(default_factory=list)


class HWiNFOReader:
    """100% read-only HWiNFO64 Shared Memory reader (zero drivers, zero writes)."""

    def __init__(self) -> None:
        self._k32 = ctypes.windll.kernel32 if hasattr(ctypes, "windll") else None
        if self._k32 is not None:
            self._k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
            self._k32.OpenFileMappingW.restype = wintypes.HANDLE
            self._k32.MapViewOfFile.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t
            ]
            self._k32.MapViewOfFile.restype = ctypes.c_void_p
            self._k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
            self._k32.UnmapViewOfFile.restype = wintypes.BOOL
            self._k32.CloseHandle.argtypes = [wintypes.HANDLE]
            self._k32.CloseHandle.restype = wintypes.BOOL

    def read_frame(self) -> Tuple[Optional[TelemetryFrame], str]:
        if self._k32 is None:
            return None, "非 Windows 环境"

        handle = None
        for name in SHM_NAMES:
            h = self._k32.OpenFileMappingW(FILE_MAP_READ, False, name)
            if h:
                handle = h
                break
        if not handle:
            return None, (
                "未检测到 HWiNFO64 共享内存。请以「仅传感器」启动 HWiNFO64，"
                "在 Settings -> Main Settings 勾选 Shared Memory Support。"
            )

        view = None
        try:
            view = self._k32.MapViewOfFile(handle, FILE_MAP_READ, 0, 0, HEADER_SIZE)
            if not view:
                return None, "无法映射 HWiNFO64 共享内存头"
            hdr = ctypes.string_at(view, HEADER_SIZE)
            self._k32.UnmapViewOfFile(view)
            view = None

            sig, ver, rev, _, _, _, _, off_r, sz_r, num_r = struct.unpack(HEADER_FMT, hdr)
            if sig != 0x53695748:
                return None, f"共享内存签名异常: {hex(sig)}"

            total = off_r + sz_r * num_r
            view = self._k32.MapViewOfFile(handle, FILE_MAP_READ, 0, 0, total)
            if not view:
                return None, "无法映射 HWiNFO64 传感器区"
            buf = ctypes.string_at(view, total)

            tctl, ppt = 0.0, 0.0
            core_clks: Dict[int, float] = {}
            eff_clks: Dict[int, float] = {}
            vids: Dict[int, float] = {}
            temps: Dict[int, float] = {}

            re_eff = re.compile(r"Core\s+#?(\d+)\s+(?:T\d+\s+)?Effective\s+Clock", re.I)
            re_clk = re.compile(r"Core\s+#?(\d+)\s+(?:T\d+\s+)?Clock\b", re.I)
            re_vid = re.compile(r"Core\s+#?(\d+)\s+VID", re.I)
            re_tmp = re.compile(r"Core\s+#?(\d+)\s*\(|Core\s+#?(\d+)\s+Temp", re.I)

            for i in range(num_r):
                off = off_r + i * sz_r
                if off + READING_PREFIX_SIZE > len(buf):
                    break
                r_type, _, _, lbl_o, lbl_u, _unit_b, val, _, _, _ = struct.unpack_from(READING_PREFIX_FMT, buf, off)
                lbl = _cstr(lbl_o) or _cstr(lbl_u)
                v = float(val)

                # HWiNFO tReading 枚举: 1=TEMP(°C), 2=VOLT(V), 5=POWER(W), 6=CLOCK(MHz)
                # 用原生枚举替代 unit 字符串匹配，彻底避免中文 Windows GBK 解码 °C 乱码导致漏读温度！
                if r_type == 1:
                    if "Tctl/Tdie" in lbl:
                        tctl = v
                    elif tctl == 0.0 and ("CPU Die" in lbl or "CCD1 (Tdie)" in lbl or "CPU Package" in lbl):
                        tctl = v
                    m = re_tmp.search(lbl)
                    if m and "Distance" not in lbl:
                        temps[int(m.group(1) or m.group(2))] = v
                elif r_type == 5:
                    if ("CPU Package Power" in lbl or "CPU PPT" in lbl) and ppt == 0.0:
                        ppt = v
                elif r_type == 6:
                    m = re_eff.search(lbl)
                    if m:
                        cid = int(m.group(1))
                        eff_clks[cid] = max(eff_clks.get(cid, 0.0), v)
                        continue
                    if "Effective" not in lbl:
                        m = re_clk.search(lbl)
                        if m:
                            cid = int(m.group(1))
                            core_clks[cid] = max(core_clks.get(cid, 0.0), v)
                elif r_type == 2:
                    m = re_vid.search(lbl)
                    if m:
                        vids[int(m.group(1))] = v

            if tctl == 0.0 and temps:
                tctl = max(temps.values())

            cids = sorted(set(eff_clks) | set(core_clks) | set(vids))
            cores = [
                CoreSample(
                    core_id=cid,
                    core_clock_mhz=round(core_clks.get(cid, eff_clks.get(cid, 0.0)), 1),
                    effective_clock_mhz=round(eff_clks.get(cid, core_clks.get(cid, 0.0)), 1),
                    vid_v=round(vids.get(cid, 0.0), 4),
                    temp_c=round(temps[cid], 1) if cid in temps else None,
                )
                for cid in cids
            ]

            if cores:
                # 消除「8 核体制差异 + 随机跳核」导致的 ±80mV 锯齿假尖刺（复读坤第 1-2 页）：
                # 优先锁定固定基准核 Core 0（只要 Core 0 处于活跃状态，即频率落在最高核 200MHz 以内）；
                # 仅当 Core 0 休眠时才回退至最高核心频率核。
                peak_clk = max(c.core_clock_mhz for c in cores)
                core0 = next((c for c in cores if c.core_id == 0), None)
                if core0 is not None and core0.core_clock_mhz >= peak_clk - 200.0 and core0.vid_v > 0.5:
                    lead = core0
                else:
                    lead = max(cores, key=lambda c: c.core_clock_mhz)
                max_clk = lead.core_clock_mhz
                max_eff = lead.effective_clock_mhz
                active_vid = lead.vid_v
                # 仅在有效频率接近满载(>3500MHz)且显著低于核心频率时计为时钟拉伸
                stretch = max(0.0, round(max_clk - max_eff, 1)) if max_eff > 3500 else 0.0
            else:
                max_eff, max_clk, active_vid, stretch = 0.0, 0.0, 0.0, 0.0

            frame = TelemetryFrame(
                timestamp=now_iso(),
                source="HWINFO_SHM",
                tctl_c=round(tctl, 1),
                ppt_w=round(ppt, 1),
                core_clock_mhz=max_clk,
                effective_clock_mhz=max_eff,
                vid_v=active_vid,
                stretch_mhz=stretch,
                cores=cores,
            )
            return frame, f"已直连 HWiNFO64 共享内存 (v{ver}.{rev}, 识别 {len(cores)} 核)"
        finally:
            if view:
                self._k32.UnmapViewOfFile(view)
            self._k32.CloseHandle(handle)


class MockZen5Telemetry:
    """Realistic Zen 5 9700X simulator (concave V/F curve + thermal inertia) for offline practice."""

    def __init__(self, seed: int = 9700) -> None:
        self._rng = random.Random(seed)
        self._t0 = time.monotonic()
        self._temp = 44.0
        self._target_mult = 46.0
        self._load_level = 0.3  # 0.0 .. 1.0

    def set_sim_load(self, load_level: float, target_mult: Optional[float] = None) -> None:
        self._load_level = max(0.0, min(1.0, load_level))
        if target_mult is not None:
            self._target_mult = target_mult

    @staticmethod
    def concave_vf_voltage(mult: float, temp_c: float) -> float:
        """Concave default Zen 5 V/F curve (resembling the red curve on Page 6 & 10)."""
        x = max(0.0, min(1.0, (mult - 36.0) / 19.5))
        # 下凹曲线：低中频升得慢，靠近 55.5x 时陡然上翘
        base_v = 0.915 + 0.145 * x + 0.215 * (x ** 2.7)
        temp_drift = max(0.0, (temp_c - 35.0)) * 0.0007
        return round(base_v + temp_drift, 4)

    def read_frame(self, sweep_mode: bool = False) -> TelemetryFrame:
        dt = time.monotonic() - self._t0
        if sweep_mode:
            # 模拟脉冲测试时温度和倍频在大网格里动态穿梭
            phase = (dt * 0.55) % (2 * math.pi)
            mult = 37.0 + (0.5 + 0.5 * math.sin(phase)) * 18.5
            target_t = 38.0 + (0.5 + 0.5 * math.cos(phase * 0.7)) * 44.0
        else:
            mult = self._target_mult + self._rng.uniform(-0.3, 0.3)
            target_t = 40.0 + self._load_level * 40.0

        self._temp += (target_t - self._temp) * 0.22 + self._rng.uniform(-0.4, 0.4)
        self._temp = max(25.0, min(92.0, self._temp))

        freq_mhz = round(mult * 100.0, 1)
        vid = self.concave_vf_voltage(mult, self._temp)
        stretch = round(self._rng.uniform(0.0, 14.0), 1)
        core_clk = round(freq_mhz + stretch, 1)

        cores = [
            CoreSample(
                core_id=i,
                core_clock_mhz=round(core_clk - self._rng.uniform(0, 60), 1),
                effective_clock_mhz=round(freq_mhz - self._rng.uniform(0, 60), 1),
                vid_v=round(vid + self._rng.uniform(-0.008, 0.008), 4),
                temp_c=round(self._temp + self._rng.uniform(-2.0, 2.0), 1),
            )
            for i in range(8)
        ]
        return TelemetryFrame(
            timestamp=now_iso(),
            source="MOCK",
            tctl_c=round(self._temp, 1),
            ppt_w=round(26.0 + self._load_level * 82.0, 1),
            core_clock_mhz=core_clk,
            effective_clock_mhz=freq_mhz,
            vid_v=vid,
            stretch_mhz=stretch,
            cores=cores,
        )
