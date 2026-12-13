"""Music videos page for other screens (tablets, phones): /mv

- browse the video library by genre, tap one to play it, and the usual buttons
  (previous, -10 s, play/pause, +10 s, next, stop), all through the same video mode
  the HDMI screen uses;
- "Watch": the tablet shows the video itself, muted, in step with the music. The sound
  stays on the speakers; like the HDMI screen, only the picture follows.

Tablets get a 720p H.264 stream made by Jellyfin (on its GPU), so they never have to
decode 4K/AV1 files. The page only reaches Jellyfin through this proxy, which holds the
API key and lets through nothing but the HLS playlist/segments and the poster image of
items in the music-video map (so the key can't be used for anything else on the LAN).

Settings: video.jellyfin_url + video.jellyfin_key (optional: without them, Watch is off).
"""
import asyncio
import re
import time
import urllib.parse

import aiohttp
from aiohttp import web

import ma_source
import video as video_mode

STREAM = {"VideoCodec": "h264", "AudioCodec": "aac", "MaxWidth": "1280", "MaxHeight": "720",
          "VideoBitrate": "3000000", "AudioBitrate": "128000", "SegmentContainer": "ts",
          "TranscodingMaxAudioChannels": "2"}
SEGMENT = re.compile(r"^(main\.m3u8|hls1/main/-?\d+\.ts)$")
SID = re.compile(r"^[A-Za-z0-9]{6,40}$")


