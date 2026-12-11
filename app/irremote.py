"""Use an ordinary IR remote (e.g. the amplifier's own) to control the player.

A Broadlink IR blaster (RM4 mini etc.) is kept in "learn" mode; every button press it
hears is decoded to a bit string (so timing jitter doesn't matter), looked up in
/etc/sendspin-hdmi/irremote.json "buttons", and sent to this box's own /api/remote/<key>.

A short press = the button's "tap" key, a long press (the blaster hears many repeat
frames) = its "hold" key. Optionally only acts while a Denon/Marantz receiver is on and
switched to one of "only_inputs", so the same remote keeps working normally on
the receiver's other inputs.

Find your remote's codes:  venv/bin/python app/irremote.py learn
"""
import json
import struct
import sys
import time
import urllib.request

import os

import config as conf

IR_CONFIG = os.path.join(os.path.dirname(conf.CONFIG_PATH), "irremote.json")
DEFAULTS = {
    "enabled": False,
    "host": "",           # Broadlink IP
    "denon_url": "",      # e.g. http://192.168.1.20:8080 - only act while the receiver is on...
    "only_inputs": [],    # ...and on one of these inputs, e.g. ["AUX2"]
    "hold_frames": 8,     # this many repeat frames in one capture = a long press
    "buttons": {},        # name -> code from "irremote.py learn"
    "actions": {},        # name -> {"tap": key, "hold": key}, keys as /api/remote/<key>
}


def load():
    try:
        with open(IR_CONFIG) as f:
            return {**DEFAULTS, **json.load(f)}
    except FileNotFoundError:
        return dict(DEFAULTS)

TICK = 1e6 / 32768  # microseconds per Broadlink timing unit


def pulses(data):
    """Broadlink IR packet -> durations in microseconds (mark, space, mark, ...)."""
    if not data or data[0] != 0x26:
        return []
    n = struct.unpack_from("<H", data, 2)[0]
    b, out, i = data[4:4 + n], [], 0
    while i < len(b):
        v = b[i]
        i += 1
        if v == 0:
            if i + 1 >= len(b):
                break
            v = (b[i] << 8) | b[i + 1]
            i += 2
        out.append(v * TICK)
    return out


def frames(data, gap=8000):
    """Split a capture into frames at long gaps; each frame -> bits from the space lengths."""
    p = pulses(data)
    raw, cur = [], []
    for k in range(0, len(p), 2):
        space = p[k + 1] if k + 1 < len(p) else 1e9
        cur.append((p[k], space))
        if space > gap:
            raw.append(cur)
            cur = []
    if cur:
        raw.append(cur)
    out = []
    for f in raw:
        if len(f) < 8:
            continue
        if f[0][0] > 2000:      # leader mark (NEC / Kaseikyo style)
            f = f[1:]
        out.append("".join("1" if s > 1100 else "0" for _, s in f[:-1]))
    return out


class Listener:
    def __init__(self, cfg):
        self.cfg = cfg
        self.dev = None
        self.gate = (0.0, False)

    def connect(self):
        import broadlink
        self.dev = broadlink.hello(self.cfg["host"])
        self.dev.auth()
        print(f"irremote: listening on {self.dev}", flush=True)

    def learn(self):
        self.dev.enter_learning()
        self.entered = time.time()

    def captures(self):
        """Yields each capture (bytes). The blaster is only kept in learn mode while
        allowed() (receiver on the player's input); otherwise learn mode is left to time
        out by itself and the receiver is checked again every few seconds."""
        import broadlink.exceptions as be
        armed = False
        while True:
            if not self.allowed():
                if armed:
                    print("irremote: receiver left the player's input - not listening", flush=True)
                armed = False
                time.sleep(3)
                continue
            if not armed:
                print("irremote: receiver on the player's input - listening", flush=True)
                self.learn()
                armed = True
            try:
                data = self.dev.check_data()
            except (be.ReadError, be.StorageError):     # nothing heard yet
                if time.time() - self.entered > 20:      # learn mode times out: re-arm it
                    self.learn()
                time.sleep(0.03)
                continue
            self.learn()
            yield data

    def allowed(self):
        """True when the receiver is on and on one of only_inputs (cached 2 s)."""
        url, inputs = self.cfg.get("denon_url"), self.cfg.get("only_inputs") or []
        if not url or not inputs:
            return True
        t, ok = self.gate
        if time.time() - t < 2:
            return ok
        try:
            xml = urllib.request.urlopen(url.rstrip("/") + "/goform/formMainZone_MainZoneXmlStatusLite.xml",
                                         timeout=1.5).read().decode()
            power = xml.split("<Power><value>")[1].split("<")[0]
            src = xml.split("<InputFuncSelect><value>")[1].split("<")[0]
            ok = power == "ON" and src in inputs
            if ok:      # only while My MTV (video mode) is actually running
                port = conf.load()["web"]["port"]
                st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/video/status", timeout=1.5).read())
                ok = bool(st.get("active"))
        except Exception as e:
            print("irremote: receiver check failed:", e, flush=True)
            ok = False
        self.gate = (time.time(), ok)
        return ok

    def press(self, data):
        fr = frames(data)
        if not fr:
            return
        code = fr[0]
        name = next((n for n, c in self.cfg["buttons"].items() if c == code), None)
        if not name:
            return
        held = len(fr) >= int(self.cfg.get("hold_frames", 8))
        act = (self.cfg.get("actions") or {}).get(name) or {}
        key = act.get("hold" if held else "tap") or (act.get("tap") if held else None)
        if not key:
            return
        port = conf.load()["web"]["port"]
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/remote/{key}", method="POST", data=b"")
            r = json.loads(urllib.request.urlopen(req, timeout=5).read() or b"{}")
        except Exception as e:
            r = {"error": str(e)}
        print(f"irremote: {name} {'hold' if held else 'tap'} -> {key}: {r}", flush=True)


def main():
    cfg = load()
    learn_only = sys.argv[1:2] == ["learn"]
    if not learn_only and not (cfg.get("enabled") and cfg.get("host")):
        print(f"irremote: enabled/host not set in {IR_CONFIG}; idle", flush=True)
        while True:
            time.sleep(3600)
    if learn_only and not cfg.get("host"):
        cfg = {**cfg, "host": sys.argv[2] if len(sys.argv) > 2 else ""}
    while True:
        try:
            li = Listener({**cfg, "only_inputs": []} if learn_only else cfg)
            li.connect()
            for data in li.captures():
                if learn_only:
                    fr = frames(data)
                    print(f"{len(fr):2d} frames  code {fr[0] if fr else '?'}", flush=True)
                else:
                    li.press(data)
        except Exception as e:
            print("irremote: error, reconnecting in 5 s:", e, flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
