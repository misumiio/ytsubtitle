"""主窗口：URL 栏 + 嵌入播放 + 设置 + 状态栏 + 日志面板。"""

import threading
from types import SimpleNamespace

from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtWidgets import (
    QComboBox, QHBoxLayout, QLineEdit, QMainWindow, QPlainTextEdit, QPushButton,
    QSplitter, QStatusBar, QVBoxLayout, QWidget,
)

from core import config
from core.libmpv import MpvCore
from core.pipeline import Pipeline
from core.player import EmbeddedPlayer
from gui.chat_widget import ChatWidget
from gui.settings_dialog import SettingsDialog
from gui.video_widget import VideoWidget


class MainWindow(QMainWindow):
    logSignal = Signal(str)
    logSignalStatus = Signal(str)
    heightSwitchDone = Signal(bool, int)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("ytsubtitle — 直播延迟翻译字幕")
        self.resize(1360, 800)

        self.mpv = MpvCore()
        self.player = EmbeddedPlayer(self.mpv)
        self.pipeline = None
        self.thread = None

        central = QWidget()
        central.setStyleSheet("background-color: black;")
        self.central_lay = QVBoxLayout(central)
        self.central_lay.setContentsMargins(6, 6, 6, 6)
        lay = self.central_lay

        self.top_bar = QWidget()
        bar = QHBoxLayout(self.top_bar)
        bar.setContentsMargins(0, 0, 0, 0)
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("粘贴 YouTube / Bilibili 直播 URL，回车或点开始")
        self.url_edit.returnPressed.connect(self.start)
        self.start_btn = QPushButton("开始")
        self.start_btn.clicked.connect(self.start)
        self.stop_btn = QPushButton("停止")
        self.stop_btn.clicked.connect(self.stop)
        self.stop_btn.setEnabled(False)
        self.full_btn = QPushButton("全屏")
        self.full_btn.clicked.connect(self.toggle_fullscreen)
        self.settings_btn = QPushButton("设置")
        self.settings_btn.clicked.connect(self.open_settings)
        self.height_combo = QComboBox()
        self.height_combo.setToolTip("清晰度上限（直播中热切换：已缓冲内容保持原清晰度，后续新拉取片段立即换为新清晰度）")
        for hv in (240, 360, 480, 720, 1080):
            self.height_combo.addItem(f"{hv}p", hv)
        self._sync_height_combo(config.load().get("height", 480))
        self.height_combo.activated.connect(self._on_height_combo_activated)
        self.log_btn = QPushButton("日志")
        self.log_btn.setCheckable(True)
        self.log_btn.toggled.connect(self._toggle_log)
        self.chat_btn = QPushButton("弹幕")
        self.chat_btn.setCheckable(True)
        self.chat_btn.setChecked(True)
        self.chat_btn.toggled.connect(self._toggle_chat)
        for w in (self.url_edit, self.start_btn, self.stop_btn, self.full_btn, self.height_combo, self.settings_btn, self.chat_btn, self.log_btn):
            bar.addWidget(w)
        lay.addWidget(self.top_bar)

        self.video = VideoWidget(self.mpv)
        self.video.doubleClicked.connect(self._exit_fullscreen)
        self.chat_panel = ChatWidget()
        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.addWidget(self.video)
        self.splitter.addWidget(self.chat_panel)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([960, 340])
        self.splitter.setCollapsible(0, False)
        self.splitter.setCollapsible(1, True)
        lay.addWidget(self.splitter, 1)

        self.log_panel = QPlainTextEdit()
        self.log_panel.setReadOnly(True)
        self.log_panel.setMaximumBlockCount(800)
        self.log_panel.setVisible(False)
        self.log_panel.setFixedHeight(160)
        lay.addWidget(self.log_panel)

        self.setCentralWidget(central)
        self.setStatusBar(QStatusBar())
        self.logSignal.connect(self.log_panel.appendPlainText)
        self.logSignalStatus.connect(self.statusBar().showMessage)
        self.heightSwitchDone.connect(self._on_height_switch_done)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._update_status)
        self.timer.start(1000)
        self.chat_timer = QTimer(self)
        self.chat_timer.timeout.connect(self._poll_chat)
        self.chat_timer.start(150)
        self._show_status("就绪。粘贴直播 URL 后点开始。")

    def _log(self, msg):
        s = str(msg)
        self.logSignal.emit(s)
        if s and not s.startswith(("[ASR", "[MT", "  [", "[drop]", "[sync]")):
            self.logSignalStatus.emit(s[:110])

    def _toggle_log(self, on):
        self.log_panel.setVisible(on)

    def _toggle_chat(self, on):
        self.chat_panel.setVisible(on)

    def _poll_chat(self):
        if self.chat_panel.isHidden():
            return
        p = self.pipeline
        if p is None:
            return
        msgs = p.poll_chat(max_items=6)
        if msgs:
            self.chat_panel.append_messages(msgs)

    def _show_status(self, text):
        self.statusBar().showMessage(text)

    def _update_status(self):
        self.chat_panel.update_status(self.pipeline)
        p = self.pipeline
        if p is None:
            return
        s = p.stats
        n = max(1, s["segments"])
        pos = p.player.time_pos()
        cd = p.player.cache_duration() if hasattr(p.player, "cache_duration") else None
        pos_s = f"{pos:.0f}s" if pos is not None else "-"
        cd_s = f"{cd:.0f}s" if isinstance(cd, (int, float)) else "-"
        self._show_status(
            f"播放 {pos_s} | 缓存 {cd_s} | {s['segments']} 句 | 迟到 {s['late']} | "
            f"ASR {s['asr']/n:.2f}s | 翻译 {s['mt']/n:.2f}s"
            + (f" | 错误: {p.error}" if p.error else "")
        )
        if self.thread and not self.thread.is_alive():
            self.start_btn.setEnabled(True)
            self.stop_btn.setEnabled(False)

    def _args(self):
        cfg = config.load()
        url = self.url_edit.text().strip()
        from pathlib import Path
        local = url if url and Path(url).exists() else None
        return SimpleNamespace(
            url=None if local else url, local=local,
            delay=cfg["delay"], max_speech=cfg["max_speech"], offset=0.0,
            model=cfg["model"], batch_wait=cfg["batch_wait"], batch_size=cfg["batch_size"],
            headless=False, duration=0, height=cfg["height"], stall=False, raw=False,
            sub_mode=cfg.get("sub_mode", "bilingual"),
        )

    def start(self):
        url = self.url_edit.text().strip()
        if not url or (self.thread and self.thread.is_alive()):
            return
        try:
            self.pipeline = Pipeline(self._args(), self.player, log=self._log)
        except RuntimeError as e:
            self._show_status(str(e))
            self.open_settings()
            return
        self.chat_panel.reset()
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self._show_status("解析直播流并启动中…")
        self.thread = threading.Thread(target=self.pipeline.run, daemon=True)
        self.thread.start()

    def stop(self):
        if self.pipeline and self.thread and self.thread.is_alive():
            self._show_status("正在停止…")
            self.pipeline.request_stop()
        self.stop_btn.setEnabled(False)

    def _sync_height_combo(self, h):
        try:
            h = int(h)
        except (TypeError, ValueError):
            return
        idx = self.height_combo.findData(h)
        self.height_combo.blockSignals(True)
        if idx < 0:
            self.height_combo.addItem(f"{h}p", h)
            idx = self.height_combo.findData(h)
        self.height_combo.setCurrentIndex(idx)
        self.height_combo.blockSignals(False)

    def _on_height_combo_activated(self, index):
        h = self.height_combo.itemData(index)
        if h is not None:
            self._apply_height_change(int(h))

    def _apply_height_change(self, h):
        cfg = config.load()
        cfg["height"] = int(h)
        config.save(cfg)
        p = self.pipeline
        if p is not None and self.thread and self.thread.is_alive() and not p.args.local:
            self.height_combo.setEnabled(False)
            self._show_status(f"正在切换清晰度到 {int(h)}p…")

            def run():
                ok = p.switch_resolution(int(h))
                self.heightSwitchDone.emit(bool(ok), int(h))

            threading.Thread(target=run, daemon=True).start()
        else:
            self._show_status(f"清晰度已设为 {int(h)}p，下次开播生效")

    def _on_height_switch_done(self, ok, h):
        self.height_combo.setEnabled(True)
        if not ok and self.pipeline is not None:
            self._sync_height_combo(self.pipeline.args.height)

    def open_settings(self):
        before_h = config.load().get("height")
        SettingsDialog(self).exec()
        after_h = config.load().get("height")
        self._sync_height_combo(after_h)
        if after_h != before_h:
            p = self.pipeline
            if p is not None and self.thread and self.thread.is_alive() and not p.args.local:
                self._apply_height_change(int(after_h))

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self._exit_fullscreen()
        else:
            self._enter_fullscreen()

    def _enter_fullscreen(self):
        self.top_bar.hide()
        self.statusBar().hide()
        self.log_panel.hide()
        self.chat_panel.hide()
        self.central_lay.setContentsMargins(0, 0, 0, 0)
        self.showFullScreen()

    def _exit_fullscreen(self):
        if not self.isFullScreen():
            return
        self.showNormal()
        self.top_bar.show()
        self.statusBar().show()
        self.central_lay.setContentsMargins(6, 6, 6, 6)
        self.log_panel.setVisible(self.log_btn.isChecked())
        self.chat_panel.setVisible(self.chat_btn.isChecked())

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_F:
            self.toggle_fullscreen()
        elif e.key() == Qt.Key_Escape and self.isFullScreen():
            self._exit_fullscreen()
        else:
            super().keyPressEvent(e)

    def closeEvent(self, e):
        self.stop()
        if self.thread:
            self.thread.join(timeout=10)
        self.video.makeCurrent()
        self.mpv.destroy_render()
        self.video.doneCurrent()
        self.mpv.destroy()
        super().closeEvent(e)