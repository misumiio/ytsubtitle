"""设置对话框：编辑与 CLI 共用的同一份配置文件。"""

from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QHBoxLayout, QLineEdit, QPushButton, QSpinBox,
)

from core import config


class SettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("设置")
        self.resize(520, 320)
        cfg = config.load()
        form = QFormLayout(self)

        self.api_url = QLineEdit(cfg.get("api_base_url", ""))
        self.api_url.setPlaceholderText("https://your-api.example.com/v1")
        form.addRow("API 地址", self.api_url)

        self.api_key = QLineEdit(cfg.get("api_key", ""))
        self.api_key.setEchoMode(QLineEdit.Password)
        form.addRow("API Token", self.api_key)

        self.model = QLineEdit(cfg.get("model", ""))
        form.addRow("翻译模型", self.model)

        asr_row = QHBoxLayout()
        self.asr_dir = QLineEdit(cfg.get("asr_model_dir", ""))
        self.asr_dir.setPlaceholderText("留空=自动探测 vinput 默认模型")
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse)
        asr_row.addWidget(self.asr_dir)
        asr_row.addWidget(browse)
        form.addRow("ASR 模型目录", asr_row)

        self.delay = QDoubleSpinBox()
        self.delay.setRange(3.0, 60.0)
        self.delay.setSingleStep(0.5)
        self.delay.setValue(cfg.get("delay", 8.0))
        form.addRow("延迟缓冲(秒)", self.delay)

        self.sub_mode = QComboBox()
        self.sub_mode.addItem("双语（中文+原文）", "bilingual")
        self.sub_mode.addItem("仅原文", "original")
        self.sub_mode.addItem("仅翻译", "translation")
        idx = self.sub_mode.findData(cfg.get("sub_mode", "bilingual"))
        self.sub_mode.setCurrentIndex(max(0, idx))
        form.addRow("字幕模式", self.sub_mode)

        self.height = QSpinBox()
        self.height.setRange(144, 2160)
        self.height.setSingleStep(120)
        self.height.setValue(cfg.get("height", 720))
        form.addRow("清晰度上限", self.height)

        self.max_speech = QDoubleSpinBox()
        self.max_speech.setRange(2.0, 20.0)
        self.max_speech.setValue(cfg.get("max_speech", 6.0))
        self.cookies_browser = QLineEdit(cfg.get("cookies_from_browser", ""))
        self.cookies_browser.setPlaceholderText("默认 firefox；可填 firefox / chrome / chromium")
        form.addRow("Cookies 浏览器", self.cookies_browser)

        self.proxy = QLineEdit(cfg.get("proxy", ""))
        self.proxy.setPlaceholderText("留空直连；例如 http://127.0.0.1:10808（YouTube 流量使用，翻译 API 保持直连）")
        form.addRow("网络代理", self.proxy)

        form.addRow("分段上限(秒)", self.max_speech)

        self.batch_wait = QDoubleSpinBox()
        self.batch_wait.setRange(0.0, 10.0)
        self.batch_wait.setSingleStep(0.1)
        self.batch_wait.setValue(cfg.get("batch_wait", 0.8))
        form.addRow("攒批等待(秒)", self.batch_wait)

        self.batch_size = QSpinBox()
        self.batch_size.setRange(1, 10)
        self.batch_size.setValue(cfg.get("batch_size", 3))
        form.addRow("攒批句数", self.batch_size)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "选择 sherpa-onnx ASR 模型目录")
        if d:
            self.asr_dir.setText(d)

    def _save(self):
        cfg = config.load()
        cfg.update({
            "api_base_url": self.api_url.text().strip(),
            "api_key": self.api_key.text().strip(),
            "model": self.model.text().strip(),
            "asr_model_dir": self.asr_dir.text().strip(),
            "delay": self.delay.value(),
            "sub_mode": self.sub_mode.currentData(),
            "height": self.height.value(),
            "max_speech": self.max_speech.value(),
            "cookies_from_browser": self.cookies_browser.text().strip(),
            "proxy": self.proxy.text().strip(),
            "batch_wait": self.batch_wait.value(),
            "batch_size": self.batch_size.value(),
        })
        config.save(cfg)
        self.accept()