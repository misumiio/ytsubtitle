#!/bin/sh
"exec" "$(dirname $0)/.venv/bin/python" "$0" "$@"
"""ytsubtitle GUI 入口。"""

import sys

from PySide6.QtWidgets import QApplication

from gui.main_window import MainWindow


def main():
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()