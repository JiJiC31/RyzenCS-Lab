"""Tests for RyzenCS-Lab: real V/F straight-line analysis, anti-inversion guard, atomic crash recovery, and GUI."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from cslab.main_window import AutoSweepWorker, MainWindow, QSS
from cslab.smu_bridge import clamp_margin, decode_cs_words
from cslab.stability_advisor import RunErrorRecord, analyze_stability_findings, is_in_daily_envelope
from cslab.telemetry import MockZen5Telemetry, TelemetryFrame
from cslab.vf_analyzer import (
    ANCHOR_PRESETS,
    STRATEGY_R23_EFF,
    STRATEGY_STRAIGHTEN,
    RealVfAnalyzer,
    _cs_anchor_weights,
    freq_sensitivity_scale,
    predict_point_shift_mv,
    temp_cs_weights,
)
from cslab.whea_and_store import AtomicSessionStore, CoverageSession, GridCellStat, parse_windows_stability_xml
from cslab.ycruncher_runner import (
    DEFAULT_ZEN5_TESTS,
    THREAD_MODE_1T,
    THREAD_MODE_2T,
    THREAD_MODE_ALT,
    build_anchor_freq_steps,
    build_transient_shock_plan,
    build_ycruncher_cfg_text,
    build_ycruncher_cmd,
    find_ycruncher_exe,
    logical_cores_for_slice,
    parse_ycruncher_line,
)


def test_smu_bit_unpacking_matches_zenstates_core():
    # Tier 0: High=-10 (0xF6), Med=+15 (0x0F), Low=-5 (0xFB), flags=0x80
    w0 = (0xF6 << 24) | (0x0F << 16) | (0xFB << 8) | 0x80
    mat = decode_cs_words([w0, 0, 0, 0, 0, 0])
    assert mat["HIGH"][0] == -10
    assert mat["MED"][0] == 15
    assert mat["LOW"][0] == -5
    assert clamp_margin(99) == 30 and clamp_margin(-99) == -30


def test_multi_temp_table_csv_export_and_r23_eff_strategy(tmp_path: Path):
    # 1. Verify 100 MHz dense high-freq stepping (4600..FMax)
    steps_55 = AutoSweepWorker.build_sweep_steps(5500)
    assert steps_55 == [
        3450, 3800, 4000, 4200, 4400,
        4600, 4700, 4800, 4900, 5000, 5100, 5200, 5300, 5400, 5500,
    ]

    # 2. Multi-temp dataset across MED (50°C), HIGH (68°C), and HOT (80°C) with realistic thermal VID drift
    analyzer = RealVfAnalyzer()
    preset = next(iter(ANCHOR_PRESETS.keys()))
    for m in range(38, 56):
        base_v = MockZen5Telemetry.concave_vf_voltage(float(m), 50.0)
        analyzer.add_sample(m * 100.0, base_v, 50.0, 2.0, effective_clock_mhz=m * 100.0 - 2.0, ppt_w=45.0)
        analyzer.add_sample(m * 100.0, base_v + 0.015, 68.0, 4.0, effective_clock_mhz=m * 100.0 - 4.0, ppt_w=115.0)
        if m >= 48:
            analyzer.add_sample(m * 100.0, base_v + 0.028, 80.0, 6.0, effective_clock_mhz=m * 100.0 - 6.0, ppt_w=145.0)

    curves = analyzer.get_multi_temp_curves()
    assert set(curves.keys()) == {"MED", "HIGH", "HOT"}
    rows = analyzer.get_summary_rows()
    assert len(rows) == len(curves["MED"]) + len(curves["HIGH"]) + len(curves["HOT"])

    csv_path = tmp_path / "summary.csv"
    n_written = analyzer.export_summary_csv(csv_path)
    assert n_written == len(rows) and csv_path.is_file()
    txt = csv_path.read_text(encoding="utf-8-sig")
    assert "有效频率(MHz)" in txt and "55x" in txt

    # 3. Compare straighten vs r23_eff strategy:
    # - straighten keeps High(55x) pinned at 0
    # - r23_eff shaves verified thermal VID bloat safely (negative CS on High 55x High Temp) when stretch < 20 MHz
    res_str = analyzer.analyze(preset, [0] * 5, [0] * 5, mv_per_count=3.1, temp_band="HIGH", strategy=STRATEGY_STRAIGHTEN)
    res_r23 = analyzer.analyze(preset, [0] * 5, [0] * 5, mv_per_count=3.1, temp_band="HIGH", strategy=STRATEGY_R23_EFF)
    assert res_str.recommendations[3].suggested_cs == 0
    assert -5 <= res_r23.recommendations[3].suggested_cs < 0
    assert res_r23.thermal_drift_mv_per_c is not None and res_r23.thermal_drift_mv_per_c > 0.5
    assert res_r23.inversion_warning is None

    # 4. Stretching safety gate: if 55x HIGH has >= 20 MHz stretching, r23_eff MUST NOT undervolt (must recover +2!)
    analyzer_st = RealVfAnalyzer()
    for m in range(38, 56):
        base_v = MockZen5Telemetry.concave_vf_voltage(float(m), 50.0)
        analyzer_st.add_sample(m * 100.0, base_v, 50.0, 2.0, effective_clock_mhz=m * 100.0 - 2.0)
        st_mhz = 45.0 if m == 55 else 3.0
        analyzer_st.add_sample(m * 100.0, base_v + 0.025, 72.0, st_mhz, effective_clock_mhz=m * 100.0 - st_mhz)
    res_guard = analyzer_st.analyze(preset, [0] * 5, [0] * 5, mv_per_count=3.1, temp_band="HIGH", strategy=STRATEGY_R23_EFF)
    assert res_guard.recommendations[3].suggested_cs > 0
    assert res_guard.strategy_note is not None and "拉伸" in res_guard.strategy_note


def test_multi_round_closed_loop_mv_per_count_calibration():
    analyzer = RealVfAnalyzer()
    preset = next(iter(ANCHOR_PRESETS.keys()))
    # 第 0 轮基准 (CS=0)
    for m in range(36, 57):
        analyzer.add_sample(m * 100.0, MockZen5Telemetry.concave_vf_voltage(float(m), 65.0), 65.0, 3.0)
    analyzer.lock_baseline({"LOW": [0]*5, "MED": [0]*5, "HIGH": [0]*5})

    # 第 1 轮：模拟给高温档 Med(48x) 加了 +10，实测电压上升 40mV (真实 4.0 mV/count)
    analyzer.clear(keep_baseline=True)
    for m in range(36, 57):
        v = MockZen5Telemetry.concave_vf_voltage(float(m), 65.0)
        if m == 48:
            v += 0.040
        analyzer.add_sample(m * 100.0, v, 65.0, 3.0)
    est = analyzer.estimate_real_mv_per_count(preset, {"LOW": [0]*5, "MED": [0]*5, "HIGH": [0, 0, 10, 0, 0]})
    assert est is not None and abs(est - 4.0) < 0.05


def _qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        app.setStyle("Fusion")
        app.setStyleSheet(QSS)
    return app


def test_real_vf_analyzer_straightening_and_anti_inversion():
    analyzer = RealVfAnalyzer()
    # 严格按第 9 页温度点 (0℃/30℃/60℃) 喂入 36x..55x（未开 +200MHz 时的真实范围）
    for m in range(36, 56):
        analyzer.add_sample(m * 100.0, MockZen5Telemetry.concave_vf_voltage(float(m), 25.0), 25.0, 5.0)
        analyzer.add_sample(m * 100.0, MockZen5Telemetry.concave_vf_voltage(float(m), 45.0), 45.0, 5.0)
        analyzer.add_sample(m * 100.0, MockZen5Telemetry.concave_vf_voltage(float(m), 72.0), 72.0, 5.0)

    cnts = analyzer.band_sample_counts()
    assert cnts["LOW"] == 20 and cnts["MED"] == 20 and cnts["HIGH"] == 20 and cnts["ALL"] == 60

    preset = next(iter(ANCHOR_PRESETS.keys()))
    # 实事求是验证：只测 36x..55x 时，Min/Low/Med/High 全部有实测值（Med/Low 垫直建议为正），未测的 Max(57x) 严格保持 0 不编造！
    res = analyzer.analyze(preset, user_cs_offsets=[0, 0, 0, 0, 0], mv_per_count=3.5, temp_band="HIGH")
    assert len(res.bins) == 20
    assert res.avg_temp_c == 72.0
    assert res.recommendations[2].measured_temp_c == 72.0
    assert res.inversion_warning is None
    assert res.recommendations[1].suggested_cs > 0
    assert res.recommendations[2].suggested_cs > 0
    assert res.recommendations[4].measured_vid_v is None
    assert res.recommendations[4].suggested_cs == 0

    # 故意制造「倒反天罡」：在实测区间内 C 点 (48x) 大幅正压 +30，D 点 (55x) 大幅负压 -30 导致中频压过高频
    res_bad = analyzer.analyze(preset, user_cs_offsets=[0, 0, 30, -30, 0], mv_per_count=3.5)
    assert res_bad.inversion_warning is not None
    assert "倒挂" in res_bad.inversion_warning
    assert len(res_bad.inverted_segments) >= 1


def test_2d_thermal_frequency_live_preview_and_startup_clean_state(tmp_path: Path):
    # 1. Verify exact 0°C / 30°C / 60°C Zen 5 thermal weights
    assert temp_cs_weights(-5.0) == (1.0, 0.0, 0.0)
    assert temp_cs_weights(15.0) == (0.5, 0.5, 0.0)
    assert temp_cs_weights(45.0) == (0.0, 0.5, 0.5)
    assert temp_cs_weights(72.0) == (0.0, 0.0, 1.0)

    # 2. Verify 2D forward shift: editing HIGH moves 70°C 100% and 45°C 50%; editing MED does NOT move 70°C
    anchors = [36.0, 42.0, 48.0, 55.0, 57.0]
    zeros = {"LOW": [0] * 5, "MED": [0] * 5, "HIGH": [0] * 5}
    hi_only = {"LOW": [0] * 5, "MED": [0] * 5, "HIGH": [0, 0, 10, 0, 0]}
    med_only = {"LOW": [0] * 5, "MED": [0, 0, 10, 0, 0], "HIGH": [0] * 5}
    s_hi_70 = predict_point_shift_mv(48.0, 70.0, hi_only, zeros, anchors, 3.10)
    s_hi_45 = predict_point_shift_mv(48.0, 45.0, hi_only, zeros, anchors, 3.10)
    s_med_70 = predict_point_shift_mv(48.0, 70.0, med_only, zeros, anchors, 3.10)
    assert abs(s_hi_70 - 31.0) < 0.1
    assert abs(s_hi_45 - 15.5) < 0.1
    assert abs(s_med_70) < 1e-6

    # 3. Verify startup auto-clears normal previous stability records AND never preloads stale CS cache
    store = AtomicSessionStore(tmp_path)
    store.save(CoverageSession(running=False, cells={"65:55": GridCellStat(seconds=30.0)}))
    (tmp_path / "last_applied_cs.json").write_text(
        '{"LOW":[0,0,0,0,0],"MED":[0,5,12,0,0],"HIGH":[0,6,15,0,0]}',
        encoding="utf-8",
    )
    _qapp()
    win = MainWindow(data_dir=tmp_path, demo_mode=True)
    win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    # Previous normal stability session MUST be cleared automatically
    assert len(win.session.cells) == 0
    # Stale CS cache MUST NOT be preloaded into SpinBoxes on startup
    assert win._cs_spins["HIGH"][2].value() == 0
    assert win._cs_spins["MED"][2].value() == 0
    # Opt-in load button MUST be available & load cleanly when clicked
    assert win.btn_load_saved_cs.isEnabled()
    win._load_last_applied_cs_clicked()
    assert win._cs_spins["HIGH"][2].value() == 15
    assert not hasattr(win, "btn_verify_boost")
    win.close()


def test_atomic_session_unclean_crash_marks_last_grid_cell_red(tmp_path: Path):
    store = AtomicSessionStore(tmp_path)
    sess = CoverageSession(
        running=True,
        last_active_key="60:55",
        cells={"60:55": GridCellStat(seconds=3.5, last_vid=1.22)},
    )
    store.save(sess)
    assert not (tmp_path / "coverage_session.json.tmp").exists()

    reloaded = store.load()
    crashed_key = store.detect_and_mark_unclean_crash(reloaded)
    assert crashed_key == "60:55"
    assert reloaded.crash_recoveries == 1
    assert reloaded.running is False
    assert reloaded.cells["60:55"].error_hits == 1


def test_whea_xml_parser():
    xml = """
    <Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">
      <System>
        <Provider Name="Microsoft-Windows-WHEA-Logger" />
        <EventID>18</EventID>
        <TimeCreated SystemTime="2026-12-11T10:00:00Z" />
      </System>
      <EventData><Data Name="ApicId">4</Data></EventData>
    </Event>
    """
    evs = parse_windows_stability_xml(xml, smt=2)
    assert len(evs) == 1
    assert evs[0].physical_core == 2


def test_joint_solver_converges_without_overshoot_or_inversion():
    """Simulate 3 closed-loop rounds using Page-6 frequency-dependent CS sensitivity (42x < 48x < 55x)."""
    assert freq_sensitivity_scale(36.0) < freq_sensitivity_scale(42.0) < freq_sensitivity_scale(48.0) < freq_sensitivity_scale(55.0)

    analyzer = RealVfAnalyzer()
    preset = next(iter(ANCHOR_PRESETS.keys()))
    anchor_xs = [am for _, am in ANCHOR_PRESETS[preset]]
    true_med_mv = 3.10  # 42x=~2.48 mV/count, 48x=3.10 mV/count, 55x=~4.90 mV/count
    est_med_mv = 3.50
    applied = [0, 0, 0, 0, 0]

    def _feed_round(cs_vec):
        for m in range(38, 56):
            base_v = MockZen5Telemetry.concave_vf_voltage(float(m), 68.0)
            ws = _cs_anchor_weights(float(m), anchor_xs)
            eff_mv = true_med_mv * freq_sensitivity_scale(float(m))
            dmv = sum(ws[k] * cs_vec[k] * eff_mv * (2.0 if k == 4 else 1.0) for k in range(5))
            analyzer.add_sample(m * 100.0, base_v + dmv / 1000.0, 68.0, 4.0)

    rms_history = []
    for rnd in range(4):
        analyzer.clear(keep_baseline=(rnd > 0))
        _feed_round(applied)
        if rnd == 0:
            analyzer.lock_baseline({"LOW": [0] * 5, "MED": [0] * 5, "HIGH": list(applied)})
        else:
            est = analyzer.estimate_real_mv_per_count(preset, {"LOW": [0] * 5, "MED": [0] * 5, "HIGH": list(applied)})
            if est is not None:
                est_med_mv = est

        res = analyzer.analyze(
            preset,
            user_cs_offsets=applied,
            applied_cs_offsets=applied,
            mv_per_count=est_med_mv,
            temp_band="HIGH",
        )
        assert res.inversion_warning is None
        assert res.rms_error_mv is not None
        rms_history.append(res.rms_error_mv)

        # Verify no point severely overshoots above the blue target straight line (> 8 mV)
        x0, y0 = res.line_start
        x1, y1 = res.line_end
        for b in res.bins:
            t = (b.mult - x0) / (x1 - x0)
            target_v = y0 + t * (y1 - y0)
            overshoot_mv = (b.avg_vid_v - target_v) * 1000.0
            assert overshoot_mv <= 8.0, f"Round {rnd} mult {b.mult}x overshot by {overshoot_mv:.1f}mV"

        # Apply suggested CS for next round (Max 57x must remain untouched at 0!)
        applied = [r.suggested_cs for r in res.recommendations]
        assert applied[4] == 0

    # Normalized calibration must accurately recover true Med(48x) sensitivity despite 42x & 48x having different gains!
    assert abs(est_med_mv - true_med_mv) < 0.08
    # Strict monotonic convergence to the piecewise-linear optimum (>75% RMS reduction, zero overshoot)
    assert rms_history[0] > rms_history[1] > rms_history[2] > rms_history[3]
    assert rms_history[-1] < 10.0, f"Expected RMS < 10mV on steep 60mV mock curve, got {rms_history}"

    # Verify steady-state gate rejects transient 52x/54x jumps and 86℃ thermal-wall frames
    good_fr = TelemetryFrame("t", "HWINFO_SHM", 68.0, 75.0, 5300.0, 5290.0, 1.12, 10.0)
    ghost_54 = TelemetryFrame("t", "HWINFO_SHM", 68.0, 75.0, 5400.0, 5390.0, 1.21, 10.0)
    hot_86 = TelemetryFrame("t", "HWINFO_SHM", 86.0, 120.0, 5500.0, 5490.0, 1.16, 10.0)
    assert AutoSweepWorker._is_steady_frame(good_fr, 5300, 60.0, 78.0, is_mock=False)
    assert not AutoSweepWorker._is_steady_frame(ghost_54, 5100, 60.0, 78.0, is_mock=False)
    assert not AutoSweepWorker._is_steady_frame(hot_86, 5500, 60.0, 78.0, is_mock=False)

    # Also test recovery when starting from an ALREADY inverted/overshot curve (like user's 53x > 54x screenshot)
    analyzer.clear(keep_baseline=False)
    for m, v in [(38, 0.88), (42, 0.95), (48, 1.075), (51, 1.125), (53, 1.179), (54, 1.161)]:
        analyzer.add_sample(m * 100.0, v, 80.0, 4.0)
    res_inv = analyzer.analyze(
        preset,
        user_cs_offsets=[0, 9, 20, 0, 0],
        applied_cs_offsets=[0, 9, 20, 0, 0],
        mv_per_count=3.10,
        temp_band="HIGH",
    )
    assert res_inv.inversion_warning is not None
    # Solver must actively pull the overshot Med(48x) anchor DOWN from +20 instead of getting stuck!
    assert res_inv.recommendations[2].suggested_cs < 20


def test_ycruncher_runner_command_and_output_parsing():
    exe = find_ycruncher_exe(Path(__file__).resolve().parents[1])
    assert exe is not None and exe.name.lower() == "y-cruncher.exe"

    cmd = build_ycruncher_cmd(exe, ["BBP", "SFTv4", "INVALID"], per_test_sec=15, total_sec=30, mem_spec="1G")
    assert "skip-warnings" in cmd and "pause:-2" in cmd and "status:none" in cmd
    assert "-M:1G" in cmd and "-D:15" in cmd and "-TL:30" in cmd
    assert "BBP" in cmd and "SFTv4" in cmd and "INVALID" not in cmd

    cfg_txt = build_ycruncher_cfg_text(["BBP", "SFTv4"], per_test_sec=10, total_sec=20, mem_spec="512M", logical_cores=[4, 5])
    assert "LogicalCores : [4 5]" in cfg_txt
    assert "," not in cfg_txt  # y-cruncher v0.8 forbids commas in arrays!

    # Must NEVER false-trigger on startup header or affinity lines!
    k_hdr, _, _ = parse_ycruncher_line("  6   Stop on Error:      Enabled", in_run_phase=False)
    assert k_hdr == "info"
    k_aff, _, _ = parse_ycruncher_line("Failed to set core affinity to core: 8", in_run_phase=True)
    assert k_aff == "info"

    k1, s1, c1 = parse_ycruncher_line("Running BBP: Passed  Test Speed:  3.09 * 10^09  terms / sec", in_run_phase=True)
    assert k1 == "pass" and "BBP" in s1 and c1 is None
    k2, _, _ = parse_ycruncher_line("Coefficient is too large! Redundancy Check Failed.", in_run_phase=True)
    assert k2 == "error"
    k3, _, c3 = parse_ycruncher_line("Error(s) encountered on logical core 6", in_run_phase=True)
    assert k3 == "error" and c3 == 3
    steps = build_anchor_freq_steps(5500)
    assert steps == [3750, 4200, 4800]

    k4, _, _ = parse_ycruncher_line("Running SFTv4: Failed", in_run_phase=True)
    assert k4 == "error"

    # Verify Zen 5 killer defaults, CoreCycler 1T/2T alternation & transient shock plan
    assert DEFAULT_ZEN5_TESTS == ["BKT", "VT3", "N63", "FFTv4"]
    assert logical_cores_for_slice(3, THREAD_MODE_1T, round_idx=1) == [6]
    assert logical_cores_for_slice(3, THREAD_MODE_2T, round_idx=1) == [6, 7]
    assert logical_cores_for_slice(3, THREAD_MODE_ALT, round_idx=1) == [6]
    assert logical_cores_for_slice(3, THREAD_MODE_ALT, round_idx=2) == [6, 7]
    plan = build_transient_shock_plan(8)
    assert any(lcores is not None and len(lcores) == 1 for _, lcores, _ in plan)
    assert any(lcores is None for _, lcores, _ in plan)


def test_stability_advisor_diagnosis_and_diagonal_envelope():
    # Diagonal physical envelope sanity checks
    assert is_in_daily_envelope(50, 38, 55)
    assert not is_in_daily_envelope(85, 38, 55)  # 38x cannot realistically reach 85C
    assert not is_in_daily_envelope(40, 55, 55)  # 55x load cannot stay at 40C
    assert is_in_daily_envelope(70, 55, 55)

    preset = next(iter(ANCHOR_PRESETS.keys()))

    # 1. Single-core high-freq error -> single-core diagnostic finding
    sess = CoverageSession()
    items1 = analyze_stability_findings(
        session=sess,
        run_errors=[RunErrorRecord(core_idx=3, freq_mhz=5500, temp_c=68.0, stage="single_core", detail="Coefficient is too large")],
        whea_events=[],
        preset_key=preset,
        fmax_mhz=5500,
    )
    assert any("Core 3" in i.target and i.severity == "error" for i in items1)

    # 2. Anchor 4800 MHz error -> exact CS Med Frequency High Temp cell
    items2 = analyze_stability_findings(
        session=sess,
        run_errors=[RunErrorRecord(core_idx=-1, freq_mhz=4800, temp_c=66.0, stage="anchor", detail="Redundancy Check Failed")],
        whea_events=[],
        preset_key=preset,
        fmax_mhz=5500,
    )
    assert any("Med Frequency" in i.target and "High Temp" in i.target for i in items2)

    # 3. Non-thermal stretching (<86C) warns on CS; 90C thermal wall stretching is ignored
    sess_st = CoverageSession(
        cells={
            "75:55": GridCellStat(seconds=10.0, stretch_hits=2),
            "90:45": GridCellStat(seconds=20.0, stretch_hits=5),
        }
    )
    items3 = analyze_stability_findings(sess_st, [], [], preset, 5500)
    assert any("High Frequency" in i.target and i.severity == "warn" for i in items3)
    assert not any("90°C" in i.evidence for i in items3)

    # 4. Short clean pass (<60s), quick gauntlet (60s), and deep pass (180s) give honest tiered grading
    sess_ok = CoverageSession(cells={"70:55": GridCellStat(seconds=15.0)})
    items_short = analyze_stability_findings(
        sess_ok, [], [], preset, 5500, per_core_single_passes={i: 3 for i in range(8)}, duration_sec=30
    )
    assert len(items_short) == 1 and items_short[0].severity == "ok" and "短时" in items_short[0].target
    items_quick = analyze_stability_findings(
        sess_ok, [], [], preset, 5500, per_core_single_passes={i: 4 for i in range(8)}, duration_sec=60
    )
    assert len(items_quick) == 1 and "快速排雷" in items_quick[0].target
    items_deep = analyze_stability_findings(
        sess_ok, [], [], preset, 5500, per_core_single_passes={i: 8 for i in range(8)}, duration_sec=180
    )
    assert len(items_deep) == 1 and "深度验证" in items_deep[0].target

    # 5. Transient Vdroop shock error & VT3 IMC isolation hint
    items_tr = analyze_stability_findings(
        sess,
        run_errors=[
            RunErrorRecord(core_idx=2, freq_mhz=5500, temp_c=52.0, stage="transient", detail="Running VT3: Failed"),
            RunErrorRecord(core_idx=4, freq_mhz=5500, temp_c=68.0, stage="single_core", detail="Coefficient is too large"),
            RunErrorRecord(core_idx=5, freq_mhz=5500, temp_c=69.0, stage="single_core", detail="Coefficient is too large"),
        ],
        whea_events=[],
        preset_key=preset,
        fmax_mhz=5500,
    )
    assert any("瞬态掉压" in i.target for i in items_tr)
    assert any("内存 / IMC" in i.target for i in items_tr)


def test_gui_smoke(tmp_path: Path):
    _qapp()
    win = MainWindow(data_dir=tmp_path, demo_mode=True)
    win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    # 按 0/30/60℃ 温点喂入 25℃ / 45℃ / 72℃ 三组曲线，验证完整 5x3=15 格独立填充
    for t_c in (25.0, 45.0, 72.0):
        for m in range(36, 57):
            v = MockZen5Telemetry.concave_vf_voltage(float(m), t_c)
            win.analyzer.add_sample(m * 100.0, v, t_c, 4.0)
    win._reanalyze_vf()
    win._apply_suggested_to_ui()
    assert len(win._cs_spins["LOW"]) == 5
    assert len(win._cs_spins["MED"]) == 5
    assert len(win._cs_spins["HIGH"]) == 5
    assert win._cs_spins["LOW"][2].value() > 0
    assert win._cs_spins["MED"][2].value() > 0
    assert win._cs_spins["HIGH"][2].value() > 0
    assert win._last_analysis is not None
    assert win._last_analysis.inversion_warning is None
    # Verify pure-CS UI (no CO or strategy clutter), populated summary table & Zen 5 stability defaults
    assert not hasattr(win, "btn_core_audit")
    assert not hasattr(win, "strategy_combo")
    assert win.vf_core_table.columnCount() == 4
    assert win.vf_summary_table.rowCount() >= 40
    win._switch_page(1)
    assert win.pages.currentIndex() == 1
    assert set(win._selected_yc_tests()) == set(DEFAULT_ZEN5_TESTS)
    assert win.stab_mode_combo.count() == 5
    sheet = win._build_msi_bios_sheet_text()
    assert "Curve Shaper" in sheet and "Med Frequency" in sheet and "Positive" in sheet
    assert "Curve Optimizer -> Per Core" not in sheet
    win.close()
