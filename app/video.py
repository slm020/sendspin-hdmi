"""Video mode: show music videos on the HDMI screen, in step with Music Assistant.

Music Assistant plays the video files (served over HTTP) as ordinary queue items, so all
the speakers, this one included, stay in sync the normal Sendspin way. This module only
makes the picture follow: when the current queue item is a video file, mpv plays it
full screen with no sound and is steered to MA's playback position. Speed is nudged
for small differences (invisible), and it seeks only for big ones. The audio is never
touched.

Also here:
- the shuffle: a shuffled list of every file in a web folder (nginx JSON or HTML
  autoindex), worked through in order so nothing repeats until everything has played;
  starting again carries on with the next video (or the same one, part-way).
- the remote: play/pause, next, previous (start of the video first), seek, and
  "sync earlier/later" which moves the picture against the sound and is saved.
"""
import asyncio
import json
import os
import random
import subprocess
import sys
import re
import time
import urllib.parse

import aiohttp

import config as conf
import ma_source
import overlay

ALL = "All"
GENRE_ORDER = ["Relax", "Up Beat", "Dance", "Dance Classics", "Throwbacks", "Country"]
VIDEO_EXT = (".mkv", ".mp4", ".webm", ".mov", ".m4v", ".avi", ".ts")
SOCK = "/run/sendspin-hdmi/mpv.sock"
XDG = "/run/sendspin-hdmi/xdg"
CROPS = "/var/lib/sendspin-hdmi/video-crops.json"   # black borders, from cropscan.py
SHUFFLE_STATE = os.path.join(conf.STATE_DIR, "video-shuffle.json")
QUEUE_AHEAD = 15          # videos put in MA's queue at a time
SEEK_OVER = 0.3           # seconds off: seek instead of changing speed
FINE = 0.03               # seconds off that count as in step
GAIN = 0.4                # speed change per second off
MAX_SPEED = 0.08          # most the speed is changed (8 %)

status = {"active": False, "url": "", "err": None, "speed": 1.0, "mpv": False, "note": ""}


def is_video(url):
    return bool(url) and url.startswith(("http://", "https://")) and \
        urllib.parse.urlparse(url).path.lower().endswith(VIDEO_EXT)


