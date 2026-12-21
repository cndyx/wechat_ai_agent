"""Visual theme and small line icons for the local management panel."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPixmap


def source_icon(label, data):
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    painter = QPainter(pix)
    painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
    circle = QPainterPath()
    circle.addEllipse(0, 0, 64, 64)
    painter.setClipPath(circle)
    photo = QPixmap()
    if data and photo.loadFromData(data):
        photo = photo.scaled(64, 64, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        painter.drawPixmap((64 - photo.width()) // 2, (64 - photo.height()) // 2, photo)
    else:
        painter.fillRect(pix.rect(), QColor('#d7f1eb'))
        painter.setPen(QColor('#09665f'))
        font = painter.font()
        font.setPixelSize(32)
        painter.setFont(font)
        painter.drawText(pix.rect(), Qt.AlignCenter, label.strip()[:1] or '·')
    painter.end()
    return QIcon(pix)


def nav_icon(path):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 24 24">'
           f'<path d="{path}" fill="none" stroke="#b7dad9" stroke-width="1.75" '
           'stroke-linecap="round" stroke-linejoin="round"/></svg>')
    pix = QPixmap()
    pix.loadFromData(svg.encode(), 'SVG')
    return QIcon(pix)


ICONS = {
    '运行概览': 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
    '来源与会话': 'M3 4h13v10H8l-5 4z M19 8h2v13l-5-4h-5',
    '渠道接入': 'M2 21h20 M5 21V3h10v18 M15 9h5v12 M9 7h2 M9 11h2 M9 15h2',
    '模型与角色': 'M3 6h5m4 0h9M3 12h11m4 0h3M3 18h2m4 0h12 M8 4h4v4H8z M14 10h4v4h-4z M5 16h4v4H5z',
    '提示词与消息': 'M14 20H5V3h10l4 4v5 M14 3v5h5 M9 11h5 M9 15h2 M15 17h7 M18.5 13.5v7',
    '每日简报': 'M4 5h16v16H4z M8 3v4 M16 3v4 M4 10h16 M8 14h3 M8 17h7',
    '运行日志': 'M3 4h18v16H3z M7 9l3 3-3 3 M13 15h4',
}

STYLE = """
QWidget {font-family:"Microsoft YaHei UI";font-size:13px;color:#213847;}
QMainWindow, QDialog, QWidget#canvas {background:#f2f6f8;}
QLabel {background:transparent;}
QFrame#sidebar {background:#102d39;border:none;}
QFrame#divider {background:#dce7eb;border:none;}
QPushButton#windowControl {background:transparent;border:none;border-radius:5px;padding:6px;}
QPushButton#windowControl:hover {background:#24505e;}
QPushButton#windowControl:pressed {background:#136c64;}
QLabel#brand {font-size:18px;font-weight:700;color:white;}
QLabel#monogram {font-size:17px;font-weight:700;color:#103f42;background:#82e3cd;border-radius:10px;}
QLabel#brandTag {font:12px "Segoe UI";color:#93b4be;}
QLabel#navSection {font-size:12px;font-weight:600;color:#88abb6;padding-left:13px;}
QPushButton#nav {background:transparent;color:#dbe8ed;text-align:left;border:none;border-radius:7px;padding:11px 11px;font-size:14px;}
QPushButton#nav:hover {background:#1a3c49;}
QPushButton#nav:checked {background:#146961;color:white;font-weight:600;}
QPushButton#nav:focus {border:1px solid #60bfb2;}
QLabel#heading {font-size:16px;font-weight:600;color:#173b49;}
QLabel#badge {padding:5px 11px;border-radius:6px;background:#e6edf2;color:#526575;font-size:12px;}
QLabel#badge[state="running"] {background:#d9f3e9;color:#116047;}
QLabel#badge[state="error"] {background:#fde9e7;color:#a5352c;}
QLabel#badge[state="starting"] {background:#fff1d9;color:#8c5b10;}
QLabel#hint {color:#586e7d;font-size:12px;}
QLabel#helpIcon {font:600 12px "Segoe UI";color:#4e6e80;background:#edf3f6;border:1px solid #c8dade;border-radius:9px;}
QLabel#helpIcon:hover {background:#d7f1eb;color:#09665f;border-color:#86c8ba;}
QToolTip, QLabel#helpPopup {background:#f2faf9;color:#173b49;border:1px solid #94bcb9;padding:6px 9px;}
QLabel#notice {color:#455f70;font-size:12px;}
QLabel#metric {font-size:23px;font-weight:600;color:#143d48;}
QWidget#card {background:#f4f9fa;border:1px solid #deeaed;border-radius:9px;}
QScrollArea {border:none;background:#fff;}
QWidget#pageBody {background:#fff;}
QTabWidget::pane {border:1px solid #d6e2e8;border-radius:8px;background:#fff;}
QTabWidget#pages::pane {border:1px solid #dce5eb;border-radius:10px;padding:5px;}
QTabBar::tab {padding:10px 12px;margin-right:3px;background:transparent;border-bottom:3px solid transparent;color:#587182;}
QTabBar::tab:selected {border-bottom:3px solid #08786f;color:#08786f;font-weight:600;}
QTabBar::tab:hover {background:#eaf2f2;}
QTabBar#promptScope::tab {padding:6px 1px;margin:0;}
QLabel#promptAudience {color:#11665f;background:#e1f4ef;border-radius:5px;padding:3px 8px;font-size:12px;}
QLineEdit,QPlainTextEdit,QTableWidget,QSpinBox,QComboBox {background:#fff;border:1px solid #cbd8df;border-radius:6px;padding:7px;selection-background-color:#caeee9;selection-color:#103b36;}
QLineEdit:focus,QPlainTextEdit:focus,QTableWidget:focus,QComboBox:focus {border:1px solid #138578;}
QLineEdit:disabled,QPlainTextEdit:disabled,QComboBox:disabled {background:#f2f5f7;color:#8193a0;}
QPlainTextEdit#promptBody {font-size:14px;}
QPlainTextEdit#promptSample {background:#f5f9f9;color:#315564;border:1px solid #deeaed;}
QListWidget#promptList {background:#f7fafb;border:1px solid #deeaed;border-radius:7px;outline:0;padding:5px;}
QListWidget#promptList::item {padding:8px 10px;border-radius:5px;color:#385566;}
QListWidget#promptList::item:hover {background:#e8f1f3;}
QListWidget#promptList::item:selected {background:#d7f1eb;color:#09665f;font-weight:600;}
QComboBox#sourceRole {padding:3px 5px;margin:4px 3px;}
QTableWidget {alternate-background-color:#f7fafc;gridline-color:#edf1f5;}
QTableWidget::item {padding:4px;border-bottom:1px solid #edf1f5;}
QHeaderView::section {background:#eff4f7;color:#526b7d;padding:9px;border:0;font-weight:600;}
QPushButton {background:#fff;border:1px solid #cbd8df;border-radius:6px;padding:8px 12px;}
QPushButton:hover {background:#e9f4f1;border-color:#72ada2;}
QPushButton:pressed {background:#d9ebe7;}
QPushButton:disabled {color:#93a5af;background:#f4f7f8;border-color:#e2e7ec;}
QPushButton#primary {background:#08766b;color:#fff;border:1px solid #08766b;font-weight:600;}
QPushButton#primary:hover {background:#075e56;}
QPushButton#primary:disabled {background:#e4edec;border-color:#e4edec;color:#93a5af;}
QPushButton#link {color:#08766b;border:none;background:transparent;padding:5px 8px;}
QPushButton#link:hover {background:#e5f2ef;}
QCheckBox {spacing:8px;background:transparent;padding:4px 0;}
QCheckBox::indicator {width:15px;height:15px;border:1px solid #9bacba;border-radius:3px;background:#fff;}
QCheckBox::indicator:checked {background:#08766b;border-color:#08766b;image:url("CHECK_ICON");}
QCheckBox::indicator:disabled {background:#edf1f4;border-color:#d2dce4;}
QMenu {background:#fff;border:1px solid #ced9e2;padding:5px;}
QMenu::item {padding:8px 22px;}
QMenu::item:selected {background:#e9f4f1;}
""".replace('CHECK_ICON', (Path(__file__).resolve().parents[1] / 'assets/check.svg').as_posix())
