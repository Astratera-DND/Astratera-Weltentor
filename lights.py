"""
Scripts and smart lights (no window code in here, so it can be tested on its own).

A script is a small .json file: a list of web requests that are sent one after another.

    [
      {"label": "Kitchen lamp", "method": "PUT",
       "url": "{HUE}/lights/1/state", "body": {"on": true, "bri": 120, "hue": 8000},
       "delay": 0.5}
    ]

  url      the address. "{HUE}" is replaced by the Hue bridge of THIS computer (address + key are stored in
           director_config.json, never inside a script), so scripts can be shared and survive a new bridge address.
           Old scripts with a full address keep working exactly as before.
  method   PUT (default), POST, GET ...
  body     optional JSON that is sent along
  headers  optional extra headers, e.g. {"Authorization": "Bearer ..."}
  delay    optional seconds to wait AFTER this request (for sequences, at most 60)
  at       optional: wait until this many seconds after the START of the script before sending this request
           (the Sequencer writes its timeline like this, so several lanes can run side by side without drifting)
  label    optional note for humans, ignored when running

Light EFFECTS (candle, fire, prism ...) use the newer Hue interface. Such a step looks like this:

      {"label": "Torch", "method": "PUT", "url": "{HUE2}/light/<id of the light>",
       "headers": {"hue-application-key": "{HUEKEY}"},
       "body": {"on": {"on": true}, "effects_v2": {"action": {"effect": "candle", "parameters": {"speed": 0.4}}}},
       "designer": {...}}

  {HUE2}   the newer interface of the paired bridge (needs https), {HUEKEY} the key of THIS computer.
  designer what the Light Designer needs to edit the step again, ignored when running.
"""
import colorsys
import json
import logging
import math
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request

try:                                    # Twinkly support lives in its own file next to this one
    import twinkly as TW
except Exception as _tw_err:            # a missing file must not break Hue scripts
    TW = None
    logging.info(f"twinkly.py not available: {_tw_err}")

MAX_DELAY = 60.0
HUE_GAP = 0.1            # seconds between two Hue light commands (the bridge drops commands sent faster than ~10/s)


class ScriptError(Exception):
    """Something a person can understand and fix. The message never contains a key."""


def hue_base(lights_cfg):
    """'https://192.168.1.20/api/KEY' for the paired bridge, or None.
    New Hue firmware only speaks HTTPS; older bridges answer plain http (stored as "scheme" in the config)."""
    hue = (lights_cfg or {}).get("hue") or {}
    ip, key = hue.get("ip"), hue.get("key")
    if ip and key:
        scheme = "https" if hue.get("scheme") == "https" else "http"
        return f"{scheme}://{ip}/api/{key}"
    return None


def hue_base2(lights_cfg):
    """'https://192.168.1.20/clip/v2/resource' (the newer interface, used for light effects), or None.
    The newer interface only answers on https, so a bridge that is only reachable by http cannot do effects."""
    hue = (lights_cfg or {}).get("hue") or {}
    if hue.get("ip") and hue.get("key") and hue.get("scheme") == "https":
        return f"https://{hue['ip']}/clip/v2/resource"
    return None


# The bridge has a self-signed certificate. On a home network we accept it, but ONLY for the paired bridge.
_UNVERIFIED = ssl.create_default_context()
_UNVERIFIED.check_hostname = False
_UNVERIFIED.verify_mode = ssl.CERT_NONE


def _context_for(url, lights_cfg):
    if not url.lower().startswith("https://"):
        return None
    ip = ((lights_cfg or {}).get("hue") or {}).get("ip")
    if ip and url.lower().startswith(f"https://{ip}/".lower()):
        return _UNVERIFIED
    return None


def resolve_text(text, lights_cfg):
    if not isinstance(text, str) or not any(t in text for t in ("{HUE}", "{HUE2}", "{HUEKEY}")):
        return text
    base = hue_base(lights_cfg)
    if not base:
        raise ScriptError("This script talks to a Hue bridge, but none is set up on this PC. "
                          "Open the 💡 Light Designer and connect your bridge first.")
    if "{HUE2}" in text:
        base2 = hue_base2(lights_cfg)
        if not base2:
            raise ScriptError("This script uses light effects, which need the bridge to answer on https. "
                              "Open the 💡 Light Designer and connect the bridge again.")
        text = text.replace("{HUE2}", base2)
    if "{HUEKEY}" in text:
        text = text.replace("{HUEKEY}", str(((lights_cfg or {}).get("hue") or {}).get("key") or ""))
    return text.replace("{HUE}", base)


def redact(message, lights_cfg):
    """Remove the bridge key from anything that is shown on screen or written to a log."""
    msg = str(message)
    key = ((lights_cfg or {}).get("hue") or {}).get("key")
    if key:
        msg = msg.replace(key, "***")
    return re.sub(r"(/api/)[0-9A-Za-z_\-]{20,}", r"\1***", msg)


