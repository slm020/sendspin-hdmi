"""Measure the black borders baked into each music video (old 4:3 / letterboxed uploads) so the
player can crop them off. Run at low priority; it only scans files it has not measured yet.
Result: /var/lib/sendspin-hdmi/video-crops.json  {file name: "WxH+X+Y" or ""}"""
import json
import os
import re
import subprocess
import sys
import urllib.parse

import video

OUT = "/var/lib/sendspin-hdmi/video-crops.json"
CROP = re.compile(r"crop=(\d+):(\d+):(\d+):(\d+)")


def probe(url):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height:format=duration", "-of", "json", url],
                       capture_output=True, text=True, errors="replace", timeout=60)
    d = json.loads(r.stdout or "{}")
    s = (d.get("streams") or [{}])[0]
    return int(s.get("width") or 0), int(s.get("height") or 0), float(d.get("format", {}).get("duration") or 0)


def measure(url):
    w, h, dur = probe(url)
    if not w or not h or dur < 20:
        return ""
    box = None   # union of the picture area over a few points in the video (dark scenes crop too much)
    for frac in (0.15, 0.35, 0.55, 0.75):
        r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{dur * frac:.1f}", "-i", url,
                            "-frames:v", "30", "-vf", "cropdetect=limit=24:round=2:reset=0", "-an",
                            "-f", "null", "-"], capture_output=True, text=True, errors="replace", timeout=120)
        m = CROP.findall(r.stderr)
        if not m:
            continue
        cw, ch, cx, cy = map(int, m[-1])
        if cw < w * 0.3 or ch < h * 0.3:
            continue   # a nearly black frame says nothing
        b = (cx, cy, cx + cw, cy + ch)
        box = b if box is None else (min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3]))
    if box is None:
        return ""
    cw, ch = box[2] - box[0], box[3] - box[1]
    if cw >= w * 0.96 and ch >= h * 0.96:
        return ""   # no real border
    return f"{cw}x{ch}+{box[0]}+{box[1]}"


def main():
    import config as conf
    try:
        done = json.load(open(OUT))
    except Exception:
        done = {}
    import asyncio
    base, files = asyncio.run(video.Video(conf.load).library(video.ALL))
    todo = [f for f in files if f not in done]
    print(f"{len(todo)} to scan of {len(files)}", flush=True)
    for i, f in enumerate(todo, 1):
        try:
            done[f] = measure(base + urllib.parse.quote(f))
        except Exception as exc:
            print(f, repr(exc), flush=True)
            continue
        if done[f]:
            print(f"{i}/{len(todo)} {f}: {done[f]}", flush=True)
        tmp = OUT + ".tmp"
        json.dump(done, open(tmp, "w"), indent=0, ensure_ascii=False)
        os.replace(tmp, OUT)


if __name__ == "__main__":
    sys.exit(main())
