"""
Sequencer engine (no window code, so it can be tested on its own).

A SEQUENCE is a timeline with one or more LANES that run side by side. Every lane holds BLOCKS placed at a start time:

    {"id": "b1", "type": "scene",    "start": 12.0, "fade": 2.0, "hold": 20.0, "name": "Tavern", "source": {...}, "steps": [...]}
    {"id": "b2", "type": "pause",    "start": 32.0, "hold": 5.0}
    {"id": "b3", "type": "blackout", "start": 37.0, "fade": 3.0, "hold": 0.0}

  scene     plays the steps of a script (copied into the block, so a later change in the library does not change the
            sequence). `fade` = seconds the lights take to reach the scene, `hold` = how long it then stays.
  pause     empty time, nothing is sent.
  blackout  fades the lights this LANE has used so far to off.

A sequence is saved as an ordinary script (see lights.py): first a note step that carries the sequence for the editor,
then every request with an "at" time ("send this N seconds after the start"). Running such a script needs no editor.
"""
import copy
import json
import os
import re
import threading
import time

import lights as L

try:
    import twinkly as TW
except Exception:                                    # Hue only
    TW = None

SEQ_VERSION = 1
META_URL = "noop://sequence"
BLOCK_TYPES = ("scene", "pause", "blackout")
MIN_SHOWN = 0.5                                      # a block always takes at least this much room on the timeline
_GROUP_ACTION = re.compile(r"/groups/(\d+)/action$")


# =====================================================================================================
#  Model
# =====================================================================================================
def new_sequence():
    return {"version": SEQ_VERSION, "lanes": [{"name": "Lane 1", "blocks": []}]}


def _num(v, default=0.0, lo=0.0, hi=24 * 3600.0):
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


def block_duration(b):
    """Seconds the block lasts (pause: its hold; scene and blackout: fade + hold)."""
    if b.get("type") == "pause":
        return _num(b.get("hold"))
    return _num(b.get("fade")) + _num(b.get("hold"))


def occupied(b):
    return max(block_duration(b), MIN_SHOWN)


def block_end(b):
    return _num(b.get("start")) + block_duration(b)


def sequence_length(seq):
    return max((block_end(b) for lane in seq["lanes"] for b in lane["blocks"]), default=0.0)


def all_blocks(seq):
    return [(li, b) for li, lane in enumerate(seq["lanes"]) for b in lane["blocks"]]


def find_block(seq, bid):
    for li, b in all_blocks(seq):
        if b.get("id") == bid:
            return li, b
    return None, None


def next_id(seq):
    used = {b.get("id") for _, b in all_blocks(seq)}
    n = 1
    while f"b{n}" in used:
        n += 1
    return f"b{n}"


def overlaps(lane, start, length, ignore_id=None):
    end = start + max(length, MIN_SHOWN)
    for o in lane["blocks"]:
        if o.get("id") == ignore_id:
            continue
        s = _num(o.get("start"))
        if start < s + occupied(o) - 1e-9 and s < end - 1e-9:
            return True
    return False


def free_start(lane, start, length, ignore_id=None):
    """The start nearest to `start` (not before 0) where a block of `length` seconds fits into the lane."""
    length = max(length, MIN_SHOWN)
    start = max(0.0, start)
    if not overlaps(lane, start, length, ignore_id):
        return start
    cands = [0.0]
    for o in lane["blocks"]:
        if o.get("id") == ignore_id:
            continue
        s = _num(o.get("start"))
        cands += [s + occupied(o), s - length]
    cands = [c for c in cands if c >= 0 and not overlaps(lane, c, length, ignore_id)]
    return min(cands, key=lambda c: abs(c - start)) if cands else start