def load_script(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise ScriptError("The script file is missing.")
    except Exception as e:
        raise ScriptError(f"The script is not valid JSON: {e}")
    if not isinstance(data, list):
        raise ScriptError("A script must be a list of requests: [ {...}, {...} ]")
    for i, step in enumerate(data, 1):
        if not isinstance(step, dict) or not isinstance(step.get("url"), str):
            raise ScriptError(f"Request {i} has no \"url\".")
    return data


def _check_hue_answer(raw):
    """The bridge answers 200 even when a command fails; the failure is in the body."""
    try:
        answer = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return
    if isinstance(answer, list):
        for item in answer:
            if isinstance(item, dict) and isinstance(item.get("error"), dict):
                raise ScriptError("The Hue bridge refused a command: "
                                  + str(item["error"].get("description", "unknown error")))
    elif isinstance(answer, dict) and isinstance(answer.get("errors"), list) and answer["errors"]:
        first = answer["errors"][0]
        raise ScriptError("The Hue bridge refused a command: "
                          + str(first.get("description", "unknown error") if isinstance(first, dict) else first))


def _sleep(seconds, cancel):
    end = time.time() + seconds
    while time.time() < end:
        if cancel is not None and cancel.is_set():
            return
        time.sleep(min(0.05, max(0.0, end - time.time())))


def _sleep_until(t_abs, cancel):
    """Waits (cancellable) until the monotonic time t_abs."""
    while True:
        left = t_abs - time.monotonic()
        if left <= 0 or (cancel is not None and cancel.is_set()):
            return
        time.sleep(min(0.05, left))


def run_script(path, lights_cfg=None, cancel=None, timeout=2.0, progress=None):
    """Runs one script file. Blocking: call it from a helper thread. Returns the number of requests sent.
    Raises ScriptError with a readable message (no keys in it) when something goes wrong."""
    return run_steps(load_script(path), lights_cfg, cancel, timeout, progress)


def run_steps(steps, lights_cfg=None, cancel=None, timeout=2.0, progress=None):
    """Runs a list of steps (what load_script returns). Same rules as run_script."""
    sent = 0
    last_was_light = False
    t0 = time.monotonic()
    for i, step in enumerate(steps, 1):
        if cancel is not None and cancel.is_set():
            break
        if str(step["url"]).lower().startswith("noop://"):              # notes for the editors (e.g. the sequence data)
            continue
        at = step.get("at")
        if isinstance(at, (int, float)) and at > 0:
            _sleep_until(t0 + float(at), cancel)
            if cancel is not None and cancel.is_set():
                break
            last_was_light = False
        if str(step["url"]).lower().startswith("twinkly://"):          # Twinkly lights: handled by twinkly.py
            if TW is None:
                raise ScriptError("This script uses Twinkly lights, but twinkly.py is missing next to the program.")
            try:
                TW.run_step(step, lights_cfg, cancel, timeout=max(timeout, 4.0))
            except TW.TwinklyError as e:
                raise ScriptError(f"Request {i} failed: {e}")
            sent += 1
            last_was_light = False
            if progress:
                try:
                    progress(i, len(steps))
                except Exception:
                    pass
            delay = step.get("delay")
            if isinstance(delay, (int, float)) and delay > 0:
                _sleep(min(float(delay), MAX_DELAY), cancel)
            continue
        url = resolve_text(step["url"], lights_cfg)
        method = str(step.get("method", "PUT")).upper()
        body = step.get("body")
        data = json.dumps(body).encode("utf-8") if body else None
        is_light = ("/lights/" in url or "/groups/" in url or "/clip/v2/resource/light/" in url
                    or "/clip/v2/resource/scene/" in url)
        if is_light and last_was_light:
            _sleep(HUE_GAP, cancel)
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        headers = step.get("headers")
        if isinstance(headers, dict):
            for k, v in headers.items():
                req.add_header(str(k), resolve_text(str(v), lights_cfg))
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_context_for(url, lights_cfg)) as resp:
                raw = resp.read(65536)
        except urllib.error.HTTPError as e:
            raise ScriptError(f"Request {i} failed: HTTP {e.code} {e.reason}")
        except Exception as e:
            raise ScriptError(f"Request {i} failed: {redact(e, lights_cfg)}")
        _check_hue_answer(raw)
        sent += 1
        last_was_light = is_light
        if progress:
            try:
                progress(i, len(steps))
            except Exception:
                pass
        delay = step.get("delay")
        if isinstance(delay, (int, float)) and delay > 0:
            _sleep(min(float(delay), MAX_DELAY), cancel)
            last_was_light = False
    return sent


# =====================================================================================================
#  Hue bridge (API v1): find, pair, read, set
# =====================================================================================================
APP_NAME = "astratera_weltentor#dm"
LIGHT_TIMEOUT = 3.0


class LinkButtonNotPressed(ScriptError):
    pass


class Unauthorized(ScriptError):
    pass


def _hue_error(answer):
    """(type, description) of the first error in a bridge answer, or None."""
    if isinstance(answer, list):
        for item in answer:
            if isinstance(item, dict) and isinstance(item.get("error"), dict):
                e = item["error"]
                return e.get("type"), str(e.get("description", "unknown error"))
    return None


