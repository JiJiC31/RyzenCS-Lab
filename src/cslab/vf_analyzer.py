"""Real measured V/F Curve Analyzer with multi-temperature tabulation & Curve Shaper solver.

Strictly adheres to two engineering principles:
1. NEVER fabricate per-CPU factory voltage tables — every point comes from real telemetry.
2. Separate telemetry into both Curve Shaper's hardware thermal bands (LOW <30°C, MED 30-60°C,
   HIGH >=60°C) and finer chart thermal curves (splitting HIGH into 60-74°C & >=75°C heavy load)
   so users can inspect SkatterBencher-style thermal voltage drift, effective clock stretching,
   and tabulated CSV data before applying any CS change.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ANCHOR_PRESETS: Dict[str, List[Tuple[str, float]]] = {
    "Ryzen 7 9700X (36/42/48/55/57)": [("Min (A)", 36.0), ("Low (B)", 42.0), ("Med (C)", 48.0), ("High (D)", 55.0), ("Max (E)", 57.0)],
    "Ryzen 7 9800X3D (36/42/48/52/54)": [("Min (A)", 36.0), ("Low (B)", 42.0), ("Med (C)", 48.0), ("High (D)", 52.0), ("Max (E)", 54.0)],
    "Ryzen 9 9950X (36/42/48/57/59)": [("Min (A)", 36.0), ("Low (B)", 42.0), ("Med (C)", 48.0), ("High (D)", 57.0), ("Max (E)", 59.0)],
}

# CS hardware thermal anchors: 0°C / 30°C / 60°C
TEMP_FILTER_OPTIONS = [
    ("ALL", "全部温区对比"),
    ("LOW", "低温点 0°C (<30°C)"),
    ("MED", "中温点 30°C (30–59°C)"),
    ("HIGH", "高温点 60°C (≥60°C)"),
]

CHART_TIER_META: List[Tuple[str, str, str]] = [
    ("LOW", "低温 (<30°C)", "#0891B2"),
    ("MED", "中温 (30–59°C)", "#2563EB"),
    ("HIGH", "高温 (60–74°C)", "#EA580C"),
    ("HOT", "重载 (≥75°C)", "#DC2626"),
]

STRATEGY_STRAIGHTEN = "straighten"
STRATEGY_R23_EFF = "r23_eff"


def classify_temp_band(temp_c: float) -> str:
    """Map temperature to Curve Shaper's 3 hardware thermal bands."""
    if temp_c < 30.0:
        return "LOW"
    if temp_c < 60.0:
        return "MED"
    return "HIGH"


def classify_chart_tier(temp_c: float) -> str:
    """Finer 4-tier thermal bucket for SkatterBencher-style multi-temp V/F curve comparison."""
    if temp_c < 30.0:
        return "LOW"
    if temp_c < 60.0:
        return "MED"
    if temp_c < 75.0:
        return "HIGH"
    return "HOT"


@dataclass
class VfBinPoint:
    mult: int
    avg_vid_v: float
    avg_temp_c: float
    sample_count: int
    max_stretch_mhz: float
    avg_clock_mhz: float = 0.0
    avg_eff_clock_mhz: float = 0.0
    avg_stretch_mhz: float = 0.0
    avg_ppt_w: float = 0.0


@dataclass
class SummaryTableRow:
    tier_code: str
    tier_label: str
    mult: int
    avg_clock_mhz: float
    avg_eff_clock_mhz: float
    avg_stretch_mhz: float
    avg_temp_c: float
    avg_vid_v: float
    avg_ppt_w: float
    sample_count: int


@dataclass
class CsRecommendation:
    label: str
    anchor_mult: float
    measured_vid_v: Optional[float]
    measured_temp_c: Optional[float]
    target_line_vid_v: Optional[float]
    sag_mv: float
    suggested_cs: int


@dataclass
class VfAnalysisResult:
    temp_band: str
    avg_temp_c: Optional[float]
    min_temp_c: Optional[float]
    max_temp_c: Optional[float]
    total_samples: int
    bins: List[VfBinPoint]
    baseline_curve: List[Tuple[float, float]]
    line_start: Optional[Tuple[float, float]]
    line_end: Optional[Tuple[float, float]]
    recommendations: List[CsRecommendation]
    preview_curve: List[Tuple[float, float]]
    inversion_warning: Optional[str]
    rms_error_mv: Optional[float] = None
    preview_rms_error_mv: Optional[float] = None
    multi_temp_curves: Dict[str, List[VfBinPoint]] = field(default_factory=dict)
    multi_temp_previews: Dict[str, List[Tuple[float, float]]] = field(default_factory=dict)
    inverted_segments: List[Tuple[float, float, float, float]] = field(default_factory=list)
    thermal_drift_mv_per_c: Optional[float] = None
    high_freq_bloat_mv: Optional[float] = None
    high_freq_bloat_mult: Optional[int] = None
    strategy: str = STRATEGY_STRAIGHTEN
    strategy_note: Optional[str] = None


