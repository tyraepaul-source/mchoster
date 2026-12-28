"""The "type these letters" picture on the sign-up page.

A picture's code carries when it was made and a random part, signed. The letters
follow from the code and the site's secret key, so nothing has to be stored for a
picture that is only looked at: asking for a million of them costs no memory. A
code is good for one answer, right or wrong.

This stops simple bots. It doesn't stop a program made to read such pictures,
which is why auth.py also limits how often one network can try.
"""
import base64
import hashlib
import hmac
import math
import random
import secrets
import struct
import threading
import time
import zlib

import config as site_cfg

LENGTH = 5
VALID = 15 * 60
WIDTH, HEIGHT = 260, 88
INK, PAPER = 45, 242

# Drawn as lines on a grid 4 wide and 6 high. Only characters
# that still can't be mistaken for each other with a line through them.
GLYPHS = {
    "A": ["06 20 46", "14 34"],
    "C": ["41 30 10 01 05 16 36 45"],
    "E": ["40 00 06 46", "03 33"],
    "H": ["00 06", "40 46", "03 43"],
    "K": ["00 06", "40 03 46"],
    "M": ["06 00 23 40 46"],
    "R": ["06 00 30 41 42 33 03", "23 46"],
    "T": ["00 40", "20 26"],
    "W": ["00 16 22 36 40"],
    "X": ["00 46", "40 06"],
    "Y": ["00 23 40", "23 26"],
    "3": ["01 10 30 41 42 33 13", "33 44 45 36 16 05"],
    "7": ["00 40 16"],
}
LETTERS = "".join(GLYPHS)

_used: dict[str, float] = {}
_lock = threading.Lock()


def _digest(purpose: str, text: str) -> bytes:
    return hmac.new(site_cfg.secret_key().encode(), f"captcha {purpose} {text}".encode(), hashlib.sha256).digest()


def _answer(body: str) -> str:
    n = int.from_bytes(_digest("letters", body), "big")
    out = ""
    for _ in range(LENGTH):
        n, i = divmod(n, len(LETTERS))
        out += LETTERS[i]
    return out


def new() -> dict:
    """{"code", "image"}: the image is an address to show directly."""
    body = f"{int(time.time())}.{secrets.token_hex(12)}"
    return {"code": f"{body}.{_digest('code', body).hex()[:32]}",
            "image": "data:image/png;base64," + base64.b64encode(draw(_answer(body))).decode()}


def check(code: str, typed: str) -> bool:
    body, _, signature = code.rpartition(".")
    if not hmac.compare_digest(signature.encode(), _digest("code", body).hex()[:32].encode()):
        return False
    now, made = time.time(), int(body.split(".")[0])     # signed, so it is ours
    if now - made > VALID:
        return False
    with _lock:
        for old in [c for c, until in _used.items() if until < now]:
            del _used[old]
        if body in _used:
            return False
        _used[body] = made + VALID + 1
    typed = "".join(typed.split()).upper()
    return hmac.compare_digest(typed.encode(), _answer(body).encode())


# ------------------------------------------------------------------ the picture

def _strokes(text, rnd):
    """Lines of the bent letters, as lists of points."""
    bend, phase, length = rnd.uniform(3, 6), rnd.uniform(0, 6.3), rnd.uniform(55, 90)
    step = (WIDTH - 36) / len(text)
    out = []
    for i, char in enumerate(text):
        size, wide = rnd.uniform(7, 8.2), rnd.uniform(.85, 1.02)
        turn, slant = rnd.uniform(-.24, .24), rnd.uniform(-.16, .16)
        cx = 18 + step * (i + .5) + rnd.uniform(-4, 4)
        cy = HEIGHT / 2 + rnd.uniform(-7, 7)
        for line in GLYPHS[char]:
            corners = [(int(p[0]) - 2, int(p[1]) - 3) for p in line.split()]
            points = []
            for (ax, ay), (bx, by) in zip(corners, corners[1:]):
                for k in range(4):                       # in pieces, so that lines bend too
                    points.append((ax + (bx - ax) * k / 4, ay + (by - ay) * k / 4))
            points.append(corners[-1])
            bent = []
            for x, y in points:
                x, y = (x + slant * y) * size * wide, y * size
                x, y = (cx + x * math.cos(turn) - y * math.sin(turn),
                        cy + x * math.sin(turn) + y * math.cos(turn))
                bent.append((x + bend / 2 * math.sin(y / 14 + phase), y + bend * math.sin(x / length * 6.3 + phase)))
            out.append((bent, rnd.uniform(1.9, 2.5)))
    for _ in range(2):                                   # and thin lines right through them
        a, b = rnd.uniform(18, HEIGHT - 18), rnd.uniform(18, HEIGHT - 18)
        wave, at = rnd.uniform(5, 13), rnd.uniform(0, 6.3)
        out.append(([(x, a + (b - a) * x / WIDTH + wave * math.sin(x / 32 + at))
                     for x in range(0, WIDTH + 1, 10)], .7))
    return out


def draw(text: str) -> bytes:
    rnd = random.SystemRandom()
    dots = random.Random(rnd.random())
    ink = [bytearray(WIDTH) for _ in range(HEIGHT)]      # 0 nothing .. 255 full
    for points, half in _strokes(text, rnd):
        for (ax, ay), (bx, by) in zip(points, points[1:]):
            dx, dy = bx - ax, by - ay
            square = dx * dx + dy * dy or 1
            left, right = max(0, int(min(ax, bx) - half - 1)), min(WIDTH, int(max(ax, bx) + half + 2))
            for y in range(max(0, int(min(ay, by) - half - 1)), min(HEIGHT, int(max(ay, by) + half + 2))):
                row = ink[y]
                for x in range(left, right):
                    t = ((x - ax) * dx + (y - ay) * dy) / square
                    t = 0 if t < 0 else 1 if t > 1 else t
                    cover = half + .5 - math.hypot(x - ax - t * dx, y - ay - t * dy)
                    if cover > 0:
                        cover = 255 if cover >= 1 else int(cover * 255)
                        if cover > row[x]:
                            row[x] = cover
    for _ in range(WIDTH * HEIGHT // 80):
        x, y = dots.randrange(WIDTH - 1), dots.randrange(HEIGHT - 1)
        shade = 0 if ink[y][x] > 128 else dots.randrange(90, 220)
        for xx, yy in ((x, y), (x + 1, y), (x, y + 1)):
            ink[yy][xx] = shade
    scale = bytes(PAPER + (INK - PAPER) * i // 255 for i in range(256))
    rows = b"".join(b"\0" + row.translate(scale) for row in ink)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))
