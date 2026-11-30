"""
Show one window of this computer on the projector (picture only, never sound).

* list_windows()      the windows you can choose from (ctypes only, nothing to install)
* availability()      (True, "") or (False, why not)
* ShareSession        captures ONE window with the Windows Graphics Capture API and hands over the newest
                      picture as a QImage. It works even when other windows cover that window. It does not touch
                      sound in any way: nothing here opens an audio device.

The capture itself comes from the small `windows-capture` package. Its Python wrapper imports OpenCV (about 50 MB)
only to save screenshots, which this program never does, so the import below hands it an empty stand-in for that one
module while it loads. Install it with   pip install windows-capture --no-deps   and build the program with
--exclude-module cv2, then the package adds well under 1 MB to the exe.
"""
import ctypes
import logging
import os
import sys
import threading
import time
import types

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtGui import QImage

MAX_FPS = 30
MAX_SIZE = (2560, 1440)            # bigger windows are scaled down to this before they reach the stage


# --------------------------------------------------------------------------------------------- windows list
def _is_windows():
    return sys.platform == "win32"


def _exe_name(pid):
    try:
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                   ctypes.POINTER(wintypes.DWORD)]
        h = k32.OpenProcess(0x1000, False, pid)            # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(520)
            n = wintypes.DWORD(520)
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return os.path.basename(buf.value)
        finally:
            k32.CloseHandle(h)
    except Exception:
        pass
    return ""


def list_windows(exclude_pids=None):
    """[{'hwnd', 'title', 'exe', 'w', 'h', 'minimized'}] of the normal windows on this PC, own windows left out."""
    if not _is_windows():
        return []
    from ctypes import wintypes
    user32, dwm = ctypes.windll.user32, ctypes.windll.dwmapi
    skip = set(exclude_pids or ()) | {os.getpid()}
    out = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _lp):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value.strip()
            if not title or title == "Program Manager":
                return True
            ex = user32.GetWindowLongW(hwnd, -20)           # GWL_EXSTYLE
            if (ex & 0x80) and not (ex & 0x40000):            # tool window that is not an app window
                return True
            cloaked = ctypes.c_int(0)
            dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)     # DWMWA_CLOAKED: hidden store apps etc.
            if cloaked.value:
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in skip:
                return True
            rc = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rc))
            w, h = rc.right - rc.left, rc.bottom - rc.top
            minimized = bool(user32.IsIconic(hwnd))
            if not minimized and (w < 120 or h < 80):
                return True
            out.append({"hwnd": int(hwnd), "title": title, "exe": _exe_name(pid.value),
                        "w": w, "h": h, "minimized": minimized})
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(cb, 0)
    except Exception as e:
        logging.warning(f"Listing windows failed: {e}")
    out.sort(key=lambda d: (d["exe"].lower(), d["title"].lower()))
    return out


def window_state(hwnd):
    """(exists, minimized) for a window handle."""
    if not _is_windows():
        return False, False
    try:
        u = ctypes.windll.user32
        return bool(u.IsWindow(hwnd)), bool(u.IsIconic(hwnd))
    except Exception:
        return False, False


def label_for(win):
    exe = win.get("exe", "")
    name = exe[:-4] if exe.lower().endswith(".exe") else exe
    t = win["title"]
    t = t if len(t) <= 70 else t[:67] + "..."
    return f"{name.capitalize()} - {t}" if name else t


# --------------------------------------------------------------------------------------------- capture back-end
_native_mod = None


def _native():
    """The windows_capture package, loaded without OpenCV (see the top of this file)."""
    global _native_mod
    if _native_mod is not None:
        return _native_mod
    had = "cv2" in sys.modules
    if not had:
        sys.modules["cv2"] = types.ModuleType("cv2")
    try:
        import windows_capture
    finally:
        if not had:
            sys.modules.pop("cv2", None)
    _native_mod = windows_capture
    return windows_capture


def availability():
    """(True, '') when a window can be captured on this computer, otherwise (False, reason)."""
    if not _is_windows():
        return False, "Showing a window is only available on Windows."
    try:
        if sys.getwindowsversion().build < 18362:
            return False, "Showing a window needs Windows 10 version 1903 or newer."
    except Exception:
        pass
    try:
        _native()
    except Exception as e:
        return False, ("The capture package is not installed. Run:  python -m pip install windows-capture --no-deps  "
                       f"(a built exe needs it installed before it is built).  [{e}]")
    return True, ""


