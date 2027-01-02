"""Drawing maps, from worlds made up here. Run with tests/run"""
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hoster"))
import mapper
import safefs
import worldmap


class Byte(int): pass
class Longs(list): pass
class Bytes(bytes): pass


def tag(v) -> tuple[int, bytes]:
    if isinstance(v, Byte): return 1, struct.pack(">b", v)
    if isinstance(v, int): return 3, struct.pack(">i", v)
    if isinstance(v, str): return 8, struct.pack(">H", len(v)) + v.encode()
    if isinstance(v, Bytes): return 7, struct.pack(">i", len(v)) + v
    if isinstance(v, Longs): return 12, struct.pack(f">i{len(v)}Q", len(v), *v)
    if isinstance(v, list):
        parts = [tag(x) for x in v]
        return 9, struct.pack(">bi", parts[0][0] if parts else 0, len(v)) + b"".join(p for _, p in parts)
    out = b""
    for k, x in v.items():
        kind, data = tag(x)
        out += bytes([kind]) + struct.pack(">H", len(k)) + k.encode() + data
    return 10, out + b"\0"


def nbt(v) -> bytes:
    return b"\x0a\0\0" + tag(v)[1]


def packed(values, bits, straddle=False) -> Longs:
    if straddle:
        whole = sum(v << i * bits for i, v in enumerate(values))
        return Longs((whole >> 64 * i) & (1 << 64) - 1 for i in range(-(-len(values) * bits // 64)))
    per = 64 // bits
    return Longs(sum(v << bits * j for j, v in enumerate(values[i:i + per])) for i in range(0, len(values), per))


# One section, y 64 to 79: stone at the bottom, on it grass, and in column 5 water three deep.
def layer(y, i):
    if i == 5:
        return 0 if y == 0 else 3 if y < 4 else 2
    return 0 if y < 3 else 1 if y == 3 else 2


NAMES = ["minecraft:stone", "minecraft:grass_block", "minecraft:air", "minecraft:water"]
CELLS = [layer(n >> 8, n & 255) for n in range(4096)]


def chunk(names=NAMES, style="Name", status="Status", heights=True):
    palette = [{"Name": n} for n in names] if style == "Name" else list(names) if style == "text" else \
        [{"id": n, "properties": {"a": "b"}} if i % 2 else {"": n} for i, n in enumerate(names)]
    out = {"DataVersion": 4000, "yPos": -4, status: "minecraft:full", "block_entities": [{"x": 1, "deep": [{"y": [2]}]}],
           "sections": [{"Y": Byte(4), "block_states": {"palette": palette, "data": packed(CELLS, 4)}},
                        {"Y": Byte(5), "block_states": {"palette": [{"Name": "minecraft:air"}] if style == "Name" else ["minecraft:air"]}}]}
    if heights:
        out["Heightmaps"] = {"WORLD_SURFACE": packed([64 + 68] * 256, 9),
                             "OCEAN_FLOOR": packed([64 + 65 if i == 5 else 64 + 68 for i in range(256)], 9)}
    return out


class Chunks(unittest.TestCase):
    def check_it(self, data, ids=None):
        found = mapper.surface(mapper.nbt(nbt(data), mapper.WANT), ids)
        self.assertEqual(found[0], ("minecraft:grass_block", 67))
        self.assertEqual(found[5], ("water/2", 67))
        self.assertEqual(len(found), 256)

    def test_every_way_blocks_were_ever_kept(self):
        self.check_it(chunk())
        self.check_it(chunk(heights=False))
        self.check_it(chunk(style="text", status="status"))          # 26.4
        self.check_it(chunk(style="mixed", status="status"))
        for version, straddle in ((2230, True), (2586, False)):      # 1.15 and 1.16
            self.check_it({"DataVersion": version, "Level": {
                "Status": "full", "Heightmaps": {"WORLD_SURFACE": packed([68] * 256, 9, straddle)}, "Sections": [
                    {"Y": Byte(4), "Palette": [{"Name": n} for n in [*NAMES, *[f"m:{i}" for i in range(20)]]],
                     "BlockStates": packed(CELLS, 5, straddle)}]}})
        numbers = bytes([1, 2, 0, 9])
        self.check_it({"DataVersion": 1343, "Level": {"Sections": [     # 1.12
            {"Y": Byte(4), "Blocks": Bytes(numbers[c] for c in CELLS), "Data": Bytes(2048)}]}}, mapper.old_ids({}))

    def test_old_variants_and_mods(self):
        level = {b"FML": {b"Registries": {b"minecraft:blocks": {b"ids": [{b"K": "botania:altar", b"V": 300}]}}}}
        ids = mapper.old_ids(level)
        self.assertEqual((ids[35, 14], ids[5, 1]), ("minecraft:red_wool", "minecraft:spruce_planks"))
        sec = {b"Blocks": bytes([300 - 256]) * 4096, b"Data": bytes([0x21]) * 2048, b"Add": bytes([0x11]) * 2048}
        self.assertEqual(mapper.Flat(sec, ids)(7), "botania:altar")

    def test_unfinished_chunks_are_left_out(self):
        self.assertIsNone(mapper.surface(mapper.nbt(nbt({**chunk(), "Status": "minecraft:noise"}), mapper.WANT)))

    def test_nonsense_never_hangs_or_crashes(self):
        good = nbt(chunk())
        deep = b"\x0a\0\0" + b"\x0a\0\0" * 5000
        for data in (b"", b"\x0a", good[:200], good[:-900], deep, b"\x0a\0\0\x09\0\1x\x0a\x7f\xff\xff\xff",
                     b"\x0a\0\0\x0c\0\1x\x7f\xff\xff\xff"):
            with self.assertRaises(mapper.Damaged):
                mapper.nbt(data, mapper.WANT)
        with self.assertRaises(mapper.Damaged):
            mapper.unpack(zlib.compress(bytes(mapper.CHUNK_LIMIT + 1)), 2)


class World(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base, self.out = Path(tmp.name, "srv"), Path(tmp.name, "map")
        self.place = self.base / "world" / "region"
        self.place.mkdir(parents=True)

    def region(self, x, z, chunks, when=1):
        """chunks: {number: a chunk, or bytes as they are}"""
        where, times, body = bytearray(4096), bytearray(4096), b""
        for i, c in chunks.items():
            data = c if isinstance(c, bytes) else zlib.compress(nbt(c))
            data = (struct.pack(">IB", len(data) + 1, 2) + data)
            data = data.ljust(-(-len(data) // 4096) * 4096, b"\0")
            where[i * 4:i * 4 + 4] = (2 + len(body) // 4096).to_bytes(3, "big") + bytes([len(data) // 4096])
            times[i * 4:i * 4 + 4] = struct.pack(">I", when)
            body += data
        path = self.place / f"r.{x}.{z}.mca"
        path.write_bytes(bytes(where + times) + body)
        os.utime(path, (when, when))

    def draw(self):
        m = mapper.Map(self.base, self.out)
        self.assertFalse(m.work(60))
        return json.loads((self.out / "index.json").read_text())

    def pixel(self, level, key, x, y):
        raw = mapper.unpng((self.out / str(level) / f"{key}.png").read_bytes())
        at = y * (mapper.SIZE * 4 + 1) + 1 + x * 4
        return tuple(raw[at:at + 4])

    def test_from_files_to_pictures(self):
        self.region(0, 0, {0: chunk()})
        self.region(-1, 0, {31: chunk()})
        index = self.draw()
        self.assertEqual((index["total"], index["left"], set(index["tiles"]["0"])), (2, 0, {"0,0", "-1,0"}))
        r, g, b, a = self.pixel(0, "0_0", 0, 0)
        self.assertTrue(g > r > b and a == 255)
        self.assertGreater(self.pixel(0, "0_0", 5, 0)[2], 100, "water is blue")
        self.assertEqual(self.pixel(0, "0_0", 16, 0), (0, 0, 0, 0), "not explored")
        self.assertEqual(self.pixel(1, "0_0", 7, 7)[3], 255)
        self.assertEqual(self.pixel(1, "0_0", 8, 0)[3], 0)
        self.assertEqual(self.pixel(1, "-1_0", 255 + 256, 0)[3], 255, "west of zero is the right half")
        self.assertEqual(set(index["tiles"]["5"]), {"0,0", "-1,0"})

    def biomes(self, key="0_0"):
        d = json.loads((self.out / "0" / f"{key}.json").read_text())
        out = [d["names"][n] for n, many in zip(d["runs"][::2], d["runs"][1::2]) for _ in range(many)]
        self.assertEqual(len(out), 128 * 128)
        return out

    def test_biomes(self):
        new = chunk()
        new["sections"][0]["biomes"] = {"palette": ["minecraft:plains", "minecraft:river", "a:b"], "data": packed([n % 3 for n in range(64)], 2)}
        new["sections"][1]["biomes"] = {"palette": ["minecraft:desert"]}
        self.region(0, 0, {0: new, 33: chunk()})
        self.draw()
        got = self.biomes()
        # on top is y 67, so the lowest of the four layers in that section
        names = ["minecraft:plains", "minecraft:river", "a:b"]
        self.assertEqual(got[:5], [*(names[n % 3] for n in range(4)), None])
        self.assertEqual(got[128:132], [names[n % 3] for n in range(4, 8)])
        self.assertIsNone(got[4 * 128 + 4], "that one doesn't say")

    def test_biomes_of_older_versions(self):
        cols = [("minecraft:stone", 70)] * 256
        ints = lambda *n: Bytes(struct.pack(f">{len(n)}i", *n))
        for raw in (Bytes([2] * 256), ints(*[2] * 256), ints(*([1] * 16 * 17 + [2] * 16 + [1] * 16 * 46)), ints(*[2] * 1536)):
            self.assertEqual(mapper.biomes({b"Level": {b"Biomes": bytes(raw)}}, cols), ["desert"] * 16, len(raw))
        self.assertEqual(mapper.biomes({b"Level": {b"Biomes": bytes([200] * 256)}}, cols, {200: "m:x"}), ["m:x"] * 16)
        for raw in (b"", b"abc", bytes([201] * 256)):
            if len(raw) % 4 == 0:
                self.assertEqual(mapper.biomes({b"Level": {b"Biomes": raw}}, cols), [None] * 16)

    def test_a_map_from_before_biomes_stays_while_it_is_read_again(self):
        self.region(0, 0, {0: chunk()})
        index = self.draw()
        tile = mapper.Tile(self.out / "0/0_0.bin")
        names = json.dumps(tile.names).encode()
        mapper.write(tile.path, zlib.compress(b"".join((len(names).to_bytes(4, "big"), names, *tile.marks, tile.block.tobytes(), tile.high.tobytes()))))
        mapper.store(self.out / "index.json", {**index, "version": 1})
        (self.out / "0/0_0.json").unlink()
        m = mapper.Map(self.base, self.out)
        self.assertEqual(set(m.tiles["0"]), {"0,0"})
        self.assertEqual(len(mapper.Tile(tile.path).names), len(tile.names))
        with_biome = chunk()
        with_biome["sections"][0]["biomes"] = {"palette": ["minecraft:plains"]}
        self.region(0, 0, {0: with_biome})
        self.draw()
        self.assertEqual(self.biomes()[0], "minecraft:plains")
        self.assertEqual(self.pixel(0, "0_0", 0, 0)[3], 255)

    def test_only_what_changed_and_never_worse_than_before(self):
        self.region(0, 0, {0: chunk(), 1: chunk()})
        first = self.draw()
        self.assertEqual(self.draw()["tiles"], first["tiles"], "nothing happened, nothing drawn")
        # One chunk was saved again with sand on top, the other is being written right now.
        sandy = chunk(["minecraft:stone", "minecraft:sand", "minecraft:air", "minecraft:water"])
        self.region(0, 0, {0: sandy, 1: b"half"}, when=2)
        second = self.draw()
        self.assertGreater(second["tiles"]["0"]["0,0"], first["tiles"]["0"]["0,0"])
        self.assertGreater(self.pixel(0, "0_0", 0, 0)[0], 180)
        self.assertEqual(self.pixel(0, "0_0", 16, 0)[3], 255, "still what it was")
        (self.place / "r.0.0.mca").unlink()
        self.region(9, 9, {0: chunk()})
        self.assertEqual(set(self.draw()["tiles"]["1"]), {"4,4"})
        self.assertFalse((self.out / "0" / "0_0.png").exists())

    def test_another_world(self):
        self.region(0, 0, {0: chunk()})
        self.draw()
        (self.base / "server.properties").write_text("level-name=other\n")
        self.assertEqual(self.draw()["tiles"]["0"], {})
        new = self.base / "other/dimensions/minecraft/overworld/region"          # since 26.1
        new.parent.mkdir(parents=True)
        self.place.rename(new)
        self.assertEqual(set(self.draw()["tiles"]["0"]), {"0,0"})

    def test_links_lead_nowhere(self):
        self.region(0, 0, {0: chunk()})
        outside = self.base.parent / "secret"
        self.place.rename(outside)
        self.place.symlink_to(outside)
        self.assertEqual(self.draw()["total"], 0)
        (self.base / "server.properties").write_text("level-name=../secret\n")
        self.assertEqual(self.draw()["total"], 0)

    def test_spawn(self):
        self.assertEqual(mapper.spawn_of({b"Data": {b"SpawnX": 5, b"SpawnZ": -7}}), [5, -7])
        self.assertEqual(mapper.spawn_of({b"Data": {b"spawn": {b"pos": struct.pack(">3i", 1, 2, -3)}}}), [1, -3])
        self.assertEqual(mapper.spawn_of({}), [0, 0])
        self.assertEqual(mapper.spawn_of({b"Data": {b"spawn": {b"pos": "x"}}}), [0, 0])

    def test_colours_of_mods(self):
        def picture(*rgb):
            rows = b"".join(b"\0" + bytes(rgb) * 4 for _ in range(4))
            return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sIIBBBBBI", 13, b"IHDR", 4, 4, 8, 2, 0, 0, 0, 0)
                    + struct.pack(">I", len(zlib.compress(rows))) + b"IDAT" + zlib.compress(rows) + bytes(4))
        jar = io.BytesIO()
        with zipfile.ZipFile(jar, "w") as z:
            z.writestr("assets/m/blockstates/box.json", '{"variants": {"on=true": {"model": "m:block/x"}, "on=false": [{"model": "m:block/box"}]}}')
            z.writestr("assets/m/models/block/box.json", '{"textures": {"side": "m:block/s", "top": "#lid", "lid": "m:block/t"}}')
            z.writestr("assets/m/textures/block/t.png", picture(200, 10, 30))
            z.writestr("assets/m/textures/block/oak_leaves.png", picture(90, 90, 90))
            z.writestr("assets/m/blockstates/loop.json", '{"variants": {"": {"model": "m:block/loop"}}}')
            z.writestr("assets/m/models/block/loop.json", '{"parent": "m:block/loop", "textures": {"top": "#a", "a": "#top"}}')
            z.writestr("assets/m/blockstates/bad.json", "[" * 100000)
        (self.base / "mods").mkdir()
        (self.base / "mods" / "m.jar").write_bytes(jar.getvalue())
        (self.base / "mods" / "broken.jar").write_bytes(b"PK")
        colours = mapper.Colours(self.base, self.out)
        self.assertEqual(colours["m:box"], (200, 10, 30))
        self.assertGreater(colours["m:oak_leaves"][1], colours["m:oak_leaves"][2])
        for name in ("m:loop", "m:bad", "m:nothing", "none:x", "odd"):
            self.assertEqual(colours[name], mapper.UNKNOWN)

    def test_every_old_block_has_a_colour(self):
        colours = mapper.Colours(self.base, self.out)
        self.assertEqual([n for n in set(mapper.old_ids({}).values()) if n != "minecraft:air" and n not in colours.fixed], [])


class Turns(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(setattr, worldmap.cfg, "data_root", worldmap.cfg.data_root)
        self.addCleanup(setattr, worldmap, "draw", worldmap.draw)
        worldmap.cfg.data_root = lambda: Path(tmp.name)
        worldmap._next.clear()

    def rec(self, sid, **more):
        worldmap.folder(sid).mkdir(parents=True)
        return {"id": sid, "map": True, "installed": True, "spec": {"preset": "paper"}, **more}

    def test_who_gets_one(self):
        servers = {r["id"]: r for r in (self.rec("a"), self.rec("off", map=False), self.rec("copy", standby=True),
                                        self.rec("phone", spec={"preset": "bedrock"}), self.rec("new", installed=False))}
        drawn = []
        worldmap.draw = lambda rec, log: drawn.append(rec["id"])
        worldmap.turn(servers, print)
        worldmap.turn(servers, print)
        self.assertEqual(drawn, ["a"], "and not again right away")
        worldmap.folder("gone").mkdir()
        worldmap.tidy(servers)
        self.assertEqual([p.name for p in worldmap.folder("a").parent.iterdir()], ["a"])

    def test_deleted_while_being_drawn(self):
        servers = {"a": self.rec("a")}
        worldmap.draw = lambda rec, log: servers.clear()
        worldmap.turn(servers, print)
        self.assertFalse(worldmap.folder("a").exists())

    def test_only_tiles(self):
        self.rec("a")
        (worldmap.folder("a") / "0").mkdir()
        (worldmap.folder("a") / "0" / "0_-1.png").write_bytes(b"x")
        worldmap.tile("a", "0/0_-1")[0].close()
        for name in ("../../.state", "0/0_-1.png", "0/../index", "6/0_0", "", "0/0_0\n"):
            with self.assertRaises(safefs.FsError):
                worldmap.tile("a", name)


if __name__ == "__main__":
    unittest.main()