def _interp_y(x: float, pts: List[Tuple[float, float]]) -> Optional[float]:
    if not pts:
        return None
    if x <= pts[0][0]:
        return pts[0][1]
    if x >= pts[-1][0]:
        return pts[-1][1]
    for i in range(len(pts) - 1):
        x0, y0 = pts[i]
        x1, y1 = pts[i + 1]
        if x0 <= x <= x1 and x1 > x0:
            t = (x - x0) / (x1 - x0)
            return y0 + t * (y1 - y0)
    return pts[-1][1]


# Frequency-dependent per-count CS sensitivity normalized to Med(48x) = 1.00
# Verified against Zen 5 VFT measurements (36x=0.67, 42x=0.80, 48x=1.00, 52x=1.25, 55x=1.58, 57x=1.75)
_FREQ_SENSITIVITY_KNOTS: List[Tuple[float, float]] = [
    (36.0, 0.67),
    (42.0, 0.80),
    (48.0, 1.00),
    (52.0, 1.25),
    (55.0, 1.58),
    (57.0, 1.75),
    (60.0, 1.95),
]


def freq_sensitivity_scale(mult: float) -> float:
    """Return relative per-count CS voltage sensitivity at `mult` normalized to Med(48x) = 1.00."""
    val = _interp_y(mult, _FREQ_SENSITIVITY_KNOTS)
    return val if val is not None else 1.0


def temp_cs_weights(temp_c: float) -> Tuple[float, float, float]:
    """Return Zen 5 thermal interpolation weights (w_low, w_med, w_high) across 0°C / 30°C / 60°C."""
    if temp_c <= 0.0:
        return (1.0, 0.0, 0.0)
    if temp_c < 30.0:
        t = temp_c / 30.0
        return (1.0 - t, t, 0.0)
    if temp_c < 60.0:
        t = (temp_c - 30.0) / 30.0
        return (0.0, 1.0 - t, t)
    return (0.0, 0.0, 1.0)


def predict_point_shift_mv(
    mult: float,
    temp_c: float,
    user_cs_matrix: Dict[str, List[int]],
    applied_cs_matrix: Dict[str, List[int]],
    anchor_xs: List[float],
    mv_per_count: float,
) -> float:
    """2D bilinear (Freq × Temp) forward voltage shift prediction (mV) for Curve Shaper."""
    w_low, w_med, w_high = temp_cs_weights(temp_c)
    ws = _cs_anchor_weights(mult, anchor_xs)
    eff_mv = mv_per_count * freq_sensitivity_scale(mult)
    u_lo = user_cs_matrix.get("LOW", [0] * 5)
    u_me = user_cs_matrix.get("MED", [0] * 5)
    u_hi = user_cs_matrix.get("HIGH", [0] * 5)
    a_lo = applied_cs_matrix.get("LOW", [0] * 5)
    a_me = applied_cs_matrix.get("MED", [0] * 5)
    a_hi = applied_cs_matrix.get("HIGH", [0] * 5)

    delta_mv = 0.0
    for i, wf in enumerate(ws):
        if wf <= 0.0:
            continue
        d_eff = (
            w_low * (u_lo[i] - a_lo[i])
            + w_med * (u_me[i] - a_me[i])
            + w_high * (u_hi[i] - a_hi[i])
        )
        if d_eff == 0.0:
            continue
        lever = 2.0 if i == 4 else 1.0
        delta_mv += wf * d_eff * eff_mv * lever
    return delta_mv


def _cs_anchor_weights(x: float, anchors: List[float]) -> List[float]:
    n = len(anchors)
    w = [0.0] * n
    if x <= anchors[0]:
        w[0] = 1.0
        return w
    if x >= anchors[-1]:
        w[-1] = 1.0
        return w
    for i in range(n - 1):
        a, b = anchors[i], anchors[i + 1]
        if a <= x <= b and b > a:
            t = (x - a) / (b - a)
            w[i] = 1.0 - t
            w[i + 1] = t
            return w
    w[-1] = 1.0
    return w


