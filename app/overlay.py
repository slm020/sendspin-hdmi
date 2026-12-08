"""On-screen graphics drawn by mpv over the video (ASS via osd-overlay): a lower-third caption
with the song title and artist, and an optional rainbow logo in the top-right corner."""
import colorsys
import math
import os
import datetime
import re

try:
    from zoneinfo import ZoneInfo
    LONDON = ZoneInfo("Europe/London")   # the box itself runs on UTC
except Exception:
    LONDON = None
import urllib.parse

W, H = 1920, 1080
FONT = "Noto Sans"
FONT_FILES = {"bold": "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
              "regular": "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"}
CAPTION_ID, LOGO_ID, CLOCK_ID, CARD_ID = 1, 2, 3, 4

TITLE_SIZE, ARTIST_SIZE, ARTIST_SPACING = 50, 30, 3
PAD_X, PAD_TOP, GAP, PAD_BOTTOM, EDGE = 40, 24, 8, 26, 8
LEFT, BOTTOM, RADIUS = 64, 36, 16

_fonts = {}


def _font(kind, size):
    key = (kind, size)
    if key not in _fonts:
        try:
            from PIL import ImageFont
            _fonts[key] = ImageFont.truetype(FONT_FILES[kind], size)
        except Exception:
            _fonts[key] = None
    return _fonts[key]


def text_width(text, kind, size, spacing=0):
    f = _font(kind, size)
    w = f.getlength(text) if f else len(text) * size * (0.58 if kind == "bold" else 0.52)
    return w + spacing * len(text)


def esc(text):
    return text.replace("\\", "∖").replace("{", "(").replace("}", ")").replace("\n", " ")


def ass_colour(r, g, b):
    return f"&H{b:02X}{g:02X}{r:02X}&"


def rainbow(t):
    r, g, b = colorsys.hsv_to_rgb(t % 1.0, 0.85, 1.0)
    return ass_colour(int(r * 255), int(g * 255), int(b * 255))


JUNK = re.compile(r"\s*[\(\[][^\)\]]*(official|video|audio|lyric|hd|hq|4k|remaster|explicit|clean)[^\)\]]*[\)\]]",
                  re.I)


def song_from(url, title="", artist=""):
    """(title, artist, year). File names are 'Artist - Song Title - Year.ext' (year optional);
    they are more reliable than the tags."""
    name = os.path.splitext(urllib.parse.unquote(url.rsplit("/", 1)[-1]))[0]
    name = JUNK.sub("", name).strip()
    year = ""
    parts = [x.strip() for x in name.split(" - ")]
    if len(parts) >= 3 and re.fullmatch(r"(19|20)\d\d", parts[-1]):
        year = parts.pop()
    if len(parts) >= 2:
        return " - ".join(parts[1:]), parts[0], year
    return (title or name), artist, year


def rounded_rect(x, y, w, h, r):
    k = r * 0.5523   # bezier circle constant
    p = [f"m {x + r} {y}", f"l {x + w - r} {y}",
         f"b {x + w - r + k} {y} {x + w} {y + r - k} {x + w} {y + r}", f"l {x + w} {y + h - r}",
         f"b {x + w} {y + h - r + k} {x + w - r + k} {y + h} {x + w - r} {y + h}", f"l {x + r} {y + h}",
         f"b {x + r - k} {y + h} {x} {y + h - r + k} {x} {y + h - r}", f"l {x} {y + r}",
         f"b {x} {y + r - k} {x + r - k} {y} {x + r} {y}"]
    return " ".join(p)


