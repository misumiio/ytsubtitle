#!/bin/sh
"exec" "$(dirname $0)/.venv/bin/python" "$0" "$@"
"""ytsubtitle GUI 入口。"""

import sys

from PySide6.QtGui import QSurfaceFormat
from PySide6.QtWidgets import QApplication

from gui.main_window import MainWindow

DARK_QSS = """
QMainWindow, QWidget { background-color: #14161a; color: #dfe6ee; }
QLineEdit, QSpinBox, QDoubleSpinBox {
    background-color: #1d2127; color: #e8eef5; border: 1px solid #2c333d;
    border-radius: 4px; padding: 4px 6px; selection-background-color: #3d6ea5;
}
QPushButton {
    background-color: #232a33; color: #e8eef5; border: 1px solid #2c333d;
    border-radius: 4px; padding: 5px 14px;
}
QPushButton:hover { background-color: #2d3641; }
QPushButton:pressed { background-color: #3d6ea5; }
QPushButton:disabled { color: #6b7480; background-color: #1a1e24; }
QPushButton:checked { background-color: #3d6ea5; }
QPlainTextEdit {
    background-color: #0d0f12; color: #cfd9e3; border: 1px solid #2c333d;
    font-family: monospace; font-size: 12px;
}
QStatusBar { background-color: #14161a; color: #9fb0c0; }
QStatusBar::item { border: none; }
QDialog { background-color: #14161a; }
QLabel { color: #dfe6ee; }
"""


def main():
    fmt = QSurfaceFormat()
    fmt.setAlphaBufferSize(0)
    fmt.setSwapBehavior(QSurfaceFormat.DoubleBuffer)
    QSurfaceFormat.setDefaultFormat(fmt)
    app = QApplication(sys.argv)
    app.setStyleSheet(DARK_QSS)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()