class HueClient:
    def __init__(self, ip, key=None, scheme="https", timeout=LIGHT_TIMEOUT):
        self.ip, self.key, self.scheme, self.timeout = ip, key, scheme, timeout

    def _open(self, method, path, body=None, headers=None):
        url = f"{self.scheme}://{self.ip}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        ctx = _UNVERIFIED if self.scheme == "https" else None
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=ctx) as resp:
                raw = resp.read(4 * 1024 * 1024)
        except urllib.error.HTTPError as e:
            raise ScriptError(f"The bridge answered HTTP {e.code} {e.reason}")
        except Exception as e:
            raise ScriptError(f"Cannot reach the bridge at {self.ip}: {redact(e, {'hue': {'key': self.key}})}")
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            raise ScriptError("The device at that address did not answer like a Hue bridge.")

    def _api(self, method, sub, body=None):
        if not self.key:
            raise Unauthorized("No bridge key yet. Connect the bridge first.")
        answer = self._open(method, f"/api/{self.key}{sub}", body)
        err = _hue_error(answer)
        if err:
            if err[0] == 1:
                raise Unauthorized("The bridge no longer accepts the saved key. Connect the bridge again.")
            raise ScriptError(f"The Hue bridge refused the request: {err[1]}")
        return answer

    def probe(self):
        """Finds out whether https or http works and returns {"name","bridgeid","scheme","ip"}. Raises ScriptError."""
        last = None
        for scheme in ("https", "http"):
            self.scheme = scheme
            try:
                cfg = self._open("GET", "/api/config")
            except ScriptError as e:
                last = e
                continue
            if isinstance(cfg, dict) and cfg.get("bridgeid"):
                return {"name": str(cfg.get("name", "Hue bridge")), "bridgeid": str(cfg["bridgeid"]),
                        "scheme": scheme, "ip": self.ip}
            last = ScriptError("The device at that address is not a Hue bridge.")
        raise last or ScriptError("Cannot reach the bridge.")

    def pair_once(self):
        """One pairing attempt. Returns the key, raises LinkButtonNotPressed until the button was pressed."""
        answer = self._open("POST", "/api", {"devicetype": APP_NAME})
        err = _hue_error(answer)
        if err:
            if err[0] == 101:
                raise LinkButtonNotPressed("Press the round link button on the bridge.")
            raise ScriptError(f"The Hue bridge refused pairing: {err[1]}")
        try:
            return answer[0]["success"]["username"]
        except Exception:
            raise ScriptError("Unexpected answer while pairing.")

    def pair(self, cancel=None, seconds=30, progress=None, interval=1.0):
        """Waits up to `seconds` for the link button. Returns the key."""
        end = time.time() + seconds
        while True:
            try:
                self.key = self.pair_once()
                return self.key
            except LinkButtonNotPressed:
                pass
            left = end - time.time()
            if progress:
                try:
                    progress(max(0, int(left)))
                except Exception:
                    pass
            if left <= 0:
                raise LinkButtonNotPressed("The link button was not pressed in time.")
            if cancel is not None and cancel.is_set():
                raise ScriptError("Pairing cancelled.")
            _sleep(min(interval, left), cancel)

    def lights(self):
        data = self._api("GET", "/lights")
        return data if isinstance(data, dict) else {}

    def groups(self):
        data = self._api("GET", "/groups")
        return data if isinstance(data, dict) else {}

    def set_light(self, light_id, body):
        return self._api("PUT", f"/lights/{light_id}/state", body)

    # ---- the newer interface (CLIP v2): only used for light effects
    def _api2(self, method, sub, body=None):
        if not self.key:
            raise Unauthorized("No bridge key yet. Connect the bridge first.")
        if self.scheme != "https":
            raise ScriptError("Light effects need the bridge to answer on https.")
        answer = self._open(method, f"/clip/v2/resource{sub}", body, {"hue-application-key": self.key})
        errors = answer.get("errors") if isinstance(answer, dict) else None
        if errors:
            first = errors[0]
            raise ScriptError("The Hue bridge refused the request: "
                              + str(first.get("description", "unknown error") if isinstance(first, dict) else first))
        return answer

    def effects_report(self):
        """What the bridge says about effects, per light number:
        {'7': {'uuid': '...', 'effects': [...], 'basic': [...]}}.
        'effects' = the newer effects (colour and speed can be set), 'basic' = the older effects (only a name).
        Lights without any effect are left out."""
        answer = self._api2("GET", "/light")
        items = answer.get("data", []) if isinstance(answer, dict) else []
        out = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            m = re.match(r"^/lights/(\d+)$", str(item.get("id_v1", "")))
            uuid = item.get("id")
            new = (((item.get("effects_v2") or {}).get("status") or {}).get("effect_values")) or []
            basic = (item.get("effects") or {}).get("effect_values") or (item.get("effects") or {}).get("status_values") or []
            new = effect_order([n for n in new if isinstance(n, str) and n != "no_effect"])
            basic = effect_order([n for n in basic if isinstance(n, str) and n != "no_effect"])
            if m and isinstance(uuid, str) and (new or basic):
                out[m.group(1)] = {"uuid": uuid, "effects": new, "basic": basic}
        return out

    def effects_map(self):
        """{'7': {'uuid': '...', 'effects': ['candle', 'fire', ...]}}, keyed by the light number used everywhere
        else in this program. Only lights that can play the newer effects are listed."""
        return {i: {"uuid": r["uuid"], "effects": r["effects"]} for i, r in self.effects_report().items() if r["effects"]}

    def set_light_v2(self, uuid, body):
        return self._api2("PUT", f"/light/{uuid}", body)

    def scenes_report(self):
        """The scenes of the Hue app, per room: [{'uuid','name','room','group','dynamic','auto_dynamic'}].
        'group' is the room's number in the older interface (the one the light list uses), or None if unknown.
        'dynamic' = the scene has a colour palette it can animate. Needs the newer interface."""
        rooms = {}
        for r in (self._api2("GET", "/room").get("data") or []):
            if isinstance(r, dict) and isinstance(r.get("id"), str):
                m = re.match(r"^/groups/(\d+)$", str(r.get("id_v1", "")))
                rooms[r["id"]] = {"name": str((r.get("metadata") or {}).get("name") or ""), "group": m.group(1) if m else None}
        out = []
        for sc in (self._api2("GET", "/scene").get("data") or []):
            if not isinstance(sc, dict) or not isinstance(sc.get("id"), str):
                continue
            grp = sc.get("group") or {}
            room = rooms.get(grp.get("rid"))
            if grp.get("rtype") != "room" or room is None:
                continue
            pal = sc.get("palette") if isinstance(sc.get("palette"), dict) else {}
            dynamic = any(isinstance(pal.get(k), list) and pal.get(k) for k in ("color", "color_temperature"))
            out.append({"uuid": sc["id"], "name": str((sc.get("metadata") or {}).get("name") or "Scene"),
                        "room": room["name"], "group": room["group"], "dynamic": dynamic,
                        "auto_dynamic": bool(sc.get("auto_dynamic"))})
        return out

    def put_scene_v2(self, uuid, body):
        return self._api2("PUT", f"/scene/{uuid}", body)