def normalize(seq):
    """Makes a sequence read from a file safe to use: known block types, numbers in range, unique ids, at least one lane."""
    out = new_sequence()
    out["lanes"] = []
    used = set()
    for lane in (seq.get("lanes") if isinstance(seq, dict) and isinstance(seq.get("lanes"), list) else []):
        if not isinstance(lane, dict):
            continue
        blocks = []
        for b in (lane.get("blocks") if isinstance(lane.get("blocks"), list) else []):
            if not isinstance(b, dict) or b.get("type") not in BLOCK_TYPES:
                continue
            nb = {"type": b["type"], "start": _num(b.get("start")), "hold": _num(b.get("hold")),
                  "name": str(b.get("name", ""))[:120]}
            if b["type"] != "pause":
                nb["fade"] = _num(b.get("fade"))
            if b["type"] == "scene":
                nb["steps"] = [s for s in (b.get("steps") or []) if isinstance(s, dict) and isinstance(s.get("url"), str)
                               and not s["url"].lower().startswith("noop://")]
                if isinstance(b.get("source"), dict):
                    nb["source"] = {k: str(v) for k, v in b["source"].items()}
            bid = str(b.get("id") or "")
            if not bid or bid in used:
                bid = ""
            nb["id"] = bid
            blocks.append(nb)
            used.add(bid)
        out["lanes"].append({"name": str(lane.get("name") or f"Lane {len(out['lanes']) + 1}")[:60], "blocks": blocks})
    if not out["lanes"]:
        out["lanes"] = new_sequence()["lanes"]
    for _, b in all_blocks(out):                          # give every block an id
        if not b["id"]:
            b["id"] = next_id(out)
    return out


# =====================================================================================================
#  Looking into steps
# =====================================================================================================
def _is_note(step):
    return str(step.get("url", "")).lower().startswith("noop://")


def strip_notes(steps):
    return [s for s in steps if isinstance(s, dict) and not _is_note(s)]


def step_ref(step):
    """What a step controls: ('v1', light id) | ('v2', v1 light id, uuid) | ('room', room id) | ('tw', device id) | None."""
    url = step.get("url", "")
    if not isinstance(url, str):
        return None
    if TW and TW.device_from_url(url):
        return ("tw", TW.device_from_url(url))
    sc = L._parse_scene_step(step)
    if sc:
        return ("room", sc["room"])
    fx = L._parse_fx_step(step)
    if fx:
        return ("v2", fx["light"], fx["uuid"])
    m = L._LIGHT_URL.match(url)
    if m:
        return ("v1", m.group(1))
    m = _GROUP_ACTION.search(url)
    if m:
        return ("room", m.group(1))
    return None


def script_length(steps):
    """How long a script runs, as far as its own timing says (0 for a script without waits)."""
    t = longest = 0.0
    for s in strip_notes(steps):
        at = s.get("at")
        here = float(at) if isinstance(at, (int, float)) else t
        longest = max(longest, here)
        d = s.get("delay")
        t = here + (float(d) if isinstance(d, (int, float)) and d > 0 else 0.0)
        longest = max(longest, t)
    return longest


def summarize(steps):
    """A few facts about a script for the library list: colours, number of lights, effects, scenes ..."""
    colors, refs = [], set()
    info = {"twinkly": False, "effects": False, "scenes": 0, "sequence": False}
    for s in steps:
        if not isinstance(s, dict):
            continue
        d = s.get("designer")
        if _is_note(s):
            info["sequence"] = info["sequence"] or (isinstance(d, dict) and "sequence" in d)
            continue
        ref = step_ref(s)
        if ref:
            refs.add(ref[:2])
        rgb = None
        if ref and ref[0] == "room":
            info["scenes"] += 1
        elif ref and ref[0] == "tw":
            info["twinkly"] = True
            body = s.get("body") if isinstance(s.get("body"), dict) else {}
            if isinstance(body.get("color"), list) and len(body["color"]) == 3:
                rgb = tuple(int(c) for c in body["color"])
            info["effects"] = info["effects"] or body.get("mode") == "effect"
        elif ref and ref[0] == "v2":
            info["effects"] = True
            rgb = L.body_to_rgb((d or {}).get("body") or {}) if isinstance(d, dict) else None
        elif ref:
            body = s.get("body") if isinstance(s.get("body"), dict) else {}
            rgb = L.body_to_rgb(body) if body.get("on") is not False else None
        if rgb and rgb not in colors and len(colors) < 6:
            colors.append(rgb)
    info.update(lights=len(refs), colors=colors, length=script_length(steps))
    return info


