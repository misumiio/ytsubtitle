"""仿 YouTube 网页深色风格的 Live Chat 侧栏：只显示、不翻译，随视频延迟同步释放。"""

import hashlib
import html
import queue
import re
import threading

import httpx

from core import config

from PySide6.QtCore import Qt, Signal, QTimer, QSize, QObject, QUrl, QRectF
from PySide6.QtGui import (
    QPixmap, QImage, QPainter, QPainterPath, QColor, QTextDocument, QFont,
)
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton,
    QVBoxLayout, QWidget, QAbstractItemView, QStyledItemDelegate,
)


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_URL_RE = re.compile(r"https?://[^\s<>]+")
_MAX_ROWS = 320


def _circle(pm, size):
    if pm is None or pm.isNull():
        return None
    scaled = pm.scaled(size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    out = QPixmap(size, size)
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing, True)
    path = QPainterPath()
    path.addEllipse(0, 0, size, size)
    p.setClipPath(path)
    x = (scaled.width() - size) // 2
    y = (scaled.height() - size) // 2
    p.drawPixmap(-x, -y, scaled)
    p.end()
    return out


def _placeholder(size):
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setBrush(QColor("#3a3d44"))
    p.setPen(Qt.NoPen)
    p.drawEllipse(0, 0, size, size)
    p.end()
    return pm


class ImageCache(QObject):
    loaded = Signal(str, bytes)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pixmaps = {}
        self._images = {}
        self._key_urls = {}
        self._queued = set()
        self._lock = threading.Lock()
        self._q = queue.Queue()
        self._client = httpx.Client(
            headers={"User-Agent": UA},
            timeout=httpx.Timeout(6.0, connect=4.0),
            follow_redirects=True,
            proxy=config.get_proxy(),
            trust_env=False,
            limits=httpx.Limits(max_connections=12, max_keepalive_connections=12),
        )
        self.loaded.connect(self._on_loaded, Qt.QueuedConnection)
        for i in range(6):
            threading.Thread(target=self._worker, name=f"ChatImg-{i}", daemon=True).start()

    def _worker(self):
        while True:
            url = self._q.get()
            data = None
            try:
                r = self._client.get(url)
                if r.status_code == 200 and 0 < len(r.content) < 1024 * 1024:
                    data = r.content
            except Exception:
                data = None
            if data:
                self.loaded.emit(url, data)

    def _enqueue(self, url):
        if not url or self._q.qsize() > 180:
            return
        with self._lock:
            if url in self._queued:
                return
            self._queued.add(url)
        self._q.put(url)

    def pixmap(self, url, circle_size=None):
        if not url:
            return None
        pm = self._pixmaps.get(url)
        if pm is None:
            self._enqueue(url)
            return None
        return _circle(pm, circle_size) if circle_size else pm

    def image(self, url):
        im = self._images.get(url)
        if im is None:
            self._enqueue(url)
        return im

    def key_for(self, url):
        k = hashlib.sha1(url.encode()).hexdigest()[:24]
        self._key_urls[k] = url
        return k

    def image_by_key(self, k):
        return self.image(self._key_urls.get(k, ""))

    def _on_loaded(self, url, data):
        im = QImage.fromData(data)
        if not im.isNull():
            self._images[url] = im
            self._pixmaps[url] = QPixmap.fromImage(im)


class _ChatDoc(QTextDocument):
    def __init__(self, images):
        super().__init__()
        self.images = images
        self.setDocumentMargin(0)
        f = QFont("Noto Sans CJK SC", 10)
        self.setDefaultFont(f)

    def loadResource(self, rtype, name):
        url = name.toString() if isinstance(name, QUrl) else str(name)
        if url.startswith("chatimg://"):
            key = url.split("chatimg://", 1)[1].rstrip("/")
            im = self.images.image_by_key(key)
            if im is not None and not im.isNull():
                return im
            return QImage()
        return super().loadResource(rtype, name)


def _esc(s):
    return html.escape(s or "")


def _text_html(t, color):
    out = []
    last = 0
    for m in _URL_RE.finditer(t or ""):
        if m.start() > last:
            out.append(f'<span style="color:{color};">{_esc(t[last:m.start()])}</span>')
        out.append(f'<span style="color:#3ea6ff;">{_esc(m.group(0))}</span>')
        last = m.end()
    if last < len(t):
        out.append(f'<span style="color:{color};">{_esc(t[last:])}</span>')
    return "".join(out)


