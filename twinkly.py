"""
✨ Twinkly lights for the Astratera Light Designer and for scripts.

Twinkly has no official interface; this uses the local one that the Twinkly app itself uses (documented by the
XLED project). Everything here is plain Python without Qt, so scripts can run without the Light Designer.

  discover()            find Twinkly lights on the network (UDP broadcast)
  Twinkly(host)         one set of lights: login (renewed automatically), read, command
  list_effects()        built-in effects + the effects uploaded with the Twinkly app, each with a fingerprint
  match_effect()        finds a saved effect again after the list in the lights changed
  apply_command()       the one place that turns a command dict into requests
  run_step()            runs one script step ("twinkly://<device id>")
  TwinklyLive           background sender for the live preview in the designer

A command is a small dict, the same in scripts and in the designer:
  {"mode": "off"}
  {"mode": "color",  "brightness": 1..100, "color": [r, g, b]}
  {"mode": "effect", "brightness": 1..100, "effect": {"kind": "builtin"|"movie", "unique_id": "...", "name": "...",
                                                       "frames": 80, "fps": 15}}
"""
import base64
import json
import logging
import os
import socket
import threading
import time
import urllib.error
import urllib.request

DISCOVERY_PORT = 5555
URL_PREFIX = "twinkly://"


class TwinklyError(Exception):
    """Something a person can understand and fix. Contains no login token."""


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def device_from_url(url):
    """'twinkly://Twinkly_6FB315' -> 'Twinkly_6FB315' (None for other urls)."""
    if isinstance(url, str) and url.lower().startswith(URL_PREFIX):
        return url[len(URL_PREFIX):].strip("/") or None
    return None


# ------------------------------------------------------------------------------------------------ discovery
def parse_discovery_reply(data, sender_ip=None):
    """Reply = 4 bytes IP (last octet first) + 'OK' + device id + 0x00."""
    if len(data) < 7 or data[4:6] != b"OK":
        return None
    ip = ".".join(str(b) for b in reversed(data[:4]))
    dev_id = data[6:].split(b"\x00")[0].decode("ascii", "replace")
    return {"ip": sender_ip or ip, "id": dev_id}


def _broadcast_addresses():
    out = ["255.255.255.255"]
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))                   # sends nothing; only asks which adapter would be used
        ip = s.getsockname()[0]
        s.close()
        parts = ip.split(".")
        if len(parts) == 4 and not ip.startswith("127."):
            out.append(".".join(parts[:3] + ["255"]))
    except OSError:
        pass
    return out


def discover(seconds=2.5, targets=None, port=DISCOVERY_PORT):
    """[{'ip','id'}] of Twinkly lights that answer within `seconds`. Never raises."""
    found = {}
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.3)
        for t in (targets or _broadcast_addresses()):
            try:
                sock.sendto(b"\x01discover", (t, port))
            except OSError as e:
                logging.info(f"Twinkly discovery: could not send to {t}: {e}")
        end = time.time() + seconds
        while time.time() < end:
            try:
                data, addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            info = parse_discovery_reply(data, addr[0])
            if info:
                found[info["id"]] = info
    except OSError as e:
        logging.info(f"Twinkly discovery not possible: {e}")
    finally:
        if sock:
            sock.close()
    return list(found.values())


def device_id_from_info(info):
    """The id discovery shows ('Twinkly_6FB315') from the device details: 'Twinkly_' + the last 3 bytes of its MAC."""
    mac = str((info or {}).get("mac") or "").replace(":", "").replace("-", "")
    return "Twinkly_" + mac[-6:].upper() if len(mac) >= 6 else None


