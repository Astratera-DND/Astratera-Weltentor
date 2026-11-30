"""
🎞 Sequencer panel: a library of light scripts on top, a timeline with several lanes in the middle, the settings of the
selected block on the right and play controls below. The engine (what is sent and when) is in sequencer_core.py;
a sequence is saved as an ordinary script and runs without this window.
"""
import json
import logging
import os

from PyQt6.QtCore import QEvent, Qt, QMimeData, QPointF, QRectF, QSize, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QDrag, QFont, QIcon, QPainter, QPen, QPixmap, QPolygonF
from PyQt6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFrame,
                             QGraphicsItem, QGraphicsScene, QGraphicsView, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                             QListView, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QVBoxLayout, QWidget)

import lights as L
import sequencer_core as S

MIME_SCRIPT = "application/x-astratera-script"
MIME_UTIL = "application/x-astratera-util"
RULER = 24
LANE_H = 60
SNAP = 0.5                                     # seconds; hold Alt for 0.1
BAD_NAME_CHARS = '\\/:*?"<>|'
COLORS = {"scene": "#5e35b1", "pause": "#546e7a", "blackout": "#37474f"}


def clean_name(name):
    name = str(name or "").strip()
    if name.lower().endswith(".json"):
        name = name[:-5].strip()
    if not name or any(c in name for c in BAD_NAME_CHARS):
        return ""
    return name + ".json"


def fmt_time(t):
    t = max(0.0, float(t))
    m, s = divmod(t, 60)
    return f"{int(m)}:{s:04.1f}"


def swatch_icon(colors):
    """A small icon that shows the colours of a script."""
    pm = QPixmap(46, 26)
    pm.fill(QColor("#1a1a1a"))
    p = QPainter(pm)
    cols = colors or [(90, 90, 90)]
    w = 46 / len(cols)
    for i, c in enumerate(cols):
        p.fillRect(int(i * w), 0, int(w) + 1, 26, QColor(*c))
    p.setPen(QPen(QColor("#555"), 1))
    p.drawRect(0, 0, 45, 25)
    p.end()
    return QIcon(pm)


# =====================================================================================================
#  Library list (drag a script onto the timeline, or double-click it)
# =====================================================================================================
class LibraryList(QListWidget):
    def __init__(self):
        super().__init__()
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(False)
        self.setMovement(QListView.Movement.Static)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setIconSize(QSize(46, 26))
        self.setGridSize(QSize(120, 52))
        self.setWordWrap(True)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setDragEnabled(True)
        self.setFixedHeight(76)

    def startDrag(self, actions):
        it = self.currentItem()
        if it is None:
            return
        md = QMimeData()
        md.setData(MIME_SCRIPT, json.dumps(it.data(Qt.ItemDataRole.UserRole)).encode("utf-8"))
        d = QDrag(self)
        d.setMimeData(md)
        d.setPixmap(it.icon().pixmap(46, 26))
        d.exec(Qt.DropAction.CopyAction)

    def wheelEvent(self, e):                   # the wheel scrolls the row sideways
        bar = self.horizontalScrollBar()
        bar.setValue(bar.value() - e.angleDelta().y())
        e.accept()


class UtilButton(QPushButton):
    """A utility block: click = add at the playhead, drag = drop it where you want it."""

    def __init__(self, text, kind, tip):
        super().__init__(text)
        self.kind = kind
        self.setToolTip(tip)
        self._press = None

    def mousePressEvent(self, e):
        self._press = e.position().toPoint()
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._press is not None and (e.position().toPoint() - self._press).manhattanLength() > 12:
            self._press = None
            self.setDown(False)
            md = QMimeData()
            md.setData(MIME_UTIL, self.kind.encode())
            d = QDrag(self)
            d.setMimeData(md)
            d.exec(Qt.DropAction.CopyAction)
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._press = None
        super().mouseReleaseEvent(e)