class _RowVisual:
    """每条消息的绘制文档与布局参数（sizeHint 与 paint 共用同一套度量，保证零偏差）。"""

    def __init__(self, msg, images):
        self.msg = msg
        self.images = images
        self.doc = _ChatDoc(images)
        self.doc2 = None  # superchat 用 doc 画头、doc2 画正文

    def build_html(self):
        m = self.msg

        def runs_html(color):
            out = []
            for text, img_url in m.runs:
                if img_url and self.images.image(img_url) is not None:
                    k = self.images.key_for(img_url)
                    out.append(f'<img src="chatimg://{k}" width="20" height="20"/>')
                    continue
                out.append(_text_html(text, color))
            return "".join(out)

        def badge_html():
            out = []
            for b_url, _ in m.badges[:3]:
                if self.images.image(b_url) is not None:
                    k = self.images.key_for(b_url)
                    out.append(f'<img src="chatimg://{k}" width="14" height="14"/> ')
            return "".join(out)

        if m.kind == "superchat":
            author = f'<span style="color:{m.header_fg}; font-size:12px; font-weight:600;">{badge_html()}{_esc(m.author)}</span>'
            amount = f'<span style="color:{m.header_fg}; font-size:14px; font-weight:700;">{_esc(m.amount)}</span>'
            self.doc.setHtml(f"{author}<br>{amount}")
            self.doc2 = _ChatDoc(self.images)
            self.doc2.setHtml(f'<span style="color:{m.body_fg}; font-size:13px;">{runs_html(m.body_fg)}</span>')
        elif m.kind == "member":
            head = f'<span style="color:#4ade80; font-size:12px; font-weight:600;">{badge_html()}{_esc(m.author)}</span>'
            body = ""
            if m.header_text:
                body += f'<div style="color:#7ee787; font-size:12px; font-weight:600; margin-top:2px;">{_text_html(m.header_text, "#7ee787")}</div>'
            if m.runs:
                body += f'<div style="color:#e8f5e9; font-size:13px; margin-top:2px;">{runs_html("#e8f5e9")}</div>'
            self.doc.setHtml(f"{head}{body}")
        else:
            name_color = "#2ba640" if m.is_member else ("#5d78ff" if m.is_mod else "#b4b4be")
            head = f'<span style="color:{name_color}; font-size:12px; font-weight:600;">{badge_html()}{_esc(m.author)}</span>'
            body = f'<span style="color:#f1f1f1; font-size:13px;">{runs_html("#f1f1f1")}</span>'
            self.doc.setHtml(f"{head}<br>{body}")


