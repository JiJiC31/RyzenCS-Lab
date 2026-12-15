"""Interactive native QPainter V/F curve canvas with live 2D CS prediction & inversion highlights."""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from .vf_analyzer import CHART_TIER_META, VfAnalysisResult, VfBinPoint

_UI_FONT = "Segoe UI Variable Text"
_MONO_FONT = "Cascadia Mono"


class VfCurveWidget(QWidget):
    """Draws measured V/F curves with real-time 2D (Freq × Temp) green Curve Shaper prediction
    in BOTH multi-temperature (`ALL`) and single-band views, plus bold inversion highlights.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(460, 340)
        self.setMouseTracking(True)
        self._result: Optional[VfAnalysisResult] = None
        self._hover_mult: Optional[int] = None
        self._mult_x_map: List[Tuple[int, float, float]] = []

    def set_result(self, res: VfAnalysisResult) -> None:
        self._result = res
        self.update()

    def mouseMoveEvent(self, event) -> None:
        if not self._mult_x_map:
            return
        mx = event.position().x()
        best_m: Optional[int] = None
        best_dx = 36.0
        for mult, sx, _sy in self._mult_x_map:
            dx = abs(sx - mx)
            if dx < best_dx:
                best_dx = dx
                best_m = mult
        if best_m != self._hover_mult:
            self._hover_mult = best_m
            self.update()

    def leaveEvent(self, event) -> None:
        if self._hover_mult is not None:
            self._hover_mult = None
            self.update()
        super().leaveEvent(event)

    @staticmethod
    def _has_active_shift(meas_pts: List[VfBinPoint], pred_pts: List[Tuple[float, float]]) -> bool:
        if len(pred_pts) < 2 or len(meas_pts) < 2:
            return False
        return any(
            abs(pred_pts[i][1] - meas_pts[i].avg_vid_v) >= 0.0005
            for i in range(min(len(meas_pts), len(pred_pts)))
        )

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = self.rect()
        p.fillRect(rect, QColor("#FFFFFF"))

        pad_l, pad_r, pad_t, pad_b = 72, 24, 42, 38
        plot = QRectF(
            pad_l,
            pad_t,
            max(10, rect.width() - pad_l - pad_r),
            max(10, rect.height() - pad_t - pad_b),
        )

        p.fillRect(plot, QColor("#F8FAFC"))
        p.setPen(QPen(QColor("#E2E8F0"), 1))
        p.drawRect(plot)

        self._mult_x_map = []
        res = self._result
        is_multi = (
            res is not None
            and res.temp_band == "ALL"
            and sum(1 for pts in res.multi_temp_curves.values() if len(pts) >= 2) >= 2
        )

        any_multi_preview = bool(
            is_multi
            and res is not None
            and any(
                self._has_active_shift(res.multi_temp_curves.get(tc, []), res.multi_temp_previews.get(tc, []))
                for tc, _, _ in CHART_TIER_META
            )
        )

        # ---- Top Legend ----
        leg_font = QFont(_UI_FONT, 9.5)
        leg_font.setWeight(QFont.Weight.Medium)
        p.setFont(leg_font)
        lx = float(pad_l)
        if is_multi and res is not None:
            for tier_code, tier_lbl, col_hex in CHART_TIER_META:
                if len(res.multi_temp_curves.get(tier_code, [])) < 2:
                    continue
                p.setPen(QPen(QColor(col_hex), 2.5))
                p.drawLine(int(lx), 20, int(lx + 18), 20)
                p.setPen(QColor("#334155"))
                p.drawText(int(lx + 24), 25, tier_lbl)
                lx += 126
            if any_multi_preview:
                pcol = "#EA580C" if res.inversion_warning else "#16A34A"
                p.setPen(QPen(QColor(pcol), 2.5, Qt.PenStyle.DashLine))
                p.drawLine(int(lx), 20, int(lx + 18), 20)
                p.setPen(QColor(pcol))
                p.drawText(int(lx + 24), 25, "实时预期")
        else:
            legends = [
                ("#94A3B8", Qt.PenStyle.DotLine, "基准"),
                ("#DC2626", Qt.PenStyle.SolidLine, "实测"),
                ("#0F6CBD", Qt.PenStyle.DashLine, "目标直线"),
                ("#16A34A", Qt.PenStyle.SolidLine, "实时预期"),
            ]
            for col, style, txt in legends:
                p.setPen(QPen(QColor(col), 2.4, style))
                p.drawLine(int(lx), 20, int(lx + 18), 20)
                p.setPen(QColor("#334155"))
                p.drawText(int(lx + 24), 25, txt)
                lx += 82 if len(txt) <= 2 else 112

        if res is None or len(res.bins) < 2:
            p.setPen(QColor("#64748B"))
            empty_f = QFont(_UI_FONT, 11.0)
            p.setFont(empty_f)
            p.drawText(plot, Qt.AlignmentFlag.AlignCenter, "暂无采样数据 · 请先点击左上角「1. 开始扫频」采集实测曲线")
            return

        # ---- Compute Axis Bounds (Include Live Preview Curves!) ----
        xs: List[float] = []
        ys: List[float] = []
        if is_multi:
            for tc, pts in res.multi_temp_curves.items():
                for b in pts:
                    xs.append(float(b.mult))
                    ys.append(b.avg_vid_v)
                for _mx, vy in res.multi_temp_previews.get(tc, []):
                    ys.append(vy)
        else:
            for b in res.bins:
                xs.append(float(b.mult))
                ys.append(b.avg_vid_v)
            if res.preview_curve:
                ys.extend(v for _, v in res.preview_curve)
            if res.baseline_curve:
                ys.extend(v for _, v in res.baseline_curve)
            if res.line_end:
                ys.append(res.line_end[1])

        x_min = max(35.0, math.floor(min(xs)) - 0.5)
        x_max = min(60.0, math.ceil(max(xs)) + 0.5)
        if x_max - x_min < 4.0:
            x_min = max(35.0, x_max - 4.0)
        y_min = max(0.70, min(ys) - 0.024)
        y_max = min(1.50, max(ys) + 0.024)
        if y_max - y_min < 0.06:
            y_max = y_min + 0.06

        def to_pt(x: float, y: float) -> QPointF:
            px = plot.left() + (x - x_min) / max(1e-6, (x_max - x_min)) * plot.width()
            py = plot.bottom() - (y - y_min) / max(1e-6, (y_max - y_min)) * plot.height()
            return QPointF(px, py)

        # ---- Crisp Grid & Readable Axis Labels ----
        p.setFont(QFont(_MONO_FONT, 9.5))
        grid_pen = QPen(QColor("#E2E8F0"), 1, Qt.PenStyle.SolidLine)
        for i in range(6):
            yv = y_min + (y_max - y_min) * i / 5.0
            pt = to_pt(x_min, yv)
            if 0 < i < 5:
                p.setPen(grid_pen)
                p.drawLine(QPointF(plot.left() + 1, pt.y()), QPointF(plot.right() - 1, pt.y()))
            p.setPen(QColor("#475569"))
            p.drawText(
                QRectF(4, pt.y() - 10, pad_l - 12, 20),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{yv:.3f}V",
            )

        tick_step = 1 if (x_max - x_min) <= 13.0 else 2
        for m in range(int(math.ceil(x_min)), int(math.floor(x_max)) + 1, tick_step):
            pt = to_pt(float(m), y_min)
            p.setPen(grid_pen)
            p.drawLine(QPointF(pt.x(), plot.top() + 1), QPointF(pt.x(), plot.bottom() - 1))
            p.setPen(QColor("#475569"))
            p.drawText(QRectF(pt.x() - 20, plot.bottom() + 6, 40, 20), Qt.AlignmentFlag.AlignCenter, f"{m}×")

        # =====================================================================
        # MODE A: Multi-Temperature Curves + Live Green Predicted Overlays
        # =====================================================================
        if is_multi:
            by_mult: Dict[int, List[Tuple[str, str, VfBinPoint, QPointF, Optional[float]]]] = {}
            for tier_code, tier_lbl, col_hex in CHART_TIER_META:
                pts = res.multi_temp_curves.get(tier_code, [])
                if len(pts) < 2:
                    continue
                pred_pts = res.multi_temp_previews.get(tier_code, [])
                has_pred = self._has_active_shift(pts, pred_pts)
                pred_map = {int(round(mx)): vy for mx, vy in pred_pts} if has_pred else {}

                # Draw measured thermal curve (slightly muted when live green prediction is active)
                path = QPainterPath()
                screen_list: List[Tuple[QPointF, VfBinPoint]] = []
                for idx, b in enumerate(pts):
                    sp = to_pt(float(b.mult), b.avg_vid_v)
                    screen_list.append((sp, b))
                    by_mult.setdefault(b.mult, []).append((tier_lbl, col_hex, b, sp, pred_map.get(b.mult)))
                    path.moveTo(sp) if idx == 0 else path.lineTo(sp)
                c_meas = QColor(col_hex)
                if has_pred:
                    c_meas.setAlpha(155)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(c_meas, 2.2))
                p.drawPath(path)

                for sp, b in screen_list:
                    is_hov = b.mult == self._hover_mult
                    p.setPen(QPen(QColor("#FFFFFF"), 1.6))
                    p.setBrush(c_meas)
                    p.drawEllipse(sp, 4.8 if is_hov else 3.2, 4.8 if is_hov else 3.2)

                # Draw LIVE green predicted curve for this thermal tier!
                if has_pred:
                    ppath = QPainterPath()
                    for idx, (mx, vy) in enumerate(pred_pts):
                        sp = to_pt(mx, vy)
                        ppath.moveTo(sp) if idx == 0 else ppath.lineTo(sp)
                    pcol = "#EA580C" if res.inversion_warning else "#16A34A"
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.setPen(QPen(QColor(pcol), 2.4, Qt.PenStyle.DashLine))
                    p.drawPath(ppath)
                    for mx, vy in pred_pts:
                        sp = to_pt(mx, vy)
                        p.setPen(QPen(QColor("#FFFFFF"), 1.4))
                        p.setBrush(QColor(pcol))
                        p.drawEllipse(sp, 3.0, 3.0)

            self._draw_inverted_segments(p, res, to_pt)

            for mult in sorted(by_mult.keys()):
                entries = by_mult[mult]
                sx = entries[0][3].x()
                avg_y = sum(e[3].y() for e in entries) / len(entries)
                self._mult_x_map.append((mult, sx, avg_y))

            if self._hover_mult is not None and self._hover_mult in by_mult:
                entries = by_mult[self._hover_mult]
                hx = entries[0][3].x()
                hy = min(e[3].y() for e in entries)
                p.setPen(QPen(QColor("#64748B"), 1.0, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(hx, plot.top() + 1), QPointF(hx, plot.bottom() - 1))

                tip_lines = [f"{self._hover_mult}×  多温区对比"]
                vids_here: List[float] = []
                max_st = 0.0
                for tier_lbl, _col, b, _sp, pv in entries:
                    short_t = tier_lbl.split()[0]
                    if pv is not None and abs(pv - b.avg_vid_v) >= 0.0005:
                        dmv = (pv - b.avg_vid_v) * 1000.0
                        tip_lines.append(f"{short_t} {b.avg_vid_v:.3f}→{pv:.3f}V ({dmv:+.0f}mV)")
                    else:
                        tip_lines.append(f"{short_t} {b.avg_vid_v:.4f}V ({b.avg_temp_c:.0f}°C)")
                    vids_here.append(b.avg_vid_v)
                    max_st = max(max_st, b.avg_stretch_mhz)
                if len(vids_here) >= 2:
                    tip_lines.append(f"温差  +{(max(vids_here) - min(vids_here)) * 1000.0:.1f} mV")
                tip_lines.append(f"拉伸  {max_st:.0f} MHz")
                self._draw_tooltip_card(p, plot, hx, hy, tip_lines, box_w=248)
            return

        # =====================================================================
        # MODE B: Single-Band Straight-Line & Live Green Prediction View
        # =====================================================================
        bins = res.bins
        if res.line_start and res.line_end:
            x0, y0 = res.line_start
            x1, y1 = res.line_end
            if x1 > x0:
                poly_pts = [to_pt(float(b.mult), b.avg_vid_v) for b in bins]
                for b in reversed(bins):
                    t = max(0.0, min(1.0, (float(b.mult) - x0) / (x1 - x0)))
                    poly_pts.append(to_pt(float(b.mult), y0 + t * (y1 - y0)))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(15, 108, 189, 18))
                p.drawPolygon(QPolygonF(poly_pts))

        if len(res.baseline_curve) >= 2:
            bpath = QPainterPath()
            for idx, (mx, vy) in enumerate(res.baseline_curve):
                pt = to_pt(mx, vy)
                bpath.moveTo(pt) if idx == 0 else bpath.lineTo(pt)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor("#94A3B8"), 1.8, Qt.PenStyle.DotLine))
            p.drawPath(bpath)

        if res.line_start and res.line_end:
            p.setPen(QPen(QColor("#0F6CBD"), 2.0, Qt.PenStyle.DashLine))
            p.drawLine(to_pt(*res.line_start), to_pt(*res.line_end))

        # Measured red curve
        rpath = QPainterPath()
        bin_screen: Dict[int, Tuple[QPointF, VfBinPoint]] = {}
        for idx, b in enumerate(bins):
            pt = to_pt(float(b.mult), b.avg_vid_v)
            bin_screen[b.mult] = (pt, b)
            self._mult_x_map.append((b.mult, pt.x(), pt.y()))
            rpath.moveTo(pt) if idx == 0 else rpath.lineTo(pt)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor("#DC2626"), 2.4))
        p.drawPath(rpath)

        for mult, (pt, _b) in bin_screen.items():
            is_hov = mult == self._hover_mult
            p.setPen(QPen(QColor("#FFFFFF"), 1.8))
            p.setBrush(QColor("#0F6CBD" if is_hov else "#DC2626"))
            rad = 5.4 if is_hov else 3.8
            p.drawEllipse(pt, rad, rad)

        # Live green predicted curve (ALWAYS updates immediately on any >= 0.5 mV CS edit!)
        has_pred = self._has_active_shift(bins, res.preview_curve)
        pred_map = {int(round(mx)): vy for mx, vy in res.preview_curve} if has_pred else {}
        if has_pred or res.inversion_warning:
            col = "#EA580C" if res.inversion_warning else "#16A34A"
            path = QPainterPath()
            for idx, (mx, vy) in enumerate(res.preview_curve):
                pt = to_pt(mx, vy)
                path.moveTo(pt) if idx == 0 else path.lineTo(pt)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(col), 2.5))
            p.drawPath(path)
            for mx, vy in res.preview_curve:
                pt = to_pt(mx, vy)
                p.setPen(QPen(QColor("#FFFFFF"), 1.4))
                p.setBrush(QColor(col))
                p.drawEllipse(pt, 3.2, 3.2)

        self._draw_inverted_segments(p, res, to_pt)

        if self._hover_mult is not None and self._hover_mult in bin_screen:
            hpt, hb = bin_screen[self._hover_mult]
            p.setPen(QPen(QColor("#64748B"), 1.0, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(hpt.x(), plot.top() + 1), QPointF(hpt.x(), plot.bottom() - 1))

            tip_lines = [
                f"{hb.mult}×  ({hb.avg_temp_c:.1f}°C · {hb.sample_count} 样本)",
                f"实测  {hb.avg_vid_v:.4f} V",
            ]
            pv = pred_map.get(hb.mult)
            if pv is not None:
                dmv = (pv - hb.avg_vid_v) * 1000.0
                tip_lines.append(f"预期  {pv:.4f} V ({dmv:+.1f} mV)")
            if hb.avg_eff_clock_mhz > 0:
                tip_lines.append(f"有效  {hb.avg_eff_clock_mhz:.0f} MHz (拉伸 {hb.avg_stretch_mhz:.0f})")
            if res.line_start and res.line_end:
                x0, y0 = res.line_start
                x1, y1 = res.line_end
                if x1 > x0:
                    t = max(0.0, min(1.0, (float(hb.mult) - x0) / (x1 - x0)))
                    tv = y0 + t * (y1 - y0)
                    dev_mv = (tv - hb.avg_vid_v) * 1000.0
                    tip_lines.append(f"目标差 {dev_mv:+.1f} mV")
            self._draw_tooltip_card(p, plot, hpt.x(), hpt.y(), tip_lines, box_w=246)

    @staticmethod
    def _draw_inverted_segments(p: QPainter, res: VfAnalysisResult, to_pt) -> None:
        if not res.inverted_segments:
            return
        p.setPen(QPen(QColor("#B91C1C"), 3.6))
        for mx0, vy0, mx1, vy1 in res.inverted_segments:
            p0, p1 = to_pt(mx0, vy0), to_pt(mx1, vy1)
            p.drawLine(p0, p1)
            p.setBrush(QColor("#FEF2F2"))
            p.drawEllipse(p0, 5.5, 5.5)
            p.drawEllipse(p1, 5.5, 5.5)

    @staticmethod
    def _draw_tooltip_card(
        p: QPainter,
        plot: QRectF,
        hx: float,
        hy: float,
        tip_lines: List[str],
        box_w: int = 236,
    ) -> None:
        line_h = 20
        box_h = 18 + line_h * len(tip_lines)
        bx = hx + 14
        if bx + box_w > plot.right() - 6:
            bx = hx - box_w - 14
        by = max(plot.top() + 8, min(hy - box_h / 2, plot.bottom() - box_h - 8))
        tip_rect = QRectF(bx, by, box_w, box_h)

        p.setPen(QPen(QColor("#334155"), 1))
        p.setBrush(QColor(15, 23, 42, 240))
        p.drawRoundedRect(tip_rect, 8, 8)

        p.setPen(QColor("#F8FAFC"))
        p.setFont(QFont(_MONO_FONT, 9.2))
        for li, ltxt in enumerate(tip_lines):
            p.drawText(QRectF(bx + 12, by + 8 + li * line_h, box_w - 20, line_h), Qt.AlignmentFlag.AlignVCenter, ltxt)
