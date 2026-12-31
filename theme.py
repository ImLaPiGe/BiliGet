# -*- coding: utf-8 -*-
"""浅蓝白现代主题（QSS）。

设计基调：
  背景  #F5F8FC  → 极浅冷白
  卡片  #FFFFFF  → 纯白 + 细边框 + 轻阴影感
  主色  #2E7CF6  → 明快蓝
  次色  #5B9BFF  → 浅蓝
  文字  #1F2A3D  → 深蓝黑
  弱文  #7C8AA0  → 灰蓝
"""

from __future__ import annotations

# ---- 调色板 ----
BG = "#F5F8FC"
CARD = "#FFFFFF"
BORDER = "#E1E9F5"
BORDER_STRONG = "#C6D8F0"
PRIMARY = "#2E7CF6"
PRIMARY_HOVER = "#4A90FF"
PRIMARY_PRESS = "#1F63D6"
PRIMARY_SOFT = "#E8F1FE"
TEXT = "#1F2A3D"
TEXT_DIM = "#7C8AA0"
SUCCESS = "#1FA971"
SUCCESS_SOFT = "#E4F7EF"
DANGER = "#E5484D"
DANGER_SOFT = "#FDECEC"
WARN = "#D98324"
ROW_HOVER = "#F0F6FF"
ROW_SELECT = "#DCEAFF"
DISABLED = "#B8C4D6"

