"""Entry point for RyzenCS-Lab with crisp fractional High-DPI scaling."""

from __future__ import annotations

import multiprocessing
import sys
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QGuiApplication, QIcon
from PySide6.QtWidgets import QApplication

from cslab.main_window import MainWindow, QSS


def main() -> int:
    multiprocessing.freeze_support()
    # Prevent blurry integer pixel-doubling on 125% / 150% / 175% Windows DPI scaling
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setApplicationName("RyzenCS-Lab")
    base_font = QFont("Segoe UI Variable Text", 10)
    base_font.setStyleHint(QFont.StyleHint.SansSerif)
    app.setFont(base_font)
    icon_path = Path(__file__).resolve().parent / "assets" / "app_icon.svg"
    if icon_path.is_file():
        app.setWindowIcon(QIcon(str(icon_path)))
    app.setStyleSheet(QSS)

    demo_mode = "--demo" in sys.argv[1:]
    if getattr(sys, "frozen", False):
        project_root = Path(sys.executable).resolve().parent
    else:
        project_root = Path(__file__).resolve().parent.parent.parent
    win = MainWindow(data_dir=project_root / "data", demo_mode=demo_mode)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