async def sway(command):
    try:
        socks = [n for n in os.listdir(XDG) if n.startswith("sway-ipc.") and n.endswith(".sock")]
    except OSError:
        socks = []
    if not socks:
        return
    env = dict(os.environ, SWAYSOCK=os.path.join(XDG, socks[0]), XDG_RUNTIME_DIR=XDG)
    try:
        p = await asyncio.create_subprocess_exec("swaymsg", command, env=env, stdout=asyncio.subprocess.DEVNULL,
                                                 stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(p.wait(), 5)
    except Exception as exc:
        print("video: swaymsg failed:", repr(exc), flush=True)


async def restore_browser():
    """sway allows one full-screen window per workspace: when mpv went full screen the kiosk
    browser lost it (and with it Chromium's kiosk look). Give it back once mpv is gone."""
    try:
        socks = [n for n in os.listdir(XDG) if n.startswith("sway-ipc.") and n.endswith(".sock")]
    except OSError:
        socks = []
    if not socks:
        return
    env = dict(os.environ, SWAYSOCK=os.path.join(XDG, socks[0]), XDG_RUNTIME_DIR=XDG)
    try:
        p = await asyncio.create_subprocess_exec("swaymsg", "[app_id=chromium] fullscreen enable", env=env,
                                                 stdout=asyncio.subprocess.DEVNULL,
                                                 stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(p.wait(), 5)
    except Exception as exc:
        print("video: could not restore the browser:", repr(exc), flush=True)


class Mpv:
    """One mpv process on the kiosk's Wayland display, driven over its JSON IPC socket."""

    def __init__(self):
        self.proc = None
        self.reader = self.writer = None
        self.n = 0
        self.waiting = {}
        self.events = asyncio.Queue()
        self.generation = 0      # +1 every time a new mpv process starts

    def display(self):
        try:
            names = sorted(n for n in os.listdir(XDG) if n.startswith("wayland-") and not n.endswith(".lock"))
        except OSError:
            names = []
        return names[0] if names else None

    async def ensure(self):
        if (self.proc and self.proc.returncode is None and self.writer and not self.writer.is_closing()
                and status["mpv"]):   # status["mpv"] is False once the reader task has died
            return True
        await self.close()
        disp = self.display()
        if not disp:
            status["note"] = "screen (sway) not running"
            return False
        try:
            os.unlink(SOCK)
        except FileNotFoundError:
            pass
        env = dict(os.environ, XDG_RUNTIME_DIR=XDG, WAYLAND_DISPLAY=disp, HOME="/root")
        self.proc = await asyncio.create_subprocess_exec(
            "mpv", "--no-config", "--idle=yes", "--force-window=yes", "--fs", "--no-audio", "--hwdec=auto-safe",
            "--vo=gpu", "--gpu-api=opengl", "--gpu-context=wayland",   # gpu-next never shows full screen under this sway
            "--keep-open=no", "--no-input-default-bindings",
            "--osc=no",          # no on-screen controller: its idle screen says "drop files here"; we draw our own card
            "--input-ipc-server=" + SOCK, "--osd-font-size=40", "--osd-duration=2500", "--cursor-autohide=always",
            "--cache=yes", "--demuxer-max-bytes=64MiB", "--msg-level=all=error", "--hr-seek=yes",
            env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        for _ in range(50):
            if os.path.exists(SOCK):
                break
            await asyncio.sleep(0.1)
        try:
            self.reader, self.writer = await asyncio.open_unix_connection(SOCK, limit=32 * 1024 * 1024)
        except OSError as exc:
            status["note"] = f"mpv did not start: {exc!r}"
            await self.close()
            return False
        asyncio.create_task(self._read())
        self.generation += 1
        status["mpv"] = True
        return True

    async def _read(self):
        try:
            while True:
                line = await self.reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue   # one odd line must not kill the reader
                rid = msg.get("request_id")
                if rid in self.waiting:
                    self.waiting.pop(rid).set_result(msg)
                elif "event" in msg:
                    self.events.put_nowait(msg)
        except Exception as exc:
            print("video: mpv reader died:", repr(exc), flush=True)
        status["mpv"] = False

    async def cmd(self, *args):
        if not self.writer:
            return None
        self.n += 1
        fut = asyncio.get_running_loop().create_future()
        self.waiting[self.n] = fut
        try:
            self.writer.write((json.dumps({"command": list(args), "request_id": self.n}) + "\n").encode())
            await self.writer.drain()
            msg = await asyncio.wait_for(fut, 3)
        except Exception:
            self.waiting.pop(self.n, None)
            return None
        return msg.get("data") if msg.get("error") == "success" else None

    async def get(self, prop):
        return await self.cmd("get_property", prop)

    async def set(self, prop, value):
        return await self.cmd("set_property", prop, value)

    async def osd(self, text):
        if self.writer:
            await self.cmd("show-text", text, 2500)

    async def close(self):
        if self.writer:
            try:
                self.writer.close()
            except Exception:
                pass
        self.reader = self.writer = None
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 3)
            except asyncio.TimeoutError:
                self.proc.kill()
        self.proc = None
        status["mpv"] = False


class Video:
    def __init__(self, get_cfg):
        self.get_cfg = get_cfg
        self.mpv = Mpv()
        self.loaded = None        # url mpv has loaded
        self.loaded_gen = -1      # ...in which mpv process
        self.last_fs = 0.0
        self.loaded_at = 0.0
        self.ready = False        # mpv has the file open and can seek
        self.last_seek = 0.0
        self.queue_id = None
        self.lock = asyncio.Lock()
        self.screen_on = True     # the TV shows this box's input (reported by the TV)
        self.away = False         # left the input while speakers were still playing along
        self.lib_at = 0.0
        self.gone_since = None
        self.stopped_at = 0.0     # a deliberate stop: no grace, clear the screen at once
        self.started_at = 0.0
        self.paused = None         # (file name, position, time) of the last pause by the remote
        self.first = None          # (file name, time): play this one next (a just-downloaded request)
        self.caption_for = None   # (url, mpv generation) the caption was drawn for
        self.card_for = None      # mpv generation the "between videos" card is drawn for
        self.logo_at = 0.0

    # ------------------------------------------------------------ settings
    @property
    def cfg(self):
        return self.get_cfg()["video"]

    sync_run = 0

    def offset(self):
        return float(self.cfg.get("offset_ms") or 0) / 1000.0

    # ------------------------------------------------------------ what MA is playing
    def current(self):
        """(url, position now, playing) for this player's current item, or None."""
        n = ma_source.state.get("now")
        if not ma_source.state.get("ok") or not n or time.time() - ma_source.state["seen"] > 5:
            return None
        url = n.get("url") or ""
        if not is_video(url) or n["status"] not in ("Playing", "Paused"):
            return None
        pos = n["position"] / 1e6
        playing = n["status"] == "Playing"
        if playing:
            pos += max(0.0, time.time() - n["updated"])
        return url, pos, playing

    def crop_for(self, url):
        try:
            mtime = os.path.getmtime(CROPS)
            if mtime != getattr(self, "crops_mtime", None):
                with open(CROPS) as f:
                    self.crops = json.load(f)
                self.crops_mtime = mtime
        except (OSError, ValueError):
            return ""
        return self.crops.get(urllib.parse.unquote(url.rsplit("/", 1)[-1]), "")

    # ------------------------------------------------------------ on-screen graphics
    async def draw_overlays(self, url):
        gen = self.mpv.generation
        if self.cfg.get("caption", True):
            genre = self.genre
            if self.caption_for != (url, gen, genre):
                self.caption_for = (url, gen, genre)
                n = ma_source.state.get("now") or {}
                title, artist, year = overlay.song_from(url, n.get("title", ""), n.get("artist", ""))
                await self.mpv.cmd("osd-overlay", overlay.CAPTION_ID, "ass-events",
                                   overlay.caption(title, artist, year, genre), overlay.W, overlay.H, 0)
        elif self.caption_for is not None:
            self.caption_for = None
            await self.mpv.cmd("osd-overlay", overlay.CAPTION_ID, "none", "")
        if self.cfg.get("clock", True):
            minute = time.strftime("%H:%M")
            if getattr(self, "clock_for", None) != (minute, gen):
                self.clock_for = (minute, gen)
                await self.mpv.cmd("osd-overlay", overlay.CLOCK_ID, "ass-events", overlay.clock(),
                                   overlay.W, overlay.H, 0)
        text = self.cfg.get("logo_text") or ""
        if time.time() - self.logo_at >= 0.2:
            self.logo_at = time.time()
            await self.mpv.cmd("osd-overlay", overlay.LOGO_ID, "ass-events" if text else "none",
                               overlay.logo(text, time.time()), overlay.W, overlay.H, 0)

    async def draw_card(self, show):
        """Black screen between videos (under the logo, caption and clock, which stay)."""
        gen = self.mpv.generation
        if show:
            if self.card_for != gen:
                self.card_for = gen
                await self.mpv.cmd("osd-overlay", overlay.CARD_ID, "ass-events", overlay.card(),
                                   overlay.W, overlay.H, -1)
            text = self.cfg.get("logo_text") or ""
            if text and time.time() - self.logo_at >= 0.2:   # keep the logo's colours moving
                self.logo_at = time.time()
                await self.mpv.cmd("osd-overlay", overlay.LOGO_ID, "ass-events",
                                   overlay.logo(text, time.time()), overlay.W, overlay.H, 0)
        elif self.card_for is not None:
            self.card_for = None
            await self.mpv.cmd("osd-overlay", overlay.CARD_ID, "none", "")

    # ------------------------------------------------------------ follow loop
    async def run(self):
        await restore_browser()   # in case a video was on screen when this service last stopped
        while True:
            try:
                await self.step()
            except Exception as exc:
                print("video:", repr(exc), flush=True)
                await asyncio.sleep(1)
            await asyncio.sleep(0.2 if status["active"] else 0.5)

    async def step(self):
        if not self.cfg.get("enabled", True):
            cur = None
        else:
            cur = self.current()
        if cur is None:
            # between two videos Music Assistant briefly reports nothing playing: keep the
            # video window up (black) for a few seconds instead of flashing the screen behind
            if status["active"] and self.cfg.get("enabled", True):
                if self.gone_since is None:
                    self.gone_since = time.time()
                if time.time() - self.gone_since < 3.5 and time.time() - self.stopped_at > 5:
                    if self.mpv.writer:
                        await self.draw_card(True)
                    return
            if status["active"]:
                print("video: stopped", flush=True)
                # close mpv completely: a long-lived mpv can lose its picture when the HDMI
                # output goes away and comes back (amp off/on); a fresh one each time is safe
                await self.mpv.close()
                await asyncio.sleep(0.3)
                await restore_browser()
                self.loaded = None
                status.update(active=False, url="", err=None, speed=1.0)
            return
        self.gone_since = None
        url, pos, playing = cur
        status["active"] = True
        if not (self.mpv.proc and self.mpv.proc.returncode is None):
            # the browser must leave full screen BEFORE the mpv window opens (sway quirk)
            await sway("[app_id=chromium] fullscreen disable")
        if not await self.mpv.ensure():
            return
        target = pos + self.offset()
        if url != self.loaded or self.loaded_gen != self.mpv.generation:
            print(f"video: {urllib.parse.unquote(url.rsplit('/', 1)[-1])} at {target:.1f}s", flush=True)
            # sway quirk (2026-12-06): if the kiosk browser is full screen when the mpv window
            # opens, mpv gets full screen in name only and never reaches the screen. Take the
            # browser out of full screen first; restore_browser() gives it back afterwards.
            await sway("[app_id=chromium] fullscreen disable")
            # load paused a little ahead, then let it run when the sound gets there
            opts = f"start={max(0.0, target + 0.5):.3f},pause=yes"
            crop = self.crop_for(url)
            if crop:
                opts += f",video-crop={crop}"   # cut off black bars baked into the file
            await self.mpv.cmd("loadfile", url, "replace", -1, opts)
            self.loaded, self.loaded_at, self.ready = url, time.time(), False
            self.loaded_gen = self.mpv.generation
            status.update(url=url, err=None)
            await self.draw_overlays(url)   # new song name with the new picture
            await self.draw_card(True)      # until the first picture is there
            return
        if not self.ready:
            if await self.mpv.get("seekable") is None:
                if time.time() - self.loaded_at > 15:
                    self.loaded = None  # try again
                await self.draw_card(True)
                return
            self.ready = True
        await self.draw_card(await self.mpv.get("idle-active") is True)
        if time.time() - self.last_fs > 5:
            # the browser grabs full screen back when the screen restarts: keep it off
            self.last_fs = time.time()
            await sway("[app_id=chromium] fullscreen disable")
        await self.draw_overlays(url)
        vpos = await self.mpv.get("time-pos")
        if vpos is None:
            return
        paused = await self.mpv.get("pause")
        err = vpos - target            # + picture ahead of the sound
        status["err"] = round(err, 3)
        if not playing:
            if not paused:
                await self.mpv.set("pause", True)
            if abs(err) > 0.1:
                await self.mpv.cmd("seek", target, "absolute+exact")
            return
        if abs(err) > SEEK_OVER:
            if 0 < err < 1.5:
                # picture ahead by a bit: hold it still until the sound catches up
                if not paused:
                    await self.mpv.set("pause", True)
                return
            if time.time() - self.last_seek > 2:
                self.last_seek = time.time()
                await self.mpv.cmd("seek", target + 0.3, "absolute+exact")
                await self.mpv.set("pause", True)   # resumes when the sound reaches it
            return
        if paused:
            if err > 0.02:
                return
            await self.mpv.set("pause", False)
        if abs(err) < FINE:
            speed = 1.0
        else:
            speed = 1.0 - max(-MAX_SPEED, min(MAX_SPEED, err * GAIN))
        if abs(speed - status["speed"]) > 0.002:
            await self.mpv.set("speed", round(speed, 4))
            status["speed"] = round(speed, 4)

    # ------------------------------------------------------------ remote
    async def remote(self, key):
        c = ma_source._client
        if c is None:
            return {"ok": False, "error": "not connected to Music Assistant"}
        qid = ma_source.state.get("queue_id") or ma_source.state.get("player_id")
        if not qid:
            return {"ok": False, "error": "nothing to control"}
        n = ma_source.state.get("now") or {}
        pos = n.get("position", 0) / 1e6 + (time.time() - n.get("updated", time.time())
                                            if n.get("status") == "Playing" else 0)
        video = status["active"]
        msg = ""
        active = n.get("status") in ("Playing", "Paused")
        if key in ("ok", "play", "playpause") and time.time() - self.started_at < 4:
            return {"ok": True, "did": "already starting"}
        if key in ("ok", "play", "playpause") and not active:
            # nothing playing: OK / Play starts the music videos (Denon only)
            if not (self.cfg.get("enabled", True) and self.cfg.get("library_url")):
                return {"ok": False, "error": "video library not set"}
            self.started_at = time.time()
            p, self.paused = self.paused, None
            base = self.load_shuffle().get("base") or ""
            if p and time.time() - p[2] < 3 * 3600 and base:
                # paused so long that Music Assistant let the stream go idle: carry on where it was
                self.first = (p[0], time.time())
                self.inserted = p[0]
                r = await self.start(solo=True)
                if p[1] > 5:
                    await asyncio.sleep(1.5)
                    await c.call("player_queues/seek", queue_id=self.queue_id, position=int(p[1]))
                return {**r, "did": f"resume {p[0]} at {int(p[1])} s"}
            r = await self.start(solo=True)
            return {**r, "did": "start videos"}
        if key == "swap":
            return await self.swap()
        if key in ("playpause", "ok", "play", "pause"):
            await c.call("player_queues/play_pause", queue_id=qid)
            msg = "Pause" if n.get("status") == "Playing" else "Play"
            base = self.load_shuffle().get("base") or ""
            url = n.get("url") or ""
            self.paused = ((urllib.parse.unquote(url[len(base):]), pos, time.time())
                           if msg == "Pause" and base and url.startswith(base) else None)
        elif key in ("stop", "back"):
            self.stopped_at = time.time()
            self.paused = None
            await c.call("player_queues/stop", queue_id=qid)
            msg = ""
        elif key in ("next", "right"):
            await c.call("player_queues/next", queue_id=qid)
            msg = "Next"
        elif key in ("prev", "previous", "left"):
            if pos > 5:
                await c.call("player_queues/seek", queue_id=qid, position=0)
                msg = "Start"
            else:
                await c.call("player_queues/previous", queue_id=qid)
                msg = "Previous"
        elif key in ("ff", "rw"):
            step = 20 if key == "ff" else -20
            await c.call("player_queues/seek", queue_id=qid, position=max(0, int(pos + step)))
            msg = f"{step:+d} s"
        elif key in ("up", "down") and self.videos_playing():
            return await self.set_genre(1 if key == "up" else -1)
        elif key in ("sync_up", "sync_down"):
            # up = picture earlier (it was behind the sound), down = picture later
            cfg = self.get_cfg()
            # keep holding and the steps grow (50, 50, 50, 150, 150, 400 ms ...) for multi-second fixes
            now_t = time.time()
            self.sync_run = (self.sync_run + 1) if now_t - getattr(self, "sync_at", 0) < 1.5 else 0
            self.sync_at = now_t
            step = 50 if self.sync_run < 3 else 150 if self.sync_run < 6 else 400
            d = step if key == "sync_up" else -step
            cfg["video"]["offset_ms"] = int(cfg["video"].get("offset_ms") or 0) + d
            conf.save(cfg)
            msg = f"Picture sync {cfg['video']['offset_ms'] / 1000:+.2f} s"
        else:
            return {"ok": False, "error": f"unknown key {key!r}"}
        if video and msg:
            await self.mpv.osd(msg)
        return {"ok": True, "did": msg, "video": video}

    # ------------------------------------------------------------ TV input on/off screen
    def videos_playing(self):
        n = ma_source.state.get("now") or {}
        return is_video(n.get("url") or "") and n.get("status") in ("Playing", "Paused")

    async def stop_videos(self, why):
        c = ma_source._client
        qid = ma_source.state.get("queue_id")
        if c and qid:
            print("video: stopping -", why, flush=True)
            self.stopped_at = time.time()
            await c.call("player_queues/stop", queue_id=qid)
        self.away = False

    async def tv_screen(self, on):
        was, self.screen_on = self.screen_on, on
        if on:
            self.away = False
        elif was and self.videos_playing():
            if ma_source.state.get("members"):
                self.away = True     # speakers are playing along: carry on until they stop
                print("video: TV left the input, speakers still playing - carrying on", flush=True)
            else:
                await self.stop_videos("TV left the input")
        return {"ok": True, "screen_on": on, "away": self.away}

    async def check_away(self):
        if not self.away:
            return
        if not self.videos_playing():
            self.away = False
        elif not ma_source.state.get("members"):
            await self.stop_videos("TV is elsewhere and the last speaker has gone")

    # ------------------------------------------------------------ swap music <-> videos
    async def swap(self):
        c = ma_source._client
        qid = ma_source.state.get("queue_id") or ma_source.state.get("player_id")
        n = ma_source.state.get("now") or {}
        st = self.load_shuffle()
        if self.videos_playing():
            saved = st.get("music")
            if not saved:
                await self.mpv.osd("No music to go back to")
                return {"ok": False, "error": "no music saved"}
            await c.call("player_queues/play_media", queue_id=qid, media=saved["uris"], option="replace")
            await asyncio.sleep(1.0)
            if saved.get("index"):
                await c.call("player_queues/play_index", queue_id=qid, index=saved["index"])
                await asyncio.sleep(1.0)
            if saved.get("pos", 0) > 3:
                await c.call("player_queues/seek", queue_id=qid, position=int(saved["pos"]))
            return {"ok": True, "did": "back to the music"}
        if n.get("status") in ("Playing", "Paused") and qid:
            q = await c.call("player_queues/get", queue_id=qid) or {}
            items = await c.call("player_queues/items", queue_id=qid, limit=500, offset=0) or []
            uris = []
            for it in items:
                mi = it.get("media_item") or {}
                u = mi.get("uri") or it.get("uri")
                if u:
                    uris.append(u)
            if uris:
                pos = n.get("position", 0) / 1e6 + (time.time() - n.get("updated", time.time())
                                                    if n.get("status") == "Playing" else 0)
                st["music"] = {"uris": uris, "index": int(q.get("current_index") or 0), "pos": round(pos)}
                self.save_shuffle(st)
        r = await self.start(resume=True)
        return {**r, "did": "videos"}

    async def refresh_library(self):
        """New files join what's still to come; deleted files are dropped."""
        st = self.load_shuffle()
        if not st.get("order"):
            return
        base, names = await self.library()
        have = set(names)
        order, i = st["order"], st.get("i", 0)
        cur = order[i] if i < len(order) else None
        kept = [x for x in order if x in have]
        new = [x for x in names if x not in set(order)]
        if len(kept) == len(order) and not new:
            return
        i = kept.index(cur) if cur in kept else min(sum(1 for x in order[:i] if x in have), len(kept))
        random.shuffle(new)
        for x in new:
            kept.insert(random.randint(min(i + 1, len(kept)), len(kept)), x)
        st.update(order=kept, i=i, base=base)
        self.save_shuffle(st)
        print(f"video: library now {len(kept)} ({len(new)} new, {len(order) + len(new) - len(kept)} gone)", flush=True)
        if new:
            self.scan_crops()

    def scan_crops(self):
        """Measure black borders of new files in the background (lowest priority)."""
        try:
            subprocess.Popen(["systemd-run", "--unit=mtv-cropscan-" + str(int(time.time())), "--nice=19",
                              "-p", "CPUWeight=5", "-p", "IOWeight=10",
                              "--working-directory=" + os.path.dirname(os.path.abspath(__file__)),
                              sys.executable, "cropscan.py"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as exc:
            print("video: crop scan not started:", repr(exc), flush=True)

    # ------------------------------------------------------------ shuffle
    async def listing(self, url):
        """(files, folders) of one nginx autoindex page (JSON, or HTML as a fallback)."""
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
            async with s.get(url) as r:
                if r.status == 404:
                    return [], []
                text = await r.text()
        files, dirs = [], []
        try:
            for f in json.loads(text):
                (dirs if f.get("type") == "directory" else files).append(f["name"])
        except ValueError:
            for href in re.findall(r'href="([^"?#]+)"', text):
                h = urllib.parse.unquote(href)
                if h.endswith("/") and h not in ("../", "/"):
                    dirs.append(h.rstrip("/"))
                elif "/" not in h:
                    files.append(h)
        return files, dirs

    def base_url(self):
        base = (self.cfg.get("library_url") or "").rstrip("/") + "/"
        if base == "/":
            raise RuntimeError("video library URL not set")
        return base

    async def library(self, genre=None):
        """(base, names) of the videos in a genre (default: the current one; "All" = every file).
        Genres are folders of links under <library>/genres/<Genre>/ (files stay in the top folder,
        so URLs, crops and captions don't change)."""
        base = self.base_url()
        files, _ = await self.listing(base)
        names = [n for n in files if n.lower().endswith(VIDEO_EXT)]
        genre = genre or self.genre
        if genre and genre != ALL:
            gfiles, _ = await self.listing(base + "genres/" + urllib.parse.quote(genre) + "/")
            have = set(names)
            names = [n for n in gfiles if n in have]   # a link to a deleted file is ignored
        return base, names

    async def genres(self):
        base = self.base_url()
        _, dirs = await self.listing(base + "genres/")
        big = []
        for g in dirs:   # a new genre shows once it has a few videos
            files, _ = await self.listing(base + "genres/" + urllib.parse.quote(g) + "/")
            if len(files) >= 5 or g == self.genre:
                big.append(g)
        dirs = big
        pref = [g for g in GENRE_ORDER if g in dirs]
        return [ALL] + pref + sorted(g for g in dirs if g not in pref)

    @property
    def genre(self):
        return self.load_shuffle().get("genre") or ALL

    def switch_genre(self, new):
        """Make `new` the current genre, keeping each genre's own place in its shuffle."""
        st = self.load_shuffle()
        old = st.get("genre") or ALL
        saved = st.setdefault("genres", {})
        saved[old] = {"order": st.get("order", []), "i": st.get("i", 0)}
        nxt = saved.get(new, {})
        st.update(genre=new, order=nxt.get("order", []), i=nxt.get("i", 0), pos=0)
        self.save_shuffle(st)
        print("video: genre", old, "->", new, flush=True)

    async def set_genre(self, step):
        """Up/Down: next/previous genre, and jump straight to a video from it (speakers stay)."""
        gs = await self.genres()
        old = self.genre
        new = gs[(gs.index(old) + step) % len(gs)] if old in gs else ALL
        self.switch_genre(new)
        r = await self.start()
        await self.mpv.osd(f"{new}  ({r.get('left_in_shuffle', 0)} to go)" if new != ALL else "All videos")
        return {**r, "did": "genre " + new}

    def load_shuffle(self):
        try:
            with open(SHUFFLE_STATE) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {"order": [], "i": 0, "pos": 0}

    def save_shuffle(self, st):
        tmp = SHUFFLE_STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, SHUFFLE_STATE)

    async def start(self, queue_id=None, fresh=False, solo=False, resume=False):
        """Play the shuffled videos on this player (or the given MA queue/group).
        Starts with the next video not yet seen (no repeats until all have played);
        resume=True carries on the last one where it stopped (used by swap);
        fresh=True reshuffles everything; solo=True takes any joined speakers out first."""
        c = ma_source._client
        if c is None:
            raise RuntimeError("not connected to Music Assistant")
        base, names = await self.library()
        if not names:
            raise RuntimeError("no video files found at " + base)
        if any(n not in set(self.load_shuffle().get("order", [])) for n in names):
            self.scan_crops()
        st = self.load_shuffle()
        have = set(names)
        order = [n for n in st.get("order", []) if n in have]
        i = min(st.get("i", 0), len(order))
        new = [n for n in names if n not in set(order)]
        random.shuffle(new)
        for n in new:  # new files go somewhere in what's still to come
            order.insert(random.randint(i, len(order)), n)
        if not resume and float(st.get("pos") or 0) > 0:
            i, st["pos"] = i + 1, 0       # it was part-watched: start with the next one
        if not resume:
            st["pos"] = 0
        if fresh or i >= len(order):
            random.shuffle(order)
            i, st["pos"] = 0, 0
        want = self.first[0] if self.first and time.time() - self.first[1] < 600 else None
        self.first = None
        if want:                     # a requested video plays first; the shuffle itself is untouched
            st["pos"] = 0
        st.update(order=order, i=i, base=base)
        self.save_shuffle(st)
        self.queue_id = queue_id or ma_source.state.get("player_id")
        if solo:
            others = ma_source.state.get("members") or []
            if others:
                try:
                    await c.call("players/cmd/set_members", target_player=self.queue_id,
                                 player_ids_to_remove=others)
                except Exception as exc:
                    print("video: could not drop speakers:", repr(exc), flush=True)
        self.away = False
        upcoming = (order[i:] + order[:i])[:QUEUE_AHEAD]
        urls = [base + urllib.parse.quote(n) for n in upcoming]
        if want:
            urls.insert(0, base + urllib.parse.quote(want))
            upcoming = [want] + upcoming
        await c.call("player_queues/play_media", queue_id=self.queue_id, media=urls, option="replace")
        pos = float(st.get("pos") or 0)
        if pos > 5:
            await asyncio.sleep(1.5)
            await c.call("player_queues/seek", queue_id=self.queue_id, position=int(pos))
        return {"ok": True, "queue_id": self.queue_id, "first": upcoming[0], "resume_at": int(pos),
                "left_in_shuffle": len(order) - i}

    @property
    def inserted(self):
        """A video played out of turn (request / resume): not a step in the shuffle. Kept in the
        state file so a restart of this service doesn't forget it."""
        return self.load_shuffle().get("inserted")

    @inserted.setter
    def inserted(self, name):
        st = self.load_shuffle()
        st["inserted"] = name
        self.save_shuffle(st)

    async def play_name(self, name):
        """Play this file now (e.g. a video just downloaded on request): it is slotted in and
        starts at once; the genre and the shuffle carry on unchanged after it. If the videos
        aren't on, they start with it (Denon only, like any start)."""
        base, every = await self.library(ALL)
        if name not in every:
            raise RuntimeError("no such video: " + name)
        self.inserted = name          # keep_shuffle must not treat it as a step in the shuffle
        self.started_at = time.time()
        self.stopped_at = 0.0
        if self.videos_playing() and ma_source._client:
            await ma_source._client.call("player_queues/play_media", queue_id=self.queue_id or ma_source.state.get("player_id"),
                                         media=[base + urllib.parse.quote(name)], option="play")
            return {"ok": True, "did": "inserted " + name}
        self.first = (name, time.time())
        r = await self.start(solo=True)
        return {**r, "did": "started with " + name}

    async def keep_shuffle(self):
        """Note progress (to carry on next time) and top the MA queue up as it plays."""
        while True:
            await asyncio.sleep(5)
            try:
                await self.check_away()
            except Exception as exc:
                print("video library:", repr(exc), flush=True)
            try:
                n = ma_source.state.get("now") or {}
                url = n.get("url") or ""
                st = self.load_shuffle()
                base = st.get("base")
                if not base or not url.startswith(base) or n.get("status") not in ("Playing", "Paused"):
                    continue
                name = urllib.parse.unquote(url[len(base):])
                order = st["order"]
                if name not in order or name == st.get("inserted"):
                    continue
                i = order.index(name)
                pos = n["position"] / 1e6
                length = (n.get("length") or 0) / 1e6
                if length and pos > length - 15:   # nearly over: next time start with the next one
                    i, pos = i + 1, 0
                if i != st["i"] or abs(pos - st.get("pos", 0)) > 10:
                    st.update(i=i, pos=round(pos))
                    self.save_shuffle(st)
                left = ma_source.state.get("queue_left")
                qid = ma_source.state.get("queue_id")
                if left is not None and left < 3 and qid and ma_source._client:
                    # the library is only re-read now and at start, when the drive is busy
                    # anyway (a timer would keep waking the USB drive the videos live on)
                    await self.refresh_library()
                    st = self.load_shuffle()
                    order = st["order"]
                    i = order.index(name) if name in order else st.get("i", 0)
                    k = len(order)
                    nxt = [order[(i + 1 + j) % k] for j in range(left, left + QUEUE_AHEAD)]
                    await ma_source._client.call("player_queues/play_media", queue_id=qid,
                                                 media=[base + urllib.parse.quote(x) for x in nxt], option="add")
                    print(f"video: added {len(nxt)} more videos to the queue", flush=True)
                    await asyncio.sleep(10)
            except Exception as exc:
                print("video shuffle:", repr(exc), flush=True)