# =====================================================================================================
#  Timeline
# =====================================================================================================
class BlockItem(QGraphicsItem):
    def __init__(self, view, block, lane):
        super().__init__()
        self.view, self.block, self.lane = view, block, lane
        self._mode = None
        self.setAcceptHoverEvents(True)
        self.colors = []
        if block["type"] == "scene":
            try:
                self.colors = S.summarize(block.get("steps") or [])["colors"]
            except Exception:
                self.colors = []
        self.place()

    @property
    def w(self):
        return max(S.occupied(self.block), S.MIN_SHOWN) * self.view.pps

    def place(self):
        self.prepareGeometryChange()
        self.setPos(self.block["start"] * self.view.pps, RULER + self.lane * LANE_H + 4)

    def boundingRect(self):
        return QRectF(0, 0, self.w, LANE_H - 8)

    def paint(self, p, option, widget=None):
        b, w, h = self.block, self.w, LANE_H - 8
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        base = QColor(COLORS.get(b["type"], "#555"))
        r = QRectF(0.5, 0.5, w - 1, h - 1)
        p.setBrush(QBrush(base))
        selected = self.view.panel.selected == b["id"]
        playing = self.view.panel.is_active(b)
        p.setPen(QPen(QColor("#ffd54f") if playing else QColor("#ffffff") if selected else base.lighter(150), 2 if (selected or playing) else 1))
        p.drawRoundedRect(r, 5, 5)
        fade_w = min(w, float(b.get("fade", 0) or 0) * self.view.pps) if b["type"] != "pause" else 0
        if fade_w > 2:                          # the fade-in as a ramp: dark (before) -> the block's colour
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(QColor(255, 255, 255, 45)))
            p.drawPolygon(QPolygonF([QPointF(1, h - 1), QPointF(fade_w, 1), QPointF(fade_w, h - 1)]))
        p.setPen(QColor("#ffffff"))
        f = QFont(p.font())
        f.setPointSize(8)
        f.setBold(True)
        p.setFont(f)
        icon = {"scene": "", "pause": "⏸ ", "blackout": "🌑 "}[b["type"]]
        p.drawText(QRectF(6, 3, w - 10, 16), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   p.fontMetrics().elidedText(icon + (b.get("name") or ""), Qt.TextElideMode.ElideRight, int(w - 10)))
        f.setBold(False)
        p.setFont(f)
        p.setPen(QColor("#d1c4e9"))
        sub = (f"fade {b.get('fade', 0):g}s · " if b["type"] != "pause" else "") + f"hold {b.get('hold', 0):g}s"
        p.drawText(QRectF(6, 19, w - 10, 14), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   p.fontMetrics().elidedText(sub, Qt.TextElideMode.ElideRight, int(w - 10)))
        for i, c in enumerate(self.colors[:6]):  # the colours of the scene
            x = 6 + i * 13
            if x + 11 < w - 6:
                p.setPen(QPen(QColor("#000"), 1))
                p.setBrush(QBrush(QColor(*c)))
                p.drawRect(QRectF(x, h - 15, 11, 9))
        p.setPen(QPen(QColor(255, 255, 255, 120), 2))     # the grip to change the length
        p.drawLine(QPointF(w - 4, 10), QPointF(w - 4, h - 10))

    def hoverMoveEvent(self, e):
        self.setCursor(Qt.CursorShape.SizeHorCursor if e.pos().x() > self.w - 8 else Qt.CursorShape.OpenHandCursor)

    def mousePressEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            e.ignore()
            return
        self.view.panel.select_block(self.block["id"])
        self._mode = "resize" if e.pos().x() > self.w - 8 else "move"
        self._press = e.scenePos()
        self._orig = (self.block["start"], self.lane, S.block_duration(self.block))
        self._to = (self.block["start"], self.lane, None)
        self.setZValue(10)
        e.accept()

    def _snap(self, t, e):
        step = 0.1 if e.modifiers() & Qt.KeyboardModifier.AltModifier else SNAP
        return round(t / step) * step

    def mouseMoveEvent(self, e):
        if self._mode is None:
            return
        pps = self.view.pps
        d = e.scenePos() - self._press
        if self._mode == "move":
            t = max(0.0, self._snap(self._orig[0] + d.x() / pps, e))
            lane = int(max(0, min(len(self.view.panel.seq["lanes"]) - 1, (e.scenePos().y() - RULER) // LANE_H)))
            self._to = (t, lane, None)
            self.setPos(t * pps, RULER + lane * LANE_H + 4)
        else:
            dur = max(S.MIN_SHOWN, self._snap(self._orig[2] + d.x() / pps, e))
            self._to = (self._orig[0], self.lane, dur)
            keep = float(self.block.get("fade", 0) or 0) if self.block["type"] != "pause" else 0.0
            self.prepareGeometryChange()
            self.block["hold"] = max(0.0, round(dur - keep, 3))
            self.update()

    def mouseReleaseEvent(self, e):
        mode, self._mode = self._mode, None
        self.setZValue(0)
        if mode == "move":
            self.view.panel.commit_move(self.block["id"], self._to[0], self._to[1])
        elif mode == "resize":
            self.view.panel.commit_resize(self.block["id"], self._to[2], self._orig)
        e.accept()

    def mouseDoubleClickEvent(self, e):
        self.view.panel.focus_settings()
        e.accept()


class TimelineView(QGraphicsView):
    playheadMoved = pyqtSignal(float)

    def __init__(self, panel):
        super().__init__()
        self.panel = panel
        self.pps = 30.0                         # pixels per second
        self.scn = QGraphicsScene(self)
        self.setScene(self.scn)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAcceptDrops(True)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setBackgroundBrush(QBrush(QColor("#151515")))
        self._ph_drag = False
        self.setMinimumHeight(RULER + LANE_H + 16)

    # ---- layout
    def rebuild(self):
        self.scn.clear()
        seq = self.panel.seq
        n = len(seq["lanes"])
        width = max((S.sequence_length(seq) + 40) * self.pps, self.viewport().width(), 600)
        self.scn.setSceneRect(0, 0, width, RULER + n * LANE_H)
        self.setFixedHeight(RULER + n * LANE_H + self.horizontalScrollBar().sizeHint().height() + 2)
        for li, lane in enumerate(seq["lanes"]):
            for b in lane["blocks"]:
                self.scn.addItem(BlockItem(self, b, li))
        self.viewport().update()

    def t_at(self, x):
        return max(0.0, x / self.pps)

    def lane_at(self, y):
        return int(max(0, min(len(self.panel.seq["lanes"]) - 1, (y - RULER) // LANE_H)))

    # ---- painting
    def drawBackground(self, p, rect):
        super().drawBackground(p, rect)
        n = len(self.panel.seq["lanes"])
        for i in range(n):
            y = RULER + i * LANE_H
            p.fillRect(QRectF(rect.left(), y, rect.width(), LANE_H), QColor("#1d1d1d" if i % 2 == 0 else "#222222"))
            if i == self.panel.cur_lane:
                p.fillRect(QRectF(rect.left(), y, rect.width(), LANE_H), QColor(255, 255, 255, 10))
        p.fillRect(QRectF(rect.left(), 0, rect.width(), RULER), QColor("#2a2a2a"))
        step = next((s for s in (0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 1800) if s * self.pps >= 60), 3600)
        minor = step / 5 if step * self.pps >= 100 else step
        t = int(max(0, rect.left()) / self.pps / minor) * minor
        f = p.font()
        f.setPointSize(8)
        p.setFont(f)
        while t * self.pps <= rect.right() + 60:
            x = t * self.pps
            major = abs(t / step - round(t / step)) < 1e-6
            p.setPen(QPen(QColor("#555" if major else "#333"), 1))
            p.drawLine(QPointF(x, RULER - (10 if major else 5)), QPointF(x, RULER + n * LANE_H))
            if major:
                p.setPen(QColor("#bbbbbb"))
                p.drawText(QPointF(x + 3, 12), fmt_time(t) if step >= 1 else f"{t:g}s")
            t += minor

    def drawForeground(self, p, rect):
        x = self.panel.playhead * self.pps
        h = RULER + len(self.panel.seq["lanes"]) * LANE_H
        p.setPen(QPen(QColor("#ff5252"), 2))
        p.drawLine(QPointF(x, 0), QPointF(x, h))
        p.setBrush(QBrush(QColor("#ff5252")))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawPolygon(QPolygonF([QPointF(x - 6, 0), QPointF(x + 6, 0), QPointF(x, 11)]))

    # ---- mouse
    def mousePressEvent(self, e):
        pos = self.mapToScene(e.position().toPoint())
        if e.button() == Qt.MouseButton.LeftButton and pos.y() < RULER:       # the ruler moves the playhead
            self._ph_drag = True
            self.panel.seek(self.t_at(pos.x()))
            e.accept()
            return
        on_block = self.itemAt(e.position().toPoint()) is not None
        super().mousePressEvent(e)
        if e.button() == Qt.MouseButton.LeftButton and not on_block:           # empty space: pick the lane
            self.panel.select_lane(self.lane_at(pos.y()))
            self.panel.select_block(None)

    def mouseMoveEvent(self, e):
        if self._ph_drag:
            self.panel.seek(self.t_at(self.mapToScene(e.position().toPoint()).x()))
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._ph_drag = False
        super().mouseReleaseEvent(e)

    def wheelEvent(self, e):
        if e.modifiers() & Qt.KeyboardModifier.ControlModifier:                # zoom around the mouse
            x = self.mapToScene(e.position().toPoint()).x()
            t = x / self.pps
            self.pps = max(6.0, min(240.0, self.pps * (1.15 if e.angleDelta().y() > 0 else 1 / 1.15)))
            self.rebuild()
            self.horizontalScrollBar().setValue(int(t * self.pps - e.position().x()))
            e.accept()
        else:
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - e.angleDelta().y())
            e.accept()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.panel.delete_selected()
            e.accept()
            return
        super().keyPressEvent(e)

    # ---- drops
    def dragEnterEvent(self, e):
        if e.mimeData().hasFormat(MIME_SCRIPT) or e.mimeData().hasFormat(MIME_UTIL):
            e.acceptProposedAction()

    def dragMoveEvent(self, e):
        if e.mimeData().hasFormat(MIME_SCRIPT) or e.mimeData().hasFormat(MIME_UTIL):
            e.acceptProposedAction()

    def dropEvent(self, e):
        pos = self.mapToScene(e.position().toPoint())
        if self.handle_drop(e.mimeData(), pos.x(), pos.y()):
            e.acceptProposedAction()

    def handle_drop(self, mime, x, y):
        lane, t = self.lane_at(y), round(self.t_at(x) / SNAP) * SNAP
        if mime.hasFormat(MIME_SCRIPT):
            try:
                item = json.loads(bytes(mime.data(MIME_SCRIPT)).decode("utf-8"))
            except Exception:
                return False
            return self.panel.add_script_block(item, lane, t)
        if mime.hasFormat(MIME_UTIL):
            return self.panel.add_util(bytes(mime.data(MIME_UTIL)).decode(), lane, t)
        return False


# =====================================================================================================
#  The panel
# =====================================================================================================
class SequencerPanel(QWidget):
    """get_cfg() -> the lights config (the library folder is cfg['library']); get_scene_dir() -> the scripts folder
    of the open scene (or None); on_saved(name) is called after a sequence was saved into the scene."""

    def __init__(self, get_cfg, get_scene_dir, on_saved=None, parent=None):
        super().__init__(parent)
        self.get_cfg, self.get_scene_dir, self.on_saved = get_cfg, get_scene_dir, on_saved
        self.seq = S.new_sequence()
        self.selected = None
        self.cur_lane = 0
        self.playhead = 0.0
        self.player = S.SequencePlayer(lambda: self.get_cfg() or {})
        self._was_playing = False
        self._loaded_name = None
        self._lib_items = []                    # [{'name','path','info'}]
        self._info_cache = {}                   # path -> (mtime, info)
        self._build()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self.refresh_library()
        self._rebuild_all()

    # ------------------------------------------------------------------ UI
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 4, 6, 4)

        top = QHBoxLayout()
        top.addWidget(QLabel("<b>Library</b>"))
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("Search scripts...")
        self.ed_search.setClearButtonEnabled(True)
        self.ed_search.textChanged.connect(self._fill_library)
        top.addWidget(self.ed_search, 1)
        self.chk_full = QCheckBox("Whole library")
        self.chk_full.setToolTip("Off: only the scripts of this scene. On: every script in your library folder "
                                 "(set it in the Light Designer: Setup).")
        self.chk_full.toggled.connect(lambda _c: self.refresh_library())
        top.addWidget(self.chk_full)
        btn_ref = QPushButton("↻")
        btn_ref.setFixedWidth(30)
        btn_ref.setToolTip("Read the folders again")
        btn_ref.clicked.connect(self.refresh_library)
        top.addWidget(btn_ref)
        root.addLayout(top)
        self.lib = LibraryList()
        self.lib.itemDoubleClicked.connect(self._lib_double)
        root.addWidget(self.lib)
        self.lbl_lib = QLabel("")
        self.lbl_lib.setStyleSheet("color: #9e9e9e;")
        root.addWidget(self.lbl_lib)

        mid = QHBoxLayout()
        tools = QVBoxLayout()
        tools.addWidget(QLabel("<b>Blocks</b>"))
        for text, kind, tip in (("⏸ Pause", "pause", "Empty time: nothing is sent. Click to add at the playhead or drag it onto a lane."),
                                ("🌑 Fade to black", "blackout", "Fades the lights this lane has used so far to off. Click or drag.")):
            b = UtilButton(text, kind, tip)
            b.clicked.connect(lambda _=False, k=kind: self.add_util(k, self.cur_lane, self.playhead))
            tools.addWidget(b)
        tools.addSpacing(8)
        tools.addWidget(QLabel("<b>Lanes</b>"))
        btn_add = QPushButton("＋ Lane")
        btn_add.setToolTip("Another lane: its blocks run at the same time as the other lanes.")
        btn_add.clicked.connect(self.add_lane)
        tools.addWidget(btn_add)
        btn_rm = QPushButton("－ Lane")
        btn_rm.setToolTip("Remove the selected lane (with its blocks).")
        btn_rm.clicked.connect(lambda: self.remove_lane(self.cur_lane))
        tools.addWidget(btn_rm)
        tools.addStretch(1)
        tw = QWidget()
        tw.setLayout(tools)
        tw.setFixedWidth(136)
        mid.addWidget(tw, 0, Qt.AlignmentFlag.AlignTop)

        center = QHBoxLayout()
        center.setSpacing(0)
        self.heads = QVBoxLayout()
        self.heads.setSpacing(0)
        self.heads.setContentsMargins(0, 0, 0, 0)
        hw = QWidget()
        hw.setLayout(self.heads)
        hw.setFixedWidth(84)
        center.addWidget(hw, 0, Qt.AlignmentFlag.AlignTop)
        self.view = TimelineView(self)
        center.addWidget(self.view, 1, Qt.AlignmentFlag.AlignTop)
        mid.addLayout(center, 1)

        self.box = QGroupBox("Block")
        self.box.setFixedWidth(230)
        bl = QVBoxLayout(self.box)
        self.lbl_type = QLabel("")
        self.lbl_type.setStyleSheet("font-weight: bold;")
        bl.addWidget(self.lbl_type)
        self.ed_bname = QLineEdit()
        self.ed_bname.setPlaceholderText("Name")
        self.ed_bname.textEdited.connect(self._settings_changed)
        bl.addWidget(self.ed_bname)
        self.sp = {}
        self.form_w = QWidget()
        form = QGridLayout(self.form_w)
        form.setContentsMargins(0, 0, 0, 0)
        form.setVerticalSpacing(3)
        for row, (key, text, tip) in enumerate((("start", "Start (s)", "When the block starts on the timeline."),
                                                ("fade", "Fade in (s)", "How long the lights take to reach this look. Twinkly lights always switch instantly."),
                                                ("hold", "Hold (s)", "How long it then stays before the next block can start."))):
            lab = QLabel(text)
            form.addWidget(lab, row, 0)
            sp = QDoubleSpinBox()
            sp.setRange(0.0, 86400.0 if key != "fade" else 3600.0)
            sp.setDecimals(1)
            sp.setSingleStep(0.5)
            sp.setToolTip(tip)
            sp.valueChanged.connect(self._settings_changed)
            form.addWidget(sp, row, 1)
            self.sp[key] = (lab, sp)
        bl.addWidget(self.form_w)
        self.lbl_len = QLabel("")
        self.lbl_len.setStyleSheet("color: #9e9e9e;")
        bl.addWidget(self.lbl_len)
        self.lbl_src = QLabel("")
        self.lbl_src.setWordWrap(True)
        self.lbl_src.setStyleSheet("color: #9e9e9e;")
        bl.addWidget(self.lbl_src)
        self.btn_del = QPushButton("🗑 Delete block")
        self.btn_del.clicked.connect(self.delete_selected)
        bl.addWidget(self.btn_del)
        self.lbl_hint = QLabel("Click a block to change its times. Drag a script from the library onto a lane.")
        self.lbl_hint.setWordWrap(True)
        self.lbl_hint.setStyleSheet("color: #9e9e9e;")
        bl.addWidget(self.lbl_hint)
        bl.addStretch(1)
        mid.addWidget(self.box, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(mid, 1)

        tr = QHBoxLayout()
        self.btn_start = QPushButton("⏮")
        self.btn_start.setToolTip("Stop and go back to the start")
        self.btn_start.clicked.connect(self.rewind)
        tr.addWidget(self.btn_start)
        self.btn_play = QPushButton("▶ Play")
        self.btn_play.setToolTip("Play from the red playhead. Click the ruler or drag the playhead to jump.")
        self.btn_play.setStyleSheet("font-weight: bold;")
        self.btn_play.clicked.connect(self.toggle_play)
        tr.addWidget(self.btn_play)
        btn_stop = QPushButton("⏹")
        btn_stop.setToolTip("Stop")
        btn_stop.clicked.connect(self.stop)
        tr.addWidget(btn_stop)
        self.lbl_time = QLabel("0:00.0 / 0:00.0")
        self.lbl_time.setMinimumWidth(110)
        tr.addWidget(self.lbl_time)
        tr.addStretch(1)
        tr.addWidget(QLabel("Open:"))
        self.cmb_open = QComboBox()
        self.cmb_open.setMinimumWidth(150)
        self.cmb_open.setToolTip("Sequences saved in this scene")
        tr.addWidget(self.cmb_open)
        btn_open = QPushButton("Load")
        btn_open.clicked.connect(self._open_clicked)
        tr.addWidget(btn_open)
        btn_file = QPushButton("📂")
        btn_file.setToolTip("Open a sequence from any file")
        btn_file.clicked.connect(self._open_file)
        tr.addWidget(btn_file)
        tr.addWidget(QLabel("Name:"))
        self.ed_name = QLineEdit()
        self.ed_name.setPlaceholderText("e.g. Tavern night")
        self.ed_name.setMinimumWidth(150)
        tr.addWidget(self.ed_name)
        self.btn_save = QPushButton("💾 Save as script")
        self.btn_save.setStyleSheet("background-color: #673ab7; color: white; font-weight: bold;")
        self.btn_save.setToolTip("Saves the sequence in this scene's scripts. Run it like any other script.")
        self.btn_save.clicked.connect(self.save_to_scene)
        tr.addWidget(self.btn_save)
        self.btn_save_lib = QPushButton("📚 Save to library")
        self.btn_save_lib.clicked.connect(self.save_to_library)
        tr.addWidget(self.btn_save_lib)
        root.addLayout(tr)
        self.lbl_status = QLabel("")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setVisible(False)
        root.addWidget(self.lbl_status)

    def _status(self, text, bad=False):
        self.lbl_status.setStyleSheet("color: #ef5350;" if bad else "color: #9ccc65;")
        self.lbl_status.setText(text)
        self.lbl_status.setVisible(bool(text))

    # ------------------------------------------------------------------ library
    def _library_folder(self):
        if self.chk_full.isChecked():
            return str((self.get_cfg() or {}).get("library") or "")
        d = self.get_scene_dir()
        return d or ""

    def refresh_library(self):
        folder = self._library_folder()
        items = S.scan_library(folder)
        for it in items:
            try:
                m = os.path.getmtime(it["path"])
                hit = self._info_cache.get(it["path"])
                if not hit or hit[0] != m:
                    info = S.summarize(S.read_script(it["path"]))
                    hit = self._info_cache[it["path"]] = (m, info)
                it["info"] = hit[1]
            except Exception:
                it["info"] = None
        self._lib_items = [it for it in items if it["info"] is not None]
        if not folder:
            self.lbl_lib.setText("No library folder set yet: open the Light Designer > Setup." if self.chk_full.isChecked()
                                 else "Open a scene to see its scripts.")
        elif not os.path.isdir(folder):
            self.lbl_lib.setText(f"Folder not found: {folder}")
        else:
            self.lbl_lib.setText("")
        self.lbl_lib.setVisible(bool(self.lbl_lib.text()))
        self._fill_library()
        self._fill_open_combo()

    def _fill_library(self, *_):
        self.lib.clear()
        shown = S.filter_items(self._lib_items, self.ed_search.text())
        origin = "library" if self.chk_full.isChecked() else "scene"
        for e in shown:
            info = e["info"]
            it = QListWidgetItem(swatch_icon(info["colors"]), e["name"].split("/")[-1])
            bits = [f"{info['lights']} light(s)"] + (["Twinkly"] if info["twinkly"] else []) + (["effects"] if info["effects"] else []) \
                + ([f"{info['scenes']} room scene(s)"] if info["scenes"] else []) + (["sequence"] if info["sequence"] else [])
            it.setToolTip(f"{e['name']}\n" + ", ".join(bits) + "\nDouble-click to add it, or drag it onto a lane.")
            it.setData(Qt.ItemDataRole.UserRole, {"path": e["path"], "name": e["name"], "origin": origin})
            self.lib.addItem(it)
        if self._lib_items and not shown:
            self.lbl_lib.setText("Nothing matches your search.")
        elif self._lib_items or self.lbl_lib.text().startswith("Nothing"):
            self.lbl_lib.setText("")
        self.lbl_lib.setVisible(bool(self.lbl_lib.text()))

    def _lib_double(self, item):
        self.add_script_block(item.data(Qt.ItemDataRole.UserRole), self.cur_lane, self.playhead)

    # ------------------------------------------------------------------ model edits
    def _rebuild_all(self):
        self._rebuild_heads()
        self.view.rebuild()
        self._sync_settings()
        self._update_time()

    def _rebuild_heads(self):
        while self.heads.count():
            w = self.heads.takeAt(0).widget()
            if w:
                w.deleteLater()
        sp = QWidget()
        sp.setFixedHeight(RULER)
        self.heads.addWidget(sp)
        self.head_edits = []
        for i, lane in enumerate(self.seq["lanes"]):
            ed = QLineEdit(lane["name"])
            ed.setFixedHeight(LANE_H)
            ed.setToolTip("Lane name. Click to select the lane: new blocks are added there.")
            ed.setStyleSheet("font-weight: bold;" + ("border: 1px solid #ffd54f;" if i == self.cur_lane else ""))
            ed.textEdited.connect(lambda t, i=i: self.seq["lanes"][i].__setitem__("name", t))
            ed.installEventFilter(self)
            ed.setProperty("lane", i)
            self.heads.addWidget(ed)
            self.head_edits.append(ed)
        self.heads.addStretch(1)

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Type.FocusIn and obj.property("lane") is not None:
            self.select_lane(int(obj.property("lane")), from_head=True)
        return super().eventFilter(obj, ev)

    def select_lane(self, i, from_head=False):
        i = max(0, min(len(self.seq["lanes"]) - 1, int(i)))
        if i != self.cur_lane:
            self.cur_lane = i
            if not from_head:
                self._rebuild_heads()
            else:
                for k, ed in enumerate(self.head_edits):
                    ed.setStyleSheet("font-weight: bold;" + ("border: 1px solid #ffd54f;" if k == i else ""))
            self.view.viewport().update()

    def add_lane(self):
        if len(self.seq["lanes"]) >= 8:
            self._status("Eight lanes are the most.", bad=True)
            return
        self.seq["lanes"].append({"name": f"Lane {len(self.seq['lanes']) + 1}", "blocks": []})
        self.cur_lane = len(self.seq["lanes"]) - 1
        self._rebuild_all()

    def remove_lane(self, i):
        if len(self.seq["lanes"]) <= 1:
            self._status("The last lane cannot be removed.", bad=True)
            return
        lane = self.seq["lanes"][i]
        if lane["blocks"] and QMessageBox.question(self, "Remove lane", f"Remove '{lane['name']}' and its {len(lane['blocks'])} block(s)?") \
                != QMessageBox.StandardButton.Yes:
            return
        del self.seq["lanes"][i]
        self.cur_lane = min(self.cur_lane, len(self.seq["lanes"]) - 1)
        if self.selected and S.find_block(self.seq, self.selected)[1] is None:
            self.selected = None
        self._rebuild_all()

    def _place_new(self, block, lane_i, start):
        lane = self.seq["lanes"][lane_i]
        block["start"] = S.free_start(lane, start, S.occupied(block))
        lane["blocks"].append(block)
        self.cur_lane = lane_i
        self.selected = block["id"]
        self._rebuild_all()

    def add_script_block(self, item, lane_i, start):
        try:
            steps = S.read_script(item["path"])
        except L.ScriptError as e:
            self._status(str(e), bad=True)
            return False
        steps = S.strip_notes(steps)
        if not steps:
            self._status("That script has no requests.", bad=True)
            return False
        name = str(item.get("name", "Scene")).split("/")[-1]
        src = {"origin": item.get("origin", ""), "file": str(item.get("name", ""))}
        self._place_new(S.make_scene_block(self.seq, name, steps, src, start), lane_i, start)
        self._status(f"Added '{name}'. Click it to set fade and hold times.")
        return True

    def add_util(self, kind, lane_i, start):
        if kind == "pause":
            b = S.make_pause_block(self.seq, start)
        elif kind == "blackout":
            b = S.make_blackout_block(self.seq, start)
        else:
            return False
        self._place_new(b, max(0, min(lane_i, len(self.seq["lanes"]) - 1)), start)
        return True

    def select_block(self, bid):
        self.selected = bid
        if bid:
            li, _ = S.find_block(self.seq, bid)
            if li is not None:
                self.select_lane(li)
        self._sync_settings()
        self.view.scn.update()

    def delete_selected(self):
        li, b = S.find_block(self.seq, self.selected)
        if b is None:
            return
        self.seq["lanes"][li]["blocks"].remove(b)
        self.selected = None
        self._rebuild_all()

    def commit_move(self, bid, start, lane_i):
        li, b = S.find_block(self.seq, bid)
        if b is None:
            return
        target = self.seq["lanes"][max(0, min(lane_i, len(self.seq["lanes"]) - 1))]
        self.seq["lanes"][li]["blocks"].remove(b)
        b["start"] = S.free_start(target, start, S.occupied(b))
        target["blocks"].append(b)
        self._rebuild_all()

    def commit_resize(self, bid, dur, orig):
        li, b = S.find_block(self.seq, bid)
        if b is None:
            return
        lane = self.seq["lanes"][li]
        keep = float(b.get("fade", 0) or 0) if b["type"] != "pause" else 0.0
        if dur is not None:
            b["hold"] = max(0.0, round(dur - keep, 3))
        if S.overlaps(lane, b["start"], S.occupied(b), ignore_id=bid):         # not into the next block
            nxt = min((o["start"] for o in lane["blocks"] if o is not b and o["start"] >= b["start"]), default=None)
            if nxt is not None:
                b["hold"] = max(0.0, round(nxt - b["start"] - keep, 3))
        self._rebuild_all()

    # ------------------------------------------------------------------ settings panel
    def focus_settings(self):
        self.ed_bname.setFocus()

    def _sync_settings(self):
        li, b = S.find_block(self.seq, self.selected)
        has = b is not None
        for w in (self.lbl_type, self.ed_bname, self.form_w, self.lbl_len, self.lbl_src, self.btn_del):
            w.setVisible(has)
        self.lbl_hint.setVisible(not has)
        for lab, sp in self.sp.values():
            lab.setVisible(has)
            sp.setVisible(has)
        if not has:
            return
        self.lbl_type.setText({"scene": "Scene", "pause": "Pause", "blackout": "Fade to black"}[b["type"]]
                              + f"  ·  {self.seq['lanes'][li]['name']}")
        for w in [self.ed_bname] + [sp for _, sp in self.sp.values()]:
            w.blockSignals(True)
        self.ed_bname.setText(b.get("name", ""))
        self.sp["start"][1].setValue(b["start"])
        self.sp["fade"][1].setValue(float(b.get("fade", 0) or 0))
        self.sp["hold"][1].setValue(float(b.get("hold", 0) or 0))
        for w in [self.ed_bname] + [sp for _, sp in self.sp.values()]:
            w.blockSignals(False)
        has_fade = b["type"] != "pause"
        self.sp["fade"][0].setVisible(has_fade)
        self.sp["fade"][1].setVisible(has_fade)
        self.sp["hold"][0].setText("Hold (s)" if b["type"] != "pause" else "Length (s)")
        self.lbl_len.setText(f"Lasts {S.block_duration(b):g} s, ends at {fmt_time(S.block_end(b))}")
        src = b.get("source") or {}
        self.lbl_src.setText(("Script: " + src.get("file", "") + (" (library)" if src.get("origin") == "library" else "")
                              + "\nA copy is kept in this sequence.") if b["type"] == "scene" else
                             ("Switches off the lights this lane used before this block." if b["type"] == "blackout" else ""))

    def _settings_changed(self, *_):
        li, b = S.find_block(self.seq, self.selected)
        if b is None:
            return
        b["name"] = self.ed_bname.text()
        if b["type"] != "pause":
            b["fade"] = round(self.sp["fade"][1].value(), 3)
        b["hold"] = round(self.sp["hold"][1].value(), 3)
        want = round(self.sp["start"][1].value(), 3)
        lane = self.seq["lanes"][li]
        b["start"] = S.free_start(lane, want, S.occupied(b), ignore_id=b["id"])
        if abs(b["start"] - want) > 1e-6:
            self._status("That spot is taken: the block was moved to the nearest free place.", bad=True)
        self.view.rebuild()
        self._sync_settings()
        self._update_time()

    # ------------------------------------------------------------------ playing
    def is_active(self, b):
        t = self.playhead
        return (self.player.playing or self._was_playing) and b["start"] <= t < S.block_end(b)

    def _update_time(self):
        self.lbl_time.setText(f"{fmt_time(self.playhead)} / {fmt_time(S.sequence_length(self.seq))}")

    def seek(self, t):
        self.playhead = max(0.0, round(float(t), 2))
        if self.player.playing:                  # jump while playing
            self.player.play(self.seq, self.playhead)
        self._update_time()
        self.view.viewport().update()

    def toggle_play(self):
        if self.player.playing:
            self.playhead = self.player.pause()
            self._after_stop()
            return
        if not any(lane["blocks"] for lane in self.seq["lanes"]):
            self._status("Add a script from the library first.", bad=True)
            return
        if self.playhead >= S.sequence_length(self.seq) - 0.01:
            self.playhead = 0.0
        self.player.play(self.seq, self.playhead)
        self._was_playing = True
        self.btn_play.setText("⏸ Pause")
        self._status("Playing...")
        self._timer.start(50)

    def stop(self):
        if self.player.playing:
            self.player.stop()
        self._after_stop()

    def rewind(self):
        self.player.stop()
        self.playhead = 0.0
        self._after_stop()

    def _after_stop(self):
        self._timer.stop()
        self._was_playing = False
        self.btn_play.setText("▶ Play")
        self._update_time()
        self.view.viewport().update()
        self.view.scn.update()

    def _tick(self):
        if self.player.playing:
            self.playhead = self.player.position()
            x = self.playhead * self.view.pps
            bar = self.view.horizontalScrollBar()
            if x > bar.value() + self.view.viewport().width() - 40 or x < bar.value():
                bar.setValue(int(max(0, x - 80)))
            self._update_time()
            self.view.viewport().update()
            self.view.scn.update()
            return
        self.playhead = self.player.position()
        err = self.player.error
        self._after_stop()
        if err:
            self._status(err, bad=True)
        else:
            self._status("Finished.")

    def shutdown(self):
        self._timer.stop()
        self.player.stop()

    # ------------------------------------------------------------------ files
    def _sequence_files(self):
        d = self.get_scene_dir()
        out = []
        for it in S.scan_library(d):
            try:
                if S.from_script(S.read_script(it["path"])) is not None:
                    out.append(it)
            except Exception:
                continue
        return out

    def _fill_open_combo(self):
        cur = self.cmb_open.currentText()
        self.cmb_open.clear()
        for it in self._sequence_files():
            self.cmb_open.addItem(it["name"] + ".json", it["path"])
        k = self.cmb_open.findText(cur)
        self.cmb_open.setCurrentIndex(max(0, k))

    def _open_clicked(self):
        p = self.cmb_open.currentData()
        if p:
            self.open_file(p)

    def _open_file(self):
        p, _ = QFileDialog.getOpenFileName(self, "Open a sequence", self.get_scene_dir() or "", "Scripts (*.json)")
        if p:
            self.open_file(p)

    def open_file(self, path):
        try:
            seq = S.from_script(S.read_script(path))
        except L.ScriptError as e:
            self._status(str(e), bad=True)
            return False
        if seq is None:
            self._status("That script was not made with the Sequencer.", bad=True)
            return False
        self.stop()
        self.seq, self.selected, self.playhead, self.cur_lane = seq, None, 0.0, 0
        self._loaded_name = os.path.basename(path)
        self.ed_name.setText(self._loaded_name[:-5])
        self._rebuild_all()
        self._status(f"Opened {self._loaded_name}.")
        return True

    def _steps_to_save(self):
        if not any(lane["blocks"] for lane in self.seq["lanes"]):
            self._status("Add a script from the library first.", bad=True)
            return None
        return S.to_script(self.seq)

    def _write(self, folder, name, steps, what):
        if not folder:
            self._status(f"No {what} folder. " + ("Open a scene first." if what == "scene" else "Set one in the Light Designer: Setup."), bad=True)
            return None
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        if os.path.exists(path) and name != self._loaded_name and QMessageBox.question(
                self, "Save", f"{name} already exists. Replace it?") != QMessageBox.StandardButton.Yes:
            return None
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(steps, f, indent=2, ensure_ascii=False)
            os.replace(tmp, path)
        except Exception as e:
            self._status(f"Could not save: {e}", bad=True)
            return None
        return path

    def save_to_scene(self):
        name = clean_name(self.ed_name.text())
        if not name:
            self._status("Give the sequence a name (no \\ / : * ? \" < > |).", bad=True)
            return
        steps = self._steps_to_save()
        if steps is None:
            return
        if self._write(self.get_scene_dir(), name, steps, "scene"):
            self._loaded_name = name
            self._status(f"Saved {name} in this scene ({len(steps) - 1} requests). Run it from the scripts list.")
            self.refresh_library()
            if self.on_saved:
                try:
                    self.on_saved(name)
                except Exception as e:
                    logging.warning(f"Sequencer on_saved failed: {e}")

    def save_to_library(self):
        name = clean_name(self.ed_name.text())
        if not name:
            self._status("Give the sequence a name (no \\ / : * ? \" < > |).", bad=True)
            return
        steps = self._steps_to_save()
        if steps is None:
            return
        if self._write(str((self.get_cfg() or {}).get("library") or ""), name, steps, "library"):
            self._status(f"Saved {name} in the library.")
            self.refresh_library()