def caption(title, artist, year="", genre=""):
    title, artist = esc(title), esc(artist.upper())
    if year:
        artist = f"{artist}  \u00b7  {year}" if artist else year
    tw = text_width(title, "bold", TITLE_SIZE)
    aw = text_width(artist, "regular", ARTIST_SIZE, ARTIST_SPACING) if artist else 0
    # one see-through bar right across the bottom; the clock is drawn into its right end
    w = W - 2 * LEFT
    h = box_height()
    x, y = LEFT, H - BOTTOM - h
    ev = []
    # soft shadow, then the box
    ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\blur14\\1c&H000000&\\1a&H90&\\p1}}"
              f"{rounded_rect(x + 4, y + 8, w, h, RADIUS)}{{\\p0}}")
    ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H120E0B&\\1a&H38&\\p1}}"
              f"{rounded_rect(x, y, w, h, RADIUS)}{{\\p0}}")
    # rainbow edge: thin vertical stripes down the left side, clipped to the rounded box
    ev += rainbow_edges(x, y, w, h)
    if genre:
        # genre in the middle of the bar; the arrows hint that Up/Down change it
        gx, gy = W // 2, y + h / 2
        ev.append(f"{{\\an2\\pos({gx},{gy - 15:.0f})\\fn{FONT}\\b0\\fs16\\bord0\\shad0\\1c&H909090&\\1a&H90&}}\u25b2")
        ev.append(f"{{\\an5\\pos({gx},{gy:.0f})\\fn{FONT}\\b0\\fs26\\fsp4\\bord0\\shad0\\1c&HB4B4B4&\\1a&H70&\\q2}}{esc(genre.upper())}")
        ev.append(f"{{\\an8\\pos({gx},{gy + 15:.0f})\\fn{FONT}\\b0\\fs16\\bord0\\shad0\\1c&H909090&\\1a&H90&}}\u25bc")
    tx = x + EDGE + PAD_X
    ev.append(f"{{\\an7\\pos({tx},{y + PAD_TOP - 6})\\fn{FONT}\\b1\\fs{TITLE_SIZE}\\bord0\\shad0"
              f"\\1c&HFFFFFF&\\q2}}{title}")
    if artist:
        ev.append(f"{{\\an7\\pos({tx},{y + PAD_TOP + TITLE_SIZE + GAP})\\fn{FONT}\\b0\\fs{ARTIST_SIZE}"
                  f"\\fsp{ARTIST_SPACING}\\bord0\\shad0\\1c&HC8C8C8&\\q2}}{artist}")
    return "\n".join(ev)


def logo(text, phase):
    """Rainbow logo, top right; the colours drift slowly with phase (seconds).
    A trailing ' MTV' goes big on its own line under the rest."""
    if not text:
        return ""
    if text.upper().endswith(" MTV") and len(text) > 4:
        lines = [(text[:-4], 46, "\\b1\\i1"), (text[-3:], 104, "\\b1\\i0")]
    else:
        lines = [(text, 56, "\\b1\\i1")]
    total = max(1, len(text.replace(" ", "")))
    out, i = [], 0
    for li, (part, size, style) in enumerate(lines):
        if li:
            out.append("\\N")
        out.append(f"{{\\fs{size}{style}}}")
        for ch in part:
            if ch == " ":
                out.append(" ")
                continue
            out.append(f"{{\\1c{rainbow(phase / 12.0 + i / total * 0.9)}}}{esc(ch)}")
            i += 1
    # lines centred on each other, the block still right-aligned to the corner
    widest = max(text_width(part, "bold", size) for part, size, _ in lines)
    cx = W - 32 - widest / 2
    return (f"{{\\an8\\pos({cx:.0f},18)\\fn{FONT}\\bord3\\3c&H000000&\\3a&H60&\\shad3\\4c&H000000&"
            f"\\4a&H90&\\blur1.2\\q2}}" + "".join(out))