# =====================================================================================================
#  Library of scripts
# =====================================================================================================
def scan_library(folder):
    """[{'name': 'Tavern/Evening', 'path': ...}] for every .json file below `folder` (any depth), A-Z."""
    out = []
    if not folder or not os.path.isdir(folder):
        return out
    base = os.path.abspath(folder)
    for dirpath, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for f in sorted(files, key=str.lower):
            if f.lower().endswith(".json") and not f.startswith("."):
                full = os.path.join(dirpath, f)
                rel = os.path.relpath(full, base)[:-5].replace(os.sep, "/")
                out.append({"name": rel, "path": full})
    out.sort(key=lambda e: e["name"].lower())
    return out


def filter_items(items, query):
    words = [w for w in str(query or "").lower().split() if w]
    return [e for e in items if all(w in e["name"].lower() for w in words)]


def read_script(path):
    """The steps of a script file (raises lights.ScriptError with a readable text)."""
    return L.load_script(path)


# =====================================================================================================
#  New blocks
# =====================================================================================================
def make_scene_block(seq, name, steps, source, start=0.0, fade=1.0, hold=None):
    steps = strip_notes(steps)
    if hold is None:
        hold = max(5.0, script_length(steps))
    return {"id": next_id(seq), "type": "scene", "start": _num(start), "fade": _num(fade), "hold": _num(hold),
            "name": name, "source": dict(source or {}), "steps": copy.deepcopy(steps)}


def make_pause_block(seq, start=0.0, hold=5.0):
    return {"id": next_id(seq), "type": "pause", "start": _num(start), "hold": _num(hold), "name": "Pause"}


def make_blackout_block(seq, start=0.0, fade=3.0):
    return {"id": next_id(seq), "type": "blackout", "start": _num(start), "fade": _num(fade), "hold": 0.0,
            "name": "Fade to black"}


# =====================================================================================================
#  Compiling the timeline into steps
# =====================================================================================================
def retime(step, fade):
    """A copy of the step whose fade is `fade` seconds (Hue lights, effects and room scenes; others stay as they are)."""
    st = copy.deepcopy(step)
    body, url = st.get("body"), st.get("url", "")
    if fade is None or not isinstance(body, dict) or not isinstance(url, str):
        return st
    ms = int(L.clamp(round(float(fade) * 1000), 0, 6_000_000))
    if L._LIGHT_URL.match(url) or _GROUP_ACTION.search(url):
        body["transitiontime"] = int(L.clamp(round(float(fade) * 10), 0, 65535))
    elif L._FX_URL.match(url):
        body["dynamics"] = {"duration": ms}
    elif L._SCENE_URL.match(url):
        recall = body.get("recall")
        if isinstance(recall, dict) and recall.get("action") == "active":
            if ms > 0:
                recall["duration"] = ms
            else:
                recall.pop("duration", None)
    return st


def _hue2_headers():
    return {"hue-application-key": "{HUEKEY}"}