def client_from_config(lights_cfg):
    hue = (lights_cfg or {}).get("hue") or {}
    if not hue.get("ip"):
        return None
    return HueClient(hue["ip"], hue.get("key"), "https" if hue.get("scheme") == "https" else "http")


def ssdp_find(timeout=2.0, target=("239.255.255.250", 1900)):
    """Addresses of devices that answer the UPnP search like a Hue bridge."""
    found = []
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\n"
           "MX: 2\r\nST: upnp:rootdevice\r\n\r\n").encode()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(0.3)
        sock.sendto(msg, target)
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if b"hue-bridgeid" in data.lower() and addr[0] not in found:
                found.append(addr[0])
    except OSError as e:
        logging.info(f"SSDP search not possible: {e}")
    finally:
        sock.close()
    return found


def cloud_find(url="https://discovery.meethue.com", timeout=3.0):
    if not url:
        return []
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read(65536).decode("utf-8", "replace"))
        return [str(d["internalipaddress"]) for d in data if isinstance(d, dict) and d.get("internalipaddress")]
    except Exception as e:
        logging.info(f"Hue cloud discovery not available: {e}")
        return []


def discover(ssdp_target=("239.255.255.250", 1900), cloud_url="https://discovery.meethue.com", extra_ips=()):
    """Finds Hue bridges on the network. Returns a list of probe() results (empty if none)."""
    ips = []
    for ip in list(ssdp_find(2.0, ssdp_target)) + list(cloud_find(cloud_url)) + list(extra_ips):
        if ip not in ips:
            ips.append(ip)
    results, lock = [], threading.Lock()

    def check(ip):
        try:
            info = HueClient(ip, timeout=2.0).probe()
        except ScriptError:
            return
        with lock:
            results.append(info)

    threads = [threading.Thread(target=check, args=(ip,), daemon=True) for ip in ips]
    for t in threads:
        t.start()
    for t in threads:
        t.join(6)
    seen, out = set(), []
    for r in results:
        if r["bridgeid"] not in seen:
            seen.add(r["bridgeid"])
            out.append(r)
    return out


# =====================================================================================================
#  Colours and light states
# =====================================================================================================
CT_MIN, CT_MAX = 153, 500          # mired: 153 = cold daylight, 500 = candle light


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def rgb_to_hs(r, g, b):
    """0-255 RGB -> Hue 'hue' (0-65535) and 'sat' (0-254)."""
    h, s, _v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    return int(round(h * 65535)) % 65536, int(round(s * 254))


def hs_to_rgb(hue, sat):
    r, g, b = colorsys.hsv_to_rgb(clamp(hue, 0, 65535) / 65535.0, clamp(sat, 0, 254) / 254.0, 1.0)
    return int(round(r * 255)), int(round(g * 255)), int(round(b * 255))


def xy_to_rgb(x, y):
    if y <= 0:
        return 255, 255, 255
    Y = 1.0
    X, Z = (Y / y) * x, (Y / y) * (1 - x - y)
    r = X * 1.656492 - Y * 0.354851 - Z * 0.255038
    g = -X * 0.707196 + Y * 1.655397 + Z * 0.036152
    b = X * 0.051713 - Y * 0.121364 + Z * 1.011530
    r, g, b = max(r, 0.0), max(g, 0.0), max(b, 0.0)
    m = max(r, g, b)
    if m > 1:
        r, g, b = r / m, g / m, b / m

    def gamma(v):
        return 12.92 * v if v <= 0.0031308 else 1.055 * (v ** (1 / 2.4)) - 0.055
    return tuple(int(round(clamp(gamma(v), 0.0, 1.0) * 255)) for v in (r, g, b))