class MusicVideosWeb:
    def __init__(self, get_cfg, get_video):
        self.get_cfg = get_cfg
        self.get_video = get_video
        self.items = {}          # file name -> Jellyfin item id
        self.ids = set()
        self.items_at = 0.0
        self.genre_cache = (0.0, None)
        self.session = None
        self.stats = {}

    @property
    def cfg(self):
        return self.get_cfg()["video"]

    @property
    def video(self):
        return self.get_video()

    def jf(self):
        url = (self.cfg.get("jellyfin_url") or "").rstrip("/")
        key = self.cfg.get("jellyfin_key") or ""
        return (url, {"Authorization": f'MediaBrowser Token="{key}"'}) if url and key else (None, None)

    async def http(self):
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        return self.session

    # ------------------------------------------------------------ Jellyfin item map
    async def load_items(self, force=False):
        url, hdr = self.jf()
        if not url or (not force and time.time() - self.items_at < 600 and self.items):
            return
        s = await self.http()
        async with s.get(url + "/Items", headers=hdr, params={
                "Recursive": "true", "IncludeItemTypes": "MusicVideo", "Fields": "Path"}) as r:
            r.raise_for_status()
            data = await r.json()
        items = {}
        for it in data.get("Items", []):
            path = it.get("Path") or ""
            if "/genres/" in path:      # genre folders are links to the same files
                continue
            items[path.rsplit("/", 1)[-1]] = it["Id"]
        self.items, self.ids, self.items_at = items, set(items.values()), time.time()

    async def item_for(self, name):
        if not name:
            return None
        try:
            await self.load_items()
            if name not in self.items and time.time() - self.items_at > 60:
                await self.load_items(force=True)   # a video added since
        except Exception as exc:
            print("mv: jellyfin items:", repr(exc), flush=True)
        return self.items.get(name)

    # ------------------------------------------------------------ what's playing
    def now_name(self):
        n = ma_source.state.get("now") or {}
        url = n.get("url") or ""
        if not video_mode.is_video(url):
            return None
        return urllib.parse.unquote(url.rsplit("/", 1)[-1])

    async def api_now(self, _req):
        n = ma_source.state.get("now") or {}
        name = self.now_name()
        status = n.get("status")
        out = {"t": time.time(), "name": name, "playing": status == "Playing",
               "active": bool(name) and status in ("Playing", "Paused"),
               "genre": self.video.genre if self.video else None,
               "logo": (self.video.cfg.get("logo_text") or "") if self.video else "",
               "caption": bool(self.video.cfg.get("caption", True)) if self.video else True,
               "clock": bool(self.video.cfg.get("clock", True)) if self.video else True,
               "watch": bool(self.jf()[0])}
        if name and out["active"]:
            pos = n.get("position", 0) / 1e6
            if status == "Playing":
                pos += max(0.0, time.time() - n.get("updated", time.time()))
            out.update(pos=round(pos, 3), length=round((n.get("length") or 0) / 1e6, 1),
                       item=await self.item_for(name))
        out["members"] = await self.member_names()
        out["surround"] = await self.surround_on()
        return web.json_response(out, headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------ receiver tile (via Home Assistant)
    def surround(self):
        c = self.cfg
        if c.get("ha_url") and c.get("ha_token") and c.get("surround_entity") and c.get("surround_speaker"):
            return c["ha_url"].rstrip("/"), {"Authorization": "Bearer " + c["ha_token"]}, c["surround_entity"]
        return None

    async def surround_on(self):
        """True/False = receiver on/off; None = no receiver tile configured."""
        s = self.surround()
        if not s:
            return None
        if time.time() - getattr(self, "_sur", (0, None))[0] < 2:
            return self._sur[1]
        try:
            sess = await self.http()
            async with sess.get(f"{s[0]}/api/states/{s[2]}", headers=s[1], timeout=aiohttp.ClientTimeout(total=5)) as r:
                st = (await r.json()).get("state")
            val = st not in ("off", "unavailable", "unknown")
        except Exception:
            val = getattr(self, "_sur", (0, None))[1]
        self._sur = (time.time(), val)
        return val

    async def set_surround(self, on):
        s = self.surround()
        sess = await self.http()
        calls = [("turn_on" if on else "turn_off", {})]
        if on and self.cfg.get("surround_source"):
            calls.append(("select_source", {"source": self.cfg["surround_source"]}))
        for i, (svc, extra) in enumerate(calls):
            if i:
                await asyncio.sleep(4)       # a waking receiver ignores the input change
            async with sess.post(f"{s[0]}/api/services/media_player/{svc}", headers=s[1],
                                 json={"entity_id": s[2], **extra}, timeout=aiohttp.ClientTimeout(total=10)) as r:
                r.raise_for_status()
        self._sur = (time.time(), on)

    async def member_names(self):
        ids = ma_source.state.get("members") or []
        if not ids or not ma_source._client:
            return []
        try:
            players = await self.players()
            return [players.get(i, i) for i in ids]
        except Exception:
            return []

    async def players(self):
        c = ma_source._client
        cached = getattr(self, "_players", (0, {}))
        if time.time() - cached[0] < 300 and cached[1]:
            return cached[1]
        res = await c.call("players/all")
        names = {p["player_id"]: (p.get("display_name") or p.get("name") or p["player_id"]) for p in res or []}
        self._players = (time.time(), names)
        return names

    # ------------------------------------------------------------ library + genres
    async def api_library(self, req):
        v = self.video
        try:
            if time.time() - self.genre_cache[0] > 120 or not self.genre_cache[1]:
                self.genre_cache = (time.time(), await v.genres())
            genre = req.query.get("genre") or v.genre
            _, names = await v.library(genre)
            await self.load_items()
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)
        names = sorted(names, key=str.casefold)
        return web.json_response({"ok": True, "genres": self.genre_cache[1], "genre": genre,
                                  "current": v.genre,
                                  "videos": [{"name": n, "item": self.items.get(n)} for n in names]})

    async def api_genre(self, req):
        """Make this the genre the shuffle plays; if videos are on, jump to one from it."""
        v = self.video
        name = req.query.get("name") or video_mode.ALL
        try:
            if name not in (self.genre_cache[1] or await v.genres()):
                return web.json_response({"ok": False, "error": "no such genre"}, status=400)
            v.switch_genre(name)
            if v.videos_playing():
                r = await v.start()
                return web.json_response({**r, "did": "genre " + name})
            return web.json_response({"ok": True, "did": "genre " + name + " (plays next start)"})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def api_play(self, req):
        """Play one video now; ?join=<speaker name> also brings that speaker in."""
        v = self.video
        try:
            name = req.query.get("name") or ""
            if name:
                r = await v.play_name(name)
            else:
                r = await v.start(solo=True)
            join = req.query.get("join")
            if join:
                r["joined"] = await self.set_member(join, True)
            return web.json_response(r)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def api_speakers(self, _req):
        """Speakers a screen can pick as "the one by me" (MA players, not groups)."""
        try:
            c = ma_source._client
            res = await c.call("players/all")
            me = ma_source.state.get("player_id")
            names = sorted({(p.get("display_name") or p.get("name")) for p in res or []
                            if p.get("type") != "group" and p["player_id"] != me
                            and p.get("available", True) and not p.get("hidden")}, key=str.casefold)
            return web.json_response({"ok": True, "speakers": names, "surround_speaker": self.cfg.get("surround_speaker") or ""})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def api_stats(self, req):
        """Watching screens report how well the picture follows the music (for tuning)."""
        if req.method == "POST":
            try:
                d = await req.json()
                self.stats[str(d.get("room") or "?")[:40]] = {**d, "at": time.time()}
            except Exception:
                pass
            return web.json_response({"ok": True})
        return web.json_response({k: v for k, v in self.stats.items() if time.time() - v["at"] < 600})

    async def api_join(self, req):
        try:
            on = req.query.get("on", "1") == "1"
            sp = self.cfg.get("surround_speaker") or ""
            if sp and self.surround() and (req.query.get("player") or "").casefold() == sp.casefold():
                await self.set_surround(on)
                return web.json_response({"ok": True, "surround": on})
            return web.json_response({"ok": True, "joined": await self.set_member(req.query.get("player") or "", on)})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def set_member(self, name, on):
        """Add/remove an MA speaker (by name) to/from this player's group."""
        c = ma_source._client
        if not c or not name:
            return False
        players = await self.players()
        pid = next((i for i, n in players.items() if n.casefold() == name.casefold()), None)
        if not pid:
            return False
        me = (self.video.queue_id if self.video else None) or ma_source.state.get("player_id")
        if on:
            for _ in range(20):          # a fresh start takes a moment to be playing
                if (ma_source.state.get("now") or {}).get("status") == "Playing":
                    break
                await asyncio.sleep(0.5)
            await c.call("players/cmd/set_members", target_player=me, player_ids_to_add=[pid])
        else:
            await c.call("players/cmd/set_members", target_player=me, player_ids_to_remove=[pid])
        return True

    # ------------------------------------------------------------ Jellyfin proxy (allow-list)
    async def hls(self, req):
        url, hdr = self.jf()
        item, rest = req.match_info["item"], req.match_info["rest"]
        sid = req.query.get("PlaySessionId") or req.query.get("sid") or ""
        if not url or item not in self.ids or not SID.match(sid):
            raise web.HTTPNotFound()
        if rest == "master.m3u8":
            q = dict(STREAM, MediaSourceId=item, PlaySessionId=sid, DeviceId="mvweb-" + sid)
        elif SEGMENT.match(rest):
            q = {k: v for k, v in req.query.items() if k.lower() not in ("api_key", "apikey")}
        else:
            raise web.HTTPNotFound()
        s = await self.http()
        async with s.get(f"{url}/Videos/{item}/{rest}", headers=hdr, params=q,
                         timeout=aiohttp.ClientTimeout(total=60)) as r:
            body = await r.read()
            ctype = r.headers.get("Content-Type", "application/octet-stream").split(";")[0]
            return web.Response(body=body, status=r.status, content_type=ctype,
                                headers={"Cache-Control": "no-store"})

    async def poster(self, req):
        url, hdr = self.jf()
        item = req.match_info["item"]
        if not url or item not in self.ids:
            raise web.HTTPNotFound()
        s = await self.http()
        async with s.get(f"{url}/Items/{item}/Images/Primary", headers=hdr,
                         params={"maxWidth": "400", "quality": "80"}) as r:
            if r.status != 200:
                raise web.HTTPNotFound()
            return web.Response(body=await r.read(), content_type=r.headers.get("Content-Type", "image/jpeg"),
                                headers={"Cache-Control": "max-age=86400"})

    async def stop(self, req):
        """The page closed Watch (or went to sleep): end its Jellyfin transcode now."""
        url, hdr = self.jf()
        sid = req.query.get("sid") or ""
        if url and SID.match(sid):
            s = await self.http()
            try:
                async with s.delete(url + "/Videos/ActiveEncodings", headers=hdr,
                                    params={"DeviceId": "mvweb-" + sid, "PlaySessionId": sid}) as r:
                    await r.read()
            except Exception as exc:
                print("mv: stop transcode:", repr(exc), flush=True)
        return web.json_response({"ok": True})

    def routes(self, static_dir):
        async def page(_req):
            return web.FileResponse(static_dir + "/mv.html", headers={"Cache-Control": "no-cache"})
        return [
            web.get("/mv", page),
            web.get("/api/mv/now", self.api_now),
            web.get("/api/mv/library", self.api_library),
            web.post("/api/mv/genre", self.api_genre),
            web.post("/api/mv/play", self.api_play),
            web.post("/api/mv/join", self.api_join),
            web.get("/api/mv/speakers", self.api_speakers),
            web.get("/api/mv/stats", self.api_stats),
            web.post("/api/mv/stats", self.api_stats),
            web.post("/api/mv/stop", self.stop),
            web.get("/mv/v/{item}/{rest:.+}", self.hls),
            web.get("/mv/poster/{item}", self.poster),
        ]