def card(text, phase, genre=""):
    """Full-screen "between videos" card (shown while mpv is idle or loading the next file,
    instead of mpv's own "drop files here" screen): dark background, a slow rainbow glow,
    the logo big in the middle and the genre underneath."""
    text = text or "Music Videos"
    ev = [f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H0C0807&\\1a&H00&\\p1}}m 0 0 l {W} 0 l {W} {H} l 0 {H}{{\\p0}}"]
    # soft drifting glow: a few big blurred blobs in rainbow colours
    for i in range(5):
        a = phase / 7.0 + i * 1.2566
        bx, by = W / 2 + math.cos(a) * 360, H / 2 - 20 + math.sin(a * 1.3) * 140
        r = 300
        ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\blur90\\1c{rainbow(phase / 20.0 + i / 5)}\\1a&HC8&\\p1}}"
                  f"m {bx - r:.0f} {by:.0f} b {bx - r:.0f} {by - r * 1.1:.0f} {bx + r:.0f} {by - r * 1.1:.0f} {bx + r:.0f} {by:.0f} "
                  f"b {bx + r:.0f} {by + r * 1.1:.0f} {bx - r:.0f} {by + r * 1.1:.0f} {bx - r:.0f} {by:.0f}{{\\p0}}")
    if text.upper().endswith(" MTV") and len(text) > 4:
        lines = [(text[:-4], 96, "\\b1\\i1"), (text[-3:], 300, "\\b1\\i0")]
    else:
        lines = [(text, 140, "\\b1\\i1")]
    total = max(1, len(text.replace(" ", "")))
    out, i = [], 0
    for li, (part, size, style) in enumerate(lines):
        if li:
            out.append("\\N")
        out.append(f"{{\\fs{size}{style}}}")
        for ch in part:
            if ch == " ":
                out.append(" ")
                continue
            out.append(f"{{\\1c{rainbow(phase / 10.0 + i / total * 0.9)}}}{esc(ch)}")
            i += 1
    ev.append(f"{{\\an5\\pos({W // 2},{H // 2 - 50})\\fn{FONT}\\bord5\\3c&H000000&\\3a&H40&"
              f"\\shad6\\4c&H000000&\\4a&H70&\\blur2\\q2}}" + "".join(out))
    # thin rainbow rule and the genre under the logo
    y, rw = H // 2 + 250, 560
    n = 28
    for k in range(n):
        x0 = W / 2 - rw / 2 + rw * k / n
        ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c{rainbow(phase / 10.0 + k / n * 0.9)}\\p1}}"
                  f"m {x0:.1f} {y} l {x0 + rw / n + 1:.1f} {y} l {x0 + rw / n + 1:.1f} {y + 5} l {x0:.1f} {y + 5}{{\\p0}}")
    label = (genre or "All videos").upper()
    ev.append(f"{{\\an8\\pos({W // 2},{y + 26})\\fn{FONT}\\b0\\fs36\\fsp10\\bord0\\shad0"
              f"\\1c&HDCDCDC&\\q2}}{esc(label)}")
    ev.append(f"{{\\an8\\pos({W // 2},{y + 84})\\fn{FONT}\\b0\\fs24\\fsp6\\bord0\\shad0"
              f"\\1c&H8C8C8C&\\q2}}UP NEXT \u2026")
    return "\n".join(ev)


def box_height():
    return PAD_TOP + TITLE_SIZE + GAP + ARTIST_SIZE + PAD_BOTTOM + 6


def clock():
    """News-channel style clock, bottom right, the same height and style as the caption box:
    big time | day over date."""
    now = datetime.datetime.now(LONDON) if LONDON else datetime.datetime.now()
    t = now.strftime("%H:%M")
    day, date = now.strftime("%A").upper(), now.strftime("%-d %b").upper()
    h = box_height()
    tw = text_width(t, "bold", 64)
    dw = max(text_width(day, "regular", 24, 3), text_width(date, "bold", 34, 1))
    w = int(PAD_X + tw + 28 + 2 + 28 + dw + PAD_X + EDGE)
    x, y = W - LEFT - w, H - BOTTOM - h
    ev = []
    cy = y + h / 2
    tx = x + PAD_X
    ev.append(f"{{\\an4\\pos({tx},{cy:.0f})\\fn{FONT}\\b1\\fs64\\bord0\\shad0\\1c&HFFFFFF&\\q2}}{t}")
    lx = tx + tw + 28
    ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HFFFFFF&\\1a&HA0&\\p1}}"
              f"m {lx:.0f} {y + 30} l {lx + 2:.0f} {y + 30} l {lx + 2:.0f} {y + h - 30} l {lx:.0f} {y + h - 30}{{\\p0}}")
    dx = lx + 2 + 28
    ev.append(f"{{\\an1\\pos({dx:.0f},{cy - 2:.0f})\\fn{FONT}\\b0\\fs24\\fsp3\\bord0\\shad0"
              f"\\1c&HC8C8C8&\\q2}}{day}")
    ev.append(f"{{\\an7\\pos({dx:.0f},{cy + 2:.0f})\\fn{FONT}\\b1\\fs34\\fsp1\\bord0\\shad0"
              f"\\1c&HFFFFFF&\\q2}}{date}")
    return "\n".join(ev)


def rainbow_edges(x, y, w, h, n=12):
    ev = []
    clip = rounded_rect(x, y, w, h, RADIUS)
    for i in range(n):
        y0, y1 = y + h * i / n, y + h * (i + 1) / n + 1
        c = rainbow(i / n * 0.85)
        for ex in (x, x + w - EDGE):
            ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c{c}\\1a&H00&\\clip(1,{clip})\\p1}}"
                      f"m {ex} {y0:.1f} l {ex + EDGE} {y0:.1f} l {ex + EDGE} {y1:.1f} l {ex} {y1:.1f}{{\\p0}}")
    return ev