def ct_to_rgb(mired):
    kelvin = 1_000_000.0 / clamp(mired, CT_MIN, CT_MAX)
    t = kelvin / 100.0
    r = 255 if t <= 66 else 329.698727446 * ((t - 60) ** -0.1332047592)
    g = 99.4708025861 * math.log(t) - 161.1195681661 if t <= 66 else 288.1221695283 * ((t - 60) ** -0.0755148492)
    b = 255 if t >= 66 else (0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307)
    return tuple(int(clamp(round(v), 0, 255)) for v in (r, g, b))


def body_to_rgb(body):
    """Colour for a swatch from a light body/state, or None when the light is off."""
    if not isinstance(body, dict) or body.get("on") is False:
        return None
    try:
        mode = body.get("colormode")
        if (mode == "xy" or (mode is None and "xy" in body)) and isinstance(body.get("xy"), (list, tuple)):
            return xy_to_rgb(float(body["xy"][0]), float(body["xy"][1]))
        if (mode == "ct" or (mode is None and "ct" in body and "hue" not in body)) and "ct" in body:
            return ct_to_rgb(int(body["ct"]))
        if "hue" in body and "sat" in body:
            return hs_to_rgb(int(body["hue"]), int(body["sat"]))
    except Exception:
        pass
    return ct_to_rgb(366)                     # a plain dimmable lamp: warm white


def capabilities(state):
    """What a light can do, from the keys in its state: {'dim','ct','color'}."""
    state = state if isinstance(state, dict) else {}
    return {"dim": "bri" in state,
            "ct": "ct" in state,
            "color": "xy" in state or ("hue" in state and "sat" in state)}


def light_caps(light):
    """Capabilities of a light from the bridge ('type' and 'state'). The type wins, so a smart plug never shows
    brightness or colour even if its state lists more keys."""
    light = light if isinstance(light, dict) else {}
    caps = capabilities(light.get("state"))
    kind = str(light.get("type", "")).lower()
    if kind.startswith("twinkly"):                  # a string of RGB lights: dimmable, white tones (as RGB), colours
        return {"dim": True, "ct": True, "color": True}
    if "plug" in kind or "on/off" in kind or "switch" in kind or "outlet" in kind:
        return {"dim": False, "ct": False, "color": False}
    if "dimmable" in kind:
        caps["ct"] = caps["color"] = False
    elif "color temperature" in kind:
        caps["color"] = False
    return caps


def capture_body(state):
    """The exact current look of a light as a command that recreates it."""
    state = state if isinstance(state, dict) else {}
    if not state.get("on", False):
        return {"on": False}
    body = {"on": True}
    if "bri" in state:
        body["bri"] = int(clamp(int(state["bri"]), 1, 254))
    mode = state.get("colormode")
    if mode == "xy" and isinstance(state.get("xy"), list) and len(state["xy"]) == 2:
        body["xy"] = [round(float(state["xy"][0]), 4), round(float(state["xy"][1]), 4)]
    elif mode == "ct" and "ct" in state:
        body["ct"] = int(clamp(int(state["ct"]), CT_MIN, CT_MAX))
    elif mode == "hs" and "hue" in state and "sat" in state:
        body["hue"], body["sat"] = int(state["hue"]), int(state["sat"])
    return body


def make_body(mode, bri=254, ct=366, rgb=(255, 255, 255)):
    """Body for the editor choices 'off', 'white' or 'color'."""
    if mode == "off":
        return {"on": False}
    body = {"on": True, "bri": int(clamp(int(bri), 1, 254))}
    if mode == "white":
        body["ct"] = int(clamp(int(ct), CT_MIN, CT_MAX))
    elif mode == "color":
        body["hue"], body["sat"] = rgb_to_hs(*rgb)
    return body


def fit_body(body, caps):
    """Removes what a light cannot do (a plug has no brightness, a white lamp no colour): the bridge would refuse it."""
    if not isinstance(body, dict):
        return {}
    b = dict(body)
    if b.get("on") is False:
        return {k: v for k, v in b.items() if k in ("on", "transitiontime")}
    if not caps.get("dim"):
        b.pop("bri", None)
    if not caps.get("ct"):
        b.pop("ct", None)
    if not caps.get("color"):
        for k in ("xy", "hue", "sat"):
            b.pop(k, None)
    return b


def body_mode(body):
    """'off', 'white', 'color' or 'dim' (brightness only) for a body."""
    if not isinstance(body, dict) or body.get("on") is False:
        return "off"
    if "xy" in body or ("hue" in body and "sat" in body):
        return "color"
    if "ct" in body:
        return "white"
    return "dim"


