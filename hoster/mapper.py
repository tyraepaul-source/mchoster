#!/usr/bin/env python3
"""Draws the map of a Java server's overworld, seen from above. Started by worldmap.py:

    mapper.py <the server's folder> <the map's folder> <seconds>

It is a program of its own so that it can run at the lowest priority, with limits on
memory: what it reads was written by the server, its mods and its owner, so none of it
is trusted. It works for the given number of seconds, saves what it has, and carries on
where it was the next time.

One pixel is one block. A region (512 x 512 blocks, one .mca file) is one tile on level
0; each further level shows twice as many blocks per pixel. Next to a tile is a .bin
with which block is on top of every column and how high it is, so that afterwards only
the chunks that were saved again have to be read. And there is a .json with the biomes,
for the page to say where the pointer is: {"names": [...], "runs": [which name, how many
times, ...]}, row by row, one for every 4 x 4 blocks.
"""
import contextlib
import gzip
import io
import json
import os
import re
import resource
import struct
import sys
import time
import zipfile
import zlib
from array import array
from pathlib import Path

import safefs

VERSION = 2                      # a higher number reads every world anew. 2: biomes
SIZE = 512
CELL = 4                         # blocks, for biomes
CELLS = SIZE // CELL
LEVELS = 6
MOST = 4096                      # regions, the ones closest to spawn: 32,000 blocks across
MEMORY = 2 << 30
CHUNK_LIMIT = 32 << 20           # a chunk, unpacked
FLUSH = 20                       # seconds between saving what is done
HERE = Path(__file__).resolve().parent
REGION = re.compile(r"r\.(-?\d{1,6})\.(-?\d{1,6})\.mca")

# Newer versions, then everything before.
PLACES = ("dimensions/minecraft/overworld/region", "region")

SEE_THROUGH = re.compile(
    r"minecraft:(air|cave_air|void_air|barrier|light|structure_void|tripwire|string|.*torch|.*_button|lever"
    r"|redstone_wire|.*glass_pane|iron_bars|chain|end_rod|ladder)$|.*:(.*_)?air$")
WATERY = re.compile(r"minecraft:(water|flowing_water|kelp|kelp_plant|seagrass|tall_seagrass|bubble_column)$")
DEPTHS = 10
UNKNOWN = (125, 125, 125)
GRASS, FOLIAGE = (0x91, 0xBD, 0x59), (0x77, 0xAB, 0x2F)
# How light a block is, by how much higher it is than the one north of it.
SHADES = (0.82, 0.96, 1.07, 1.17, 1.28)


class Damaged(Exception):
    pass


# ---------------------------------------------------------------- Minecraft's files

_SIZES = {1: 1, 2: 2, 3: 4, 4: 8, 5: 4, 6: 8}
_ITEMS = {7: 1, 11: 4, 12: 8}
_NUMBER = {1: struct.Struct(">b"), 2: struct.Struct(">h"), 3: struct.Struct(">i"),
           4: struct.Struct(">q"), 5: struct.Struct(">f"), 6: struct.Struct(">d")}
_int = struct.Struct(">i").unpack_from


def _skip(b, p, tag, depth=0):
    if tag in _SIZES:
        return p + _SIZES[tag]
    if tag == 8:
        return p + 2 + (b[p] << 8 | b[p + 1])
    if tag in _ITEMS:
        return p + 4 + max(0, _int(b, p)[0]) * _ITEMS[tag]
    if depth > 100:
        raise Damaged
    if tag == 9:
        kind, n = b[p], _int(b, p + 1)[0]
        p += 5
        if kind in _SIZES:
            return p + max(0, n) * _SIZES[kind]
        for _ in range(n):
            p = _skip(b, p, kind, depth + 1)
        return p
    if tag == 10:
        while tag := b[p]:
            p = _skip(b, p + 3 + (b[p + 1] << 8 | b[p + 2]), tag, depth + 1)
        return p + 1
    raise Damaged


def _read(b, p, tag, want, depth=0):
    """(value, where it ends). `want` names what is needed of a compound, {b"name":
    want of that}; the rest is passed over. None: everything."""
    if tag in _NUMBER:
        return _NUMBER[tag].unpack_from(b, p)[0], p + _SIZES[tag]
    if tag == 8:
        end = p + 2 + (b[p] << 8 | b[p + 1])
        return bytes(b[p + 2:end]).decode("utf-8", "replace"), end
    if tag in _ITEMS:
        end = p + 4 + max(0, _int(b, p)[0]) * _ITEMS[tag]
        return b[p + 4:end], end                    # as it is, see _longs
    if depth > 100:
        raise Damaged
    if tag == 9:
        kind, n = b[p], _int(b, p + 1)[0]
        p, out = p + 5, []
        for _ in range(n):
            value, p = _read(b, p, kind, want, depth + 1)
            out.append(value)
        return out, p
    if tag == 10:
        out = {}
        while tag := b[p]:
            start = p + 3
            p = start + (b[p + 1] << 8 | b[p + 2])
            name = b[start:p]
            if want is None:
                out[name], p = _read(b, p, tag, None, depth + 1)
            elif name in want:
                out[name], p = _read(b, p, tag, want[name], depth + 1)
            else:
                p = _skip(b, p, tag, depth + 1)
        return out, p + 1
    raise Damaged


