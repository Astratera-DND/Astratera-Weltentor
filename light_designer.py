"""
💡 Light Designer: connect a Philips Hue bridge, design a light scene, save it as a normal script.

All talking to the bridge happens on helper threads, so a slow or missing bridge never freezes the window.
The result is an ordinary .json script (see lights.py); running it does not need this window.
"""
import html
import json
import logging
import os
import threading

from PyQt6.QtCore import Qt, QObject, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                             QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                             QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton, QSlider, QSpinBox,
                             QSplitter, QStyle, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

import lights as L

try:
    import twinkly as TW
except Exception as _e:                                  # Hue keeps working without twinkly.py
    TW = None
    logging.info(f"twinkly.py not available: {_e}")

ID_ROLE = Qt.ItemDataRole.UserRole
ROOM_ROLE = Qt.ItemDataRole.UserRole + 1          # on a room row: the room's number on the bridge
BASE_ROLE = Qt.ItemDataRole.UserRole + 2          # on a room row: its name without the scene marker
BAD_NAME_CHARS = '\\/:*?"<>|'


class _Bg(QObject):
    done = pyqtSignal(int, object, object)      # token, result, error
    progress = pyqtSignal(str)
    problem = pyqtSignal(str)


def swatch_icon(rgb):
    pm = QPixmap(18, 18)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    if rgb is None:
        p.setPen(QPen(QColor(130, 130, 130), 1.5))
        p.setBrush(Qt.BrushStyle.NoBrush)
    else:
        p.setPen(QPen(QColor(20, 20, 20), 1))
        p.setBrush(QColor(*rgb))
    p.drawEllipse(2, 2, 14, 14)
    p.end()
    return QIcon(pm)


def clean_script_name(name):
    name = (name or "").strip()
    if name.lower().endswith(".json"):
        name = name[:-5].strip()
    if not name or any(c in name for c in BAD_NAME_CHARS):
        return None
    return name + ".json"


PRESETS = [("Red", (255, 0, 0)), ("Orange", (255, 110, 0)), ("Amber", (255, 170, 0)), ("Yellow", (255, 235, 0)),
           ("Green", (0, 220, 40)), ("Teal", (0, 200, 160)), ("Cyan", (0, 220, 255)), ("Blue", (0, 70, 255)),
           ("Purple", (140, 0, 255)), ("Pink", (255, 70, 180)), ("Magenta", (255, 0, 140)), ("White", (255, 255, 255))]

_SLIDER_CSS = ("QSlider::groove:horizontal {height: 12px; border-radius: 6px; background: %s;}"
               "QSlider::handle:horizontal {background: #ffffff; border: 2px solid #202020; width: 12px; margin: -4px 0; border-radius: 8px;}")


class ColorPicker(QWidget):
    """Small colour chooser: quick colours plus hue and saturation sliders (brightness has its own slider)."""
    changed = pyqtSignal(QColor)

    def __init__(self):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        prow = QHBoxLayout()
        prow.setSpacing(4)
        for name, rgb in PRESETS:
            b = QPushButton()
            b.setFixedSize(30, 24)
            b.setToolTip(name)
            b.setStyleSheet("background-color: rgb(%d,%d,%d); border: 1px solid #202020; border-radius: 4px;" % rgb)
            b.clicked.connect(lambda _=False, c=rgb: self.setColor(QColor(*c), emit=True))
            prow.addWidget(b)
        prow.addStretch(1)
        lay.addLayout(prow)
        lay.addWidget(QLabel("Hue"))
        self.sl_h = QSlider(Qt.Orientation.Horizontal)
        self.sl_h.setRange(0, 359)
        stops = ", ".join(f"stop:{i / 6:.3f} hsv({i * 60 % 360},255,255)" for i in range(7))
        self.sl_h.setStyleSheet(_SLIDER_CSS % f"qlineargradient(x1:0, y1:0, x2:1, y2:0, {stops})")
        lay.addWidget(self.sl_h)
        lay.addWidget(QLabel("Saturation (left = white, right = full colour)"))
        self.sl_s = QSlider(Qt.Orientation.Horizontal)
        self.sl_s.setRange(0, 100)
        self.sl_s.setValue(100)
        lay.addWidget(self.sl_s)
        self.preview = QLabel()
        self.preview.setFixedHeight(18)
        lay.addWidget(self.preview)
        self.sl_h.valueChanged.connect(self._moved)
        self.sl_s.valueChanged.connect(self._moved)
        self._paint()

    def color(self):
        return QColor.fromHsv(self.sl_h.value(), int(self.sl_s.value() * 255 / 100), 255)

    def _paint(self):
        full = QColor.fromHsv(self.sl_h.value(), 255, 255).name()
        self.sl_s.setStyleSheet(_SLIDER_CSS % f"qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #ffffff, stop:1 {full})")
        self.preview.setStyleSheet(f"background-color: {self.color().name()}; border: 1px solid #202020; border-radius: 4px;")

    def _moved(self, _v):
        self._paint()
        self.changed.emit(self.color())

    def setColor(self, color, emit=False):
        h = color.hsvHue()
        for w in (self.sl_h, self.sl_s):
            w.blockSignals(True)
        if h >= 0:                                  # grey has no hue: keep the old one
            self.sl_h.setValue(h)
        self.sl_s.setValue(int(round(color.hsvSaturation() * 100 / 255)))
        for w in (self.sl_h, self.sl_s):
            w.blockSignals(False)
        self._paint()
        if emit:
            self.changed.emit(self.color())

    def currentColor(self):
        return self.color()


class LightTree(QTreeWidget):
    """Tree of rooms and lights. A click on a light's colour circle switches that light on or off."""
    iconClicked = pyqtSignal(object)

    def icon_zone(self, item):
        """(left, right) x range of the circle in viewport coordinates."""
        r = self.visualItemRect(item)
        ind = self.style().pixelMetric(QStyle.PixelMetric.PM_IndicatorWidth, None, self)
        left = r.left() + ind + 4
        return left, left + 26

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            pos = e.position().toPoint()
            item = self.itemAt(pos)
            if item is not None and item.childCount() == 0 and item.data(0, ID_ROLE) is not None:
                lo, hi = self.icon_zone(item)
                if lo <= pos.x() <= hi:
                    e.accept()
                    self.iconClicked.emit(item)
                    return
        super().mousePressEvent(e)


def fetch_scenes(client):
    """The Hue app's scenes. Never fails the connection: without them the scene list is simply empty."""
    try:
        return client.scenes_report()
    except L.ScriptError as e:
        logging.info(f"No scenes available: {L.redact(e, {'hue': {'key': client.key}})}")
        return []