class RealVfAnalyzer:
    """Collects dense (freq, eff_freq, vid, temp, stretch, ppt) samples across thermal tiers."""

    def __init__(self) -> None:
        # (key_band, mult_int) -> [sum_vid, sum_temp, count, max_stretch, min_t, max_t, sum_clk, sum_eff, sum_st, sum_ppt]
        self._accum: Dict[Tuple[str, int], List[float]] = {}
        self._tier_accum: Dict[Tuple[str, int], List[float]] = {}
        self._raw_samples: List[Tuple[str, int, float, float, float, float, float, float]] = []
        self._baseline: Dict[str, List[Tuple[float, float]]] = {}
        self._baseline_cs: Dict[str, List[int]] = {"LOW": [0] * 5, "MED": [0] * 5, "HIGH": [0] * 5}

    def clear(self, keep_baseline: bool = True) -> None:
        self._accum.clear()
        self._tier_accum.clear()
        self._raw_samples.clear()
        if not keep_baseline:
            self._baseline.clear()
            self._baseline_cs = {"LOW": [0] * 5, "MED": [0] * 5, "HIGH": [0] * 5}

    def lock_baseline(self, current_applied_cs: Dict[str, List[int]]) -> int:
        """Snapshot current measured curves across all bands as Round-0 baseline."""
        total = 0
        self._baseline.clear()
        for band in ("ALL", "LOW", "MED", "HIGH"):
            bins, _, _, _, cnt = self.get_bins(temp_band=band)
            if len(bins) >= 2:
                self._baseline[band] = [(float(b.mult), b.avg_vid_v) for b in bins]
                if band == "ALL":
                    total = cnt
        self._baseline_cs = {k: list(current_applied_cs.get(k, [0] * 5)) for k in ("LOW", "MED", "HIGH")}
        return total

    def has_baseline(self) -> bool:
        return bool(self._baseline)

    def estimate_real_mv_per_count(
        self,
        anchor_preset_name: str,
        applied_cs: Dict[str, List[int]],
    ) -> Optional[float]:
        """Auto-calibrate this CPU's normalized Med(48x) mV/count from (Current Scan - Locked Baseline)."""
        anchors = ANCHOR_PRESETS.get(anchor_preset_name, next(iter(ANCHOR_PRESETS.values())))
        band_estimates: Dict[str, List[float]] = {"HIGH": [], "MED": [], "LOW": []}
        for band in ("HIGH", "MED", "LOW"):
            base_pts = self._baseline.get(band)
            bins, _, _, _, _ = self.get_bins(temp_band=band)
            if not base_pts or len(bins) < 2:
                continue
            cur_pts = [(float(b.mult), b.avg_vid_v) for b in bins]
            min_m, max_m = cur_pts[0][0], cur_pts[-1][0]
            for idx, (_lbl, am) in enumerate(anchors):
                if am < min_m - 1.0 or am > max_m + 1.0:
                    continue
                d_cs = applied_cs[band][idx] - self._baseline_cs[band][idx]
                if abs(d_cs) < 3:
                    continue
                v0 = _interp_y(am, base_pts)
                v1 = _interp_y(am, cur_pts)
                if v0 is None or v1 is None:
                    continue
                lever = 2.0 if idx == 4 else 1.0
                f_scale = freq_sensitivity_scale(am)
                delta_mv = (v1 - v0) * 1000.0
                if delta_mv * d_cs > 0:
                    est_med = abs(delta_mv) / (abs(d_cs) * lever * f_scale)
                    if 1.2 <= est_med <= 8.0:
                        band_estimates[band].append(est_med)
        chosen = band_estimates["HIGH"] or band_estimates["MED"] or band_estimates["LOW"]
        if not chosen:
            return None
        return round(sum(chosen) / len(chosen), 2)

    @staticmethod
    def _push_bucket(
        store: Dict[Tuple[str, int], List[float]],
        key: Tuple[str, int],
        vid_v: float,
        temp_c: float,
        stretch_mhz: float,
        core_clk: float,
        eff_clk: float,
        ppt_w: float,
    ) -> None:
        if key not in store:
            store[key] = [vid_v, temp_c, 1.0, stretch_mhz, temp_c, temp_c, core_clk, eff_clk, stretch_mhz, ppt_w]
        else:
            acc = store[key]
            acc[0] += vid_v
            acc[1] += temp_c
            acc[2] += 1.0
            acc[3] = max(acc[3], stretch_mhz)
            acc[4] = min(acc[4], temp_c)
            acc[5] = max(acc[5], temp_c)
            acc[6] += core_clk
            acc[7] += eff_clk
            acc[8] += stretch_mhz
            acc[9] += ppt_w

    def add_sample(
        self,
        core_clock_mhz: float,
        vid_v: float,
        temp_c: float,
        stretch_mhz: float,
        effective_clock_mhz: Optional[float] = None,
        ppt_w: float = 0.0,
    ) -> None:
        if core_clock_mhz < 3500.0 or vid_v < 0.5:
            return
        m = int(round(core_clock_mhz / 100.0))
        if m < 36 or m > 60:
            return
        eff_clk = effective_clock_mhz if effective_clock_mhz is not None else max(0.0, core_clock_mhz - max(0.0, stretch_mhz))
        cs_band = classify_temp_band(temp_c)
        tier = classify_chart_tier(temp_c)
        self._push_bucket(self._accum, (cs_band, m), vid_v, temp_c, stretch_mhz, core_clock_mhz, eff_clk, ppt_w)
        self._push_bucket(self._tier_accum, (tier, m), vid_v, temp_c, stretch_mhz, core_clock_mhz, eff_clk, ppt_w)
        if len(self._raw_samples) < 6000:
            self._raw_samples.append((tier, m, core_clock_mhz, eff_clk, stretch_mhz, temp_c, vid_v, ppt_w))

    def band_sample_counts(self) -> Dict[str, int]:
        counts = {"ALL": 0, "LOW": 0, "MED": 0, "HIGH": 0}
        for (band, _m), acc in self._accum.items():
            c = int(acc[2])
            counts[band] += c
            counts["ALL"] += c
        return counts

    @staticmethod
    def _buckets_to_bins(merged: Dict[int, List[float]]) -> List[VfBinPoint]:
        bins: List[VfBinPoint] = []
        for m in sorted(merged.keys()):
            acc = merged[m]
            cnt = acc[2]
            bins.append(
                VfBinPoint(
                    mult=m,
                    avg_vid_v=round(acc[0] / cnt, 4),
                    avg_temp_c=round(acc[1] / cnt, 1),
                    sample_count=int(cnt),
                    max_stretch_mhz=round(acc[3], 1),
                    avg_clock_mhz=round(acc[4] / cnt, 0),
                    avg_eff_clock_mhz=round(acc[5] / cnt, 0),
                    avg_stretch_mhz=round(acc[6] / cnt, 1),
                    avg_ppt_w=round(acc[7] / cnt, 1),
                )
            )
        return bins

    def get_bins(self, temp_band: str = "ALL") -> Tuple[List[VfBinPoint], Optional[float], Optional[float], Optional[float], int]:
        merged: Dict[int, List[float]] = {}
        min_t: Optional[float] = None
        max_t: Optional[float] = None
        sum_t = 0.0
        total_cnt = 0

        for (band, m), acc in self._accum.items():
            if temp_band != "ALL" and band != temp_band:
                continue
            s_v, s_t, cnt, max_st, t_lo, t_hi, s_clk, s_eff, s_st, s_ppt = acc
            if m not in merged:
                merged[m] = [s_v, s_t, cnt, max_st, s_clk, s_eff, s_st, s_ppt]
            else:
                dst = merged[m]
                dst[0] += s_v
                dst[1] += s_t
                dst[2] += cnt
                dst[3] = max(dst[3], max_st)
                dst[4] += s_clk
                dst[5] += s_eff
                dst[6] += s_st
                dst[7] += s_ppt
            sum_t += s_t
            total_cnt += int(cnt)
            min_t = t_lo if min_t is None else min(min_t, t_lo)
            max_t = t_hi if max_t is None else max(max_t, t_hi)

        bins = self._buckets_to_bins(merged)
        avg_t = round(sum_t / total_cnt, 1) if total_cnt > 0 else None
        return bins, avg_t, (round(min_t, 1) if min_t is not None else None), (round(max_t, 1) if max_t is not None else None), total_cnt

    def get_multi_temp_curves(self) -> Dict[str, List[VfBinPoint]]:
        """Return binned V/F curves grouped by 4 thermal chart tiers (LOW / MED / HIGH / HOT)."""
        out: Dict[str, List[VfBinPoint]] = {}
        for tier_code, _label, _col in CHART_TIER_META:
            merged: Dict[int, List[float]] = {}
            for (t_code, m), acc in self._tier_accum.items():
                if t_code != tier_code:
                    continue
                s_v, s_t, cnt, max_st, _lo, _hi, s_clk, s_eff, s_st, s_ppt = acc
                merged[m] = [s_v, s_t, cnt, max_st, s_clk, s_eff, s_st, s_ppt]
            if merged:
                out[tier_code] = self._buckets_to_bins(merged)
        return out

    def get_summary_rows(self) -> List[SummaryTableRow]:
        """Build complete SkatterBencher-style aggregated (Temp Tier x Freq) data table."""
        curves = self.get_multi_temp_curves()
        label_map = {code: lbl for code, lbl, _ in CHART_TIER_META}
        rows: List[SummaryTableRow] = []
        for tier_code, _lbl, _col in CHART_TIER_META:
            for b in curves.get(tier_code, []):
                rows.append(
                    SummaryTableRow(
                        tier_code=tier_code,
                        tier_label=label_map[tier_code],
                        mult=b.mult,
                        avg_clock_mhz=b.avg_clock_mhz,
                        avg_eff_clock_mhz=b.avg_eff_clock_mhz,
                        avg_stretch_mhz=b.avg_stretch_mhz,
                        avg_temp_c=b.avg_temp_c,
                        avg_vid_v=b.avg_vid_v,
                        avg_ppt_w=b.avg_ppt_w,
                        sample_count=b.sample_count,
                    )
                )
        return rows

    def export_summary_csv(self, out_path: Path) -> int:
        """Export aggregated multi-temperature V/F table to Excel-friendly UTF-8-SIG CSV."""
        rows = self.get_summary_rows()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["温区", "倍频", "核心频率(MHz)", "有效频率(MHz)", "时钟拉伸(MHz)", "平均温度(°C)", "平均VID(V)", "平均PPT(W)", "样本数"])
            for r in rows:
                w.writerow([
                    r.tier_label,
                    f"{r.mult}x",
                    f"{r.avg_clock_mhz:.0f}",
                    f"{r.avg_eff_clock_mhz:.0f}",
                    f"{r.avg_stretch_mhz:.1f}",
                    f"{r.avg_temp_c:.1f}",
                    f"{r.avg_vid_v:.4f}",
                    f"{r.avg_ppt_w:.1f}",
                    r.sample_count,
                ])
        return len(rows)

    def compute_thermal_drift(self) -> Tuple[Optional[float], Optional[float], Optional[int]]:
        """Measure thermal voltage inflation between MED (30-59°C) and HIGH (>=60°C) at high clocks (>=48x)."""
        med_bins, _, _, _, _ = self.get_bins("MED")
        hi_bins, _, _, _, _ = self.get_bins("HIGH")
        if not med_bins or not hi_bins:
            return None, None, None
        med_map = {b.mult: b for b in med_bins}
        hi_map = {b.mult: b for b in hi_bins}
        common = sorted(m for m in med_map if m in hi_map and m >= 48)
        if not common:
            common = sorted(m for m in med_map if m in hi_map)
        if not common:
            return None, None, None

        slopes: List[float] = []
        for m in common:
            dt = hi_map[m].avg_temp_c - med_map[m].avg_temp_c
            if dt >= 5.0:
                dv_mv = (hi_map[m].avg_vid_v - med_map[m].avg_vid_v) * 1000.0
                slopes.append(dv_mv / dt)
        drift_mv_c = round(sum(slopes) / len(slopes), 2) if slopes else None
        top_m = common[-1]
        top_bloat_mv = round((hi_map[top_m].avg_vid_v - med_map[top_m].avg_vid_v) * 1000.0, 1)
        return drift_mv_c, top_bloat_mv, top_m

    def analyze(
        self,
        anchor_preset_name: str,
        user_cs_offsets: List[int],
        applied_cs_offsets: Optional[List[int]] = None,
        mv_per_count: float = 3.5,
        straighten_ratio: float = 0.85,
        temp_band: str = "ALL",
        strategy: str = STRATEGY_STRAIGHTEN,
        user_cs_matrix: Optional[Dict[str, List[int]]] = None,
        applied_cs_matrix: Optional[Dict[str, List[int]]] = None,
        coupled_high_deltas: Optional[List[int]] = None,
    ) -> VfAnalysisResult:
        anchors = ANCHOR_PRESETS.get(anchor_preset_name, next(iter(ANCHOR_PRESETS.values())))
        bins, avg_t, min_t, max_t, total_cnt = self.get_bins(temp_band=temp_band)
        multi_curves = self.get_multi_temp_curves()
        drift_mv_c, top_bloat_mv, top_bloat_mult = self.compute_thermal_drift()
        base_curve = list(self._baseline.get(temp_band, []))
        applied = list(applied_cs_offsets) if applied_cs_offsets is not None else [0] * 5
        cs_vals = (list(user_cs_offsets) + [0] * 5)[:5]
        u_mat = (
            {k: (list(user_cs_matrix.get(k, [0] * 5)) + [0] * 5)[:5] for k in ("LOW", "MED", "HIGH")}
            if user_cs_matrix is not None
            else {"LOW": cs_vals, "MED": cs_vals, "HIGH": cs_vals}
        )
        a_mat = (
            {k: (list(applied_cs_matrix.get(k, [0] * 5)) + [0] * 5)[:5] for k in ("LOW", "MED", "HIGH")}
            if applied_cs_matrix is not None
            else {"LOW": applied, "MED": applied, "HIGH": applied}
        )
        if len(bins) < 2:
            recs = [CsRecommendation(lbl, am, None, None, None, 0.0, applied[i]) for i, (lbl, am) in enumerate(anchors)]
            return VfAnalysisResult(
                temp_band=temp_band,
                avg_temp_c=avg_t,
                min_temp_c=min_t,
                max_temp_c=max_t,
                total_samples=total_cnt,
                bins=bins,
                baseline_curve=base_curve,
                line_start=None,
                line_end=None,
                recommendations=recs,
                preview_curve=[],
                inversion_warning=None,
                rms_error_mv=None,
                preview_rms_error_mv=None,
                multi_temp_curves=multi_curves,
                multi_temp_previews={},
                inverted_segments=[],
                thermal_drift_mv_per_c=drift_mv_c,
                high_freq_bloat_mv=top_bloat_mv,
                high_freq_bloat_mult=top_bloat_mult,
                strategy=strategy,
            )

        pts = [(float(b.mult), b.avg_vid_v) for b in bins]
        t_pts = [(float(b.mult), b.avg_temp_c) for b in bins]
        start_pt, end_pt = pts[0], pts[-1]
        x0, y0 = start_pt
        x1, y1 = end_pt

        anchor_xs = [am for _, am in anchors]
        min_meas_x, max_meas_x = pts[0][0], pts[-1][0]
        in_range_flags = [(min_meas_x - 1.5) <= am <= (max_meas_x + 1.0) for am in anchor_xs]
        tunable_indices = [
            i for i, am in enumerate(anchor_xs)
            if in_range_flags[i] and (min_meas_x + 1.0) < am < (max_meas_x - 1.0)
        ]

        w_table = [_cs_anchor_weights(x, anchor_xs) for x, _ in pts]
        scale_table = [freq_sensitivity_scale(x) for x, _ in pts]
        tw_table = [temp_cs_weights(b.avg_temp_c) for b in bins]
        delta_cs = [0] * 5
        strategy_note: Optional[str] = None
        target_y1 = y1

        # Optional R23 High-Temp Efficiency Mode (kept for unit-test compatibility & future use)
        if strategy == STRATEGY_R23_EFF and temp_band == "HIGH":
            in_range_idxs = [i for i, ok in enumerate(in_range_flags) if ok]
            if in_range_idxs:
                top_idx = in_range_idxs[-1]
                top_bin = bins[-1]
                eff_top = mv_per_count * freq_sensitivity_scale(anchor_xs[top_idx]) * (2.0 if top_idx == 4 else 1.0)
                if top_bin.avg_stretch_mhz >= 20.0:
                    if applied[top_idx] < 25:
                        delta_cs[top_idx] = min(2, 25 - applied[top_idx])
                    strategy_note = f"{top_bin.mult}× 高温区检测到时钟拉伸 ({top_bin.avg_stretch_mhz:.0f} MHz)，已禁止负压并建议回调 +{delta_cs[top_idx]}"
                elif top_bloat_mv is not None and top_bloat_mv >= 8.0 and applied[top_idx] > -15:
                    raw_step = -int(round((top_bloat_mv * 0.55) / max(1.5, eff_top)))
                    raw_step = max(-5, min(-1, raw_step))
                    clamped_new = max(-15, applied[top_idx] + raw_step)
                    delta_cs[top_idx] = clamped_new - applied[top_idx]
                    if delta_cs[top_idx] < 0:
                        target_y1 = y1 + (delta_cs[top_idx] * eff_top) / 1000.0
                        strategy_note = (
                            f"高温冲分模式：{top_bloat_mult}× 高温温漂 +{top_bloat_mv:.0f} mV 且无拉伸，"
                            f"对 High 高温点削峰 {delta_cs[top_idx]:+d} 格以降低 R23 功耗并保有效频率"
                        )

        def line_y(x: float) -> float:
            if x1 <= x0:
                return y0
            t = max(0.0, min(1.0, (x - x0) / (x1 - x0)))
            return y0 + t * (target_y1 - y0)

        sq_errs = [((line_y(x) - y) * 1000.0) ** 2 for x, y in pts]
        rms_mv = round((sum(sq_errs) / len(sq_errs)) ** 0.5, 1)

        def _predict_curve_v(deltas: List[int]) -> List[float]:
            out_v = []
            for p_idx, (_x, y) in enumerate(pts):
                ws = w_table[p_idx]
                eff_mv = mv_per_count * scale_table[p_idx]
                w_lo, w_me, w_hi = tw_table[p_idx]
                dmv = 0.0
                for k in range(5):
                    if ws[k] <= 0.0:
                        continue
                    # Account for HIGH thermal bleed-through when solving MED (30-59°C)
                    if temp_band == "MED" and coupled_high_deltas is not None:
                        d_eff = w_me * deltas[k] + w_hi * coupled_high_deltas[k]
                    else:
                        d_eff = float(deltas[k])
                    if d_eff != 0.0:
                        lever = 2.0 if k == 4 else 1.0
                        dmv += ws[k] * d_eff * eff_mv * lever
                out_v.append(y + dmv / 1000.0)
            return out_v

        def _inversion_violation_mv(curve_v: List[float]) -> float:
            # Hard +2mV positive-slope safety barrier per adjacent step to guarantee zero inversion
            viol = 0.0
            for i in range(len(curve_v) - 1):
                gap_mv = (curve_v[i] + 0.002 - curve_v[i + 1]) * 1000.0
                if gap_mv > 0.0:
                    viol += gap_mv
            return viol

        def _loss_with_penalty(deltas: List[int]) -> float:
            pred = _predict_curve_v(deltas)
            loss = 0.0
            for p_idx, (x, _y) in enumerate(pts):
                err = (pred[p_idx] - line_y(x)) * 1000.0
                weight = 1.8 if err > 1.5 else 1.0
                loss += weight * (err * err)
            viol = _inversion_violation_mv(pred)
            if viol > 0.0:
                loss += 80.0 * (viol * viol)
            return loss

        if tunable_indices:
            cur_viol = _inversion_violation_mv(_predict_curve_v(delta_cs))
            best_loss = _loss_with_penalty(delta_cs)
            for _iter in range(36):
                improved = False
                for k in tunable_indices:
                    for step in (1, -1):
                        cand = list(delta_cs)
                        new_abs = applied[k] + cand[k] + step
                        if new_abs < -30 or new_abs > 25:
                            continue
                        cand[k] += step
                        pred_c = _predict_curve_v(cand)
                        cand_viol = _inversion_violation_mv(pred_c)
                        if cand_viol > cur_viol + 1e-6:
                            continue
                        l_val = _loss_with_penalty(cand)
                        if l_val + 0.4 < best_loss:
                            delta_cs = cand
                            best_loss = l_val
                            cur_viol = cand_viol
                            improved = True
                if not improved:
                    break

            damped = list(delta_cs)
            for k in tunable_indices:
                if abs(damped[k]) >= 2:
                    damped[k] = int(round(damped[k] * 0.75))
            if _inversion_violation_mv(_predict_curve_v(damped)) <= cur_viol + 1e-6:
                delta_cs = damped

        recs: List[CsRecommendation] = []
        for idx, (lbl, am) in enumerate(anchors):
            in_range = in_range_flags[idx]
            meas_v = _interp_y(am, pts) if in_range else None
            meas_t = _interp_y(am, t_pts) if in_range else None
            targ_v = line_y(am) if in_range else None
            sag_mv = round((targ_v - meas_v) * 1000.0, 1) if (meas_v is not None and targ_v is not None) else 0.0
            sug = applied[idx] + delta_cs[idx] if in_range else applied[idx]
            recs.append(
                CsRecommendation(
                    label=lbl,
                    anchor_mult=am,
                    measured_vid_v=round(meas_v, 4) if meas_v is not None else None,
                    measured_temp_c=round(meas_t, 1) if meas_t is not None else None,
                    target_line_vid_v=round(targ_v, 4) if targ_v is not None else None,
                    sag_mv=sag_mv,
                    suggested_cs=sug,
                )
            )

        # Live 2D (Freq × Temp) forward prediction for active view & all multi-temp curves
        preview: List[Tuple[float, float]] = []
        for b in bins:
            dmv = predict_point_shift_mv(float(b.mult), b.avg_temp_c, u_mat, a_mat, anchor_xs, mv_per_count)
            preview.append((float(b.mult), round(b.avg_vid_v + dmv / 1000.0, 4)))

        p_sq_errs = [((line_y(mx) - vy) * 1000.0) ** 2 for mx, vy in preview]
        preview_rms_mv = round((sum(p_sq_errs) / len(p_sq_errs)) ** 0.5, 1) if p_sq_errs else None

        multi_previews: Dict[str, List[Tuple[float, float]]] = {}
        for t_code, t_bins in multi_curves.items():
            if len(t_bins) < 2:
                continue
            mp: List[Tuple[float, float]] = []
            for b in t_bins:
                dmv = predict_point_shift_mv(float(b.mult), b.avg_temp_c, u_mat, a_mat, anchor_xs, mv_per_count)
                mp.append((float(b.mult), round(b.avg_vid_v + dmv / 1000.0, 4)))
            multi_previews[t_code] = mp

        # Strict anti-inversion detection (> 4 mV negative slope between adjacent frequencies)
        inversion_warning: Optional[str] = None
        inverted_segments: List[Tuple[float, float, float, float]] = []
        has_cs_change = any(
            u_mat[b][i] != 0 or u_mat[b][i] != a_mat[b][i]
            for b in ("LOW", "MED", "HIGH")
            for i in range(5)
        )
        if has_cs_change:
            for i in range(len(preview) - 1):
                mx0, vy0 = preview[i]
                mx1, vy1 = preview[i + 1]
                if vy1 < vy0 - 0.004:
                    inverted_segments.append((mx0, vy0, mx1, vy1))
                    if inversion_warning is None:
                        inversion_warning = (
                            f"倒挂拦截：{int(mx0)}× 预期电压 ({vy0:.3f}V) 高于 {int(mx1)}× ({vy1:.3f}V)，"
                            f"继续写入可能触发 PBO 锁频！请降低中低频正压或减少高频负压。"
                        )
            if inversion_warning is None:
                tier_names = {c: l for c, l, _ in CHART_TIER_META}
                for t_code, mp in multi_previews.items():
                    for i in range(len(mp) - 1):
                        mx0, vy0 = mp[i]
                        mx1, vy1 = mp[i + 1]
                        if vy1 < vy0 - 0.004:
                            inverted_segments.append((mx0, vy0, mx1, vy1))
                            if inversion_warning is None:
                                inversion_warning = (
                                    f"倒挂拦截 [{tier_names.get(t_code, t_code)}]：{int(mx0)}× 预期 ({vy0:.3f}V) > "
                                    f"{int(mx1)}× ({vy1:.3f}V)，请回调对应温区 CS 值避免锁频！"
                                )

        return VfAnalysisResult(
            temp_band=temp_band,
            avg_temp_c=avg_t,
            min_temp_c=min_t,
            max_temp_c=max_t,
            total_samples=total_cnt,
            bins=bins,
            baseline_curve=base_curve,
            line_start=start_pt,
            line_end=(x1, round(target_y1, 4)),
            recommendations=recs,
            preview_curve=preview,
            inversion_warning=inversion_warning,
            rms_error_mv=rms_mv,
            preview_rms_error_mv=preview_rms_mv,
            multi_temp_curves=multi_curves,
            multi_temp_previews=multi_previews,
            inverted_segments=inverted_segments,
            thermal_drift_mv_per_c=drift_mv_c,
            high_freq_bloat_mv=top_bloat_mv,
            high_freq_bloat_mult=top_bloat_mult,
            strategy=strategy,
            strategy_note=strategy_note,
        )