# =====================================================================================================
#  Light effects (Hue "effects": candle, fire, prism ...)
# =====================================================================================================
EFFECT_LABELS = {"candle": "Candle", "fire": "Fireplace", "prism": "Prism", "sparkle": "Sparkle", "opal": "Opal",
                 "glisten": "Glisten", "underwater": "Underwater", "cosmos": "Cosmos", "sunbeam": "Sunbeam",
                 "enchant": "Enchant"}
STOP_EFFECT = {"effects_v2": {"action": {"effect": "no_effect"}}}


def effect_label(name):
    return EFFECT_LABELS.get(name) or str(name).replace("_", " ").capitalize()


def effect_order(names):
    """Known effects in a pleasant fixed order, then any new ones the bridge reports."""
    known = [n for n in EFFECT_LABELS if n in names]
    return known + [n for n in names if n not in EFFECT_LABELS]


# What each effect looks like, in plain words. Hue does not publish exact colours: these come from Hue's own
# wording and press reviews, so they describe the character of an effect, not exact values.
EFFECT_HINTS = {
    "candle": "A soft, warm flicker like a candle flame.",
    "fire": "Stronger flashes of orange and red, like an open fire.",
    "prism": "Loops through the whole colour wheel, so your colour is only the starting point.",
    "sparkle": "Festive twinkling of small bright points.",
    "opal": "Soft pastel shades drifting into each other.",
    "glisten": "Like Sparkle, but faster and more intense.",
    "underwater": "Gentle waves in tones close to your colour, with slight brightness changes.",
    "cosmos": "Your colour pulses slowly between dark and full brightness.",
    "sunbeam": "Your colour, now and then briefly turning warm white.",
    "enchant": "Cycles through the saturation and brightness of your colour (also known as Magic World).",
}


def effect_hint(name):
    return EFFECT_HINTS.get(name, "")


def rgb_to_xy(r, g, b):
    """0-255 RGB -> CIE xy as the Hue lights expect it (wide gamut RGB, gamma corrected)."""
    def lin(v):
        v = clamp(v, 0, 255) / 255.0
        return ((v + 0.055) / 1.055) ** 2.4 if v > 0.04045 else v / 12.92
    r, g, b = lin(r), lin(g), lin(b)
    X = r * 0.664511 + g * 0.154324 + b * 0.162028
    Y = r * 0.283881 + g * 0.668433 + b * 0.047685
    Z = r * 0.000088 + g * 0.072310 + b * 0.986039
    total = X + Y + Z
    if total <= 0:
        return 0.3127, 0.3290                     # white point
    return round(X / total, 4), round(Y / total, 4)


def fx_request_body(body, fx, fade=None):
    """The newer-interface command that starts effect `fx` ({'effect', 'speed'}) on a light and takes brightness
    and colour from the ordinary body (colour only if the body is a colour; otherwise the effect keeps its own)."""
    out = {"on": {"on": True}}
    if "bri" in body:
        out["dimming"] = {"brightness": round(clamp(int(body["bri"]) / 254.0 * 100.0, 1.0, 100.0), 1)}
    params = {}
    if body_mode(body) == "color":
        rgb = body_to_rgb(body)
        if rgb:
            x, y = rgb_to_xy(*rgb)
            params["color"] = {"xy": {"x": x, "y": y}}
    if isinstance(fx.get("speed"), (int, float)):
        params["speed"] = round(clamp(float(fx["speed"]), 0.0, 1.0), 2)
    action = {"effect": str(fx["effect"])}
    if params:
        action["parameters"] = params
    out["effects_v2"] = {"action": action}
    if fade is not None:
        out["dynamics"] = {"duration": int(clamp(round(float(fade) * 1000), 0, 6_000_000))}
    return out


# =====================================================================================================
#  Twinkly lights in the designer's light list ("tw:<device id>") and in scripts ("twinkly://<device id>")
# =====================================================================================================
TW_PREFIX = "tw:"


def is_tw(light_id):
    return str(light_id).startswith(TW_PREFIX)


def tw_device(light_id):
    return str(light_id)[len(TW_PREFIX):]


def tw_light(name, state, n_led=None):
    """A Twinkly device as a light entry like the ones the Hue bridge delivers, so the list and editor treat it alike.
    state = Twinkly.read_state()."""
    state = state if isinstance(state, dict) else {}
    on = state.get("mode") not in (None, "off")
    bri = state.get("brightness")
    st = {"on": on, "bri": int(clamp(round((100 if bri is None else bri) * 254 / 100.0), 1, 254)), "reachable": True,
          "ct": 366, "colormode": "ct"}
    rgb = state.get("color")
    if state.get("mode") == "color" and rgb:
        h, s = rgb_to_hs(*rgb)
        if s >= 8:                                           # nearly white stays a white tone
            st.update(colormode="hs", hue=h, sat=s)
    st.setdefault("hue", 0)
    st.setdefault("sat", 0)
    return {"name": name, "type": "Twinkly string" + (f" ({n_led} LEDs)" if n_led else ""), "state": st}