class LightDesigner(QDialog):
    HUE_HINT = "Own colours = the effect's usual colours. Color = the effect played in your colour."
    TW_HINT = "Twinkly effects bring their own colours and speed. Only the brightness can be changed here."

    def __init__(self, parent, lights_cfg, scripts_dir, on_cfg_changed=None, on_saved=None, edit_script=None):
        super().__init__(parent)
        self.setWindowTitle("💡 Light Designer")
        self.resize(960, 700)
        self.cfg = json.loads(json.dumps(lights_cfg or {}))
        self.scripts_dir = scripts_dir
        self.on_cfg_changed = on_cfg_changed
        self.on_saved = on_saved
        self._edit_script = edit_script

        self.client = None
        self.sender = None
        self.lights = {}            # id -> {"name","type","state"}
        self.groups = {}
        self.model = {}             # id -> {"include": bool, "body": dict}
        self.snapshot = {}          # id -> state when the bridge was connected (for "Restore")
        self.touched = set()
        self.v2 = {}                # id -> {"uuid", "effects"}: lights that can play effects (newer Hue interface)
        self.fx_touched = set()     # lights where this window started an effect (so it can stop it again)
        self.fx_report = {}         # id -> what the bridge says about effects ("effects" newer style, "basic" older)
        self.fx_note = ""           # why there are no effects, in words
        self.tw = {}                # device id -> {"client","ip","name","effects"}: connected Twinkly lights
        self.tw_lights = {}         # "tw:<id>" -> light entry shaped like a Hue light
        self.tw_snapshot = {}       # device id -> Twinkly.read_state() when connected (for "Restore")
        self.tw_live = None
        self.hue_name = ""
        self.scenes = []            # the Hue app's scenes: [{"uuid","name","room","group","dynamic","auto_dynamic"}]
        self.room_scene = {}        # room number -> {"uuid","name","room_name","dynamic"}: the scene chosen for that room
        self._hue_lights = {}
        self._hue_groups = {}
        self.hidden = set(str(k) for k in (self.cfg.get("hidden_lights") or []))   # light keys the person filtered away
        self.delays = {}            # id -> delay kept from a loaded script
        self.loaded_seq = []        # order of a loaded script: ("light", id) / ("raw", step)
        self.loaded_name = None
        self._busy_pair = None      # cancel Event while pairing
        self._closed = False
        self.seq_panel = None       # the Sequencer section; built the first time it is opened
        self._seq_grow = 0          # how many pixels the window grew when the Sequencer was unfolded
        self._tok = 0
        self._cbs = {}
        self._items = {}            # light id -> tree item
        self._found = []

        self._bg_obj = _Bg()
        self._bg_obj.done.connect(self._on_bg_done)
        self._bg_obj.progress.connect(self._on_pair_progress)
        self._bg_obj.problem.connect(lambda m: self._status(m, bad=True))

        self._build_ui()
        self._enable_connected(False)
        self._sync_editor()
        self._update_devices()
        hue = self.cfg.get("hue") or {}
        if hue.get("ip"):
            self.ed_ip.setText(hue["ip"])
            self._connect(auto=True)
        saved_tw = ((self.cfg.get("twinkly") or {}).get("devices") or {}) if TW else {}
        for dev_id, d in saved_tw.items():
            if isinstance(d, dict):
                self._tw_connect_device(dev_id, d.get("ip"), auto=True)
        if not hue.get("ip") and not saved_tw:           # first start: show where to connect
            QTimer.singleShot(0, self._open_setup)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        root = QVBoxLayout(self)

        drow = QHBoxLayout()
        self.lbl_devices = QLabel("")
        self.lbl_devices.setTextFormat(Qt.TextFormat.RichText)
        drow.addWidget(self.lbl_devices, 1)
        self.btn_setup = QPushButton("⚙ Setup")
        self.btn_setup.setToolTip("Connect your Hue bridge and your Twinkly lights.")
        self.btn_setup.clicked.connect(self._open_setup)
        drow.addWidget(self.btn_setup)
        root.addLayout(drow)

        # The connection controls live in their own window so they do not take room from the editor.
        self.setup_dlg = QDialog(self)
        self.setup_dlg.setWindowTitle("Light Designer setup")
        sv = QVBoxLayout(self.setup_dlg)
        box = QGroupBox("Hue bridge")
        bl = QHBoxLayout(box)
        self.lbl_bridge = QLabel("Not connected")
        self.lbl_bridge.setMinimumWidth(220)
        bl.addWidget(self.lbl_bridge, 1)
        self.btn_find = QPushButton("🔍 Find bridge")
        self.btn_find.clicked.connect(self._find)
        bl.addWidget(self.btn_find)
        self.ed_ip = QLineEdit()
        self.ed_ip.setPlaceholderText("or type the bridge IP, e.g. 192.168.1.20")
        self.ed_ip.setMinimumWidth(240)
        bl.addWidget(self.ed_ip)
        self.btn_connect = QPushButton("Connect")
        self.btn_connect.clicked.connect(self._connect_clicked)
        bl.addWidget(self.btn_connect)
        sv.addWidget(box)
        tbox = QGroupBox("Twinkly lights")
        tv = QVBoxLayout(tbox)
        tl = QHBoxLayout()
        self.lbl_tw = QLabel("Not connected" if TW else "twinkly.py is missing next to the program")
        self.lbl_tw.setMinimumWidth(220)
        tl.addWidget(self.lbl_tw, 1)
        self.btn_tw_find = QPushButton("🔍 Find Twinkly")
        self.btn_tw_find.setToolTip("Searches the network and connects to the Twinkly lights it finds. Nothing else to press.")
        self.btn_tw_find.clicked.connect(self._tw_find)
        tl.addWidget(self.btn_tw_find)
        self.ed_tw_ip = QLineEdit()
        self.ed_tw_ip.setPlaceholderText("or type the Twinkly's IP, e.g. 192.168.1.50")
        self.ed_tw_ip.setMinimumWidth(240)
        self.ed_tw_ip.textEdited.connect(lambda _t: self._tw_grey(None))
        tl.addWidget(self.ed_tw_ip)
        self.btn_tw_connect = QPushButton("Connect")
        self.btn_tw_connect.clicked.connect(self._tw_connect_clicked)
        tl.addWidget(self.btn_tw_connect)
        tv.addLayout(tl)
        self.lbl_tw_help = QLabel("Either click Find (it connects by itself) or type the IP address and click Connect.")
        self.lbl_tw_help.setStyleSheet("color: #9e9e9e;")
        self.lbl_tw_help.setWordWrap(True)
        tv.addWidget(self.lbl_tw_help)
        tbox.setEnabled(TW is not None)
        sv.addWidget(tbox)
        lbox = QGroupBox("Script library")
        lv = QVBoxLayout(lbox)
        lr = QHBoxLayout()
        self.ed_library = QLineEdit(str(self.cfg.get("library") or ""))
        self.ed_library.setPlaceholderText("Folder with all your light scripts, e.g. D:\\DnD\\LightLibrary")
        self.ed_library.editingFinished.connect(self._library_edited)
        lr.addWidget(self.ed_library, 1)
        self.btn_library = QPushButton("📁 Browse...")
        self.btn_library.clicked.connect(self._library_browse)
        lr.addWidget(self.btn_library)
        lv.addLayout(lr)
        lh = QLabel("'Save to library' writes here, and the Sequencer's 'Whole library' list reads from here "
                    "(sub folders are fine).")
        lh.setStyleSheet("color: #9e9e9e;")
        lh.setWordWrap(True)
        lv.addWidget(lh)
        sv.addWidget(lbox)
        self.lbl_pair = QLabel("")
        self.lbl_pair.setStyleSheet("color: #ffb74d;")
        self.lbl_pair.setWordWrap(True)
        sv.addWidget(self.lbl_pair)
        sb = QHBoxLayout()
        sb.addStretch(1)
        btn_sclose = QPushButton("Close")
        btn_sclose.clicked.connect(self.setup_dlg.hide)
        sb.addWidget(btn_sclose)
        sv.addLayout(sb)
        self.setup_dlg.resize(760, 10)

        split = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(split, 1)

        # ---- left: rooms and lights
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(QLabel("Tick the lights that belong to this script. Select lights to edit them."))
        self.tree = LightTree()
        self.tree.iconClicked.connect(self._toggle_light)
        self.tree.setHeaderHidden(True)
        self.tree.setToolTip("Click a light's circle to switch that light on or off.")
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.itemSelectionChanged.connect(self._sync_editor)
        self.tree.itemChanged.connect(self._on_item_changed)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._tree_menu)
        ll.addWidget(self.tree, 1)
        self.lbl_hidden = QLabel("")
        self.lbl_hidden.setStyleSheet("color: #ffb74d;")
        self.lbl_hidden.setWordWrap(True)
        self.lbl_hidden.setVisible(False)
        ll.addWidget(self.lbl_hidden)
        row = QHBoxLayout()
        self.btn_capture = QPushButton("📷 Capture current look")
        self.btn_capture.setToolTip("Reads how the selected lights look right now (all lights if none is selected) "
                                    "and takes that over. Set your lights in the Hue app or by hand, then capture.")
        self.btn_capture.clicked.connect(self._capture)
        row.addWidget(self.btn_capture)
        self.btn_refresh = QPushButton("↻ Refresh")
        self.btn_refresh.clicked.connect(self._refresh)
        row.addWidget(self.btn_refresh)
        self.btn_filter = QPushButton("👁 Filter lights...")
        self.btn_filter.setToolTip("Choose which lights are listed. Hidden lights stay hidden next time. "
                                   "Tip: right-click a light to hide it.")
        self.btn_filter.clicked.connect(self._filter_dialog)
        row.addWidget(self.btn_filter)
        ll.addLayout(row)
        split.addWidget(left)

        # ---- right: editor
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        self.scene_box = QGroupBox("Hue scene")
        scl = QVBoxLayout(self.scene_box)
        self.lbl_scene = QLabel("")
        self.lbl_scene.setWordWrap(True)
        scl.addWidget(self.lbl_scene)
        srow = QHBoxLayout()
        self.cmb_scene = QComboBox()
        self.cmb_scene.setToolTip("The scenes you made in the Hue app for this room.")
        self.cmb_scene.currentIndexChanged.connect(self._set_scene)
        srow.addWidget(self.cmb_scene, 1)
        self.chk_scene_dyn = QCheckBox("Animated")
        self.chk_scene_dyn.setToolTip("Let the scene's colours keep moving, like 'dynamic' in the Hue app. "
                                      "Only scenes with a colour palette can do this.")
        self.chk_scene_dyn.toggled.connect(self._set_scene_dyn)
        srow.addWidget(self.chk_scene_dyn)
        scl.addLayout(srow)
        self.lbl_scene_hint = QLabel("The scene plays on the whole room. Lights you tick below are set after it. "
                                     "Use 'Capture current look' to read the scene's colours into the lights.")
        self.lbl_scene_hint.setWordWrap(True)
        self.lbl_scene_hint.setStyleSheet("color: #9e9e9e;")
        scl.addWidget(self.lbl_scene_hint)
        self.scene_box.setVisible(False)
        rl.addWidget(self.scene_box)

        self.editor = QGroupBox("Selected lights")
        el = QVBoxLayout(self.editor)
        mrow = QHBoxLayout()
        self.mode_group = QButtonGroup(self)
        self.mode_btns = {}
        for key, text in (("off", "Off"), ("white", "On / White"), ("color", "Color"), ("effect", "✨ Effect")):
            b = QPushButton(text)
            b.setCheckable(True)
            self.mode_group.addButton(b)
            self.mode_btns[key] = b
            b.clicked.connect(lambda _=False, k=key: self._set_mode(k))
            mrow.addWidget(b)
        self.mode_btns["effect"].setVisible(False)       # only for Twinkly lights: Hue lights pick an effect in the list
        self.mode_btns["effect"].setToolTip("Play one of the lights' effects. Off / White / Color give the lights one plain colour instead.")
        self.mode_group.setExclusive(True)
        el.addLayout(mrow)

        self.lbl_bri = QLabel("Brightness")
        el.addWidget(self.lbl_bri)
        self.sl_bri = QSlider(Qt.Orientation.Horizontal)
        self.sl_bri.setRange(1, 254)
        self.sl_bri.setValue(254)
        self.sl_bri.valueChanged.connect(self._set_bri)
        el.addWidget(self.sl_bri)

        self.lbl_fx = QLabel("Effect")
        el.addWidget(self.lbl_fx)
        self.cmb_fx = QComboBox()
        self.cmb_fx.setToolTip("Lights that can play effects show them here: Hue effects (candle, fireplace, prism ...) "
                               "or the effects of your Twinkly lights. For Hue the effect and its colour are set separately.")
        self.cmb_fx.currentIndexChanged.connect(self._set_fx)
        el.addWidget(self.cmb_fx)
        self.lbl_fx_desc = QLabel("")
        self.lbl_fx_desc.setWordWrap(True)
        self.lbl_fx_desc.setStyleSheet("color: #b0bec5; font-style: italic;")
        self.lbl_fx_desc.setToolTip("Described from Hue's own wording and press reviews. Hue does not publish exact "
                                    "colours: your eyes on the bulb are the best test.")
        el.addWidget(self.lbl_fx_desc)
        self.btn_tw_names = QPushButton("✎ Name the built-in effects...")
        self.btn_tw_names.setToolTip("The Twinkly lights only give their built-in effects numbers. Give them names you will recognise.")
        self.btn_tw_names.clicked.connect(self._tw_names_dialog)
        el.addWidget(self.btn_tw_names)
        self.lbl_speed = QLabel("Effect speed (0 = slow, 100 = fast)")
        el.addWidget(self.lbl_speed)
        self.sl_speed = QSlider(Qt.Orientation.Horizontal)
        self.sl_speed.setRange(0, 100)
        self.sl_speed.setValue(50)
        self.sl_speed.valueChanged.connect(self._set_speed)
        self.sp_speed = QSpinBox()
        self.sp_speed.setRange(0, 100)
        self.sp_speed.setValue(50)
        self.sp_speed.setToolTip("The speed as a number, so you can note down settings you like.")
        self.sp_speed.valueChanged.connect(self.sl_speed.setValue)
        self.speed_row = QWidget()
        sr = QHBoxLayout(self.speed_row)
        sr.setContentsMargins(0, 0, 0, 0)
        sr.addWidget(self.sl_speed, 1)
        sr.addWidget(self.sp_speed)
        el.addWidget(self.speed_row)
        self.lbl_fx_hint = QLabel(self.HUE_HINT)
        self.lbl_fx_hint.setWordWrap(True)
        self.lbl_fx_hint.setStyleSheet("color: #9e9e9e;")
        el.addWidget(self.lbl_fx_hint)

        self.lbl_ct = QLabel("White tone:  cool  ←→  warm")
        el.addWidget(self.lbl_ct)
        self.sl_ct = QSlider(Qt.Orientation.Horizontal)
        self.sl_ct.setRange(L.CT_MIN, L.CT_MAX)
        self.sl_ct.setValue(366)
        self.sl_ct.valueChanged.connect(self._set_ct)
        el.addWidget(self.sl_ct)

        self.color_dlg = ColorPicker()
        self.color_dlg.changed.connect(self._set_color)
        el.addWidget(self.color_dlg)
        el.addStretch(1)
        rl.addWidget(self.editor, 1)

        frow = QHBoxLayout()
        frow.addWidget(QLabel("Fade time (seconds):"))
        self.sp_fade = QDoubleSpinBox()
        self.sp_fade.setRange(0.0, 600.0)
        self.sp_fade.setSingleStep(0.1)
        self.sp_fade.setDecimals(1)
        self.sp_fade.setValue(0.4)
        self.sp_fade.setToolTip("How long the lights take to change. 0 = instantly. Saved into the script. "
                                "Twinkly lights always change instantly.")
        frow.addWidget(self.sp_fade)
        frow.addStretch(1)
        self.chk_live = QCheckBox("Live preview")
        self.chk_live.setChecked(True)
        self.chk_live.setToolTip("Send every change to the selected lights while you edit, and play a script when you load it. "
                                 "Off: nothing is sent until you press 'Play all ticked lights'.")
        self.chk_live.toggled.connect(lambda on: self.btn_apply.setVisible(not on))
        frow.addWidget(self.chk_live)
        rl.addLayout(frow)

        arow = QHBoxLayout()
        self.btn_apply = QPushButton("▶ Play all ticked lights")
        self.btn_apply.setToolTip("Sends every ticked light (and the room scenes) to the lights. "
                                  "Only needed while 'Live preview' is off: with it on, every change and every Load is sent at once.")
        self.btn_apply.clicked.connect(self._apply_all)
        self.btn_apply.setVisible(False)                 # live preview is on at the start
        arow.addWidget(self.btn_apply)
        self.btn_restore = QPushButton("⟲ Restore original lights")
        self.btn_restore.setToolTip("Puts every light you changed back to how it was when you connected.")
        self.btn_restore.clicked.connect(self._restore)
        arow.addWidget(self.btn_restore)
        rl.addLayout(arow)

        sbox = QGroupBox("Script")
        sl = QVBoxLayout(sbox)
        r1 = QHBoxLayout()
        r1.addWidget(QLabel("Edit existing:"))
        self.cmb_existing = QComboBox()
        self.cmb_existing.setMinimumWidth(180)
        r1.addWidget(self.cmb_existing, 1)
        self.btn_load = QPushButton("Load")
        self.btn_load.clicked.connect(self._load_clicked)
        r1.addWidget(self.btn_load)
        sl.addLayout(r1)
        r2 = QHBoxLayout()
        r2.addWidget(QLabel("Name:"))
        self.ed_name = QLineEdit()
        self.ed_name.setPlaceholderText("e.g. Tavern evening")
        r2.addWidget(self.ed_name, 1)
        self.btn_save = QPushButton("💾 Save script")
        self.btn_save.setStyleSheet("background-color: #673ab7; color: white; font-weight: bold;")
        self.btn_save.clicked.connect(self._save)
        r2.addWidget(self.btn_save)
        self.btn_save_lib = QPushButton("📚 To library")
        self.btn_save_lib.setToolTip("Saves this script into your script library folder (set in Setup) as well, "
                                     "so any scene and the Sequencer can use it.")
        self.btn_save_lib.clicked.connect(self._save_to_library)
        r2.addWidget(self.btn_save_lib)
        sl.addLayout(r2)
        self.lbl_kept = QLabel("")
        self.lbl_kept.setStyleSheet("color: #9e9e9e;")
        sl.addWidget(self.lbl_kept)
        rl.addWidget(sbox)
        split.addWidget(right)
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 3)

        bottom = QHBoxLayout()
        self.lbl_status = QLabel("")
        self.lbl_status.setWordWrap(True)
        bottom.addWidget(self.lbl_status, 1)
        self.btn_seq = QPushButton("🎞 Sequencer  ▸")
        self.btn_seq.setCheckable(True)
        self.btn_seq.setToolTip("Build a longer light script on a timeline: several lanes, fades, pauses. "
                                "It is saved as an ordinary script, so you run it from the main window as usual.")
        self.btn_seq.toggled.connect(self._toggle_sequencer)
        bottom.addWidget(self.btn_seq)
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.close)
        bottom.addWidget(btn_close)
        root.addLayout(bottom)
        self.seq_host = QWidget()                       # unfolds below the designer
        QVBoxLayout(self.seq_host).setContentsMargins(0, 0, 0, 0)
        self.seq_host.setVisible(False)
        root.addWidget(self.seq_host)

        if not self.scripts_dir:
            self.btn_save.setEnabled(False)
            self.btn_save.setToolTip("Open a scene first: scripts are saved inside the scene.")
        self._fill_existing()

    # ------------------------------------------------------------------ helpers
    def _status(self, text, bad=False):
        self.lbl_status.setStyleSheet("color: #ef5350;" if bad else "color: #9ccc65;")
        self.lbl_status.setText(text)

    def _safe(self, e):
        return L.redact(e, self.cfg)

    def _bg(self, fn, cb):
        self._tok += 1
        tok = self._tok
        self._cbs[tok] = cb
        obj = self._bg_obj

        def run():
            try:
                res, err = fn(), None
            except Exception as e:              # shown to the person, never crashes the helper thread
                res, err = None, e
            try:
                obj.done.emit(tok, res, err)
            except RuntimeError:
                pass
        threading.Thread(target=run, name="light-designer", daemon=True).start()

    def _on_bg_done(self, tok, res, err):
        cb = self._cbs.pop(tok, None)
        if cb and not self._closed:
            if err is not None and not isinstance(err, L.ScriptError):
                logging.warning(f"Light Designer: {self._safe(err)}")
            cb(res, err)

    def _enable_connected(self, on):
        for w in (self.tree, self.btn_capture, self.btn_refresh, self.btn_filter, self.btn_apply, self.btn_restore,
                  self.btn_load, self.cmb_existing, self.chk_live, self.sp_fade):
            w.setEnabled(on)

    def _any_connected(self):
        return self.client is not None or bool(self.tw)

    def _open_setup(self):
        self.setup_dlg.show()
        self.setup_dlg.raise_()
        self.setup_dlg.activateWindow()

    def _on_pair_progress(self, text):
        self.lbl_pair.setText(text)
        if text:
            self._status(text)              # also visible when the setup window is closed

    def _update_devices(self):
        """The row under the title: every device with a dot, green when connected."""
        def dot(color):
            return f'<span style="color:{color}; font-size:16px;">●</span>&nbsp;'
        parts = []
        hue = self.cfg.get("hue") or {}
        if self.client is not None:
            parts.append(dot("#66bb6a") + "Hue: " + html.escape(self.hue_name or hue.get("name") or self.client.ip))
        elif hue.get("ip"):
            parts.append(dot("#757575") + "Hue: " + html.escape(str(hue.get("name") or hue["ip"])) + " (not connected)")
        saved = ((self.cfg.get("twinkly") or {}).get("devices") or {})
        for dev in sorted(set(saved) | set(self.tw)):
            if dev in self.tw:
                parts.append(dot("#66bb6a") + "Twinkly: " + html.escape(str(self.tw[dev]["name"])))
            else:
                name = (saved.get(dev) or {}).get("name") or dev
                parts.append(dot("#757575") + "Twinkly: " + html.escape(str(name)) + " (not connected)")
        if parts:
            self.lbl_devices.setText("&nbsp;&nbsp;&nbsp;&nbsp;".join(parts))
        else:
            self.lbl_devices.setText('<span style="color:#ffb74d;">Nothing connected yet. '
                                     'Click ⚙ Setup to connect your Hue bridge or Twinkly lights.</span>')

    def _tw_grey(self, how):
        """Greys out (but never locks) the Twinkly controls that are not needed any more.
        how: 'found' (Find connected: IP + Connect not needed), 'ip' (typed IP connected: Find not needed), None (all normal)."""
        grey = "color: #6b6b6b;"
        for w, on in ((self.ed_tw_ip, how == "found"), (self.btn_tw_connect, how == "found"),
                      (self.btn_tw_find, how == "ip")):
            w.setStyleSheet(grey if on else "")
        self.ed_tw_ip.setToolTip("Not needed: the Twinkly lights were found already. Type an address here only "
                                 "to add another one." if how == "found" else "")
        self.btn_tw_connect.setToolTip("Not needed: the Twinkly lights were found already." if how == "found" else "")
        self.btn_tw_find.setToolTip("Not needed: connected by address already. Click it to search the network anyway."
                                    if how == "ip" else "Searches the network and connects to the Twinkly lights "
                                    "it finds. Nothing else to press.")

    def _library_edited(self):
        path = self.ed_library.text().strip()
        if path != str(self.cfg.get("library") or ""):
            self.cfg["library"] = path
            self._store_cfg()
            self._status("Library folder saved." if path else "Library folder cleared.")
            if self.seq_panel is not None:
                self.seq_panel.refresh_library()

    def _library_browse(self):
        p = QFileDialog.getExistingDirectory(self.setup_dlg, "Choose your script library folder", self.ed_library.text())
        if p:
            self.ed_library.setText(os.path.normpath(p))
            self._library_edited()

    def _fill_existing(self):
        self.cmb_existing.clear()
        if self.scripts_dir and os.path.isdir(self.scripts_dir):
            for n in sorted(os.listdir(self.scripts_dir), key=str.lower):
                if n.lower().endswith(".json"):
                    self.cmb_existing.addItem(n)

    # ------------------------------------------------------------------ connecting
    def _find(self):
        self.btn_find.setEnabled(False)
        self._status("Searching the network for a Hue bridge...")
        self._bg(L.discover, self._found_bridges)

    def _found_bridges(self, res, err):
        self.btn_find.setEnabled(True)
        if err is not None or not res:
            self._status("No bridge found automatically. Type its IP address instead "
                         "(Hue app: Settings > Bridges, or your router's device list).", bad=True)
            return
        self._found = res
        pick = res[0]
        if len(res) > 1:
            names = [f"{r['name']} ({r['ip']})" for r in res]
            choice, ok = QInputDialog.getItem(self, "Hue bridges", "Several bridges found:", names, 0, False)
            if not ok:
                return
            pick = res[names.index(choice)]
        self.ed_ip.setText(pick["ip"])
        self._status(f"Found {pick['name']} at {pick['ip']}. Press Connect.")

    def _connect_clicked(self):
        if self._busy_pair is not None:
            self._busy_pair.set()
            return
        self._connect(auto=False)

    def _connect(self, auto):
        ip = self.ed_ip.text().strip().replace("http://", "").replace("https://", "").strip("/")
        if not ip:
            self._status("Click Find bridge or type the bridge's IP address first.", bad=True)
            return
        hue = self.cfg.get("hue") or {}
        key = hue.get("key") if hue.get("ip") == ip else None
        cancel = threading.Event()
        allow_pair = not auto
        progress = self._bg_obj.progress

        def job():
            client = L.HueClient(ip)
            info = client.probe()
            if key:
                client.key = key
                try:
                    lights_ = client.lights()
                    return info, client, lights_, client.groups(), fx_info(client), scene_info(client)
                except L.Unauthorized:
                    client.key = None
                    if not allow_pair:
                        raise
            if not allow_pair:
                raise L.ScriptError("Not paired yet.")
            progress.emit("Press the round link button on top of your Hue bridge now... (30 s)")
            client.pair(cancel, 30, progress=lambda left: progress.emit(
                f"Press the round link button on top of your Hue bridge now... ({left} s)"))
            return info, client, client.lights(), client.groups(), fx_info(client), scene_info(client)

        def fx_info(client):
            """Which lights can play effects, and if none can, why. Never fails the connection."""
            try:
                report = client.effects_report()
            except L.ScriptError as e:
                why = L.redact(e, {'hue': {'key': client.key}})
                logging.info(f"No light effects available: {why}")
                return {}, {}, f"The bridge's effects interface did not answer ({why})."
            fx = {i: {"uuid": r["uuid"], "effects": r["effects"]} for i, r in report.items() if r["effects"]}
            basic = [i for i, r in report.items() if r["basic"] and not r["effects"]]
            if fx:
                return fx, report, ""
            if basic:
                return {}, report, (f"{len(basic)} light(s) only offer basic effects (just a name, no colour or speed), "
                                    "which this designer does not use. Hover a light to see them.")
            return {}, report, ("None of your lights report effects to the bridge. Older lights often only offer "
                                "effects inside the Hue app.")

        def scene_info(client):
            return fetch_scenes(client)

        self.btn_find.setEnabled(False)
        self.ed_ip.setEnabled(False)
        if allow_pair:
            self._busy_pair = cancel
            self.btn_connect.setText("Cancel")
        else:
            self.btn_connect.setEnabled(False)
        self._status("Connecting...")
        self._bg(job, lambda res, err: self._connected(res, err, auto))

    def _connected(self, res, err, auto):
        self._busy_pair = None
        self.btn_connect.setText("Connect")
        self.btn_connect.setEnabled(True)
        self.btn_find.setEnabled(True)
        self.ed_ip.setEnabled(True)
        self.lbl_pair.setText("")
        if err is not None:
            self._update_devices()
            if auto:
                self.lbl_bridge.setText("Not connected")
                self._status(f"Could not reach the saved bridge ({self._safe(err)}). Check the address and press Connect.",
                             bad=True)
            else:
                self._status(self._safe(err), bad=True)
            return
        info, client, lights_, groups, (fx_lights, report, note), scenes = res
        self.client = client
        self.hue_name = str(info.get("name") or "")
        self.scenes = scenes
        self.room_scene = {}
        self.v2 = fx_lights
        self.fx_report = report
        self.fx_note = note
        self.fx_touched.clear()
        client.scheme = info["scheme"]
        self.cfg["hue"] = {"ip": client.ip, "key": client.key, "scheme": info["scheme"], "name": info["name"]}
        self._store_cfg()
        self.lbl_bridge.setText(f"✔ {info['name']} ({client.ip}, {info['scheme']})")
        self._update_devices()
        if self.sender:
            self.sender.stop()
        self.sender = L.LiveSender(client, on_error=lambda m: self._emit_problem(m))
        self.snapshot = {i: dict(d.get("state", {})) for i, d in lights_.items() if isinstance(d, dict)}
        self.touched = {i for i in self.touched if L.is_tw(i)}
        self._load_lights(lights_, groups, reset=True)
        self._enable_connected(True)
        self._status(f"Connected. {len(self.lights)} lights found."
                     + (f" {len(self.v2)} can play effects." if self.v2 else f" No effects: {self.fx_note}")
                     + (f" {len(self.scenes)} scenes found." if self.scenes else ""))
        if self._edit_script:
            name, self._edit_script = self._edit_script, None
            i = self.cmb_existing.findText(name)
            if i >= 0:
                self.cmb_existing.setCurrentIndex(i)
                self._load_script(name, play=False)            # opened for editing: do not change the lights yet

    def _store_cfg(self):
        if self.on_cfg_changed:
            try:
                self.on_cfg_changed(json.loads(json.dumps(self.cfg)))
            except Exception as e:
                logging.warning(f"Could not store light settings: {e}")

    def _emit_problem(self, msg):
        try:
            self._bg_obj.problem.emit(self._safe(msg))
        except RuntimeError:
            pass

    # ------------------------------------------------------------------ Twinkly
    def _tw_names(self):
        return (self.cfg.get("twinkly") or {}).get("names") or {}

    def _tw_find(self):
        self.btn_tw_find.setEnabled(False)
        self._status("Searching the network for Twinkly lights...")
        self._bg(lambda: TW.discover(2.5), self._tw_found)

    def _tw_found(self, res, err):
        self.btn_tw_find.setEnabled(True)
        if err is not None or not res:
            self._status("No Twinkly found automatically. Type its IP address instead "
                         "(Twinkly app: Settings > Device).", bad=True)
            return
        for d in res:
            self._tw_connect_device(d["id"], d["ip"], auto=False, via="found")

    def _tw_connect_clicked(self):
        ip = self.ed_tw_ip.text().strip().replace("http://", "").strip("/")
        if not ip:
            self._status("Click Find Twinkly or type the Twinkly's IP address first.", bad=True)
            return
        self._tw_connect_device(None, ip, auto=False, via="ip")

    def _tw_connect_device(self, dev_id, ip, auto, via=None):
        via = via or ("found" if auto else "ip")             # lights saved from last time count as found
        names = dict(self._tw_names())

        def job():
            if dev_id:
                client, used = TW.connect(dev_id, ip)
            else:
                client = TW.Twinkly(ip)
                client.login()
                used = ip
            info = client.info()
            return {"id": dev_id or TW.device_id_from_info(info) or ip, "ip": used, "client": client, "info": info,
                    "state": client.read_state(), "effects": client.list_effects(names)}
        self.btn_tw_connect.setEnabled(False)
        self._bg(job, lambda res, err: self._tw_connected(res, err, auto, via))

    def _tw_connected(self, res, err, auto, via=None):
        self.btn_tw_connect.setEnabled(True)
        if err is not None:
            self._update_devices()
            if not self.tw:
                self._tw_grey(None)
            self._status((f"Could not reach the saved Twinkly lights ({err}). Check that they are on and press Connect."
                          if auto else str(err)), bad=True)
            if not self.tw:
                self.lbl_tw.setText("Not connected" + (" (the saved lights did not answer)" if auto else ""))
                self.lbl_tw.setToolTip(str(err))
            return
        dev, info = res["id"], res["info"]
        name = str(info.get("device_name") or dev)
        self.tw[dev] = {"client": res["client"], "ip": res["ip"], "name": name, "effects": res["effects"],
                        "n_led": info.get("number_of_led")}
        lid = L.TW_PREFIX + dev
        self.tw_lights[lid] = L.tw_light(name, res["state"], info.get("number_of_led"))
        self.tw_snapshot.setdefault(dev, res["state"])
        if self.tw_live is None:
            self.tw_live = TW.TwinklyLive(on_error=lambda m: self._emit_problem(m))
        self.tw_live.clients[dev] = res["client"]
        self.tw_live.effects[dev] = res["effects"]
        tw = self.cfg.setdefault("twinkly", {})
        tw.setdefault("devices", {})[dev] = {"ip": res["ip"], "name": name}
        tw.setdefault("names", {})
        self._store_cfg()
        self._compose(reset=False)
        self._enable_connected(True)
        self.lbl_tw.setText("✔ " + ", ".join(v["name"] for v in self.tw.values()))
        self.lbl_tw.setToolTip("")
        self._update_devices()
        if (via or "found") == "found":
            self.ed_tw_ip.setText(res["ip"])
        self._tw_grey("ip" if via == "ip" else "found")
        built = sum(1 for e in res["effects"] if e["kind"] == "builtin")
        self._status(f"Twinkly '{name}' connected: {built} built-in and {len(res['effects']) - built} uploaded effects.")

    def _tw_reload(self, done):
        """Reads every connected Twinkly again (state and effect list), keeps your edits, then calls done(lost, relinked)."""
        names = dict(self._tw_names())
        devs = {d: v["client"] for d, v in self.tw.items()}

        def job():
            return {d: (c.read_state(), c.list_effects(names)) for d, c in devs.items()}

        def cb(res, err):
            if err is not None:
                self._status(str(err), bad=True)
                return
            lost = relinked = 0
            for d, (state, effects) in res.items():
                dev = self.tw[d]
                dev["effects"] = effects
                if self.tw_live:
                    self.tw_live.effects[d] = effects
                lid = L.TW_PREFIX + d
                self.tw_lights[lid] = L.tw_light(dev["name"], state, dev.get("n_led"))
                m = self.model.get(lid)
                if m and m.get("fx"):
                    entry, how = TW.match_effect(m["fx"].get("tw"), effects)
                    if entry is None:
                        m.pop("fx")
                        lost += 1
                    else:
                        m["fx"] = {"effect": entry["key"], "tw": TW.effect_fingerprint(entry)}
                        relinked += how != "id"
            self._compose(reset=False)
            self._sync_editor()
            done(lost, relinked)
        self._bg(job, cb)

    def _tw_names_dialog(self):
        entries = [(d, e) for d, v in self.tw.items() for e in v["effects"] if e["kind"] == "builtin"]
        if not entries:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Name the built-in effects")
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("The Twinkly lights only number their built-in effects. Play each one, then give it a name "
                             "you will recognise.\nLeave a field empty to go back to the number."))
        form = QFormLayout()
        edits = []
        for d, e in entries:
            ed = QLineEdit(self._tw_names().get(e["key"], ""))
            ed.setPlaceholderText(f"Built-in {e['id'] + 1}")
            form.addRow(f"Built-in {e['id'] + 1}", ed)
            edits.append((e, ed))
        lay.addLayout(form)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        self._names_dlg = dlg
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        names = self.cfg.setdefault("twinkly", {}).setdefault("names", {})
        for e, ed in edits:
            txt = ed.text().strip()
            if txt:
                names[e["key"]] = txt
            else:
                names.pop(e["key"], None)
            e["name"] = txt or f"Built-in {e['id'] + 1}"
            for m in self.model.values():
                fx = m.get("fx")
                if fx and isinstance(fx.get("tw"), dict) and fx["tw"].get("unique_id") == e["key"]:
                    fx["tw"]["name"] = e["name"]
        self._store_cfg()
        for i in self.model:
            self._refresh_item(i)
        self._sync_editor()

    # ------------------------------------------------------------------ lights tree
    @staticmethod
    def _num_key(s):
        return (0, int(s)) if str(s).isdigit() else (1, str(s))

    def _load_lights(self, lights_, groups, reset):
        self._hue_lights = {i: d for i, d in lights_.items() if isinstance(d, dict)}
        self._hue_groups = groups if isinstance(groups, dict) else {}
        self._compose(reset)

    def _compose(self, reset):
        """Hue lights and Twinkly lights in one list. reset: forget the edits made to the Hue lights."""
        self.lights = dict(self._hue_lights)
        self.lights.update(self.tw_lights)
        self.groups = self._hue_groups
        old = self.model
        self.model = {}
        for i, d in self.lights.items():
            if i in old and (not reset or L.is_tw(i)):
                self.model[i] = old[i]
            else:
                self.model[i] = {"include": False, "body": L.capture_body(d.get("state"))}
        self._rebuild_tree()

    def _rebuild_tree(self):
        selected = set(self._selected_ids())
        self.tree.blockSignals(True)
        self.tree.clear()
        self._items = {}
        placed = set()
        rooms = [g for g in self.groups.values() if isinstance(g, dict) and g.get("type") == "Room"]
        for gid, g in sorted(((k, v) for k, v in self.groups.items() if isinstance(v, dict) and v.get("type") == "Room"),
                             key=lambda kv: str(kv[1].get("name", "")).lower()):
            ids = [i for i in sorted(g.get("lights", []), key=self._num_key) if i in self.lights and self._shown(i)]
            if not ids:
                continue
            self._add_parent(str(g.get("name", "Room")), ids, room=gid)
            placed.update(ids)
        in_rooms = {i for g in rooms for i in g.get("lights", [])}
        rest = [i for i in sorted(self.lights, key=self._num_key)
                if i not in in_rooms and not L.is_tw(i) and self._shown(i)]
        if rest:
            self._add_parent("Other lights", rest)
        tw_ids = [i for i in sorted(self.tw_lights, key=self._num_key) if self._shown(i)]
        if tw_ids:
            self._add_parent("✨ Twinkly", tw_ids)
        self.tree.expandAll()
        for i in selected:
            if i in self._items:
                self._items[i].setSelected(True)
        self.tree.blockSignals(False)
        self._update_parent_checks()
        self._update_hidden_label()

    # ---- filter: lights the person does not want to see in the list
    def _hkey(self, lid):
        """A light's key in the filter: its unique id from the bridge (survives renumbering), else its number."""
        return str((self.lights.get(lid) or {}).get("uniqueid") or f"id:{lid}")

    def _shown(self, lid):
        return self._hkey(lid) not in self.hidden

    def _hidden_ids(self):
        return [i for i in self.lights if not self._shown(i)]

    def _update_hidden_label(self):
        n = len(self._hidden_ids())
        self.lbl_hidden.setVisible(n > 0)
        if n:
            self.lbl_hidden.setText(f"🙈 {n} of {len(self.lights)} lights hidden by your filter. "
                                    "Use 'Filter lights...' to show them again.")
        self.btn_filter.setText(f"👁 Filter lights... ({n} hidden)" if n else "👁 Filter lights...")

    def _set_hidden(self, hidden_keys):
        """Replaces the filter, saves it with the other light settings and redraws the list."""
        known = {self._hkey(i) for i in self.lights}
        self.hidden = (self.hidden - known) | set(hidden_keys)        # keep entries of lights that are not here right now
        self.cfg["hidden_lights"] = sorted(self.hidden)
        self._store_cfg()
        for i in self._hidden_ids():
            if i in self.model:
                self.model[i]["include"] = False                      # a hidden light is no longer part of the script
        self._rebuild_tree()
        self._sync_editor()

    def _hide_ids(self, ids):
        self._set_hidden({self._hkey(i) for i in ids} | {self._hkey(i) for i in self._hidden_ids()})

    def _tree_menu(self, pos):
        it = self.tree.itemAt(pos)
        if it is None:
            return
        ids = self._selected_ids()
        if it.childCount():
            clicked = [it.child(k).data(0, ID_ROLE) for k in range(it.childCount())]
        else:
            clicked = [it.data(0, ID_ROLE)]
        if not set(clicked) & set(ids):
            ids = [i for i in clicked if i in self.model]
        if not ids:
            return
        menu = QMenu(self)
        act = menu.addAction(f"🙈 Hide {len(ids)} light(s) from this list" if len(ids) > 1 else "🙈 Hide this light from this list")
        if menu.exec(self.tree.viewport().mapToGlobal(pos)) is act:
            self._hide_ids(ids)

    def _filter_dialog(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Filter lights")
        dlg.resize(420, 500)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("Ticked lights are shown in the list, unticked ones are hidden (and stay hidden next time).\n"
                             "Select several lights (Shift or Ctrl+click, Ctrl+A for all) to hide or show them at once.\n"
                             "A hidden light is also unticked, so it is not part of the script you save."))
        lst = QListWidget()
        lst.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        room_of = {}
        for g in self.groups.values():
            if isinstance(g, dict) and g.get("type") == "Room":
                for i in g.get("lights", []):
                    room_of.setdefault(i, str(g.get("name", "")))
        for i in sorted(self.lights, key=lambda i: (room_of.get(i, "~").lower(), self._num_key(i))):
            name = str(self.lights[i].get("name", f"Light {i}"))
            it = QListWidgetItem(f"{name}   ({room_of[i]})" if i in room_of else name)
            it.setData(ID_ROLE, i)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if self._shown(i) else Qt.CheckState.Unchecked)
            lst.addItem(it)
        lay.addWidget(lst, 1)

        def mark(state, only_selected):
            for it in (lst.selectedItems() if only_selected else [lst.item(k) for k in range(lst.count())]):
                it.setCheckState(state)
        row = QHBoxLayout()
        for text, state, only_sel, tip in (
                ("Hide selected", Qt.CheckState.Unchecked, True, "Hides the highlighted lights."),
                ("Show selected", Qt.CheckState.Checked, True, "Shows the highlighted lights."),
                ("Show all", Qt.CheckState.Checked, False, "Shows every light."),
                ("Hide all", Qt.CheckState.Unchecked, False, "Hides every light.")):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, st=state, o=only_sel: mark(st, o))
            row.addWidget(b)
        lay.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        self._filter_dlg = dlg
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self._set_hidden({self._hkey(lst.item(k).data(ID_ROLE)) for k in range(lst.count())
                          if lst.item(k).checkState() == Qt.CheckState.Unchecked})

    def _room_title(self, base, room):
        sc = self.room_scene.get(room) if room else None
        return base + (f"   🎬 {sc['name']}" + (" (animated)" if sc.get("dynamic") else "") if sc else "")

    def _update_room_titles(self):
        for n in range(self.tree.topLevelItemCount()):
            p = self.tree.topLevelItem(n)
            room = p.data(0, ROOM_ROLE)
            if room:
                p.setText(0, self._room_title(p.data(0, BASE_ROLE), room))

    def _add_parent(self, title, ids, room=None):
        parent = QTreeWidgetItem([self._room_title(title, room)])
        parent.setData(0, ROOM_ROLE, room)
        parent.setData(0, BASE_ROLE, title)
        parent.setFlags(parent.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsAutoTristate)
        parent.setCheckState(0, Qt.CheckState.Unchecked)
        self.tree.addTopLevelItem(parent)
        for i in ids:
            d = self.lights[i]
            it = QTreeWidgetItem([""])
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setData(0, ID_ROLE, i)
            parent.addChild(it)
            self._items[i] = it
            self._refresh_item(i)

    def _refresh_item(self, lid):
        it, m, d = self._items.get(lid), self.model.get(lid), self.lights.get(lid, {})
        if not it or not m:
            return
        self.tree.blockSignals(True)          # changing text/icon must not look like a tick by the user
        try:
            self._fill_item(it, m, d, lid)
        finally:
            self.tree.blockSignals(False)

    def _fill_item(self, it, m, d, lid):
        unreachable = isinstance(d.get("state"), dict) and d["state"].get("reachable") is False
        fx = m.get("fx")
        it.setText(0, str(d.get("name", f"Light {lid}")) + ("  (unreachable)" if unreachable else "")
                   + (f"  ✨ {self._fx_label(lid, fx)}" if fx and L.body_mode(m["body"]) != "off" else ""))
        it.setIcon(0, swatch_icon(L.body_to_rgb(m["body"])))
        caps = L.light_caps(d)
        kinds = [k for k, v in (("dimmable", caps["dim"]), ("white tones", caps["ct"]), ("colors", caps["color"]),
                                ("effects", lid in self.v2 or bool(self._fx_options(lid)))) if v]
        basic = (self.fx_report.get(lid) or {}).get("basic") if lid not in self.v2 else None
        it.setToolTip(0, f"{d.get('type', '')}: {', '.join(kinds) if kinds else 'on/off only'}"
                         + (f"\nBasic effects only: {', '.join(L.effect_label(b) for b in basic)}" if basic else ""))
        it.setCheckState(0, Qt.CheckState.Checked if m["include"] else Qt.CheckState.Unchecked)

    def _update_parent_checks(self):
        self.tree.blockSignals(True)
        for n in range(self.tree.topLevelItemCount()):
            p = self.tree.topLevelItem(n)
            states = {p.child(k).checkState(0) for k in range(p.childCount())}
            p.setCheckState(0, Qt.CheckState.Checked if states == {Qt.CheckState.Checked}
                            else Qt.CheckState.Unchecked if states <= {Qt.CheckState.Unchecked}
                            else Qt.CheckState.PartiallyChecked)
        self.tree.blockSignals(False)

    def _on_item_changed(self, item, col):
        # a tick on a light or on a room
        ids = [item.child(k).data(0, ID_ROLE) for k in range(item.childCount())] if item.childCount() \
            else [item.data(0, ID_ROLE)]
        state = item.checkState(0)
        if state == Qt.CheckState.PartiallyChecked:
            return
        for i in ids:
            if i in self.model:
                self.model[i]["include"] = state == Qt.CheckState.Checked
        self._update_parent_checks()

    def _selected_ids(self):
        ids = []
        for it in self.tree.selectedItems():
            if it.childCount():
                ids += [it.child(k).data(0, ID_ROLE) for k in range(it.childCount())]
            else:
                ids.append(it.data(0, ID_ROLE))
        out = []
        for i in ids:
            if i is not None and i in self.model and i not in out:
                out.append(i)
        return out

    def _set_included(self, ids, on=True):
        for i in ids:
            self.model[i]["include"] = on
            self._refresh_item(i)
        self._update_parent_checks()

    # ------------------------------------------------------------------ refresh / capture
    def _refresh(self):
        def twinkly_part():
            if self.tw:
                self._tw_reload(lambda lost, relinked: self._status(
                    "Refreshed."
                    + (f" {lost} Twinkly effect(s) are no longer on the lights and were removed." if lost else "")
                    + (f" {relinked} Twinkly effect(s) were found again by name." if relinked else ""), bad=bool(lost)))
            else:
                self._status("Refreshed.")
        if self.client:
            self._read_lights(lambda lights_, groups: (self._load_lights(lights_, groups, reset=False), twinkly_part()), None)
        else:
            twinkly_part()

    def _capture(self):
        ids = self._selected_ids() or [i for i in self.model if self._shown(i)]

        def take(which):
            for i in which:
                if i in self.lights:
                    self.model[i]["body"] = L.capture_body(self.lights[i].get("state"))
                    self.model[i].pop("fx", None)
                    self.model[i]["include"] = True
                    self._refresh_item(i)

        def finish():
            self._update_parent_checks()
            self._sync_editor()
            self._status(f"Captured the current look of {len(ids)} light(s).")

        def after_hue():
            tw_ids = [i for i in ids if L.is_tw(i)]
            if tw_ids and self.tw:
                self._tw_reload(lambda lost, relinked: (take(tw_ids), finish()))
            else:
                finish()

        def apply(lights_, groups):
            self._load_lights(lights_, groups, reset=False)
            take([i for i in ids if not L.is_tw(i)])
            after_hue()
        if self.client:
            self._read_lights(apply, None)
        else:
            after_hue()

    def _read_lights(self, apply, done_text):
        if not self.client:
            return
        client = self.client
        self._status("Reading the lights...")

        def job():
            return client.lights(), client.groups(), fetch_scenes(client)

        def done(res, err):
            if err is not None:
                self._status(self._safe(err), bad=True)
                return
            self.scenes = res[2]
            apply(res[0], res[1])
            if done_text:
                self._status(done_text)
        self._bg(job, done)

    # ------------------------------------------------------------------ editor
    def _caps_of(self, lid):
        return L.light_caps(self.lights.get(lid, {}))

    def _sync_editor(self):
        ids = self._selected_ids()
        self.editor.setEnabled(bool(ids) and self._any_connected())
        self.editor.setTitle(f"Selected lights ({len(ids)})" if ids else "Selected lights (none selected)")
        self._sync_scene()
        if not ids:
            for w in (self.lbl_bri, self.sl_bri, self.lbl_ct, self.sl_ct, self.color_dlg, self.mode_btns["color"],
                      self.mode_btns["effect"], self.lbl_fx, self.cmb_fx, self.lbl_fx_desc, self.lbl_speed,
                      self.speed_row, self.lbl_fx_hint, self.btn_tw_names):
                w.setVisible(False)
            return
        caps = [self._caps_of(i) for i in ids]
        can_color = all(c["color"] for c in caps)
        can_ct = all(c["ct"] for c in caps)
        can_dim = all(c["dim"] for c in caps)
        body = self.model[ids[0]]["body"]
        mode = L.body_mode(body)
        mode = "white" if mode == "dim" else mode
        tw_only = all(L.is_tw(i) for i in ids)
        fx_lists = [self._fx_options(i) for i in ids]
        common = [(k, lab) for k, lab in fx_lists[0] if all(k in dict(lst) for lst in fx_lists)] if all(fx_lists) else []
        cur_fx = self.model[ids[0]].get("fx") or {}
        eff_mode = tw_only and bool(cur_fx) and mode != "off"      # Twinkly: playing an effect, not a plain colour
        widgets = (self.sl_bri, self.sl_ct, self.color_dlg, self.cmb_fx, self.sl_speed, *self.mode_btns.values())
        for w in widgets:
            w.blockSignals(True)
        self.mode_btns["effect" if eff_mode else mode].setChecked(True)
        if "bri" in body:
            self.sl_bri.setValue(int(body["bri"]))
        if "ct" in body:
            self.sl_ct.setValue(int(body["ct"]))
        self.cmb_fx.clear()
        if not tw_only:
            self.cmb_fx.addItem("None (steady light)", "")
        for key, label in common:
            self.cmb_fx.addItem(label, key)
        k = self.cmb_fx.findData(cur_fx.get("effect", ""))
        self.cmb_fx.setCurrentIndex(max(0, k))
        if tw_only and cur_fx and k < 0:
            self.cmb_fx.setCurrentIndex(-1)
        if isinstance(cur_fx.get("speed"), (int, float)):
            self.sl_speed.setValue(int(round(cur_fx["speed"] * 100)))
        self.sp_speed.blockSignals(True)
        self.sp_speed.setValue(self.sl_speed.value())
        self.sp_speed.blockSignals(False)
        rgb = L.body_to_rgb(body)
        if mode == "color" and rgb:
            self.color_dlg.setColor(QColor(*rgb))
        for w in widgets:
            w.blockSignals(False)
        # What a light cannot do is not shown at all (a plug only has Off / On).
        if tw_only:
            can_fx = fx_on = eff_mode and bool(common)           # the list is only there in Effect mode
        else:
            can_fx = bool(common) and mode != "off"
            fx_on = can_fx and bool(self.cmb_fx.currentData())
        self.mode_btns["effect"].setVisible(tw_only and bool(common))
        self.mode_btns["white"].setText("White" if tw_only else "Own colours" if fx_on
                                        else "On" if not (can_dim or can_ct) else "On / White")
        for w in (self.lbl_fx, self.cmb_fx):
            w.setVisible(can_fx)
        for w in (self.lbl_speed, self.speed_row):
            w.setVisible(fx_on and not tw_only)
        self.lbl_fx_hint.setText(self.TW_HINT if tw_only else self.HUE_HINT)
        self.lbl_fx_hint.setVisible(fx_on)
        self.btn_tw_names.setVisible(fx_on and tw_only and any(
            e["kind"] == "builtin" for i in ids for e in (self.tw.get(L.tw_device(i)) or {}).get("effects", [])))
        hint = self._fx_description(ids[0], self.cmb_fx.currentData() or "") if fx_on else ""
        self.lbl_fx_desc.setText(hint)
        self.lbl_fx_desc.setVisible(bool(hint))
        self.mode_btns["color"].setVisible(can_color)
        self.lbl_bri.setVisible(can_dim and mode != "off")
        self.sl_bri.setVisible(can_dim and mode != "off")
        self.lbl_ct.setVisible(can_ct and mode == "white" and not fx_on)
        self.sl_ct.setVisible(can_ct and mode == "white" and not fx_on)
        self.color_dlg.setVisible(can_color and mode == "color" and not (fx_on and tw_only))

    # ---- Hue scenes (the ones made in the Hue app), one per room
    def _room_of(self, lid):
        for gid, g in self.groups.items():
            if isinstance(g, dict) and g.get("type") == "Room" and lid in g.get("lights", []):
                return str(gid)
        return None

    def _scene_room(self):
        """The room number when everything selected is a Hue light of one single room, else None."""
        ids = self._selected_ids()
        if not ids or self.client is None or any(L.is_tw(i) for i in ids):
            return None
        rooms = {self._room_of(i) for i in ids}
        return rooms.pop() if len(rooms) == 1 and None not in rooms else None

    def _scenes_of(self, room):
        return sorted((sc for sc in self.scenes if sc.get("group") == room), key=lambda sc: sc["name"].lower())

    def _scene_by_uuid(self, uuid):
        return next((sc for sc in self.scenes if sc["uuid"] == uuid), None)

    def _sync_scene(self):
        room = self._scene_room()
        scs = self._scenes_of(room) if room else []
        self.scene_box.setVisible(bool(scs))
        if not scs:
            return
        cur = self.room_scene.get(room)
        self.lbl_scene.setText(f"Room: {scs[0]['room']}")
        for w in (self.cmb_scene, self.chk_scene_dyn):
            w.blockSignals(True)
        self.cmb_scene.clear()
        self.cmb_scene.addItem("No scene (set the lights yourself)", "")
        for sc in scs:
            self.cmb_scene.addItem(sc["name"], sc["uuid"])
        self.cmb_scene.setCurrentIndex(max(0, self.cmb_scene.findData(cur["uuid"]) if cur else 0))
        meta = self._scene_by_uuid(cur["uuid"]) if cur else None
        can_dyn = bool(meta and meta["dynamic"])
        self.chk_scene_dyn.setVisible(can_dyn)
        self.chk_scene_dyn.setChecked(bool(cur and cur.get("dynamic") and can_dyn))
        for w in (self.cmb_scene, self.chk_scene_dyn):
            w.blockSignals(False)

    def _set_scene(self, _i=None):
        room = self._scene_room()
        if not room:
            return
        uuid = self.cmb_scene.currentData() or ""
        meta = self._scene_by_uuid(uuid) if uuid else None
        if meta is None:
            self.room_scene.pop(room, None)
        else:
            self.room_scene[room] = {"uuid": uuid, "name": meta["name"], "room_name": meta["room"], "dynamic": False}
            self._send_scene(room)
        self._update_room_titles()
        self._sync_scene()

    def _set_scene_dyn(self, on):
        room = self._scene_room()
        if room and room in self.room_scene:
            self.room_scene[room]["dynamic"] = bool(on)
            self._send_scene(room)
            self._update_room_titles()

    def _send_scene(self, room, force=False):
        sc = self.room_scene.get(room)
        if not sc or not self.sender or not (force or self.chk_live.isChecked()):
            return
        self.sender.submit("scene:" + room, L.scene_recall_body(sc["dynamic"], self._fade_value()), uuid=("scene", sc["uuid"]))
        self.touched.update(i for i in (self.groups.get(room) or {}).get("lights", []) if i in self.snapshot)

    def _find_scene(self, want):
        """The scene of a saved script on this bridge: by its id, else by room and name (ids change if the bridge is reset)."""
        sc = self._scene_by_uuid(want["uuid"])
        if sc is None:
            sc = next((x for x in self.scenes if x["name"] == want["name"] and x["room"] == want["room_name"]), None)
        return sc

    def _fx_label(self, lid, fx):
        if L.is_tw(lid):
            return str((fx.get("tw") or {}).get("name") or "effect")
        return L.effect_label(fx["effect"])

    def _fx_options(self, lid):
        """[(key, label)] of the effects a light can play."""
        if L.is_tw(lid):
            dev = self.tw.get(L.tw_device(lid))
            return [(e["key"], e["name"]) for e in dev["effects"]] if dev else []
        return [(e, L.effect_label(e)) for e in self.v2.get(lid, {}).get("effects", [])]

    def _tw_entry(self, lid, key):
        dev = self.tw.get(L.tw_device(lid)) if L.is_tw(lid) else None
        for e in (dev or {}).get("effects", []):
            if e["key"] == key:
                return e
        return None

    def _fx_description(self, lid, key):
        if not L.is_tw(lid):
            return L.effect_hint(key)
        e = self._tw_entry(lid, key)
        if not e:
            return ""
        if e["kind"] == "builtin":
            return "A built-in effect of your Twinkly lights."
        secs = (e["frames"] / e["fps"]) if e.get("frames") and e.get("fps") else None
        return "Uploaded with the Twinkly app" + (f": {e['frames']} frames at {e['fps']} fps, one loop is about {secs:.0f} s."
                                                  if secs else ".")

    def _snapshot_body(self, lid):
        if L.is_tw(lid):
            st = self.tw_snapshot.get(L.tw_device(lid))
            return L.capture_body(L.tw_light("", st)["state"]) if st else {}
        return L.capture_body(self.snapshot.get(lid) or {})

    def _toggle_light(self, item):
        """Click on the circle: switch this one light on or off."""
        lid = item.data(0, ID_ROLE)
        m = self.model.get(lid)
        if not m or not self._any_connected():
            return
        caps = self._caps_of(lid)
        if m["body"].get("on") is False:
            body = m.get("last_on")
            if not body:
                snap = self._snapshot_body(lid)
                body = snap if snap.get("on") else L.make_body("white", 254, 366)
            body = dict(body, on=True)
        else:
            m["last_on"] = dict(m["body"])
            body = {"on": False}
        m["body"] = L.fit_body(body, caps)
        m["include"] = True
        self._refresh_item(lid)
        self._update_parent_checks()
        self._live(lid)
        if lid in self._selected_ids():
            self._sync_editor()

    def _edit_selected(self, change):
        ids = self._selected_ids()
        if not ids:
            return
        for i in ids:
            body = change(dict(self.model[i]["body"]))
            self.model[i]["body"] = L.fit_body(body, self._caps_of(i))
            self.model[i]["include"] = True
            self._refresh_item(i)
            self._live(i)
        self._update_parent_checks()

    def _live(self, lid):
        if (self.tw_live if L.is_tw(lid) else self.sender) and self.chk_live.isChecked():
            self._send(lid)

    def _fade_value(self):
        return round(float(self.sp_fade.value()), 1)

    def _send(self, lid):
        m = self.model[lid]
        info = self.v2.get(lid)
        self.touched.add(lid)
        if L.is_tw(lid):
            if self.tw_live:
                self.tw_live.submit(L.tw_device(lid), L.tw_command(m["body"], m.get("fx")))
            return
        if m.get("fx") and info and L.body_mode(m["body"]) != "off":
            self.fx_touched.add(lid)
            self.sender.submit(lid, L.fx_request_body(m["body"], m["fx"], self._fade_value()), uuid=info["uuid"])
            return
        body = dict(m["body"])
        body["transitiontime"] = int(L.clamp(round(self._fade_value() * 10), 0, 65535))
        stop = None
        if lid in self.fx_touched and info:                   # an effect is still running on this light: stop it first
            stop = info["uuid"]
            self.fx_touched.discard(lid)
        self.sender.submit(lid, body, stop_uuid=stop)

    def _set_fx(self, _index):
        ids = self._selected_ids()
        if not ids:
            return
        key = self.cmb_fx.currentData() or ""
        speed = self.sl_speed.value() / 100.0
        for i in ids:
            if L.is_tw(i) and not key:
                continue                                      # a Twinkly light plays an effect or a plain colour, never "none"
            if key and L.is_tw(i):
                entry = self._tw_entry(i, key)
                if entry is None:
                    continue
                self.model[i]["fx"] = {"effect": key, "tw": TW.effect_fingerprint(entry)}
            elif key:
                self.model[i]["fx"] = {"effect": key, "speed": speed}
            elif self.model[i].pop("fx", None) and i in self.v2:
                self.fx_touched.add(i)                       # it may be playing right now: the next command stops it
            self.model[i]["include"] = True
            self._refresh_item(i)
            self._live(i)
        self._update_parent_checks()
        self._sync_editor()

    def _set_speed(self, v):
        self.sp_speed.blockSignals(True)
        self.sp_speed.setValue(int(v))
        self.sp_speed.blockSignals(False)
        for i in self._selected_ids():
            fx = self.model[i].get("fx")
            if fx and not L.is_tw(i):
                fx["speed"] = v / 100.0
                self._live(i)

    def _current_rgb(self):
        c = self.color_dlg.currentColor()
        return c.red(), c.green(), c.blue()

    def _set_mode(self, mode):
        bri, ct, rgb = self.sl_bri.value(), self.sl_ct.value(), self._current_rgb()
        if mode == "effect":
            self._enter_effect(bri, ct, rgb)
            return
        if mode in ("white", "color"):
            for i in self._selected_ids():
                m = self.model[i]
                if L.is_tw(i) and m.get("fx"):               # a plain colour replaces the effect (remembered for later)
                    m["last_fx"] = m.pop("fx")
        self._edit_selected(lambda b: L.make_body(mode, bri, ct, rgb))
        self._sync_editor()

    def _enter_effect(self, bri, ct, rgb):
        """Twinkly: switch the selected lights from a plain colour to an effect (the last one used, else the first)."""
        for i in self._selected_ids():
            if not L.is_tw(i):
                continue
            m = self.model[i]
            want = m.get("fx") or m.get("last_fx")
            entry = self._tw_entry(i, want["effect"]) if want else None
            if entry is None:
                opts = self._fx_options(i)
                entry = self._tw_entry(i, opts[0][0]) if opts else None
            if entry is None:
                continue
            m["fx"] = {"effect": entry["key"], "tw": TW.effect_fingerprint(entry)}
            m.pop("last_fx", None)
            body = m["body"]
            if body.get("on") is False or "bri" not in body:
                body = L.make_body("white", bri, ct, rgb)
            m["body"] = L.fit_body(body, self._caps_of(i))
            m["include"] = True
            self._refresh_item(i)
            self._live(i)
        self._update_parent_checks()
        self._sync_editor()

    def _set_bri(self, v):
        self._edit_selected(lambda b: dict(b, bri=int(v)) if b.get("on") else b)

    def _set_ct(self, v):
        def f(b):
            if not b.get("on"):
                return b
            for k in ("xy", "hue", "sat"):
                b.pop(k, None)
            b["ct"] = int(v)
            return b
        self._edit_selected(f)

    def _set_color(self, color):
        if not self.mode_btns["color"].isChecked():
            return
        hue, sat = L.rgb_to_hs(color.red(), color.green(), color.blue())

        def f(b):
            if not b.get("on"):
                return b
            for k in ("xy", "ct"):
                b.pop(k, None)
            b["hue"], b["sat"] = hue, sat
            return b
        self._edit_selected(f)

    # ------------------------------------------------------------------ apply / restore
    def _apply_all(self):
        if not (self.sender or self.tw_live):
            return
        ids = [i for i, m in self.model.items() if m["include"]]
        if not ids and not self.room_scene:
            self._status("Tick at least one light first.", bad=True)
            return
        for room in self.room_scene:                          # scenes first, the single lights on top
            self._send_scene(room, force=True)
        for i in ids:
            self._send(i)
        self._status(f"Sent to {len(ids)} light(s)." + (f" {len(self.room_scene)} scene(s) played." if self.room_scene else ""))

    def _restore(self, quiet=False, wait=0.0):
        if not (self.sender or self.tw_live):
            return
        ids = sorted(self.touched, key=self._num_key)
        for i in ids:
            if L.is_tw(i):
                st = self.tw_snapshot.get(L.tw_device(i))
                if st and self.tw_live:
                    self.tw_live.submit_restore(L.tw_device(i), st)
            elif i in self.snapshot and self.sender:
                stop = self.v2[i]["uuid"] if i in self.fx_touched and i in self.v2 else None
                self.sender.submit(i, L.capture_body(self.snapshot[i]), stop_uuid=stop)
        self.touched.clear()
        self.fx_touched.clear()
        if wait:
            for q in (self.sender, self.tw_live):
                if q:
                    q.wait_idle(wait)
        if not quiet:
            self._status(f"Restored {len(ids)} light(s).")

    # ------------------------------------------------------------------ script load / save
    def _load_clicked(self):
        name = self.cmb_existing.currentText()
        if name:
            self._load_script(name)

    def _load_script(self, name, play=True):
        path = os.path.join(self.scripts_dir or "", name)
        try:
            steps = L.load_script(path)
        except L.ScriptError as e:
            self._status(str(e), bad=True)
            return
        entries, fade = L.parse_script(steps, self.cfg)
        for m in self.model.values():
            m["include"] = False
            m.pop("fx", None)
        self.delays.clear()
        self.loaded_seq = []
        self.room_scene = {}
        scene_lost = 0
        unknown = 0
        fx_lost = 0
        relinked = 0
        for e in entries:
            if "raw" in e:
                self.loaded_seq.append(("raw", e["raw"]))
                continue
            if "scene" in e:
                meta = self._find_scene(e["scene"])
                if meta is None or meta["group"] is None or meta["group"] in self.room_scene:
                    self.loaded_seq.append(("raw", e["step"]))        # scene or room is gone: keep the step as it was
                    scene_lost += 1
                    continue
                self.room_scene[meta["group"]] = {"uuid": meta["uuid"], "name": meta["name"], "room_name": meta["room"],
                                                  "dynamic": bool(e["scene"]["dynamic"] and meta["dynamic"])}
                self.loaded_seq.append(("scene", meta["group"]))
                continue
            lid = e["light"]
            if lid not in self.model:                      # light no longer exists on this bridge: keep the step
                step = L.build_script([e])[0]
                self.loaded_seq.append(("raw", step))
                unknown += 1
                continue
            self.model[lid]["body"] = L.fit_body(e["body"], self._caps_of(lid))
            self.model[lid]["include"] = True
            if e.get("fx") and L.is_tw(lid):
                entry, how = TW.match_effect(e["fx"].get("tw"), (self.tw.get(L.tw_device(lid)) or {}).get("effects", []))
                if entry is None:
                    fx_lost += 1
                else:
                    self.model[lid]["fx"] = {"effect": entry["key"], "tw": TW.effect_fingerprint(entry)}
                    relinked += how != "id"
            elif e.get("fx"):
                if e["fx"]["effect"] in self.v2.get(lid, {}).get("effects", []):
                    self.model[lid]["fx"] = dict(e["fx"])
                else:
                    fx_lost += 1
            if "delay" in e:
                self.delays[lid] = e["delay"]
            self.loaded_seq.append(("light", lid))
        if fade is not None:
            self.sp_fade.setValue(fade)
        for i in self.model:
            self._refresh_item(i)
        self._update_parent_checks()
        self._update_room_titles()
        self._sync_editor()
        self.loaded_name = name
        self.ed_name.setText(name[:-5])
        raw = sum(1 for k, _ in self.loaded_seq if k == "raw")
        self.lbl_kept.setText(f"{raw} step(s) in this script are not light settings (or belong to missing lights) "
                              "and are kept unchanged when you save." if raw else "")
        hid = sum(1 for i, m in self.model.items() if m["include"] and not self._shown(i))
        played = False
        if play and self.chk_live.isChecked() and (self.sender or self.tw_live) \
                and (self.room_scene or any(m["include"] for m in self.model.values())):
            self._apply_all()                              # with live preview on, loading shows the script on the lights
            played = True
        self._status(f"Loaded {name}." + (" Playing it on the lights." if played else "") + (f" {unknown} light(s) no longer exist on the bridge." if unknown else "")
                     + (f" {hid} light(s) in it are hidden by your filter but still part of the script." if hid else "")
                     + (f" {fx_lost} effect(s) are not available on your lights and were left out." if fx_lost else "")
                     + (f" {scene_lost} scene(s) were not found on this bridge and are kept unchanged." if scene_lost else "")
                     + (f" {relinked} Twinkly effect(s) were found again by name (their id had changed)." if relinked else ""),
                     bad=bool(fx_lost or scene_lost))

    def collect_steps(self):
        in_seq = {val for kind, val in self.loaded_seq if kind == "scene"}
        entries, used = [self._scene_entry(r) for r in self.room_scene if r not in in_seq], set()   # new scenes come first
        for kind, val in self.loaded_seq:
            if kind == "raw":
                entries.append({"raw": val})
            elif kind == "scene":
                if val in self.room_scene:
                    entries.append(self._scene_entry(val))
            elif self.model.get(val, {}).get("include"):
                entries.append(self._entry(val))
                used.add(val)
        for lid in self._tree_order():
            if self.model[lid]["include"] and lid not in used:
                entries.append(self._entry(lid))
        return L.build_script(entries, fade=self._fade_value())

    def _scene_entry(self, room):
        sc = self.room_scene[room]
        return {"scene": {"room": room, "room_name": sc["room_name"], "uuid": sc["uuid"], "name": sc["name"],
                          "dynamic": bool(sc.get("dynamic"))}}

    def _entry(self, lid):
        e = {"light": lid, "name": str(self.lights.get(lid, {}).get("name", "")),
             "body": L.fit_body(self.model[lid]["body"], self._caps_of(lid))}
        if lid in self.delays:
            e["delay"] = self.delays[lid]
        if self.model[lid].get("fx") and L.is_tw(lid):
            e["fx"] = dict(self.model[lid]["fx"])
        elif self.model[lid].get("fx") and lid in self.v2:
            e["fx"], e["uuid"] = dict(self.model[lid]["fx"]), self.v2[lid]["uuid"]
        return e

    def _tree_order(self):
        out = []
        for n in range(self.tree.topLevelItemCount()):
            p = self.tree.topLevelItem(n)
            out += [p.child(k).data(0, ID_ROLE) for k in range(p.childCount())]
        return out

    def _save(self):
        if not self.scripts_dir:
            return
        name = clean_script_name(self.ed_name.text())
        if not name:
            self._status("Give the script a name (no \\ / : * ? \" < > |).", bad=True)
            return
        steps = self.collect_steps()
        if not steps:
            self._status("Tick at least one light first.", bad=True)
            return
        path = os.path.join(self.scripts_dir, name)
        if os.path.exists(path) and name != self.loaded_name:
            if QMessageBox.question(self, "Save script", f"{name} already exists. Replace it?") \
                    != QMessageBox.StandardButton.Yes:
                return
        try:
            os.makedirs(self.scripts_dir, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(steps, f, indent=2, ensure_ascii=False)
            os.replace(tmp, path)
        except Exception as e:
            self._status(f"Could not save: {e}", bad=True)
            return
        self.loaded_name = name
        self._fill_existing()
        self.cmb_existing.setCurrentIndex(max(0, self.cmb_existing.findText(name)))
        self._status(f"Saved {name} ({len(steps)} steps).")
        if self.on_saved:
            try:
                self.on_saved(name)
            except Exception as e:
                logging.warning(f"on_saved failed: {e}")

    def _save_to_library(self):
        folder = str(self.cfg.get("library") or "").strip()
        if not folder:
            self._open_setup()
            self._status("Choose your library folder in Setup first.", bad=True)
            return
        name = clean_script_name(self.ed_name.text())
        if not name:
            self._status("Give the script a name (no \\ / : * ? \" < > |).", bad=True)
            return
        steps = self.collect_steps()
        if not steps:
            self._status("Tick at least one light first.", bad=True)
            return
        path = os.path.join(folder, name)
        if os.path.exists(path) and QMessageBox.question(self, "Save to library", f"{name} already exists in the library. "
                                                         "Replace it?") != QMessageBox.StandardButton.Yes:
            return
        try:
            os.makedirs(folder, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(steps, f, indent=2, ensure_ascii=False)
            os.replace(tmp, path)
        except Exception as e:
            self._status(f"Could not save to the library: {e}", bad=True)
            return
        self._status(f"Saved {name} in the library ({len(steps)} steps).")

    # ------------------------------------------------------------------ sequencer
    def _toggle_sequencer(self, show):
        self.btn_seq.setText("🎞 Sequencer  ▾" if show else "🎞 Sequencer  ▸")
        if show and self.seq_panel is None:
            try:
                import sequencer
            except Exception as e:
                self.btn_seq.blockSignals(True)
                self.btn_seq.setChecked(False)
                self.btn_seq.blockSignals(False)
                self.btn_seq.setText("🎞 Sequencer  ▸")
                self._status(f"The Sequencer could not be loaded (sequencer.py / sequencer_core.py next to the program?): {e}",
                             bad=True)
                return
            self.seq_panel = sequencer.SequencerPanel(lambda: self.cfg, lambda: self.scripts_dir,
                                                      on_saved=self._sequence_saved)
            self.seq_host.layout().addWidget(self.seq_panel)
        self.seq_host.setVisible(show)
        if self.seq_panel is not None:
            if show:
                self.seq_panel.refresh_library()
        self._resize_for_sequencer(show)

    def _resize_for_sequencer(self, show):
        """Unfolding makes the window taller (as far as the screen allows); folding gives that height back."""
        if self.isMaximized() or self.isFullScreen():
            return
        if show:
            h = (self.seq_panel.sizeHint().height() if self.seq_panel else 380) + 8
            scr = self.screen()
            avail = scr.availableGeometry() if scr is not None else None
            new_h, w = self.height() + h, self.width()
            if avail is not None:
                new_h = min(new_h, avail.height() - 40)             # leave room for the title bar
                w = max(w, min(1180, avail.width() - 20))
            self._seq_grow = max(0, new_h - self.height())
            self.resize(w, new_h)
            if avail is not None:
                fg = self.frameGeometry()
                self.move(min(max(fg.left(), avail.left()), max(avail.left(), avail.right() - fg.width() + 1)),
                          min(max(fg.top(), avail.top()), max(avail.top(), avail.bottom() - fg.height() + 1)))
        else:
            target = self.height() - self._seq_grow
            self._seq_grow = 0
            self.layout().activate()
            self.resize(self.width(), max(self.minimumSizeHint().height(), target))

    def _sequence_saved(self, name):
        self._fill_existing()
        i = self.cmb_existing.findText(name)
        if i >= 0:
            self.cmb_existing.setCurrentIndex(i)
        if self.on_saved:
            try:
                self.on_saved(name)
            except Exception as e:
                logging.warning(f"on_saved failed: {e}")

    # ------------------------------------------------------------------ closing
    def _finish(self):
        if self._closed:
            return
        if self.seq_panel is not None:
            try:
                self.seq_panel.shutdown()
            except Exception as e:
                logging.debug(f"sequencer shutdown: {e}")
        if (self.sender or self.tw_live) and self.touched:
            if QMessageBox.question(self, "Light Designer", "Put the lights back the way they were when you opened "
                                    "the designer?") == QMessageBox.StandardButton.Yes:
                self._restore(quiet=True, wait=3.0)
        self._closed = True
        if self._busy_pair is not None:
            self._busy_pair.set()
        if self.sender:
            self.sender.stop()
        if self.tw_live:
            self.tw_live.stop()

    def closeEvent(self, e):
        self._finish()
        super().closeEvent(e)

    def done(self, r):
        self._finish()
        super().done(r)
