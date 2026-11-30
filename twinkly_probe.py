#!/usr/bin/env python3
"""
twinkly_probe.py - a first look at your Twinkly lights, for the Astratera Light Designer.

What it does
  1. Looks for Twinkly lights on your network (or uses the address you give it).
  2. Logs in and READS: device info, mode, brightness, colour, built-in effects, and the effects/movies you
     uploaded with the Twinkly app (plus how much storage is left).
  3. Optionally (--write-test) changes brightness, colour and effect for a few seconds so you can see what
     works, then puts the lights back how they were.
  4. Writes everything it learned into twinkly_report.json (no login token inside) and prints a summary.

Needs only Python 3.8+, nothing to install.  Your computer and the lights must be on the same network.

  python twinkly_probe.py                      read only, finds the lights itself
  python twinkly_probe.py --host 192.168.1.50  read only, you give the address
  python twinkly_probe.py --write-test         also try changing the lights (they return to how they were)
"""
import argparse
import base64
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request

DISCOVERY_PORT = 5555


# ----------------------------------------------------------------------------------------------- discovery
def parse_discovery_reply(data, sender_ip=None):
    """Reply = 4 bytes IP (last octet first) + 'OK' + device id + 0x00. Returns {'ip','id'} or None."""
    if len(data) < 7 or data[4:6] != b"OK":
        return None
    ip = ".".join(str(b) for b in reversed(data[:4]))
    dev_id = data[6:].split(b"\x00")[0].decode("ascii", "replace")
    return {"ip": sender_ip or ip, "announced_ip": ip, "id": dev_id}


def local_broadcast_addresses():
    """255.255.255.255 plus the /24 broadcast of this computer's main network (helps on PCs with several adapters)."""
    out = ["255.255.255.255"]
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))                  # no packet is sent; only asks which adapter would be used
        ip = s.getsockname()[0]
        s.close()
        parts = ip.split(".")
        if len(parts) == 4 and not ip.startswith("127."):
            out.append(".".join(parts[:3] + ["255"]))
    except OSError:
        pass
    return out


def discover(seconds=3.0, targets=None, port=DISCOVERY_PORT):
    found = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.3)
    msg = b"\x01discover"
    try:
        for t in (targets or local_broadcast_addresses()):
            try:
                sock.sendto(msg, (t, port))
            except OSError as e:
                print(f"  (could not send to {t}: {e})")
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
                found[info["ip"]] = info
    finally:
        sock.close()
    return list(found.values())