def nbt(data: bytes, want=None) -> dict:
    try:
        if data[0] != 10:
            raise Damaged
        return _read(data, 3 + (data[1] << 8 | data[2]), 10, want)[0]
    except (IndexError, struct.error, RecursionError) as exc:
        raise Damaged from exc


def _longs(raw) -> array:
    out = array("Q", raw[:len(raw) // 8 * 8])
    if sys.byteorder == "little":
        out.byteswap()
    return out


def unpack(data, kind) -> bytes:
    if kind == 3:
        return data
    if kind not in (1, 2):
        raise Damaged                               # e.g. LZ4, which has to be chosen by hand
    d = zlib.decompressobj(31 if kind == 1 else 15)
    try:
        out = d.decompress(data, CHUNK_LIMIT)
    except zlib.error as exc:
        raise Damaged from exc
    if not d.eof:
        raise Damaged
    return out


class Region:
    def __init__(self, base, path):
        self.base, self.path = base, path
        self.file, self.size = safefs.open_read(base, path)
        head = self.file.read(8192).ljust(8192, b"\0")
        # Where a chunk is and when it was saved: together they change with every save.
        self.marks = [head[i:i + 4] + head[4096 + i:4100 + i] for i in range(0, 4096, 4)]

    def chunk(self, i) -> bytes:
        where = int.from_bytes(self.marks[i][:3], "big") * 4096
        self.file.seek(where)
        head = self.file.read(5)
        length = int.from_bytes(head[:4], "big") - 1
        if len(head) < 5 or not 0 <= length <= CHUNK_LIMIT:
            raise Damaged
        kind = head[4]
        if kind & 128:                              # too big for the file, so it has its own
            _, x, z, _ = self.path.rsplit("/", 1)[1].split(".")
            own = f"{self.path.rsplit('/', 1)[0]}/c.{int(x) * 32 + i % 32}.{int(z) * 32 + i // 32}.mcc"
            with safefs.open_read(self.base, own)[0] as fh:
                return unpack(fh.read(CHUNK_LIMIT), kind & 127)
        return unpack(self.file.read(length), kind)


# ----------------------------------------------------------- what is on top of a chunk

_NAME = {b"Name": None, b"id": None, b"": None}
_BLOCKS = {b"palette": _NAME, b"data": None}
_OLD = {b"Y": None, b"Palette": _NAME, b"BlockStates": None, b"Blocks": None, b"Data": None, b"Add": None}
_HEIGHTS = {b"WORLD_SURFACE": None, b"OCEAN_FLOOR": None}
WANT = {b"DataVersion": None, b"Status": None, b"status": None, b"yPos": None, b"Heightmaps": _HEIGHTS,
        b"sections": {b"Y": None, b"block_states": _BLOCKS, b"biomes": {b"palette": None, b"data": None}},
        b"Level": {b"Biomes": None, b"Status": None, b"Heightmaps": _HEIGHTS, b"Sections": _OLD}}
FULL = ("full", "minecraft:full", "fullchunk", "postprocessed", "")
STRADDLE = 2529                  # before this version (20w17a) numbers were split across longs


def _numbers(raw, bits, straddle) -> object:
    """A function: the n-th of the numbers packed into these longs."""
    longs, mask = _longs(raw), (1 << bits) - 1
    if not straddle:
        per = 64 // bits
        return lambda n: longs[n // per] >> n % per * bits & mask

    def at(n):
        i, off = divmod(n * bits, 64)
        value = longs[i] >> off
        if off + bits > 64:
            value |= longs[i + 1] << 64 - off
        return value & mask
    return at


def _heights(raw, straddle, tall):
    if not raw:
        return None
    n = len(raw) // 8
    if n == 36:
        return _numbers(raw, 9, True)
    for bits in (9, 10, 12 if tall else 11):
        if n == -(-256 // (64 // bits)):
            return _numbers(raw, bits, False)
    return None


class Flat:
    """A section from before 1.13, where blocks are numbers."""

    def __init__(self, sec, ids):
        self.blocks, self.data, self.add, self.ids = sec[b"Blocks"], sec.get(b"Data"), sec.get(b"Add"), ids

    def __call__(self, n):
        block, half = self.blocks[n], (lambda raw: raw[n >> 1] >> (n & 1) * 4 & 15)
        if self.add:
            block |= half(self.add) << 8
        meta = half(self.data) if self.data else 0
        return self.ids.get((block, meta)) or self.ids.get((block, 0)) or "minecraft:unknown"


def _name(entry) -> str:
    """{"Name": ...}; from 26.4 on {"id": ...}, or only the name if the block has no
    properties, which is wrapped as {"": ...} in a list that has both."""
    if isinstance(entry, dict):
        entry = entry.get(b"Name") or entry.get(b"id") or entry.get(b"")
    return entry if isinstance(entry, str) else ""


def _section(sec, version, ids):
    """A function from a position to a block's name, or None if it is all air."""
    if b"Blocks" in sec:
        return Flat(sec, ids) if len(sec[b"Blocks"]) == 4096 else None
    states = sec.get(b"block_states") or {b"palette": sec.get(b"Palette"), b"data": sec.get(b"BlockStates")}
    names = [_name(p) for p in states.get(b"palette") or ()]
    if not names or all(SEE_THROUGH.match(n) for n in names):
        return None
    if not states.get(b"data"):
        return lambda n: names[0]
    at = _numbers(states[b"data"], max(4, (len(names) - 1).bit_length()), version < STRADDLE)
    return lambda n: names[at(n)]


def surface(root: dict, ids=None):
    """[(name, height)] of the 256 columns of a chunk, west to east and then south, None
    where there is nothing. Or None: the chunk isn't finished."""
    version = root.get(b"DataVersion", 0)
    level = root.get(b"Level") or root
    if level.get(b"status", level.get(b"Status", "")) not in FULL:
        return None
    sections = {}
    for sec in level.get(b"sections") or level.get(b"Sections") or ():
        if (blocks := _section(sec, version, ids or {})) and b"Y" in sec:
            sections[sec[b"Y"]] = blocks
    if not sections:
        return [None] * 256
    top, low = max(sections) * 16 + 15, min(sections) * 16
    floor = root.get(b"yPos", 0) * 16 if b"sections" in root else 0
    maps, straddle = level.get(b"Heightmaps") or {}, version < STRADDLE
    tall = len(sections) > 127
    highest = _heights(maps.get(b"WORLD_SURFACE"), straddle, tall)
    bottom = _heights(maps.get(b"OCEAN_FLOOR"), straddle, tall)
    out, cache = [], {}
    for i in range(256):
        y = min(top, highest(i) - 1 + floor) if highest else top
        found = None
        while y >= low:
            blocks = sections.get(y >> 4)
            if not blocks:
                y = (y >> 4) * 16 - 1
                continue
            name = blocks((y & 15) << 8 | i)
            seen = cache.get(name)
            if seen is None:
                seen = cache[name] = 1 if SEE_THROUGH.match(name) else 2 if WATERY.match(name) else 3
            if seen == 1:
                y -= 1
                continue
            if seen == 2:
                deep = y + 1 - (bottom(i) + floor) if bottom else _depth(sections, y, low, i)
                name = f"water/{min(DEPTHS - 1, int(max(0, deep) ** .5 * 1.5))}"
            found = (name, y)
            break
        out.append(found)
    return out


def _depth(sections, y, low, i) -> int:
    start = y
    while y >= low and start - y < 40:
        blocks = sections.get(y >> 4)
        if not blocks or not WATERY.match(blocks((y & 15) << 8 | i)):
            break
        y -= 1
    return start - y


def biomes(root: dict, columns, ids=None) -> list:
    """The names of the biomes on top of a chunk, one for every 4 x 4 blocks, None if unknown."""
    heights = [(columns[i // 4 * 64 + 32 + i % 4 * 4 + 2] or (None, 64))[1] for i in range(16)]
    level, out = root.get(b"Level") or root, []
    if b"Level" not in root:                        # since 1.18
        there = {s[b"Y"]: s[b"biomes"] for s in level.get(b"sections") or () if s.get(b"biomes") and b"Y" in s}
        if not there:
            return [None] * 16
        for i, y in enumerate(heights):
            sec = there.get(min(max(there), max(min(there), y >> 4))) or {}
            names, n = sec.get(b"palette") or [None], 0
            if sec.get(b"data") and len(names) > 1:
                n = _numbers(sec[b"data"], (len(names) - 1).bit_length(), False)((y & 15) >> 2 << 4 | i)
            name = names[n]
            if isinstance(name, dict):
                name = _name(name)
            out.append(name[:100] if isinstance(name, str) and name else None)
        return out
    raw, known = level.get(b"Biomes") or b"", {**BIOMES, **(ids or {})}
    if len(raw) == 256:                             # before 1.13: one byte for every column
        numbers = [raw[i // 4 * 64 + 32 + i % 4 * 4 + 2] for i in range(16)]
    else:
        every = array("i", raw)
        if sys.byteorder == "little":
            every.byteswap()
        if len(every) == 256:                       # before 1.15
            numbers = [every[i // 4 * 64 + 32 + i % 4 * 4 + 2] for i in range(16)]
        elif len(every) >= 1024:
            numbers = [every[min(len(every) // 16 - 1, max(0, y >> 2)) * 16 + i] for i, y in enumerate(heights)]
        else:
            return [None] * 16
    return [known.get(n) for n in numbers]


BIOMES = dict(enumerate("""ocean plains desert mountains forest taiga swamp river nether_wastes the_end frozen_ocean
    frozen_river snowy_tundra snowy_mountains mushroom_fields mushroom_field_shore beach desert_hills wooded_hills
    taiga_hills mountain_edge jungle jungle_hills jungle_edge deep_ocean stone_shore snowy_beach birch_forest
    birch_forest_hills dark_forest snowy_taiga snowy_taiga_hills giant_tree_taiga giant_tree_taiga_hills
    wooded_mountains savanna savanna_plateau badlands wooded_badlands_plateau badlands_plateau small_end_islands
    end_midlands end_highlands end_barrens warm_ocean lukewarm_ocean cold_ocean deep_warm_ocean
    deep_lukewarm_ocean deep_cold_ocean deep_frozen_ocean""".split())) | {
    127: "the_void", 129: "sunflower_plains", 130: "desert_lakes", 131: "gravelly_mountains", 132: "flower_forest",
    133: "taiga_mountains", 134: "swamp_hills", 140: "ice_spikes", 149: "modified_jungle", 151: "modified_jungle_edge",
    155: "tall_birch_forest", 156: "tall_birch_hills", 157: "dark_forest_hills", 158: "snowy_taiga_mountains",
    160: "giant_spruce_taiga", 161: "giant_spruce_taiga_hills", 162: "modified_gravelly_mountains",
    163: "shattered_savanna", 164: "shattered_savanna_plateau", 165: "eroded_badlands",
    166: "modified_wooded_badlands_plateau", 167: "modified_badlands_plateau", 168: "bamboo_jungle",
    169: "bamboo_jungle_hills", 170: "soul_sand_valley", 171: "crimson_forest", 172: "warped_forest",
    173: "basalt_deltas", 174: "dripstone_caves", 175: "lush_caves"}


def old_biomes(level: dict) -> dict:
    """{number: name} of the ones mods added to a world from before 1.18, which lists them itself."""
    fml = level.get(b"FML") or level.get(b"fml") or {}
    try:
        return {int(e[b"V"]): e[b"K"][:100] for e in fml[b"Registries"][b"minecraft:biomes"][b"ids"]}
    except (KeyError, TypeError, AttributeError, ValueError):
        return {}


# ------------------------------------------------------------------- blocks as numbers

def old_ids(level: dict) -> dict:
    """{(number, variant): name} for worlds from before 1.13. A modded one lists its own."""
    out = {}
    for line in (HERE / "blocks-1.12.txt").read_text().splitlines():
        n, *names = line.split()
        for meta, name in enumerate(names):
            if name != "-":
                out[int(n), meta] = f"minecraft:{name}"
    fml = level.get(b"FML") or level.get(b"fml") or {}
    try:
        blocks = fml[b"Registries"][b"minecraft:blocks"][b"ids"]
        for entry in blocks:
            if not entry[b"K"].startswith("minecraft:"):
                out[int(entry[b"V"]), 0] = entry[b"K"]
    except (KeyError, TypeError, AttributeError):
        pass
    return out


# --------------------------------------------------------------------------- colours

def png_average(data: bytes):
    """The mean colour of a picture, or None. Only what textures use: no interlacing."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    p, body, plte, trns, head = 8, [], b"", b"", None
    while p + 8 <= len(data):
        n, kind = struct.unpack_from(">I4s", data, p)
        part = data[p + 8:p + 8 + n]
        p += 12 + n
        if kind == b"IHDR":
            head = struct.unpack(">IIBBBBB", part)
        elif kind == b"PLTE":
            plte = part
        elif kind == b"tRNS":
            trns = part
        elif kind == b"IDAT":
            body.append(part)
    if not head:
        return None
    w, h, depth, colour, _, _, interlace = head
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(colour)
    if not channels or interlace or depth == 16 or not 0 < w <= 1024 or not 0 < h <= 1 << 16:
        return None
    h = min(h, w)                                   # an animation: its first picture
    line, bpp = (w * channels * depth + 7) // 8, max(1, channels * depth // 8)
    raw = zlib.decompressobj().decompress(b"".join(body), (line + 1) * h)
    if len(raw) < (line + 1) * h:
        return None
    before, total, weight = bytearray(line), [0, 0, 0], 0
    for y in range(h):
        how, row = raw[y * (line + 1)], bytearray(raw[y * (line + 1) + 1:(y + 1) * (line + 1)])
        for i in range(line if how else 0):
            a, b = row[i - bpp] if i >= bpp else 0, before[i]
            c = before[i - bpp] if i >= bpp else 0
            if how == 4:
                e = a + b - c
                da, db, dc = abs(e - a), abs(e - b), abs(e - c)
                add = a if da <= db and da <= dc else b if db <= dc else c
            else:
                add = {1: a, 2: b, 3: (a + b) // 2}.get(how, 0)
            row[i] = row[i] + add & 255
        before = row
        for x in range(w):
            if depth < 8:
                v = row[x * depth // 8] >> 8 - depth - x * depth % 8 & (1 << depth) - 1
            else:
                v = row[x * channels]
            alpha = 255
            if colour == 3:
                rgb = plte[v * 3:v * 3 + 3]
                alpha = trns[v] if v < len(trns) else 255
            elif colour in (0, 4):
                rgb = [v * 255 // ((1 << depth) - 1)] * 3
                alpha = row[x * 2 + 1] if colour == 4 else 255
            else:
                rgb = row[x * channels:x * channels + 3]
                alpha = row[x * 4 + 3] if colour == 6 else 255
            if len(rgb) == 3:
                weight += alpha
                for k in range(3):
                    total[k] += rgb[k] * alpha
    return tuple(t // weight for t in total) if weight else None


class Textures:
    """The colour of a block, from the picture for its top side in the mods' files."""
    LIMIT = 1 << 20
    BEST = ("top", "up", "end", "all", "texture", "cross", "crop", "plant", "particle", "side")

    def __init__(self, jars):
        self.places, self.open = {}, {}             # {name space: [zip]}
        for fh in jars:
            with contextlib.suppress(OSError, ValueError, zipfile.BadZipFile, NotImplementedError):
                z = zipfile.ZipFile(fh)
                for space in {m[1] for n in z.namelist() if (m := re.match(r"assets/([^/]+)/(?:blockstates|textures)/", n))}:
                    self.places.setdefault(space, []).append(z)

    def _file(self, space, path):
        for z in self.places.get(space, ()):
            with contextlib.suppress(KeyError, OSError, ValueError, RuntimeError, NotImplementedError,
                                     EOFError, zipfile.BadZipFile, zlib.error):
                with z.open(f"assets/{space}/{path}") as fh:
                    data = fh.read(self.LIMIT + 1)
                return data if len(data) <= self.LIMIT else None
        return None

    def _json(self, space, path):
        try:
            data = json.loads(self._file(space, path) or b"{}")
        except (ValueError, RecursionError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _split(name, space="minecraft"):
        a, colon, b = str(name).rpartition(":")
        return (a, b) if colon else (space, b)

    def _models(self, space, path):
        state = self._json(space, f"blockstates/{path}.json")
        found = []
        variants = state.get("variants")
        if isinstance(variants, dict):
            found = [variants[k] for k in sorted(variants, key=lambda k: "=true" in k)]
        elif isinstance(state.get("multipart"), list):
            found = [part.get("apply") for part in state["multipart"] if isinstance(part, dict)]
        for one in found[:4]:
            one = one[0] if isinstance(one, list) and one else one
            if isinstance(one, dict) and one.get("model"):
                yield one["model"]
        yield f"{space}:block/{path}"

    def colour(self, name):
        space, path = self._split(name)
        for model in self._models(space, path):
            textures, at = {}, model
            for _ in range(8):
                s, p = self._split(at)
                data = self._json(s, f"models/{p if '/' in p else 'block/' + p}.json")
                if isinstance(data.get("textures"), dict):
                    textures = {**data["textures"], **textures}
                if not (at := data.get("parent")):
                    break
            for key in [*self.BEST, *textures]:
                value = textures.get(key)
                for _ in range(8):
                    if isinstance(value, dict):         # {"sprite": ...} in the newest versions
                        value = value.get("sprite")
                    if isinstance(value, str) and value.startswith("#"):
                        value = textures.get(value[1:])
                if isinstance(value, str) and (rgb := self._picture(*self._split(value), path)):
                    return rgb
        for folder in ("block", "blocks"):
            for end in ("_top", "", "_side"):
                if rgb := self._picture(space, f"{folder}/{path}{end}", path):
                    return rgb
        return None

    def _picture(self, space, path, block):
        data = self._file(space, f"textures/{path}.png")
        try:
            rgb = png_average(data) if data else None
        except (zlib.error, struct.error, IndexError):
            return None
        # Grass and leaves are grey pictures that the game colours in.
        if rgb and max(rgb) - min(rgb) < 12 and re.search(r"leaves|grass|vine|fern|foliage", block):
            tint = FOLIAGE if "leaves" in block or "vine" in block else GRASS
            rgb = tuple(c * t // 255 for c, t in zip(rgb, tint))
        return rgb


class Colours:
    """Minecraft's own blocks come from blocks.txt. For the rest the mods are asked, once."""

    def __init__(self, base, folder):
        self.base, self.path = base, folder / "colours.json"
        self.fixed = {}
        for line in (HERE / "blocks.txt").read_text().splitlines():
            name, rgb = line.split()
            self.fixed[f"minecraft:{name}"] = tuple(bytes.fromhex(rgb))
        for i in range(DEPTHS):
            t = i / (DEPTHS - 1)
            self.fixed[f"water/{i}"] = tuple(round(a + (b - a) * t) for a, b in zip((84, 134, 214), (34, 58, 128)))
        self.jars = []
        with contextlib.suppress(safefs.FsError):
            self.jars = [[e["name"], e["size"], e["mtime"]] for e in safefs.listdir(base, "mods")
                         if e["name"].endswith(".jar")]
        known = load(self.path)
        self.found = known.get("found", {}) if known.get("jars") == self.jars else {}
        self.changed = bool(known) and known.get("jars") != self.jars and bool(self.jars or known.get("jars"))
        self.textures = None

    def __getitem__(self, name):
        if name in self.fixed:
            return self.fixed[name]
        if name not in self.found:
            if self.textures is None:
                files = []
                for jar, *_ in self.jars:
                    with contextlib.suppress(safefs.FsError):
                        files.append(safefs.open_read(self.base, f"mods/{jar}")[0])
                self.textures = Textures(files)
            self.found[name] = self.textures.colour(name)
        return tuple(self.found[name] or UNKNOWN)

    def save(self):
        store(self.path, {"jars": self.jars, "found": self.found})


# ------------------------------------------------------------------------------ tiles

def png(rows: list[bytes]) -> bytes:
    """RGBA rows as a picture."""
    def part(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", len(rows[0]) // 4, len(rows), 8, 6, 0, 0, 0))
            + part(b"IDAT", zlib.compress(b"".join(b"\0" + r for r in rows), 6)) + part(b"IEND", b""))


def unpng(data: bytes) -> bytes:
    """Back to rows of 1 + 4 * SIZE bytes. Only for what png() made."""
    n = struct.unpack_from(">I", data, 33)[0]
    return zlib.decompress(data[41:41 + n])


def write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def store(path, data):
    write(path, json.dumps(data, separators=(",", ":")).encode())


def load(path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


class Tile:
    """What is known about one region."""

    def __init__(self, path):
        self.path = path
        try:
            raw = zlib.decompress(path.read_bytes())
            n = int.from_bytes(raw[:4], "big")
            self.names = json.loads(raw[4:4 + n])
            if old := isinstance(self.names, list):             # from before there were biomes
                self.names = {"blocks": self.names, "biomes": [None]}
            self.names, self.kinds = self.names["blocks"], self.names["biomes"]
            raw = raw[4 + n:]
            self.marks = [raw[i:i + 8] for i in range(0, 8192, 8)]
            self.block, self.high = array("H"), array("h")
            self.block.frombytes(raw[8192:8192 + SIZE * SIZE * 2])
            self.high.frombytes(raw[8192 + SIZE * SIZE * 2:8192 + SIZE * SIZE * 4])
            self.biome = array("H", bytes(CELLS * CELLS * 2) if old else raw[8192 + SIZE * SIZE * 4:])
            if len(self.high) != SIZE * SIZE or len(self.biome) != CELLS * CELLS:
                raise ValueError
            if old:
                self.marks = [b"\xff" * 8] * 1024                # read it all once more, and keep the rest meanwhile
        except (OSError, ValueError, KeyError, TypeError, zlib.error):
            self.names, self.kinds, self.marks = [None], [None], [bytes(8)] * 1024
            self.biome = array("H", bytes(CELLS * CELLS * 2))
            self.block, self.high = array("H", bytes(SIZE * SIZE * 2)), array("h", bytes(SIZE * SIZE * 2))
        self.number = {n: i for i, n in enumerate(self.names)}
        self.kind = {n: i for i, n in enumerate(self.kinds)}

    def put(self, i, columns, biomes):
        numbers, highs = [], []
        for col in columns:
            name, y = col or (None, 0)
            n = self.number.get(name)
            if n is None:
                n = self.number[name] = len(self.names)
                self.names.append(name)
            numbers.append(n)
            highs.append(max(-32768, min(32767, y)))
        at = i // 32 * 16 * SIZE + i % 32 * 16
        for row in range(16):
            self.block[at:at + 16] = array("H", numbers[row * 16:row * 16 + 16])
            self.high[at:at + 16] = array("h", highs[row * 16:row * 16 + 16])
            at += SIZE
        for n, name in enumerate(biomes):
            if name not in self.kind:
                self.kind[name] = len(self.kinds)
                self.kinds.append(name)
            self.biome[(i // 32 * 4 + n // 4) * CELLS + i % 32 * 4 + n % 4] = self.kind[name]

    def save(self):
        names = json.dumps({"blocks": self.names, "biomes": self.kinds}).encode()
        write(self.path, zlib.compress(b"".join((len(names).to_bytes(4, "big"), names, *self.marks,
                                                 self.block.tobytes(), self.high.tobytes(), self.biome.tobytes())), 1))

    def where(self) -> dict:
        """The biomes, short enough to send to everybody."""
        runs = []
        for n in self.biome:
            if runs and runs[-2] == n:
                runs[-1] += 1
            else:
                runs += [n, 1]
        return {"names": self.kinds, "runs": runs}

    def draw(self, colours) -> list[bytes]:
        looks = []                                  # [shade][block] -> 4 bytes
        base = [colours[n] if n else None for n in self.names]
        for shade in SHADES:
            looks.append([bytes([*(min(255, int(c * shade)) for c in rgb), 255]) if rgb else bytes(4) for rgb in base])
        rows, block, high = [], self.block, self.high
        for y in range(SIZE):
            at = y * SIZE
            here = high[at:at + SIZE]
            # The row north of the first one is in another tile: go by the next one instead.
            north, south = (high[at - SIZE:at], here) if y else (here, high[SIZE:2 * SIZE])
            rows.append(b"".join([looks[2 if a == b else 0 if b < a - 2 else 1 if b < a else 4 if b > a + 2 else 3][n]
                                  for n, a, b in zip(block[at:at + SIZE], north, south)]))
        return rows


def halve(raw: bytes) -> list[bytes]:
    """A tile at half its size, as SIZE / 2 rows."""
    out, line = [], SIZE * 4 + 1
    for y in range(0, SIZE, 2):
        a, b = raw[y * line + 1:(y + 1) * line], raw[(y + 1) * line + 1:(y + 2) * line]
        row = bytearray(SIZE * 2)
        for c in range(4):
            row[c::4] = bytes([(p + q + r + s) >> 2 for p, q, r, s in
                               zip(a[c::8], a[c + 4::8], b[c::8], b[c + 4::8])])
        if b"\0" in row[3::4] or min(row[3::4]) < 255:       # don't darken the edges
            for i in range(3, len(row), 4):
                if 0 < row[i] < 255:
                    for c in (1, 2, 3):
                        row[i - c] = min(255, row[i - c] * 255 // row[i])
                    row[i] = 255
        out.append(bytes(row))
    return out


# ---------------------------------------------------------------------------- the map

def world_of(base) -> str | None:
    """Where this server's overworld is kept."""
    m = re.search(r"^level-name\s*[=:]\s*(.*?)\s*$", safefs.read_text(base, "server.properties"), re.M)
    name = (m[1] if m else "") or "world"
    for place in PLACES:
        with contextlib.suppress(safefs.FsError):
            if any(REGION.fullmatch(e["name"]) for e in safefs.listdir(base, f"{name}/{place}")):
                return f"{name}/{place}"
    return None


def level_dat(base, name) -> dict:
    try:
        with safefs.open_read(base, f"{name}/level.dat")[0] as fh, gzip.open(fh) as z:
            return nbt(z.read(CHUNK_LIMIT))
    except (safefs.FsError, OSError, EOFError, zlib.error, Damaged):
        return {}


def spawn_of(level) -> list[int]:
    data = level.get(b"Data") or {}
    with contextlib.suppress(AttributeError, TypeError, KeyError, struct.error):
        if b"spawn" in data:                        # newer versions: [x, y, z]
            x, _, z = struct.unpack(">3i", bytes(data[b"spawn"][b"pos"]))
            return [x, z]
        return [int(data[b"SpawnX"]), int(data[b"SpawnZ"])]
    return [0, 0]


class Map:
    def __init__(self, base, folder):
        self.base, self.folder = base, folder
        self.place = world_of(base)
        self.index = load(folder / "index.json")
        if self.index.get("version") == 1 and self.index.get("world") == self.place:
            # The pictures are fine. They stay until the regions have been read for their biomes.
            self.index |= {"version": VERSION, "regions": dict.fromkeys(self.index["regions"])}
        if self.index.get("version") != VERSION or self.index.get("world") != self.place:
            self.index = {"version": VERSION, "world": self.place, "regions": {}, "spawn": [0, 0], "total": 0,
                          "tiles": {str(n): {} for n in range(LEVELS)}}
        self.tiles, self.regions = self.index["tiles"], self.index["regions"]
        self.colours, self.ids, self.biomes, self.stale = None, {}, {}, set()

    def path(self, level, key, end="png"):
        return self.folder / str(level) / f"{key.replace(',', '_')}.{end}"

    def look(self):
        """[(key, mark)] of the regions to read, closest to spawn first."""
        found = {}
        if self.place:
            level = level_dat(self.base, self.place.split("/")[0])
            self.index["spawn"] = spawn_of(level)
            self.ids, self.biomes = old_ids(level), old_biomes(level)
            for e in safefs.listdir(self.base, self.place):
                if (m := REGION.fullmatch(e["name"])) and e["size"]:
                    found[f"{int(m[1])},{int(m[2])}"] = [e["size"], e["mtime"]]
        sx, sz = (n // SIZE for n in self.index["spawn"])
        near = lambda key: max(abs(int(n) - s) for n, s in zip(key.split(","), (sx, sz)))
        keep = sorted(found, key=near)[:MOST]
        self.index["total"] = len(keep)
        for key in set(self.regions) - set(keep):
            del self.regions[key]
            self.path(0, key, "bin").unlink(missing_ok=True)
            self.path(0, key, "json").unlink(missing_ok=True)
            self.drop(0, key)
        self.colours = Colours(self.base, self.folder)
        if self.colours.changed:                    # other mods: maybe other colours
            for key in self.regions:
                self.regions[key] = None
        return [(k, found[k]) for k in keep if self.regions.get(k) != found[k]]

    def drop(self, level, key):
        self.path(level, key).unlink(missing_ok=True)
        if self.tiles[str(level)].pop(key, None) is not None:
            self.above(level, key)

    def above(self, level, key):
        if level + 1 < LEVELS:
            x, z = (int(n) >> 1 for n in key.split(","))
            self.stale.add((level + 1, f"{x},{z}"))

    def put(self, level, key, rows):
        if not any(any(r[3::4]) for r in rows):
            return self.drop(level, key)
        write(self.path(level, key), png(rows))
        self.tiles[str(level)][key] = max(int(time.time()), self.tiles[str(level)].get(key, 0) + 1)
        self.above(level, key)

    def read(self, key):
        """Bring one region up to date. False if some of it couldn't be read."""
        x, z = key.split(",")
        region, tile = Region(self.base, f"{self.place}/r.{x}.{z}.mca"), Tile(self.path(0, key, "bin"))
        fine = True
        with region.file:
            for i, mark in enumerate(region.marks):
                if mark == tile.marks[i]:
                    continue
                columns, where = None, [None] * 16
                if mark[:4] != bytes(4):
                    try:
                        root = nbt(region.chunk(i), WANT)
                        if columns := surface(root, self.ids):
                            with contextlib.suppress(IndexError, KeyError, TypeError, AttributeError, ValueError):
                                where = biomes(root, columns, self.biomes)
                    except (Damaged, safefs.FsError, IndexError, KeyError, TypeError, AttributeError, ValueError):
                        fine = False                # being written just now, or broken: keep what we had
                        continue
                tile.marks[i] = mark
                tile.put(i, columns or [None] * 256, where)
        tile.save()
        store(self.path(0, key, "json"), tile.where())
        self.put(0, key, tile.draw(self.colours))
        return fine

    def shrink(self):
        for level in range(1, LEVELS):
            for _, key in sorted(s for s in self.stale if s[0] == level):
                x, z = map(int, key.split(","))
                quarter = {}
                for dx, dz in ((0, 0), (1, 0), (0, 1), (1, 1)):
                    child = f"{2 * x + dx},{2 * z + dz}"
                    if child in self.tiles[str(level - 1)]:
                        with contextlib.suppress(OSError, zlib.error, struct.error):
                            quarter[dx, dz] = halve(unpng(self.path(level - 1, child).read_bytes()))
                empty = [bytes(SIZE * 2)] * (SIZE // 2)
                self.put(level, key, [a + b for dz in (0, 1) for a, b in
                                      zip(quarter.get((0, dz), empty), quarter.get((1, dz), empty))])
        self.stale.clear()

    def save(self):
        self.shrink()
        self.colours.save()
        store(self.folder / "index.json", self.index)

    def work(self, seconds) -> bool:
        """True if there is more to do."""
        parent, end = os.getppid(), time.monotonic() + seconds
        todo, saved = self.look(), time.monotonic()
        self.index["left"] = len(todo)
        for key, mark in todo:
            if time.monotonic() > end or os.getppid() != parent:
                break
            with contextlib.suppress(safefs.FsError):           # gone meanwhile
                # A chunk that can't be read is tried again when the file changes.
                self.read(key)
            self.regions[key] = mark
            self.index["left"] -= 1
            if time.monotonic() - saved > FLUSH:
                self.save()
                saved = time.monotonic()
        self.save()
        return bool(self.index["left"])


def main():
    base, folder, seconds = Path(sys.argv[1]), Path(sys.argv[2]), float(sys.argv[3])
    os.nice(19)
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    folder.mkdir(parents=True, exist_ok=True)
    print("more" if Map(base, folder).work(seconds) else "done")


if __name__ == "__main__":
    main()