def tw_command(body, fx=None):
    """Designer look (Hue-style body + optional effect) -> command for twinkly.py."""
    if body_mode(body) == "off":
        return {"mode": "off"}
    cmd = {}
    if "bri" in body:
        cmd["brightness"] = int(clamp(round(int(body["bri"]) * 100 / 254.0), 1, 100))
    if isinstance(fx, dict) and isinstance(fx.get("tw"), dict):
        cmd["mode"] = "effect"
        cmd["effect"] = dict(fx["tw"])
    else:
        cmd["mode"] = "color"
        cmd["color"] = list(body_to_rgb(body) or (255, 255, 255))
    return cmd


# =====================================================================================================
#  Script <-> light entries
# =====================================================================================================
_LIGHT_URL = re.compile(r"^(?:\{HUE\}|https?://[^/]+/api/[^/]+)/lights/(\d+)/state$")
_FX_URL = re.compile(r"^\{HUE2\}/light/([0-9a-fA-F-]{36})$")
_SCENE_URL = re.compile(r"^\{HUE2\}/scene/([0-9a-fA-F-]{36})$")


def scene_recall_body(dynamic, fade=None):
    """Body that recalls a Hue app scene: as it is saved ('active', with a fade) or animated ('dynamic_palette')."""
    if dynamic:
        return {"recall": {"action": "dynamic_palette"}}
    recall = {"action": "active"}
    if isinstance(fade, (int, float)) and fade > 0:
        recall["duration"] = int(clamp(round(float(fade) * 1000), 0, 6_000_000))
    return {"recall": recall}


def _parse_scene_step(step):
    """A scene step written by the Light Designer -> {'room','room_name','uuid','name','dynamic'}, or None."""
    url = step.get("url", "")
    m = _SCENE_URL.match(url) if isinstance(url, str) else None
    d = step.get("designer")
    sc = d.get("scene") if isinstance(d, dict) else None
    if not m or str(step.get("method", "PUT")).upper() != "PUT" or not isinstance(sc, dict) \
            or not isinstance(sc.get("room"), str):
        return None
    return {"room": sc["room"], "room_name": str(sc.get("room_name", "")), "uuid": m.group(1),
            "name": str(sc.get("name", "")), "dynamic": bool(sc.get("dynamic"))}


def _parse_fx_step(step):
    """An effect step written by the Light Designer -> editable entry, or None."""
    url = step.get("url", "")
    m = _FX_URL.match(url) if isinstance(url, str) else None
    d = step.get("designer")
    if not m or str(step.get("method", "PUT")).upper() != "PUT" or not isinstance(d, dict):
        return None
    if not isinstance(d.get("light"), str) or not isinstance(d.get("body"), dict) \
            or not isinstance(d.get("fx"), dict) or not isinstance(d["fx"].get("effect"), str):
        return None
    return {"light": d["light"], "name": step.get("label") or "", "body": dict(d["body"]), "fx": dict(d["fx"]),
            "uuid": m.group(1)}


def _parse_tw_step(step):
    """A Twinkly step written by the Light Designer -> editable entry, or None."""
    dev = TW.device_from_url(step.get("url")) if TW else None
    d = step.get("designer")
    if not dev or not isinstance(d, dict) or d.get("light") != TW_PREFIX + dev or not isinstance(d.get("body"), dict):
        return None
    entry = {"light": d["light"], "name": step.get("label") or "", "body": dict(d["body"])}
    fx = d.get("fx")
    if isinstance(fx, dict) and isinstance(fx.get("tw"), dict):
        entry["fx"] = {"effect": str(fx.get("effect", "")), "tw": dict(fx["tw"])}
    return entry


def build_script(entries, fade=None):
    """entries: [{'light':'1','name':'Desk','body':{...},'delay':0.5}] or [{'raw': <step kept as it was>}].
    fade: seconds (applied to every light as 'transitiontime')."""
    steps = []
    for e in entries:
        if "raw" in e:
            steps.append(e["raw"])
            continue
        if "scene" in e:
            sc = e["scene"]
            steps.append({"label": f"Scene: {sc.get('name', '')} ({sc.get('room_name', '')})", "method": "PUT",
                          "url": "{HUE2}/scene/%s" % sc["uuid"], "headers": {"hue-application-key": "{HUEKEY}"},
                          "body": scene_recall_body(bool(sc.get("dynamic")), fade),
                          "designer": {"scene": {"room": str(sc["room"]), "room_name": sc.get("room_name", ""),
                                                 "name": sc.get("name", ""), "dynamic": bool(sc.get("dynamic"))}}})
            continue
        if is_tw(e["light"]):
            plain = dict(e["body"])
            fx = e.get("fx") if body_mode(plain) != "off" else None
            step = {"label": e.get("name") or tw_device(e["light"]), "method": "TWINKLY",
                    "url": "twinkly://" + tw_device(e["light"]), "body": tw_command(plain, fx),
                    "designer": {"light": str(e["light"]), "body": plain}}
            if fx:
                step["designer"]["fx"] = {"effect": str(fx.get("effect", "")), "tw": dict(fx["tw"])}
            d = e.get("delay")
            if isinstance(d, (int, float)) and d > 0:
                step["delay"] = float(d)
            steps.append(step)
            continue
        if e.get("fx") and e.get("uuid") and body_mode(e["body"]) != "off":
            plain = dict(e["body"])
            step = {"label": e.get("name") or f"Light {e['light']}", "method": "PUT",
                    "url": "{HUE2}/light/%s" % e["uuid"],
                    "headers": {"hue-application-key": "{HUEKEY}"},
                    "body": fx_request_body(plain, e["fx"], fade),
                    "designer": {"light": str(e["light"]), "body": plain, "fx": dict(e["fx"])}}
            d = e.get("delay")
            if isinstance(d, (int, float)) and d > 0:
                step["delay"] = float(d)
            steps.append(step)
            continue
        body = dict(e["body"])
        if fade is not None:
            body["transitiontime"] = int(clamp(round(float(fade) * 10), 0, 65535))
        step = {"label": e.get("name") or f"Light {e['light']}", "method": "PUT",
                "url": "{HUE}/lights/%s/state" % e["light"], "body": body}
        d = e.get("delay")
        if isinstance(d, (int, float)) and d > 0:
            step["delay"] = float(d)
        steps.append(step)
    return steps


