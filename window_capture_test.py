"""
Try showing a window on THIS computer, without starting the whole program.

    python window_capture_test.py            -> lists your open windows, you pick one, it captures for 10 seconds
    python window_capture_test.py 3 20       -> window number 3 from the list, 20 seconds

It prints how many pictures per second arrive, the size of the window, the processor time the capture needed, and saves
the last picture as window_capture_test.png so you can look at it. Nothing in here touches any sound device.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PyQt6.QtCore import QCoreApplication, QTimer
import window_share as ws


def main(argv):
    ok, why = ws.availability()
    print("Capture available:", "yes" if ok else f"NO - {why}")
    if not ok:
        return
    wins = ws.list_windows()
    for i, w in enumerate(wins, 1):
        print(f"  {i:2d}. {ws.label_for(w)}   [{w['w']}x{w['h']}]{'  (minimized)' if w['minimized'] else ''}")
    if not wins:
        print("No windows found.")
        return
    pick = int(argv[0]) if argv else int(input("Which window number? "))
    secs = float(argv[1]) if len(argv) > 1 else 10.0
    win = wins[pick - 1]
    print(f"\nCapturing: {ws.label_for(win)} for {secs:.0f} s (move things in that window to see the rate)")

    app = QCoreApplication([])
    sess = ws.ShareSession(win["hwnd"], win["title"], cursor=False)
    last = {"img": None}
    sess.frame_ready.connect(lambda: last.__setitem__("img", sess.take_frame() or last["img"]))
    sess.ended.connect(lambda r: print("ended:", r))
    cpu0, t0 = time.process_time(), time.time()
    if not sess.start():
        return
    QTimer.singleShot(int(secs * 1000), app.quit)
    app.exec()
    sess.stop()
    dt = time.time() - t0
    cpu = time.process_time() - cpu0
    print(f"\n{sess.frames} pictures in {dt:.1f} s = {sess.frames / dt:.1f} per second")
    print(f"window size {sess.size[0]}x{sess.size[1]}; processor time used by this script: {100 * cpu / dt:.0f}% of one core")
    if last["img"] is not None:
        last["img"].save("window_capture_test.png")
        print(f"last picture: {last['img'].width()}x{last['img'].height()} -> window_capture_test.png")
    else:
        print("No picture arrived. If the window is minimized, restore it. Some protected windows cannot be captured.")


if __name__ == "__main__":
    main(sys.argv[1:])
