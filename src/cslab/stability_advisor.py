"""Deterministic hardware stability diagnosis and BIOS CO/CS remediation advisor.

No vague heuristics or filler text: every recommendation is strictly derived from observed
evidence (exact core ID, multiplier, temperature, error class, non-thermal stretching, or
unclean crash cell) and mapped directly to BIOS Curve Optimizer (CO) or Curve Shaper (CS).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .vf_analyzer import ANCHOR_PRESETS, classify_temp_band
from .whea_and_store import CoverageSession, StabilityEvent

VALID_CELL_MIN_SEC = 5.0
THERMAL_WALL_TEMP_C = 86.0


@dataclass
class RunErrorRecord:
    core_idx: int            # >=0 for specific physical core, -1 for all-core/unknown
    freq_mhz: int            # target or observed MHz at time of failure
    temp_c: Optional[float]
    stage: str               # 'anchor' | 'single_core' | 'transient' | 'all_core' | 'pulse'
    detail: str


@dataclass
class DiagnosisItem:
    severity: str            # 'error' | 'warn' | 'ok' | 'info'
    target: str              # e.g. 'CO · Core 3' or 'CS · Med (48×) 高温 60°C'
    evidence: str            # factual measured observation
    action: str              # exact BIOS adjustment instruction


def is_in_daily_envelope(temp_c: int, mult: int, max_mult: int) -> bool:
    """Physically reachable daily-use Temp × Mult diagonal band (matches Zen 5 thermal reality).

    Low multipliers cannot realistically sustain 80-85°C under normal cooling, and full FMax
    cannot realistically sustain 40°C under load. Using a diagonal band avoids misleading
    rectangular coverage denominators.
    """
    hi_m = max(50, int(max_mult))
    if mult < 38 or mult > hi_m:
        return False
    if mult <= 43:
        return 40 <= temp_c <= 70
    if mult <= 49:
        return 45 <= temp_c <= 80
    return 50 <= temp_c <= 85


def _nearest_cs_anchor(mult: float, preset_key: str) -> Tuple[str, float]:
    anchors = ANCHOR_PRESETS.get(preset_key, next(iter(ANCHOR_PRESETS.values())))
    best_lbl, best_m = anchors[0]
    best_dist = abs(mult - best_m)
    for lbl, am in anchors[1:]:
        d = abs(mult - am)
        if d < best_dist:
            best_dist = d
            best_lbl, best_m = lbl, am
    return best_lbl.split()[0], best_m


def _temp_band_bios_name(temp_c: Optional[float]) -> str:
    if temp_c is None:
        return "High Temp (60°C)"
    b = classify_temp_band(temp_c)
    return {
        "LOW": "Low Temp (0°C)",
        "MED": "Med Temp (30°C)",
        "HIGH": "High Temp (60°C)",
    }[b]


def _parse_cell_key(key: str) -> Optional[Tuple[int, int]]:
    parts = key.split(":")
    if len(parts) != 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None


def analyze_stability_findings(
    session: CoverageSession,
    run_errors: List[RunErrorRecord],
    whea_events: List[StabilityEvent],
    preset_key: str,
    fmax_mhz: int,
    per_core_single_passes: Optional[Dict[int, int]] = None,
    duration_sec: int = 30,
) -> List[DiagnosisItem]:
    """Produce ordered, evidence-backed BIOS CO/CS remediation suggestions."""
    items: List[DiagnosisItem] = []
    max_mult = max(50, int(fmax_mhz) // 100)

    # 1. Analyze y-cruncher / run-time errors (distinguish transient, single-core, and all-core/IMC)
    high_freq_bad_cores: Dict[int, List[RunErrorRecord]] = {}
    anchor_band_errors: Dict[Tuple[str, float, str], List[RunErrorRecord]] = {}
    transient_errors: List[RunErrorRecord] = []
    thermal_trips: List[RunErrorRecord] = []
    has_vt3_or_imc_hint = False

    for err in run_errors:
        if "温度保护" in err.detail or "温度上限" in err.detail:
            thermal_trips.append(err)
            continue
        if "VT3" in err.detail.upper() or "COEFFICIENT" in err.detail.upper():
            has_vt3_or_imc_hint = True
        if err.stage == "transient":
            transient_errors.append(err)
            continue
        mult = max(36.0, err.freq_mhz / 100.0) if err.freq_mhz > 0 else float(max_mult)
        if err.stage == "anchor" or mult < 50.5:
            a_lbl, a_m = _nearest_cs_anchor(mult, preset_key)
            t_name = _temp_band_bios_name(err.temp_c)
            anchor_band_errors.setdefault((a_lbl, a_m, t_name), []).append(err)
        elif err.core_idx >= 0:
            high_freq_bad_cores.setdefault(err.core_idx, []).append(err)
        else:
            a_lbl, a_m = _nearest_cs_anchor(mult, preset_key)
            t_name = _temp_band_bios_name(err.temp_c)
            anchor_band_errors.setdefault((a_lbl, a_m, t_name), []).append(err)

    for tr in thermal_trips:
        items.append(
            DiagnosisItem(
                severity="warn",
                target="散热 / 功耗墙",
                evidence=tr.detail,
                action="触发温度保护中止，并非计算报错。请检查水冷/风冷转速或适当调低 BIOS PPT 上限后再测。",
            )
        )

    for te in transient_errors:
        who = f"Core {te.core_idx}" if te.core_idx >= 0 else "多线程启停"
        items.append(
            DiagnosisItem(
                severity="error",
                target=f"瞬态掉压 · {who}",
                evidence=f"轻重载启停切换阶段（{who}）触发异常：{te.detail}",
                action="属于 PBO 休眠↔冲频瞬间 Vdroop 缺压，请提高 Curve Shaper 的 Low/Med Frequency（中温 30°C 与高温 60°C）正压 +3 至 +5；若指向单核则同步放宽该核 BIOS CO。",
            )
        )

    # 1a. Anchor / mid-low frequency failures -> point directly to specific CS cell
    for (a_lbl, a_m, t_name), errs in anchor_band_errors.items():
        sample_e = errs[0]
        t_txt = f"{sample_e.temp_c:.0f}°C" if sample_e.temp_c is not None else "未知温度"
        items.append(
            DiagnosisItem(
                severity="error",
                target=f"CS · {a_lbl} Frequency ({a_m:.0f}×) - {t_name}",
                evidence=f"在 {sample_e.freq_mhz} MHz / {t_txt} 阶段触发异常：{sample_e.detail}",
                action=f"将 BIOS Curve Shaper 中「{a_lbl} Frequency - {t_name}」调高 +3 至 +5 格后重测。",
            )
        )

    # 1b. High-frequency per-core failures: 1-2 cores -> Per-Core CO; >=3 cores -> High/Max CS
    if len(high_freq_bad_cores) >= 3:
        cores_str = ", ".join(f"Core {c}" for c in sorted(high_freq_bad_cores))
        items.append(
            DiagnosisItem(
                severity="error",
                target=f"CS · High Frequency ({max_mult}×) - High Temp (60°C)",
                evidence=f"高频段多颗核心同时报错（{cores_str}），属于整体高频电压不足而非个别弱核。",
                action="将全核 CO 整体回调 +3 至 +5，或在 Curve Shaper 的 High Frequency - High Temp 回调 +3 至 +5。",
            )
        )
    else:
        for cid, errs in sorted(high_freq_bad_cores.items()):
            e0 = errs[0]
            items.append(
                DiagnosisItem(
                    severity="error",
                    target=f"单核异常 · Core {cid}",
                    evidence=f"Core {cid} 在 {e0.freq_mhz} MHz 单核测试报错：{e0.detail}",
                    action=f"Core {cid} 高频余量不足，请在 BIOS 中单独放宽该核电压余量（或调高对应 High Frequency CS 正压 +3 至 +5）。",
                )
            )

    if has_vt3_or_imc_hint and (len(high_freq_bad_cores) >= 2 or bool(anchor_band_errors)):
        items.append(
            DiagnosisItem(
                severity="info",
                target="排查提示 · 内存 / IMC 隔离",
                evidence="报错出现在 VT3 / 大数组校验中，该项同时重压内存控制器 (IMC) 与 FCLK。",
                action="若多个核心随机报错，请先确认内存 EXPO / FCLK 绝对稳定（可先降回 JEDEC 默认复测），避免把内存不稳定误判为 CPU 曲线问题。",
            )
        )

    # 2. Recent WHEA-Logger 18/19 attribution
    whea_cores = sorted({ev.physical_core for ev in whea_events if ev.event_id in (18, 19) and ev.physical_core is not None})
    if whea_cores:
        for cid in whea_cores:
            if cid not in high_freq_bad_cores:
                items.append(
                    DiagnosisItem(
                        severity="error",
                        target=f"WHEA 18/19 · Core {cid}",
                        evidence=f"系统日志记录到 Core {cid} 硬件纠错/崩溃事件。",
                        action=f"Core {cid} 存在缺压风险，请在 BIOS 中适当回调该核电压余量；若仅待机重启，同步检查 Low/Med CS 正压。",
                    )
                )

    # 3. Unclean crash / error cells recorded in 2D CoverageSession
    crash_cells = []
    stretch_by_cs: Dict[Tuple[str, float, str], List[str]] = {}
    for k, st in sorted(session.cells.items()):
        parsed = _parse_cell_key(k)
        if parsed is None:
            continue
        tb, mb = parsed
        if st.error_hits > 0:
            crash_cells.append((tb, mb, st.error_note))
        elif st.stretch_hits > 0 and tb < THERMAL_WALL_TEMP_C:
            a_lbl, a_m = _nearest_cs_anchor(float(mb), preset_key)
            t_name = _temp_band_bios_name(float(tb))
            stretch_by_cs.setdefault((a_lbl, a_m, t_name), []).append(f"{mb}×@{tb}°C")

    if crash_cells and not run_errors:
        tb, mb, note = crash_cells[0]
        a_lbl, a_m = _nearest_cs_anchor(float(mb), preset_key)
        t_name = _temp_band_bios_name(float(tb))
        items.append(
            DiagnosisItem(
                severity="error",
                target=f"CS · {a_lbl} Frequency ({a_m:.0f}×) - {t_name}",
                evidence=f"历史崩溃/异常落在 {mb}× @ {tb}°C（{note or '异常中断'}）。",
                action=f"若为低中频轻载重启，将「{a_lbl} Frequency - {t_name}」调高 +3 至 +5；若为高频满载，优先回调对应弱核 CO。",
            )
        )

    # 4. Non-thermal clock stretching (<86°C) -> subtle undervolt performance loss
    for (a_lbl, a_m, t_name), pts in stretch_by_cs.items():
        pts_txt = "、".join(pts[:4]) + (" 等" if len(pts) > 4 else "")
        items.append(
            DiagnosisItem(
                severity="warn",
                target=f"CS · {a_lbl} Frequency ({a_m:.0f}×) - {t_name}",
                evidence=f"未撞温度墙（<86°C）但检测到时钟拉伸：{pts_txt}（核心频高于有效频 >50 MHz）。",
                action=f"该区间处于边缘缺压状态（未报错但可能暗降性能），建议将「{a_lbl} Frequency - {t_name}」增加 +2 至 +3 格。",
            )
        )

    # 5. Honest coverage & pass summary (never over-claim 100% stability on short runs)
    daily_valid = 0
    daily_total = 0
    for tb in range(20, 100, 5):
        for mb in range(36, 59):
            if is_in_daily_envelope(tb, mb, max_mult):
                daily_total += 1
                st = session.cells.get(f"{tb}:{mb}")
                if st is not None and st.seconds >= VALID_CELL_MIN_SEC and st.error_hits == 0:
                    daily_valid += 1

    if not items:
        untested_cores = (
            [c for c, cnt in sorted(per_core_single_passes.items()) if cnt <= 0]
            if per_core_single_passes is not None
            else []
        )
        if untested_cores:
            c_txt = ", ".join(f"Core {c}" for c in untested_cores)
            items.append(
                DiagnosisItem(
                    severity="info",
                    target="待补充验证",
                    evidence=f"当前无报错，但以下核心尚未独立完成单核 1T/2T 高频验证：{c_txt}。",
                    action="建议执行「快速排雷」或「深度逐核轮巡 (CoreCycler)」，确保全部物理核独立过测。",
                )
            )
        elif duration_sec < 60:
            items.append(
                DiagnosisItem(
                    severity="ok",
                    target="短时抽检通过",
                    evidence=f"本轮短测零报错、零非热墙拉伸；日常斜带有效覆盖（≥5s）{daily_valid}/{daily_total} 格。",
                    action="单核时长不足 60s 仅排除明显欠压。建议运行「快速排雷」（每核 60s+）或「深度逐核轮巡」（每核 3–15 分钟 × 多轮）。",
                )
            )
        elif duration_sec < 180:
            items.append(
                DiagnosisItem(
                    severity="ok",
                    target="快速排雷通过",
                    evidence=f"快速排雷零报错、零非热墙拉伸；日常斜带有效覆盖（≥5s）{daily_valid}/{daily_total} 格。",
                    action="已过基础排雷。写入 BIOS 长期日用前，建议跑「深度逐核轮巡 (1T+2T 交替)」每核 10 分钟或搭配外部 AIDA64 (CPU+FPU+Cache) 复验。",
                )
            )
        else:
            items.append(
                DiagnosisItem(
                    severity="ok",
                    target="深度验证通过",
                    evidence=f"长时硬核验证零报错、零非热墙拉伸；日常斜带有效覆盖（≥5s）{daily_valid}/{daily_total} 格。",
                    action="当前参数具备高置信度日用稳定性，可点右上角「导出 BIOS」将 Curve Shaper 写入主板 BIOS 永久生效。",
                )
            )

    return items