QSS = f"""
/* ================= 全局 ================= */
QWidget {{
    background-color: {BG};
    color: {TEXT};
    font-family: "Microsoft YaHei UI", "Segoe UI", "Microsoft YaHei", sans-serif;
    font-size: 13px;
}}

QMainWindow, QDialog {{
    background-color: {BG};
}}

/* ================= 分组卡片 ================= */
QGroupBox {{
    background-color: {CARD};
    border: 1px solid {BORDER};
    border-radius: 10px;
    margin-top: 14px;
    padding: 12px 10px 10px 10px;
    font-weight: 600;
    color: #2B3A55;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 14px;
    padding: 0 6px;
    background-color: {CARD};
    color: #2B3A55;
}}

/* ================= 文字标签 ================= */
QLabel {{
    background: transparent;
    color: {TEXT};
}}
QLabel[role="hint"] {{
    color: {TEXT_DIM};
}}
QLabel[role="brand"] {{
    color: {PRIMARY};
    font-size: 20px;
    font-weight: 700;
    letter-spacing: 0.5px;
}}
QLabel[role="subtitle"] {{
    color: {TEXT_DIM};
    font-size: 12px;
}}
QLabel[role="count"] {{
    color: {PRIMARY};
    font-weight: 600;
}}

/* ================= 按钮 ================= */
QPushButton {{
    background-color: {CARD};
    color: #2B3A55;
    border: 1px solid {BORDER_STRONG};
    border-radius: 7px;
    padding: 6px 14px;
    min-height: 18px;
}}
QPushButton:hover {{
    background-color: {ROW_HOVER};
    border-color: {PRIMARY};
    color: {PRIMARY_PRESS};
}}
QPushButton:pressed {{
    background-color: {PRIMARY_SOFT};
}}
QPushButton:disabled {{
    color: {DISABLED};
    border-color: {BORDER};
    background-color: #FAFCFF;
}}
QPushButton:default {{
    border-color: {PRIMARY};
}}

/* 主操作按钮 */
QPushButton[role="primary"] {{
    background-color: {PRIMARY};
    color: #FFFFFF;
    border: none;
    border-radius: 8px;
    font-weight: 600;
    font-size: 14px;
    padding: 9px 18px;
}}
QPushButton[role="primary"]:hover {{
    background-color: {PRIMARY_HOVER};
}}
QPushButton[role="primary"]:pressed {{
    background-color: {PRIMARY_PRESS};
}}
QPushButton[role="primary"]:disabled {{
    background-color: #A9C6F2;
    color: #FFFFFF;
}}

/* 表格内的小按钮 */
QPushButton[role="cell"] {{
    padding: 2px 6px;
    font-size: 12px;
    border-radius: 5px;
    min-height: 16px;
    border: 1px solid {BORDER_STRONG};
    background-color: {CARD};
}}
QPushButton[role="cell"]:hover {{
    border-color: {PRIMARY};
    background-color: {PRIMARY_SOFT};
    color: {PRIMARY_PRESS};
}}

/* ================= 输入框 ================= */
QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox {{
    background-color: {CARD};
    border: 1px solid {BORDER_STRONG};
    border-radius: 7px;
    padding: 6px 9px;
    selection-background-color: {PRIMARY};
    selection-color: #FFFFFF;
}}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {{
    border: 1px solid {PRIMARY};
    background-color: #FFFFFF;
}}
QLineEdit:disabled, QPlainTextEdit:disabled {{
    background-color: #F7FAFE;
    color: {DISABLED};
}}

/* ================= 下拉框 ================= */
QComboBox {{
    background-color: {CARD};
    border: 1px solid {BORDER_STRONG};
    border-radius: 7px;
    padding: 5px 9px;
    min-height: 18px;
}}
QComboBox:hover {{
    border-color: {PRIMARY};
}}
QComboBox:focus {{
    border: 1px solid {PRIMARY};
}}
QComboBox::drop-down {{
    border: none;
    width: 22px;
}}
QComboBox::down-arrow {{
    image: none;
    border-left: 4px solid transparent;
    border-right: 4px solid transparent;
    border-top: 5px solid {TEXT_DIM};
    width: 0;
    height: 0;
    margin-right: 8px;
}}
QComboBox QAbstractItemView {{
    background-color: {CARD};
    border: 1px solid {BORDER_STRONG};
    border-radius: 7px;
    padding: 4px;
    outline: none;
    selection-background-color: {PRIMARY_SOFT};
    selection-color: {PRIMARY_PRESS};
}}
QComboBox QAbstractItemView::item {{
    padding: 5px 8px;
    border-radius: 5px;
    min-height: 22px;
}}

/* ================= 复选框 ================= */
QCheckBox {{
    spacing: 7px;
    background: transparent;
}}
QCheckBox::indicator {{
    width: 16px;
    height: 16px;
    border: 1px solid {BORDER_STRONG};
    border-radius: 4px;
    background-color: {CARD};
}}
QCheckBox::indicator:hover {{
    border-color: {PRIMARY};
}}
QCheckBox::indicator:checked {{
    background-color: {PRIMARY};
    border-color: {PRIMARY};
    image: url(:/qt-project.org/styles/commonstyle/images/standardbutton-apply-16.png);
}}
QCheckBox::indicator:indeterminate {{
    background-color: {PRIMARY};
    border-color: {PRIMARY};
}}

/* ================= 表格 ================= */
QTableWidget, QTableView {{
    background-color: {CARD};
    alternate-background-color: #FAFCFF;
    border: 1px solid {BORDER};
    border-radius: 8px;
    gridline-color: transparent;
    selection-background-color: {ROW_SELECT};
    selection-color: {TEXT};
    outline: none;
}}
QTableWidget::item {{
    padding: 5px 7px;
    border: none;
    border-bottom: 1px solid #F0F4FA;
}}
QTableWidget::item:hover {{
    background-color: {ROW_HOVER};
}}
QTableWidget::item:selected {{
    background-color: {ROW_SELECT};
    color: {TEXT};
}}
QHeaderView {{
    background-color: transparent;
}}
QHeaderView::section {{
    background-color: #EDF3FC;
    color: #53627C;
    border: none;
    border-bottom: 1px solid {BORDER};
    border-right: 1px solid #F2F6FC;
    padding: 7px 8px;
    font-weight: 600;
    font-size: 12px;
}}
QHeaderView::section:first {{
    border-top-left-radius: 7px;
}}
QHeaderView::section:last {{
    border-top-right-radius: 7px;
    border-right: none;
}}
QTableCornerButton::section {{
    background-color: #EDF3FC;
    border: none;
}}

/* ================= 滚动条 ================= */
QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 2px 2px 2px 0;
}}
QScrollBar::handle:vertical {{
    background: #C6D8F0;
    border-radius: 5px;
    min-height: 30px;
}}
QScrollBar::handle:vertical:hover {{
    background: #9FBDE8;
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    height: 0;
    background: none;
    border: none;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 10px;
    margin: 0 2px 2px 2px;
}}
QScrollBar::handle:horizontal {{
    background: #C6D8F0;
    border-radius: 5px;
    min-width: 30px;
}}
QScrollBar::handle:horizontal:hover {{
    background: #9FBDE8;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    width: 0;
    background: none;
    border: none;
}}

/* ================= 进度条 ================= */
QProgressBar {{
    background-color: #EDF3FC;
    border: none;
    border-radius: 5px;
    text-align: center;
    color: #3C4A63;
    font-size: 11px;
    min-height: 16px;
    max-height: 16px;
}}
QProgressBar::chunk {{
    background-color: {PRIMARY};
    border-radius: 5px;
}}

/* ================= 日志 ================= */
QPlainTextEdit[role="log"] {{
    background-color: #FBFDFF;
    border: 1px solid {BORDER};
    border-radius: 8px;
    color: #5A6B85;
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 11px;
    padding: 6px 8px;
}}

/* ================= 状态栏 ================= */
QStatusBar {{
    background-color: #EDF3FC;
    color: {TEXT_DIM};
    border-top: 1px solid {BORDER};
}}
QStatusBar::item {{
    border: none;
}}

/* ================= 菜单 / 提示 ================= */
QToolTip {{
    background-color: #2B3A55;
    color: #FFFFFF;
    border: none;
    border-radius: 5px;
    padding: 5px 8px;
}}

QMessageBox {{
    background-color: {CARD};
}}
QMessageBox QLabel {{
    background: transparent;
}}

/* ================= 分隔线 ================= */
QFrame[role="hline"] {{
    background-color: {BORDER};
    max-height: 1px;
    border: none;
}}
"""