def parse_script(steps, lights_cfg=None):
    """Splits a script into editable light entries and untouched raw steps.
    Only the FIRST step per light is editable; everything else (other URLs, repeats, other bridges) stays raw.
    Returns (entries, fade_seconds_or_None)."""
    base = hue_base(lights_cfg)
    entries, seen, fade = [], set(), None
    for step in steps:
        if not isinstance(step, dict):
            entries.append({"raw": step})
            continue
        sc = _parse_scene_step(step)
        if sc and ("scene", sc["room"]) not in seen:
            seen.add(("scene", sc["room"]))
            dur = ((step.get("body") or {}).get("recall") or {}).get("duration")
            if fade is None and isinstance(dur, (int, float)):
                fade = dur / 1000.0
            entries.append({"scene": sc, "step": step})
            continue
        tw_entry = _parse_tw_step(step)
        if tw_entry and tw_entry["light"] not in seen:
            seen.add(tw_entry["light"])
            if isinstance(step.get("delay"), (int, float)):
                tw_entry["delay"] = step["delay"]
            entries.append(tw_entry)
            continue
        fx_entry = _parse_fx_step(step)
        if fx_entry and fx_entry["light"] not in seen:
            seen.add(fx_entry["light"])
            dur = ((step.get("body") or {}).get("dynamics") or {}).get("duration")
            if fade is None and isinstance(dur, (int, float)):
                fade = dur / 1000.0
            if isinstance(step.get("delay"), (int, float)):
                fx_entry["delay"] = step["delay"]
            entries.append(fx_entry)
            continue
        url = step.get("url", "")
        m = _LIGHT_URL.match(url) if isinstance(url, str) else None
        editable = bool(m) and str(step.get("method", "PUT")).upper() == "PUT" and isinstance(step.get("body"), dict)
        if editable and not url.startswith("{HUE}"):
            editable = bool(base) and url.startswith(base + "/")        # old full address: only for the paired bridge
        if editable and m.group(1) in seen:
            editable = False
        if not editable:
            entries.append({"raw": step})
            continue
        body = dict(step["body"])
        tt = body.pop("transitiontime", None)
        if fade is None and isinstance(tt, (int, float)):
            fade = tt / 10.0
        seen.add(m.group(1))
        entry = {"light": m.group(1), "name": step.get("label") or "", "body": body}
        if isinstance(step.get("delay"), (int, float)):
            entry["delay"] = step["delay"]
        entries.append(entry)
    return entries, fade


# =====================================================================================================
#  Live preview: never blocks the window, never floods the bridge
# =====================================================================================================
class LiveSender:
    """submit(light_id, body) returns at once. A helper thread sends the newest command per light,
    one after another with a pause in between (the bridge accepts about 10 commands per second).
    A newer command for the same light replaces an older one that has not been sent yet."""

    def __init__(self, client, gap=0.12, on_error=None):
        self.client, self.gap, self.on_error = client, gap, on_error
        self._pending = {}
        self._order = []
        self._cv = threading.Condition()
        self._stop = False
        self._busy = False
        self._last_error = None
        self._thread = threading.Thread(target=self._loop, name="hue-live", daemon=True)
        self._thread.start()

    def submit(self, light_id, body, uuid=None, stop_uuid=None):
        """uuid: send `body` through the newer interface to that light (effects).
        stop_uuid: first stop a running effect on that light, then send `body` the ordinary way."""
        with self._cv:
            if light_id not in self._pending:
                self._order.append(light_id)
            self._pending[light_id] = (dict(body), uuid, stop_uuid)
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
                lid = self._order.pop(0)
                body, uuid, stop_uuid = self._pending.pop(lid)
                self._busy = True
            try:
                if stop_uuid:
                    self.client.set_light_v2(stop_uuid, STOP_EFFECT)
                    time.sleep(self.gap)
                if isinstance(uuid, tuple):                         # ("scene", scene id)
                    self.client.put_scene_v2(uuid[1], body)
                elif uuid:
                    self.client.set_light_v2(uuid, body)
                else:
                    self.client.set_light(lid, body)
                self._last_error = None
            except Exception as e:
                msg = str(e)
                if msg != self._last_error:                 # report each problem once, not 8 times a second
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
