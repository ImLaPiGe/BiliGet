# -*- coding: utf-8 -*-
"""BiliGet 桌面版入口（PySide6）。

直接运行： python bili_gui.py
不再依赖浏览器 / HTTP 服务 / 端口。
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import (QColor, QFont, QIcon, QLinearGradient, QPainter,  # noqa: E402
                           QPalette, QPixmap)
from PySide6.QtWidgets import QApplication  # noqa: E402

import theme  # noqa: E402
from ui_main import MainWindow  # noqa: E402


def make_icon() -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    g = QLinearGradient(0, 0, 64, 64)
    g.setColorAt(0.0, QColor("#5B9BFF"))
    g.setColorAt(1.0, QColor("#2E7CF6"))
    p.setBrush(g)
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(0, 0, 64, 64, 15, 15)
    p.setPen(QColor("white"))
    f = QFont("Microsoft YaHei UI", 32)
    f.setBold(True)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignCenter, "B")
    p.end()
    return QIcon(pm)


def main() -> int:
    # 高 DPI：让 Qt 按系统缩放比例渲染，避免界面被拉糊
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)

    app = QApplication(sys.argv)
    app.setApplicationName("BiliGet")
    app.setApplicationDisplayName("BiliGet")
    app.setWindowIcon(make_icon())

    # 浅蓝白主题：Fusion 风格在所有系统上表现一致，再叠加 QSS
    app.setStyle("Fusion")
    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(theme.BG))
    palette.setColor(QPalette.WindowText, QColor(theme.TEXT))
    palette.setColor(QPalette.Base, QColor(theme.CARD))
    palette.setColor(QPalette.AlternateBase, QColor("#FAFCFF"))
    palette.setColor(QPalette.Text, QColor(theme.TEXT))
    palette.setColor(QPalette.Button, QColor(theme.CARD))
    palette.setColor(QPalette.ButtonText, QColor(theme.TEXT))
    palette.setColor(QPalette.Highlight, QColor(theme.PRIMARY))
    palette.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
    palette.setColor(QPalette.PlaceholderText, QColor(theme.TEXT_DIM))
    palette.setColor(QPalette.ToolTipBase, QColor("#2B3A55"))
    palette.setColor(QPalette.ToolTipText, QColor("#FFFFFF"))
    app.setPalette(palette)

    app.setStyleSheet(theme.QSS)

    font = QFont("Microsoft YaHei UI", 9)
    app.setFont(font)

    win = MainWindow()
    win.setWindowIcon(app.windowIcon())
    win.show()
    return app.exec()


if __name__ == "__main__":
    # 冻结版（exe）里 sys.executable 是程序自身：下载器通过这个隐藏入口
    # 把 yt-dlp 当子进程调用，避免重新拉起 GUI。
    if len(sys.argv) > 1 and sys.argv[1] == "--run-ytdlp":
        import yt_dlp  # noqa: PLC0415
        raise SystemExit(yt_dlp.main(["yt-dlp", *sys.argv[2:]]))
    raise SystemExit(main())