# ------------------------------------------------------------------------------------------------ one set of lights
class Twinkly:
    def __init__(self, host, timeout=4.0):
        self.host = host
        self.base = f"http://{host}/xled/v1"
        self.timeout = timeout
        self.token = None

    def _request(self, method, path, body=None, auth=True):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if auth and self.token:
            req.add_header("X-Auth-Token", self.token)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                status, raw = r.status, r.read(300000)
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read(300000)
        except Exception as e:
            raise TwinklyError(f"The Twinkly lights at {self.host} did not answer ({e}).")
        text = raw.decode("utf-8", "replace")
        try:
            payload = json.loads(text) if text.strip() else None
        except ValueError:
            payload = text[:200]
        return status, payload

    def login(self):
        status, p = self._request("POST", "/login", {"challenge": base64.b64encode(os.urandom(32)).decode()}, auth=False)
        if not isinstance(p, dict) or not p.get("authentication_token"):
            raise TwinklyError(f"The Twinkly lights at {self.host} refused the login (HTTP {status}).")
        self.token = p["authentication_token"]
        status, p2 = self._request("POST", "/verify", {"challenge-response": p.get("challenge-response", "")})
        if not (isinstance(p2, dict) and p2.get("code") == 1000):
            self.token = None
            raise TwinklyError(f"The Twinkly lights at {self.host} did not accept the login (HTTP {status}).")

    def call(self, method, path, body=None, auth=True, _retry=True):
        """Returns the answer (dict). A refused login token is renewed once: the lights keep one login at a time,
        and the Twinkly app or Home Assistant may have taken it."""
        if auth and not self.token and path not in ("/login", "/verify"):
            self.login()
        status, payload = self._request(method, path, body, auth)
        if status == 401 and auth and _retry and path not in ("/login", "/verify"):
            self.login()
            return self.call(method, path, body, auth, _retry=False)
        return status, payload

    def get(self, path, optional=False):
        status, p = self.call("GET", path)
        if status == 200 and isinstance(p, dict) and p.get("code", 1000) == 1000:
            return p
        if optional:
            return None
        raise TwinklyError(f"The Twinkly lights refused to tell {path} (HTTP {status}).")

    def post(self, path, body):
        status, p = self.call("POST", path, body)
        if status == 200 and isinstance(p, dict) and p.get("code") == 1000:
            return p
        raise TwinklyError(f"The Twinkly lights refused a command ({path}: HTTP {status}"
                           + (f", code {p.get('code')}" if isinstance(p, dict) and "code" in p else "") + ").")

    # ---- reading
    def info(self):
        status, p = self.call("GET", "/gestalt", auth=False)
        return p if status == 200 and isinstance(p, dict) else {}

    def read_state(self):
        """{'mode','brightness'(0-100),'color'(r,g,b),'movie_id','effect_id'}; missing things are None."""
        mode = (self.get("/led/mode", optional=True) or {}).get("mode")
        bri = (self.get("/led/out/brightness", optional=True) or {}).get("value")
        col = self.get("/led/color", optional=True) or {}
        rgb = (col["red"], col["green"], col["blue"]) if all(k in col for k in ("red", "green", "blue")) else None
        movie = (self.get("/movies/current", optional=True) or {}).get("id")
        eff = self.get("/led/effects/current", optional=True) or {}
        return {"mode": mode, "brightness": bri, "color": rgb, "movie_id": movie,
                "effect_id": eff.get("effect_id", eff.get("preset_id"))}

    def list_effects(self, names=None):
        """Built-in effects first, then the uploaded ones, as
        [{'key': unique_id, 'kind': 'builtin'|'movie', 'id': int, 'name': str, 'frames': int|None, 'fps': int|None}]."""
        names = names or {}
        out = []
        eff = self.get("/led/effects", optional=True) or {}
        uids = eff.get("unique_ids")
        if not isinstance(uids, list):
            uids = [f"builtin-{i}" for i in range(int(eff.get("effects_number") or 0))]
        for i, uid in enumerate(uids):
            out.append({"key": str(uid), "kind": "builtin", "id": i, "name": names.get(str(uid)) or f"Built-in {i + 1}",
                        "frames": None, "fps": None})
        mv = self.get("/movies", optional=True) or {}
        for m in mv.get("movies") or []:
            if isinstance(m, dict) and "id" in m:
                uid = str(m.get("unique_id") or f"movie-{m['id']}")
                out.append({"key": uid, "kind": "movie", "id": m["id"], "name": str(m.get("name") or f"Effect {m['id']}"),
                            "frames": m.get("frames_number"), "fps": m.get("fps")})
        return out

    def storage(self):
        mv = self.get("/movies", optional=True) or {}
        return {k: mv[k] for k in ("available_frames", "max_capacity", "max") if k in mv}