# ----------------------------------------------------------------------------------------------- report helpers
def redact(obj):
    """Copy of obj without anything that identifies the device or logs in (token, MAC address)."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            lk = str(k).lower()
            if "token" in lk or "challenge" in lk:
                out[k] = "<hidden>"
            elif lk in ("mac", "hw_id", "uuid") or lk.endswith("_mac"):
                out[k] = re.sub(r"^[0-9A-Fa-f]{2}[:-][0-9A-Fa-f]{2}[:-][0-9A-Fa-f]{2}", "xx:xx:xx", str(v)) if lk == "mac" else "<hidden>"
            else:
                out[k] = redact(v)
        return out
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


def ok(payload):
    return isinstance(payload, dict) and payload.get("code") == 1000


class Twinkly:
    def __init__(self, host, timeout=5.0):
        self.host = host
        self.base = f"http://{host}/xled/v1"
        self.timeout = timeout
        self.token = None
        self.calls = []

    def call(self, method, path, body=None, auth=True):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if auth and self.token:
            req.add_header("X-Auth-Token", self.token)
        status, raw, error = None, b"", None
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                status, raw = r.status, r.read(300000)
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read(300000)
        except Exception as e:
            error = str(e)
        text = raw.decode("utf-8", "replace")
        try:
            payload = json.loads(text) if text.strip() else None
        except ValueError:
            payload = text[:300]
        self.calls.append({"method": method, "path": path, "request": redact(body), "http_status": status,
                           "error": error, "response": redact(payload)})
        return status, payload, error

    def login(self):
        challenge = base64.b64encode(os.urandom(32)).decode()
        status, payload, err = self.call("POST", "/login", {"challenge": challenge}, auth=False)
        if not isinstance(payload, dict) or not payload.get("authentication_token"):
            return False, f"login failed (HTTP {status}, {err or payload})"
        self.token = payload["authentication_token"]
        status, payload2, err = self.call("POST", "/verify", {"challenge-response": payload.get("challenge-response", "")})
        if not ok(payload2):
            return False, f"verify failed (HTTP {status}, {err or payload2})"
        return True, "logged in"


READ_ONLY = [                                 # (label, path, needs login)
    ("device info", "/gestalt", False),
    ("firmware version", "/fw/version", False),
    ("device name", "/device_name", True),
    ("mode", "/led/mode", True),
    ("brightness", "/led/out/brightness", True),
    ("saturation", "/led/out/saturation", True),
    ("colour", "/led/color", True),
    ("built-in effects", "/led/effects", True),
    ("current built-in effect", "/led/effects/current", True),
    ("movie settings", "/led/movie/config", True),
    ("uploaded movies / effects", "/movies", True),
    ("current movie", "/movies/current", True),
    ("playlist", "/playlist", True),
    ("current playlist entry", "/playlist/current", True),
    ("timer", "/timer", True),
    ("summary", "/summary", True),
]


def summarize(t, results):
    s = {}
    g = results.get("device info") or {}
    for k in ("product_name", "product_version", "hardware_version", "number_of_led", "led_profile", "movie_capacity",
              "max_supported_led", "fw_family"):
        if k in g:
            s[k] = g[k]
    mode = results.get("mode") or {}
    s["mode"] = mode.get("mode")
    b = results.get("brightness") or {}
    s["brightness"] = {"value": b.get("value"), "mode": b.get("mode")} if b else None
    eff = results.get("built-in effects") or {}
    s["built_in_effects"] = eff.get("effects_number")
    s["built_in_effect_ids"] = eff.get("unique_ids")
    mv = results.get("uploaded movies / effects") or {}
    movies = mv.get("movies") if isinstance(mv, dict) else None
    s["uploaded_movies"] = [{k: m.get(k) for k in ("id", "name", "unique_id", "frames_number", "fps") if k in m}
                            for m in movies if isinstance(m, dict)] if isinstance(movies, list) else None
    if isinstance(mv, dict):
        s["storage"] = {k: mv[k] for k in ("available_frames", "max_capacity") if k in mv}
    cur = results.get("current movie")
    s["current_movie"] = cur if isinstance(cur, dict) else None
    col = results.get("colour") or {}
    s["colour_supported"] = bool(col) and ok(col)
    return s


def print_summary(host, s, results, say=print):
    say(f"\n=== {host} ===")
    for label, val in (("Product", s.get("product_name")), ("Firmware", s.get("product_version")),
                       ("LEDs", s.get("number_of_led")), ("LED profile", s.get("led_profile")),
                       ("Mode now", s.get("mode")), ("Brightness", s.get("brightness")),
                       ("Built-in effects", s.get("built_in_effects")),
                       ("Movie capacity (gestalt)", s.get("movie_capacity")),
                       ("Storage", s.get("storage")), ("Can set a plain colour", s.get("colour_supported"))):
        if val not in (None, {}, ""):
            say(f"  {label}: {val}")
    movies = s.get("uploaded_movies")
    if movies is None:
        say("  Uploaded effects: this firmware did not list them (that is useful to know too).")
    else:
        say(f"  Uploaded effects ({len(movies)}):")
        for m in movies:
            say(f"    - {m.get('name', '?')}  (id {m.get('id')}, {m.get('frames_number', '?')} frames)")
    missing = [l for l, _p, _a in READ_ONLY if l not in results]
    if missing:
        say("  Not available on this device: " + ", ".join(missing))


def read_all(t):
    results = {}
    for label, path, needs_login in READ_ONLY:
        if needs_login and not t.token:
            continue
        status, payload, err = t.call("GET", path, auth=needs_login)
        if status == 200 and isinstance(payload, dict) and payload.get("code", 1000) == 1000:
            results[label] = payload
    return results


# ----------------------------------------------------------------------------------------------- optional write test
def write_test(t, results, pause=3.0, say=print):
    """Changes the lights for a few seconds and restores them. Returns a list of {step, ok, detail}."""
    steps = []

    def step(name, method, path, body, look):
        say(f"  -> {name}")
        status, payload, err = t.call(method, path, body)
        good = ok(payload)
        steps.append({"step": name, "ok": good, "http_status": status, "answer": redact(payload) if not good else None})
        say(f"     {'sent OK' if good else 'NOT accepted: ' + str(err or payload)}. {look if good else ''}")
        if good:
            time.sleep(pause)
        return good

    old_mode = (results.get("mode") or {}).get("mode")
    old_bri = results.get("brightness") or {}
    old_col = results.get("colour") or {}
    old_movie = results.get("current movie") or {}
    n_eff = (results.get("built-in effects") or {}).get("effects_number") or 0
    movies = ((results.get("uploaded movies / effects") or {}).get("movies")) or []
    say("\nWrite test: watch the lights. Everything is put back at the end.")
    try:
        step("brightness 30%", "POST", "/led/out/brightness", {"mode": "enabled", "type": "A", "value": 30}, "Lights should get dimmer.")
        step("brightness 100%", "POST", "/led/out/brightness", {"mode": "enabled", "type": "A", "value": 100}, "Back to full.")
        if step("mode: colour", "POST", "/led/mode", {"mode": "color"}, "Lights show one static colour."):
            step("colour red", "POST", "/led/color", {"red": 255, "green": 0, "blue": 0}, "Should turn red.")
            step("colour blue (hue/sat/value form)", "POST", "/led/color", {"hue": 240, "saturation": 255, "value": 255}, "Should turn blue.")
        if n_eff:
            step("built-in effect 0", "POST", "/led/mode", {"mode": "effect", "effect_id": 0}, "A built-in effect plays.")
        if movies:
            first = movies[0] if isinstance(movies[0], dict) else {}
            if "id" in first:
                step(f"uploaded effect '{first.get('name', first['id'])}'", "POST", "/movies/current", {"id": first["id"]},
                     "Your uploaded effect should play.")
                step("mode: movie", "POST", "/led/mode", {"mode": "movie"}, "Plays the selected uploaded effect.")
    finally:
        say("  -> putting everything back")
        if old_movie.get("id") is not None:
            t.call("POST", "/movies/current", {"id": old_movie["id"]})
        if old_bri.get("value") is not None:
            t.call("POST", "/led/out/brightness", {"mode": old_bri.get("mode", "enabled"), "type": "A", "value": old_bri["value"]})
        if old_col.get("red") is not None:                   # the lights remember their last plain colour
            t.call("POST", "/led/mode", {"mode": "color"})
            t.call("POST", "/led/color", {"red": old_col["red"], "green": old_col["green"], "blue": old_col["blue"]})
        if old_mode == "effect":
            eid = (results.get("current built-in effect") or {}).get("effect_id")
            t.call("POST", "/led/mode", {"mode": "effect", "effect_id": eid} if eid is not None else {"mode": "movie"})
        elif old_mode:
            t.call("POST", "/led/mode", {"mode": old_mode})
    return steps


# ----------------------------------------------------------------------------------------------- main
def main(argv=None, say=print):
    ap = argparse.ArgumentParser(description="Read-only look at Twinkly lights (optionally a short write test).")
    ap.add_argument("--host", help="address of the lights, e.g. 192.168.1.50 (otherwise they are searched for)")
    ap.add_argument("--write-test", action="store_true", help="also change brightness/colour/effect briefly, then restore")
    ap.add_argument("--out", default="twinkly_report.json", help="where to write the report")
    ap.add_argument("--timeout", type=float, default=5.0)
    ap.add_argument("--discover-seconds", type=float, default=3.0)
    ap.add_argument("--discover-target", help=argparse.SUPPRESS)
    ap.add_argument("--discover-port", type=int, default=DISCOVERY_PORT, help=argparse.SUPPRESS)
    ap.add_argument("--no-pause", action="store_true", help="do not wait for Enter at the end")
    ap.add_argument("--pause", type=float, default=3.0, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    report = {"tool": "twinkly_probe", "python": sys.version.split()[0], "devices": []}
    hosts = []
    if args.host:
        hosts = [{"ip": h.strip(), "id": None} for h in args.host.split(",") if h.strip()]
    else:
        say("Searching for Twinkly lights on your network...")
        hosts = discover(args.discover_seconds, [args.discover_target] if args.discover_target else None, args.discover_port)
        say(f"Found {len(hosts)}: " + (", ".join(f"{h['id']} at {h['ip']}" for h in hosts) if hosts else "none"))
        if not hosts:
            say("\nNothing answered. Check that this computer and the lights are on the same network (not a guest Wi-Fi)\n"
                "and that a firewall is not blocking UDP. Or find the lights' address in the Twinkly app\n"
                "(Settings > Device > IP) or in your router, and run:  python twinkly_probe.py --host <address>")
    for h in hosts:
        say(f"\nTalking to {h['ip']} ...")
        t = Twinkly(h["ip"], args.timeout)
        entry = {"host": h["ip"], "discovery_id": h.get("id")}
        good, msg = t.login()
        say(f"  login: {msg}")
        entry["login"] = msg
        results = read_all(t)
        entry["summary"] = summarize(t, results)
        print_summary(h["ip"], entry["summary"], results, say)
        if args.write_test and good:
            entry["write_test"] = write_test(t, results, args.pause, say)
        entry["calls"] = t.calls
        report["devices"].append(entry)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    say(f"\nReport written to {os.path.abspath(args.out)}  (it contains no login token).")
    say("Please send me that file, and tell me what you saw during the write test (if you ran it).")
    return report


if __name__ == "__main__":
    try:
        rep = main()
    except KeyboardInterrupt:
        rep = None
    if "--no-pause" not in sys.argv and sys.stdin is not None and sys.stdin.isatty():
        try:
            input("\nPress Enter to close...")
        except EOFError:
            pass