class _Delegate(QStyledItemDelegate):
    def __init__(self, list_widget, images):
        super().__init__(list_widget)
        self.lw = list_widget
        self.images = images
        self._visuals = {}

    def _visual(self, index):
        msg = index.data(Qt.UserRole)
        vis = self._visuals.get(msg.id)
        if vis is None:
            vis = _RowVisual(msg, self.images)
            vis.build_html()
            self._visuals[msg.id] = vis
        return vis

    def remove_old(self, keep_msgs):
        keep = {m.id for m in keep_msgs}
        for k in list(self._visuals.keys()):
            if k not in keep:
                self._visuals.pop(k, None)

    def refresh_all_html(self):
        for v in self._visuals.values():
            v.build_html()

    def _metrics(self, vis, w):
        rw = max(100, int(w))
        if vis.msg.kind == "superchat":
            # item 内边距: 外 (8,5,8,5), 卡片内 hdr (8,5,8,5) + avatar 28 + gap 8
            card_w = rw - 16
            hdr_w = card_w - 16 - 28 - 8
            vis.doc.setTextWidth(max(40, hdr_w))
            hdr_h = max(34.0, vis.doc.size().height()) + 10.0
            vis.doc2.setTextWidth(max(40, card_w - 20))
            body_h = max(20.0, vis.doc2.size().height()) + 14.0
            total = hdr_h + body_h + 10.0
            return (hdr_h, body_h, total)
        # normal / member: 外 margins (10,5,10,5)，文字 x=40 (avatar 22 + margins)
        tw = max(40, rw - 42 - 10)
        vis.doc.setTextWidth(tw)
        th = max(20.0, vis.doc.size().height())
        total = th + (18.0 if vis.msg.kind == "member" else 11.0)
        return (None, None, total)

    def sizeHint(self, option, index):
        w = self.lw.viewport().width() or self.lw.width() or 320
        vis = self._visual(index)
        _, _, total = self._metrics(vis, w)
        return QSize(int(w), int(total + 0.5))

    def paint(self, painter, option, index):
        vis = self._visual(index)
        r = option.rect
        painter.save()
        painter.fillRect(r, QColor("#1b1e23"))
        m = vis.msg

        if m.kind == "superchat":
            hdr_h, body_h, _ = self._metrics(vis, r.width())
            card_x = r.left() + 8.0
            card_y = r.top() + 5.0
            card_w = r.width() - 16.0
            card_h = hdr_h + body_h
            path = QPainterPath()
            path.addRoundedRect(QRectF(card_x, card_y, card_w, card_h), 6.0, 6.0)
            painter.save()
            painter.setClipPath(path)
            painter.fillRect(QRectF(card_x, card_y, card_w, hdr_h), QColor(m.header_bg))
            painter.fillRect(QRectF(card_x, card_y + hdr_h, card_w, body_h), QColor(m.body_bg))
            painter.restore()

            av = self.images.pixmap(m.author_photo, 28) or _placeholder(28)
            painter.drawPixmap(int(card_x + 8), int(card_y + (hdr_h - 28) / 2), av)
            painter.save()
            painter.translate(card_x + 8 + 28 + 8, card_y + 5)
            vis.doc.drawContents(painter)
            painter.restore()

            painter.save()
            painter.translate(card_x + 10, card_y + hdr_h + 7)
            vis.doc2.drawContents(painter)
            painter.restore()
        else:
            av = self.images.pixmap(m.author_photo, 22) or _placeholder(22)
            if m.kind == "member":
                # 会员高亮卡底色（头像放在卡片内左侧）
                box_x = r.left() + 8.0
                box_y = r.top() + 5.0
                box_w = r.width() - 16.0
                box_h = r.height() - 10.0
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor("#1d3524"))
                painter.drawRoundedRect(QRectF(box_x, box_y, box_w, box_h), 4.0, 4.0)
                painter.fillRect(QRectF(box_x, box_y + 3, 3, box_h - 6), QColor("#2ba640"))
                tx = box_x + 36.0
                ty = box_y + 5.5
            else:
                painter.drawPixmap(int(r.left() + 10), int(r.top() + 6), av)
                tx = r.left() + 40.0
                ty = r.top() + 5.5
            if m.kind == "member":
                painter.drawPixmap(int(box_x + 8), int(box_y + 6), av)
            painter.save()
            painter.translate(tx, ty)
            vis.doc.drawContents(painter)
            painter.restore()
        painter.restore()


class ChatWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.images = ImageCache(self)
        self.images.loaded.connect(self._on_image_loaded)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        hdr = QFrame()
        hdr.setObjectName("chatHdr")
        hdr.setStyleSheet("QFrame#chatHdr { background-color:#23262c; border-bottom:1px solid #2f343d; }")
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(12, 9, 12, 9)
        title = QLabel("实时聊天")
        title.setObjectName("chatTitle")
        title.setStyleSheet("QLabel#chatTitle { color:#f1f3f5; font-weight:600; font-size:13px; border:none; background:transparent; }")
        sub = QLabel("Live Chat")
        sub.setStyleSheet("color:#8b95a1; font-size:11px; border:none; background:transparent;")
        hl.addWidget(title)
        hl.addSpacing(6)
        hl.addWidget(sub)
        hl.addStretch(1)
        self.badge_label = QLabel("同步")
        self.badge_label.setStyleSheet("color:#9fb0c0; font-size:11px; background:#2a313b; border:none; border-radius:4px; padding:1px 6px;")
        hl.addWidget(self.badge_label)
        lay.addWidget(hdr)

        self.status_lbl = QLabel("等待开播…")
        self.status_lbl.setStyleSheet("color:#8b95a1; font-size:11px; padding:4px 12px 2px 12px; background:#1b1e23; border:none;")
        lay.addWidget(self.status_lbl)

        self.list = QListWidget()
        self.list.setFrameShape(QFrame.NoFrame)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.list.setSelectionMode(QAbstractItemView.NoSelection)
        self.list.setUniformItemSizes(False)
        self.list.setSpacing(1)
        self.delegate = _Delegate(self.list, self.images)
        self.list.setItemDelegate(self.delegate)
        self.list.setStyleSheet(
            "QListWidget { background-color:#1b1e23; border:none; outline:none; }"
            "QListWidget::item { background:transparent; border:none; padding:0; margin:0; }"
            "QScrollBar:vertical { background:#1b1e23; width:7px; margin:0; }"
            "QScrollBar::handle:vertical { background:#454b54; border-radius:3px; min-height:28px; }"
            "QScrollBar::handle:vertical:hover { background:#5a626e; }"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }"
        )
        self.list.verticalScrollBar().valueChanged.connect(self._on_scroll)
        lay.addWidget(self.list, 1)

        self.jump_btn = QPushButton("↓ 新消息")
        self.jump_btn.setCursor(Qt.PointingHandCursor)
        self.jump_btn.setStyleSheet(
            "QPushButton { background:#3ea6ff; color:#0f1115; border:none; border-radius:10px; "
            "padding:4px 10px; font-size:11px; font-weight:600; }"
        )
        self.jump_btn.setVisible(False)
        self.jump_btn.clicked.connect(self._jump_bottom)
        jlay = QHBoxLayout()
        jlay.setContentsMargins(10, 0, 10, 2)
        jlay.addStretch(1)
        jlay.addWidget(self.jump_btn)
        lay.addLayout(jlay)

        bottom = QFrame()
        bottom.setObjectName("chatBottom")
        bottom.setStyleSheet("QFrame#chatBottom { background-color:#23262c; border-top:1px solid #2f343d; }")
        bl = QHBoxLayout(bottom)
        bl.setContentsMargins(10, 8, 10, 8)
        box = QLabel("ライブチャット（同步只读 · 不翻译）")
        box.setObjectName("chatBox")
        box.setStyleSheet("QLabel#chatBox { color:#7d8590; background:#191b20; border:1px solid #363c46; border-radius:13px; padding:4px 10px; font-size:11px; }")
        bl.addWidget(box, 1)
        lay.addWidget(bottom)

        self.setStyleSheet("ChatWidget { background-color:#1b1e23; border:1px solid #2c333d; border-radius:6px; }")
        self._stick = True
        self._updating_scroll = False

    def _on_image_loaded(self, _url, _data):
        # 新头像/徽章/emoji 到达后重算高度并刷新可见行
        self.delegate.refresh_all_html()
        self.list.doItemsLayout()
        self.list.viewport().update()

    def _on_scroll(self, val):
        if self._updating_scroll:
            return
        sb = self.list.verticalScrollBar()
        at_bottom = val >= sb.maximum() - 18
        self._stick = at_bottom
        if at_bottom:
            self.jump_btn.setVisible(False)

    def _jump_bottom(self):
        self._stick = True
        self.jump_btn.setVisible(False)
        self._do_scroll_bottom()

    def append_messages(self, msgs):
        if not msgs:
            return
        for m in msgs:
            it = QListWidgetItem()
            it.setFlags(Qt.NoItemFlags)
            it.setData(Qt.UserRole, m)
            self.list.addItem(it)

        while self.list.count() > _MAX_ROWS:
            old = self.list.takeItem(0)
            # 对应 visual 稍后由 remove_old 清理
        msgs_now = [self.list.item(i).data(Qt.UserRole) for i in range(self.list.count())]
        self.delegate.remove_old(msgs_now)
        self.list.doItemsLayout()

        if self._stick:
            self._do_scroll_bottom()
        else:
            self.jump_btn.setVisible(True)

    def _do_scroll_bottom(self):
        if self._stick:
            self._updating_scroll = True
            sb = self.list.verticalScrollBar()
            sb.setValue(sb.maximum())
            self._updating_scroll = False

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.list.doItemsLayout()

    def reset(self):
        self.list.clear()
        self.delegate.remove_old([])
        self._stick = True
        self.jump_btn.setVisible(False)
        self.status_lbl.setText("等待开播…")

    def update_status(self, pipeline):
        c = getattr(pipeline, "chat_client", None) if pipeline is not None else None
        if pipeline is None:
            self.status_lbl.setText("就绪 · 粘贴 YouTube 直播 URL 开始")
            return
        if pipeline.args.local:
            self.status_lbl.setText("本地文件无实时聊天")
            return
        if c is None:
            self.status_lbl.setText("未连接聊天室（非 YouTube 源或尚未启动）")
            return
        if c.error:
            self.status_lbl.setText(c.error[:48])
            return
        if not c.ready:
            self.status_lbl.setText("正在连接 YouTube 聊天室…")
            return
        if not pipeline.unpaused:
            self.status_lbl.setText("缓冲中 · 弹幕将随画面同步出现")
        else:
            lag = pipeline.chat_delay_estimate()
            if lag is not None:
                self.status_lbl.setText(f"弹幕随视频同步延迟 ≈ {lag:.0f}s · 仅原文不翻译")
            else:
                self.status_lbl.setText("弹幕随视频同步显示 · 仅原文不翻译")