# ------------------------------------------------------------------------------------------------ effects: finding them again
def effect_fingerprint(entry):
    """What a script stores about an effect, so it can be found again."""
    return {"kind": entry["kind"], "unique_id": entry["key"], "name": entry["name"],
            "frames": entry.get("frames"), "fps": entry.get("fps")}


def match_effect(saved, available):
    """Finds a saved effect among the effects the lights have now. Returns (entry, how) or (None, reason).
      1. same unique id (the lights' own id for it; survives other effects being added or removed)
      2. same name and same length (frames + fps), when the unique id changed (e.g. uploaded again)
      3. same name, if only one effect has that name
    The position number is never used: it shifts whenever the list changes. Built-in effects have no names
    of their own, so they match by unique id only."""
    if not isinstance(saved, dict):
        return None, "no effect saved"
    kind = saved.get("kind", "movie")
    pool = [e for e in available if e["kind"] == kind]
    uid = str(saved.get("unique_id") or "").casefold()
    if uid:
        for e in pool:
            if e["key"].casefold() == uid:
                return e, "id"
    if kind == "builtin":
        return None, "this built-in effect is not on the lights"
    name = str(saved.get("name") or "").strip().casefold()
    if not name:
        return None, "no name to look for"
    same = [e for e in pool if e["name"].strip().casefold() == name]
    if not same:
        return None, f"no effect called '{saved.get('name')}' on the lights"
    if saved.get("frames") is not None and saved.get("fps") is not None:
        shaped = [e for e in same if e.get("frames") == saved["frames"] and e.get("fps") == saved["fps"]]
        if len(shaped) == 1:
            return shaped[0], "name and length"
        if len(shaped) > 1:
            return None, f"several effects called '{saved.get('name')}' look the same"
    if len(same) == 1:
        return same[0], "name"
    return None, f"several effects are called '{saved.get('name')}'"


# ------------------------------------------------------------------------------------------------ commands
def apply_command(client, cmd, effects=None):
    """Sends one command. `effects` = client.list_effects() (looked up when needed and not given).
    Returns how a saved effect was found ('id', 'name and length', 'name') or None."""
    if not isinstance(cmd, dict):
        raise TwinklyError("A Twinkly step needs a command.")
    mode = cmd.get("mode")
    if mode == "off":
        client.post("/led/mode", {"mode": "off"})
        return None
    if mode not in ("color", "effect"):
        raise TwinklyError(f"Unknown Twinkly command '{mode}'.")
    how = None
    entry = None
    if mode == "effect":                                  # find the effect first: fail before touching the lights
        entry, how = match_effect(cmd.get("effect"), effects if effects is not None else client.list_effects())
        if entry is None:
            name = (cmd.get("effect") or {}).get("name") or "?"
            raise TwinklyError(f"The effect '{name}' is not on your Twinkly lights any more ({how}). "
                               "It may have been deleted in the Twinkly app: upload it again or choose another one.")
    bri = cmd.get("brightness")
    if isinstance(bri, (int, float)):
        client.post("/led/out/brightness", {"mode": "enabled", "type": "A", "value": int(clamp(round(bri), 0, 100))})
    if mode == "color":
        r, g, b = [int(clamp(int(v), 0, 255)) for v in (cmd.get("color") or (255, 255, 255))]
        client.post("/led/mode", {"mode": "color"})
        client.post("/led/color", {"red": r, "green": g, "blue": b})
    elif entry["kind"] == "builtin":
        client.post("/led/mode", {"mode": "effect", "effect_id": entry["id"]})
    else:
        client.post("/movies/current", {"id": entry["id"]})
        client.post("/led/mode", {"mode": "movie"})
    return how


def restore_state(client, state):
    """Puts the lights back as read_state() saw them."""
    if not isinstance(state, dict):
        return
    if state.get("movie_id") is not None:
        try:
            client.post("/movies/current", {"id": state["movie_id"]})
        except TwinklyError:
            pass
    if state.get("brightness") is not None:
        client.post("/led/out/brightness", {"mode": "enabled", "type": "A", "value": int(state["brightness"])})
    if state.get("color"):
        client.post("/led/mode", {"mode": "color"})
        r, g, b = state["color"]
        client.post("/led/color", {"red": r, "green": g, "blue": b})
    mode = state.get("mode")
    if mode == "effect" and state.get("effect_id") is not None:
        client.post("/led/mode", {"mode": "effect", "effect_id": state["effect_id"]})
    elif mode:
        client.post("/led/mode", {"mode": mode})