def _blackout_steps(refs, fade):
    """[(seconds after the block start, step)] that switch the given lights off over `fade` seconds."""
    tt = int(L.clamp(round(fade * 10), 0, 65535))
    ms = int(L.clamp(round(fade * 1000), 0, 6_000_000))
    lights, rooms, tws = {}, [], []
    for r in refs:
        if r[0] == "room" and r[1] not in rooms:
            rooms.append(r[1])
        elif r[0] == "tw" and r[1] not in tws:
            tws.append(r[1])
        elif r[0] in ("v1", "v2"):
            if r[0] == "v2" or r[1] not in lights:
                lights[r[1]] = r
    out = []
    for gid in rooms:
        out.append((0.0, {"label": "Fade to black", "method": "PUT", "url": "{HUE}/groups/%s/action" % gid,
                          "body": {"on": False, "transitiontime": tt}}))
    for lid, r in sorted(lights.items(), key=lambda kv: (len(kv[0]), kv[0])):
        if r[0] == "v2":
            out.append((0.0, {"label": "Fade to black", "method": "PUT", "url": "{HUE2}/light/%s" % r[2],
                              "headers": _hue2_headers(), "body": {"on": {"on": False}, "dynamics": {"duration": ms}}}))
        else:
            out.append((0.0, {"label": "Fade to black", "method": "PUT", "url": "{HUE}/lights/%s/state" % lid,
                              "body": {"on": False, "transitiontime": tt}}))
    for dev in tws:                                   # Twinkly cannot fade: off when the others are dark
        out.append((fade, {"label": "Fade to black", "method": "TWINKLY", "url": "twinkly://" + dev, "body": {"mode": "off"}}))
    return out


def _block_events(lane_index, lane, b):
    """[(at, step)] of one block, `at` = seconds from the start of the whole sequence."""
    start = _num(b.get("start"))
    out = []
    if b["type"] == "scene":
        t = 0.0
        for s in strip_notes(b.get("steps") or []):
            at = s.get("at")
            here = float(at) if isinstance(at, (int, float)) and at >= 0 else t
            d = s.get("delay")
            t = here + (float(d) if isinstance(d, (int, float)) and d > 0 else 0.0)
            st = retime(s, _num(b.get("fade")))
            st.pop("delay", None)
            st.pop("at", None)
            out.append((start + here, st))
    elif b["type"] == "blackout":
        refs = []
        for o in lane["blocks"]:
            if o["type"] == "scene" and _num(o.get("start")) < start:
                refs += [r for r in (step_ref(s) for s in strip_notes(o.get("steps") or [])) if r]
        for off, st in _blackout_steps(refs, _num(b.get("fade"))):
            out.append((start + off, st))
    return out


def _chase_key(step):
    ref = step_ref(step)
    if ref and ref[0] == "room" and L._parse_scene_step(step):
        return ("room", ref[1])
    return ("url", step.get("url"))


def compile_steps(seq, start_at=0.0):
    """The sequence as a list of steps with "at" times. start_at > 0: from that moment on, preceded by the steps that
    bring the lights to the look they have at that moment (without fades). Returns (steps, chase_count)."""
    events = []
    for li, lane in enumerate(seq["lanes"]):
        for bi, b in enumerate(sorted(lane["blocks"], key=lambda x: _num(x.get("start")))):
            for k, (at, st) in enumerate(_block_events(li, lane, b)):
                events.append((round(at, 3), li, bi, k, st))
    events.sort(key=lambda e: e[:4])
    start_at = max(0.0, float(start_at))
    chase, future = [], []
    for at, li, bi, k, st in events:
        (chase if at < start_at - 1e-9 else future).append((at, st))
    kept = {}                                          # one step per light: the latest one before the playhead
    for n, (at, st) in enumerate(chase):
        kept[_chase_key(st)] = (n, retime(st, 0))
    chase_steps = [st for _, st in sorted(kept.values(), key=lambda t: t[0])]
    out = [dict(st) for st in chase_steps]
    for at, st in future:
        st = dict(st)
        rel = round(at - start_at, 3)
        if rel > 0:
            st["at"] = rel
        out.append(st)
    return _with_effect_stops(out), len(chase_steps)


