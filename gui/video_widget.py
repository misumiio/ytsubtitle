"""libmpv 嵌入渲染控件：QOpenGLWidget + mpv render API。"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QOpenGLContext
from PySide6.QtOpenGLWidgets import QOpenGLWidget

from core.libmpv import MpvCore


class VideoWidget(QOpenGLWidget):
    frameReady = Signal()
    doubleClicked = Signal()

    def __init__(self, mpv: MpvCore, parent=None):
        super().__init__(parent)
        self.mpv = mpv
        self._need_render = False
        self.setMinimumSize(320, 180)
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.frameReady.connect(self._on_frame_ready, Qt.QueuedConnection)

    def _on_frame_ready(self):
        self._need_render = True
        self.update()

    def initializeGL(self):
        if self.mpv._render_ctx:
            return
        ctx = QOpenGLContext.currentContext()

        def get_proc(_ctx, name):
            p = ctx.getProcAddress(name)
            return int(p) if p is not None else 0

        self.mpv.create_render_context(get_proc)
        self.mpv.set_update_callback(lambda _ctx: self.frameReady.emit())

    def paintGL(self):
        # 只在 mpv 通知有更新时调用 mpv.render：Qt 因侧栏/状态栏/鼠标等普通重绘触发的 paintGL
        # 直接复用 FBO 里已有帧，避免提前抽走队列中的下一帧造成 20ms/47ms 交替节奏抖动
        if not self._need_render:
            return
        self._need_render = False
        ctx = QOpenGLContext.currentContext()
        f = ctx.functions()
        f.glClearColor(0.0, 0.0, 0.0, 1.0)
        f.glClear(0x4000)  # GL_COLOR_BUFFER_BIT
        dpr = self.devicePixelRatioF()
        self.mpv.render(
            self.defaultFramebufferObject(),
            int(self.width() * dpr),
            int(self.height() * dpr),
        )

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._need_render = True
        self.update()

    def moveEvent(self, e):
        super().moveEvent(e)
        self.update()

    def mouseDoubleClickEvent(self, e):
        self.doubleClicked.emit()
        super().mouseDoubleClickEvent(e)