# ------------------------------------------------------------------------------------------------ finding the device again
def connect(device_id, ip, timeout=4.0, rediscover=True):
    """Logged-in client for a device. If it does not answer at `ip` (its address may have changed), the network is
    searched for its id. Returns (client, ip_used)."""
    tried = []
    if ip:
        tried.append(ip)
        try:
            c = Twinkly(ip, timeout)
            c.login()
            return c, ip
        except TwinklyError as e:
            err = e
    else:
        err = TwinklyError("No address known.")
    if rediscover:
        for d in discover(2.5):
            if d["id"] == device_id and d["ip"] not in tried:
                c = Twinkly(d["ip"], timeout)
                c.login()
                return c, d["ip"]
    raise TwinklyError(f"Could not reach the Twinkly lights '{device_id}': {err}")


def run_step(step, lights_cfg, cancel=None, timeout=4.0):
    """Runs one script step {'url': 'twinkly://<device id>', 'body': <command>}."""
    dev = device_from_url(step.get("url"))
    if not dev:
        raise TwinklyError("This Twinkly step has no device.")
    tw = (lights_cfg or {}).get("twinkly") or {}
    known = (tw.get("devices") or {}).get(dev) or {}
    if not tw.get("devices"):
        raise TwinklyError("This script uses Twinkly lights, but none is set up on this PC. "
                           "Open the 💡 Light Designer and connect your Twinkly first.")
    client, _ip = connect(dev, known.get("ip"), timeout)
    cmd = step.get("body")
    effects = client.list_effects(tw.get("names")) if isinstance(cmd, dict) and cmd.get("mode") == "effect" else None
    apply_command(client, cmd, effects)


# ------------------------------------------------------------------------------------------------ live preview
class TwinklyLive:
    """submit(device, command) returns at once; a helper thread sends the newest command per device.
    Mirrors lights.LiveSender, so the designer treats both the same way."""

    def __init__(self, gap=0.2, on_error=None):
        self.clients = {}                 # device id -> logged-in Twinkly
        self.effects = {}                 # device id -> list_effects() result
        self.gap, self.on_error = gap, on_error
        self._pending = {}
        self._order = []
        self._cv = threading.Condition()
        self._stop = False
        self._busy = False
        self._last_error = None
        self._thread = threading.Thread(target=self._loop, name="twinkly-live", daemon=True)
        self._thread.start()

    def submit(self, device, cmd):
        with self._cv:
            if device not in self._pending:
                self._order.append(device)
            self._pending[device] = ("cmd", dict(cmd))
            self._cv.notify()

    def submit_restore(self, device, state):
        with self._cv:
            if device not in self._pending:
                self._order.append(device)
            self._pending[device] = ("restore", dict(state))
            self._cv.notify()

    def wait_idle(self, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end:
            with self._cv:
                if not self._pending and not self._busy:
                    return True
            time.sleep(0.01)
        return False

    def stop(self):
        with self._cv:
            self._stop = True
            self._pending.clear()
            self._order.clear()
            self._cv.notify()

    def _loop(self):
        while True:
            with self._cv:
                while not self._pending and not self._stop:
                    self._cv.wait()
                if self._stop:
                    return
                dev = self._order.pop(0)
                kind, payload = self._pending.pop(dev)
                self._busy = True
            try:
                client = self.clients.get(dev)
                if client is None:
                    raise TwinklyError(f"The Twinkly lights '{dev}' are not connected.")
                if kind == "restore":
                    restore_state(client, payload)
                else:
                    apply_command(client, payload, self.effects.get(dev))
                self._last_error = None
            except Exception as e:
                msg = str(e)
                if msg != self._last_error:
                    self._last_error = msg
                    if self.on_error:
                        try:
                            self.on_error(msg)
                        except Exception:
                            pass
            finally:
                with self._cv:
                    self._busy = False
            time.sleep(self.gap)