def _with_effect_stops(steps):
    """A plain light command on a light that still plays an effect first needs the effect stopped (same as the designer)."""
    playing, out = {}, []
    for st in steps:
        ref = step_ref(st)
        if ref and ref[0] == "v2":
            playing[ref[1]] = ref[2]
        elif ref and ref[0] == "v1" and ref[1] in playing:
            stop = {"label": "Stop effect", "method": "PUT", "url": "{HUE2}/light/%s" % playing.pop(ref[1]),
                    "headers": _hue2_headers(), "body": dict(L.STOP_EFFECT)}
            if "at" in st:
                stop["at"] = st["at"]
            out.append(stop)
        out.append(st)
    return out


# =====================================================================================================
#  Sequence <-> script file
# =====================================================================================================
def to_script(seq):
    """The steps to write into a script file: the sequence note first, then the timed requests."""
    steps, _ = compile_steps(seq, 0.0)
    note = {"label": "Sequence (open it in the Sequencer to edit)", "method": "NOOP", "url": META_URL,
            "designer": {"sequence": copy.deepcopy(seq)}}
    return [note] + steps


def from_script(steps):
    """The sequence stored in a script, or None if the script was not made by the Sequencer."""
    for s in steps or []:
        if isinstance(s, dict) and _is_note(s) and isinstance(s.get("designer"), dict) \
                and isinstance(s["designer"].get("sequence"), dict):
            return normalize(s["designer"]["sequence"])
    return None


# =====================================================================================================
#  Playing
# =====================================================================================================
class SequencePlayer:
    """Plays a sequence on a helper thread. The window asks position() / playing / error from a timer."""

    def __init__(self, get_cfg):
        self.get_cfg = get_cfg
        self._cancel = threading.Event()
        self._gen = 0
        self._lock = threading.RLock()
        self._t_launch = None
        self._start_at = 0.0
        self.playing = False
        self.error = ""
        self.sent = 0
        self._length = 0.0

    def position(self):
        with self._lock:
            if self.playing and self._t_launch is not None:
                return min(self._length, self._start_at + (time.monotonic() - self._t_launch))
            return self._start_at

    def play(self, seq, start_at=0.0):
        self.stop()
        seq = copy.deepcopy(seq)
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._cancel = cancel = threading.Event()
            self._start_at = max(0.0, float(start_at))
            self._t_launch = None
            self._length = sequence_length(seq)
            self.playing = True
            self.error = ""
            self.sent = 0
        cfg = json.loads(json.dumps(self.get_cfg() or {}))
        threading.Thread(target=self._run, args=(gen, cancel, seq, self._start_at, cfg), name="sequence", daemon=True).start()

    def _run(self, gen, cancel, seq, start_at, cfg):
        err = ""
        try:
            steps, n_chase = compile_steps(seq, start_at)
            sent = 0
            if n_chase:                                 # first bring the lights to how they look at the playhead
                sent += L.run_steps(steps[:n_chase], cfg, cancel)
            with self._lock:
                if gen == self._gen:
                    self._t_launch = time.monotonic()
            sent += L.run_steps(steps[n_chase:], cfg, cancel)
            if not cancel.is_set():                     # the last block may still be holding
                L._sleep_until(self._t_launch + max(0.0, self._length - start_at), cancel)
            with self._lock:
                if gen == self._gen:
                    self.sent = sent
        except L.ScriptError as e:
            err = str(e)
        except Exception as e:
            err = L.redact(e, cfg)
        with self._lock:
            if gen != self._gen:
                return
            if err:
                self.error = err
            if not cancel.is_set():
                self._start_at = self._length if not err else self.position()
            self.playing = False

    def pause(self):
        """Stops where it is and returns that position (play() from there carries on)."""
        pos = self.position()
        self.stop()
        with self._lock:
            self._start_at = pos
        return pos

    def stop(self):
        with self._lock:
            pos = self.position() if self.playing else self._start_at
            self._cancel.set()
            self._gen += 1
            self.playing = False
            self._start_at = pos
