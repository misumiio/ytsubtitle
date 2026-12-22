#!/bin/sh
"exec" "$(dirname $0)/.venv/bin/python" "$0" "$@"
"""ytsubtitle GUI 入口。"""

import sys

from PySide6.QtGui import QSurfaceFormat
from PySide6.QtWidgets import QApplication

from gui.main_window import MainWindow


def main():
    fmt = QSurfaceFormat()
    fmt.setAlphaBufferSize(0)
    fmt.setSwapBehavior(QSurfaceFormat.DoubleBuffer)
    QSurfaceFormat.setDefaultFormat(fmt)
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()