class _WgcCapture(object):
    """The real thing: Windows Graphics Capture of one window, on its own thread."""
    def __init__(self, hwnd, cursor, fps):
        self.hwnd, self.cursor, self.fps = hwnd, cursor, fps
        self._control = None

    def start(self, frame_cb, closed_cb):
        wc_mod = _native()
        interval = max(1, int(1000 / max(1, self.fps)))
        # Optional settings. Which of them Windows accepts depends on its version, and it only says so
        # when the capture starts. A refused one is dropped and the capture is started again; the
        # picture rate is limited by ShareSession itself, so none of them is needed for it to work.
        opts = {"draw_border": False,                         # no yellow outline around the shared window
                "minimum_update_interval": interval,
                "cursor_capture": bool(self.cursor)}

        def build(o):
            wc = wc_mod.WindowsCapture(window_hwnd=int(self.hwnd), **o)

            @wc.event
            def on_frame_arrived(frame, control):
                frame_cb(frame.frame_buffer, int(frame.width), int(frame.height), control.stop)

            @wc.event
            def on_closed():
                closed_cb()
            return wc

        keys = {"border": "draw_border", "interval": "minimum_update_interval", "cursor": "cursor_capture"}
        while True:
            try:
                self._control = build(opts).start_free_threaded()
                return
            except Exception as e:
                if not opts:
                    raise
                text = str(e).lower()
                named = [k for w, k in keys.items() if w in text and k in opts]
                drop = named or list(opts)                    # unclear which one: drop all of them
                logging.info(f"Capture without {drop} ({e})")
                for k in drop:
                    opts.pop(k, None)

    def stop(self):
        c, self._control = self._control, None
        if c is not None:
            try:
                c.stop()
            except Exception:
                pass


class _FakeCapture(object):
    """Moving test picture, for the tests and for trying the stage without Windows."""
    def __init__(self, hwnd, cursor, fps):
        self.fps = fps
        self._stop = threading.Event()
        self.size = (1280, 720)

    def start(self, on_frame, on_closed):
        import numpy as np

        def run():
            w, h = self.size
            i = 0
            while not self._stop.is_set():
                a = np.zeros((h, w, 4), dtype=np.uint8)
                a[..., 3] = 255
                a[..., 0] = 60
                a[..., 2] = 160
                x = (i * 12) % (w - 100)
                a[100:200, x:x + 100, 1] = 255               # a green square that moves
                on_frame(a, w, h, self._stop.set)
                i += 1
                time.sleep(1.0 / max(1, self.fps))
            on_closed()
        threading.Thread(target=run, name="fake-capture", daemon=True).start()

    def stop(self):
        self._stop.set()


def _make_capture(hwnd, cursor, fps):
    if hwnd == 0:
        return _FakeCapture(hwnd, cursor, fps)
    return _WgcCapture(hwnd, cursor, fps)


# --------------------------------------------------------------------------------------------- session
class ShareSession(QObject):
    frame_ready = pyqtSignal()          # a newer picture is waiting: take_frame()
    ended = pyqtSignal(str)             # 'stopped' / 'closed' / the error text

    def __init__(self, hwnd, title="", cursor=False, max_fps=MAX_FPS, max_size=MAX_SIZE, parent=None):
        super().__init__(parent)
        self.hwnd, self.title, self.cursor = hwnd, title, bool(cursor)
        self.max_fps, self.max_size = max(1, int(max_fps)), max_size
        self._cap = None
        self._lock = threading.Lock()
        self._latest = None
        self._pending = False
        self._stopped = False
        self._last_emit = 0.0
        self._last_frame_at = 0.0
        self.started_at = 0.0
        self.frames = 0
        self.size = (0, 0)              # size of the window as it is captured

    def start(self):
        self.started_at = time.monotonic()
        try:
            self._cap = _make_capture(self.hwnd, self.cursor, self.max_fps)
            self._cap.start(self._on_frame, self._on_closed)
            return True
        except Exception as e:
            logging.warning(f"Starting the window capture failed: {e}")
            self._cap = None
            self._finish(str(e) or "could not start the capture")
            return False

    def _on_frame(self, buf, w, h, stop_fn):                 # capture thread
        if self._stopped:
            try:
                stop_fn()
            except Exception:
                pass
            return
        now = time.monotonic()
        self._last_frame_at = now
        if now - self._last_emit < 0.9 / self.max_fps:
            return
        try:
            import numpy as np
            arr = buf if buf.flags["C_CONTIGUOUS"] else np.ascontiguousarray(buf)
            img = QImage(arr.data, w, h, arr.strides[0], QImage.Format.Format_RGB32)    # looks at the capture memory...
            mw, mh = self.max_size
            if w > mw or h > mh:
                img = img.scaled(mw, mh, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            else:
                img = img.copy()                                                          # ...so it must be copied
        except Exception as e:
            logging.debug(f"Window capture frame dropped: {e}")
            return
        self._last_emit = now
        with self._lock:
            self._latest = img
            self.frames += 1
            self.size = (w, h)
            fire = not self._pending
            self._pending = True
        if fire:
            self.frame_ready.emit()

    def take_frame(self):
        with self._lock:
            img, self._latest, self._pending = self._latest, None, False
        return img

    def seconds_without_frame(self):
        ref = self._last_frame_at or self.started_at
        return time.monotonic() - ref if ref else 0.0

    def _on_closed(self):                                    # capture thread: the window went away
        self._finish("closed")

    def _finish(self, reason):
        if getattr(self, "_ended_sent", False):
            return
        self._ended_sent = True
        self._stopped = True
        self.ended.emit(reason)

    def stop(self):
        if self._stopped and self._cap is None:
            return
        self._stopped = True
        cap, self._cap = self._cap, None
        if cap is not None:
            threading.Thread(target=cap.stop, name="share-stop", daemon=True).start()
        self._finish("stopped")
