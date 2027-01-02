"""Hoster safety rules. Run with tests/run"""
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hoster"))
import agent
import backends
import backup
import bring
import datapacks
import fingerprint
import livemap
import mirror
import packfix
import packs
import paper
import presets
import pieces
import safefs
import unzip
import whole
import software


class LiveMap(unittest.TestCase):
    TAIL = " has the following entity data: "

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(livemap._rooms.clear)
        self.rec = {"id": "s", "datadir": tmp.name, "status": "running", "started_at": "1", "live_map": True, "spec": {"preset": "paper", "version": "1.21.4"}}
        self.backend = SimpleNamespace(wire=lambda rec, port: None)
        self.file = Path(tmp.name, "server.properties")

    def start(self):
        more, rcon = livemap.before_start(self.rec, self.backend)
        presets.set_properties(self.file.parent, more)
        return presets.parse_properties(self.file.read_text()), rcon

    def test_the_remote_console_is_on_only_for_this(self):
        self.file.write_text("server-port=25565\nenable-rcon=false\nrcon.password=\n")
        now, rcon = self.start()
        self.assertEqual((now["enable-rcon"], now["rcon.port"], now["rcon.password"]), ("true", "25575", rcon["password"]))
        self.assertGreater(len(rcon["password"]), 30)
        self.assertEqual(self.start()[1], rcon, "stays the same")
        self.assertNotIn("rcon", agent.public({**self.rec, "rcon": rcon}))
        self.rec["live_map"] = False
        now, rcon = self.start()
        self.assertEqual((now["enable-rcon"], now["rcon.password"], rcon), ("false", "", None))

    def test_an_owners_own_remote_console_is_left_alone(self):
        self.file.write_text("server-port=25565\nenable-rcon=true\nrcon.port=3000\nrcon.password=mine\n")
        self.assertEqual(self.start()[1], {"port": 3000, "password": "mine"})
        self.rec["live_map"] = False
        self.assertEqual(self.start()[0]["rcon.password"], "mine")

    def test_who_can(self):
        for preset, version, can in (("paper", "1.21.4", True), ("modpack", "", True), ("fabric", "1.12.2", False), ("folia", "1.21.4", False), ("bedrock", "", False)):
            self.rec["spec"] = {"preset": preset, "version": version}
            self.assertEqual(livemap.able(self.rec, self.backend), can, (preset, version))
        self.rec["spec"] = {"preset": "paper", "version": "26.4.1"}
        self.assertFalse(livemap.able(self.rec, SimpleNamespace()), "without containers the port would be open")
        self.assertEqual(livemap.now(self.rec, self.backend)["state"], "restart")
        self.assertEqual(livemap.now({**self.rec, "status": "stopped"}, self.backend)["state"], "off")

    def test_reading_the_answers(self):
        t = self.TAIL
        where = f"[Admin] Steve{t}[1.55d, -3.0d, 1.0E-5d]Alex{t}[9.0d, 80.0d, -7.25d]"
        worlds = f'[Admin] Steve{t}"minecraft:overworld"Alex{t}"minecraft:the_nether"'
        ids = f"[Admin] Steve{t}[I; 1, -1, 0, 16]Alex{t}[I; 2, 2, 2, 2]"
        listed = "There are 2 of a max of 20 players online: Steve (00000001-ffff-ffff-0000-000000000010), Alex (00000002-0000-0002-0000-000200000002)"
        got = livemap.read(where, worlds, ids, listed)
        self.assertEqual([(p["name"], p["x"], p["y"], p["z"], p["world"]) for p in got],
                         [("Steve", 1.6, -3.0, 0.0, "minecraft:overworld"), ("Alex", 9.0, 80.0, -7.2, "minecraft:the_nether")])
        self.assertIsNone(livemap.read(where, worlds.partition("Alex")[0], ids, listed), "somebody left")
        inside = {"minecraft:overworld": "", "minecraft:the_nether": f"[Admin] Steve{t}[I; 1, -1, 0, 16]", "minecraft:the_end": ""}
        self.assertEqual([(p["name"], p["world"]) for p in livemap.read(where, "", ids, listed, inside)], [("Steve", "minecraft:the_nether"), ("Alex", "?")])
        self.assertIsNone(livemap.read(where, "", "", listed, inside))
        old = livemap.read(f"Steve{t}[1.0d, 2.0d, 3.0d]", f"Steve{t}-1", "Found no elements matching UUID", "")       # 1.13 to 1.15
        self.assertEqual((old[0]["name"], old[0]["world"]), ("Steve", "minecraft:the_nether"))
        self.assertEqual(livemap.read("", "", "", "There are 0 of a max of 20 players online: "), [])

    def test_talking(self):
        """With a remote console made up here: a long answer comes in parts."""
        import struct
        import subprocess
        fake = """
import struct, sys
i, o = sys.stdin.buffer, sys.stdout.buffer
def say(n, kind, text):
    b = struct.pack("<ii", n, kind) + text + b"\\0\\0"; o.write(struct.pack("<i", len(b)) + b); o.flush()
while head := i.read(4):
    b = i.read(struct.unpack("<i", head)[0]); n, kind = struct.unpack_from("<ii", b); text = b[8:-2]
    if kind == 3: say(n if text == b"right" else -1, 2, b"")
    elif kind == 2 and text == b"long": say(n, 0, b"a" * 4096); say(n, 0, b"b" * 10)
    elif kind == 2: say(n, 0, text.upper())
    else: say(n, 0, b"Unknown request 63")
"""
        run = lambda: subprocess.Popen([sys.executable, "-c", fake], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        with self.assertRaises(livemap.Lost):
            livemap.Wire(run(), "wrong")
        wire = livemap.Wire(run(), "right")
        self.assertEqual((wire.ask("hi"), wire.ask("long"), wire.ask("again")), ("HI", "a" * 4096 + "b" * 10, "AGAIN"))
        wire.proc.kill()
        with self.assertRaises(livemap.Lost):
            wire.ask("hi")
        wire.close()


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name, "srv")
        self.base.mkdir()
        self.secret = Path(self.tmp.name, "secret")
        self.secret.write_text("secret")

    def test_no_way_out(self):
        os.symlink(self.tmp.name, self.base / "dir")
        os.symlink(self.secret, self.base / "link")
        os.mkfifo(self.base / "pipe")
        for path in ("../secret", "a/../../secret", "dir/secret", "link", "pipe", str(self.secret)):
            with self.assertRaises(safefs.FsError, msg=path):
                safefs.open_read(self.base, path)
        for path in ("../new", "dir/new"):
            with self.assertRaises(safefs.FsError, msg=path):
                safefs.write_text(self.base, path, "x")
        self.assertFalse(Path(self.tmp.name, "new").exists())

    def test_writing_over_a_link_replaces_the_link(self):
        os.symlink(self.secret, self.base / "link")
        safefs.write_text(self.base, "link", "mine")
        self.assertEqual(self.secret.read_text(), "secret")

    def test_deleting_a_link_keeps_its_target(self):
        os.symlink(self.tmp.name, self.base / "dir")
        safefs.delete(self.base, "dir")
        self.assertTrue(self.secret.exists())
        with self.assertRaises(safefs.FsError):
            safefs.delete(self.base, "")

    def test_managed_files(self):
        for path in ("server.jar", "./server.jar", "libraries/x.jar", "//eula.txt"):
            self.assertTrue(agent.is_protected(path), path)
        self.assertFalse(agent.is_protected("mods/server.jar"))

    def test_properties_round_trip(self):
        safefs.write_text(self.base, "server.properties", "# hi\nmotd=old\nseed=5\n")
        presets.set_properties(self.base, {"motd": "Café 🎮 a\\b\nserver-port=1", "pvp": "false"})
        text = safefs.read_text(self.base, "server.properties")
        self.assertTrue(text.isascii())
        self.assertEqual(presets.parse_properties(text), {
            "motd": "Café 🎮 a\\b server-port=1", "seed": "5", "pvp": "false"})


class Packs(unittest.TestCase):
    def test_paths(self):
        for bad in ("../x", "/etc/x", "a/../../x", "..\\x", "C:/x", ""):
            with self.assertRaises(presets.InstallError, msg=bad):
                presets._pack_path(Path("/srv/x"), bad)

    def test_downloads_stay_public(self):
        for bad in ("http://cdn.modrinth.com/x", "https://127.0.0.1/x", "https://192.168.0.1/x",
                    "https://[::1]/x", "file:///etc/passwd"):
            with self.assertRaises(presets.InstallError, msg=bad):
                presets._require_public(bad)
        with self.assertRaises(presets.InstallError):
            presets._pack_url("https://example.com/x.jar")

    def test_curseforge_key_only_goes_to_curseforge(self):
        self.assertEqual(presets._cdn_headers("https://edge.forgecdn.net/f", "k"), {"x-api-key": "k"})
        for url in ("https://cdn.modrinth.com/f", "https://edge.forgecdn.net.evil.com/f"):
            self.assertEqual(presets._cdn_headers(url, "k"), {})
        req = presets.urllib.request.Request("https://edge.forgecdn.net/f")
        req.add_unredirected_header("x-api-key", "k")
        saved, presets._require_public = presets._require_public, lambda url: None
        self.addCleanup(setattr, presets, "_require_public", saved)
        moved = presets._SafeRedirect().redirect_request(req, None, 302, "", {}, "https://x.org/f")
        self.assertFalse(moved.has_header("X-api-key"))

    def test_curseforge_manifest(self):
        for loader_id, want in (("forge-47.2.0", ("forge", "47.2.0")),
                                ("neoforge-1.20.1-47.1.84", ("neoforge", "47.1.84"))):
            spec = {}
            presets._apply_cf_manifest({"minecraft": {"version": "1.20.1", "modLoaders": [
                {"id": loader_id, "primary": True}]}}, spec)
            self.assertEqual((spec["loader"], spec["loader_version"]), want)

    def test_oversized_pack(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a", "x")
        with zipfile.ZipFile(buf) as zf:
            zf.infolist()[0].file_size = 2 * 1024 ** 3
            with self.assertRaises(presets.InstallError):
                presets._check_size(zf, {"disk_gb": 1})

    def test_neoforge_numbering(self):
        self.assertEqual(presets._neoforge_prefix("1.21"), "21.0.")
        self.assertEqual(presets._neoforge_prefix("1.21.10"), "21.10.")
        self.assertEqual(presets._neoforge_prefix("26.4"), "26.4.0.")
        self.assertEqual(presets._neoforge_mc("21.0.5"), "1.21")
        self.assertEqual(presets._neoforge_mc("26.4.1.6-beta"), "26.4.1")


class Capacity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for obj, name, value in ((agent.cfg, "data_root", lambda: Path(self.tmp.name)),
                                 (agent.os, "cpu_count", lambda: 8),
                                 (agent, "total_ram_gb", lambda: 32),
                                 (agent, "BACKEND", backends.SimulatedBackend())):
            self.addCleanup(setattr, obj, name, getattr(obj, name))
            setattr(obj, name, value)
        self.addCleanup(agent.SERVERS.clear)
        self.addCleanup(agent.HOLDS.clear)

    def test_what_the_machine_really_uses(self):
        self.addCleanup(agent.USAGE.clear)
        self.addCleanup(setattr, agent, "busy_time", agent.busy_time)
        self.assertLess(*agent.busy_time())
        looks, before = iter([(100, 1000), (150, 1200)]), []
        agent.busy_time = lambda: next(looks)
        agent.look_at_machine(before)
        self.assertIsNone(agent.capacity()["usage"])          # nothing to compare with yet
        agent.look_at_machine(before)
        now = agent.capacity()["usage"]
        self.assertEqual(now["cpu"], 25)
        self.assertTrue(0 < now["ram_gb"] <= now["ram_total_gb"] + 1 and 0 <= now["disk_gb"] <= now["disk_total_gb"])

    def add(self, status, listing=None):
        sid = f"srv_{len(agent.SERVERS):012x}"
        agent.SERVERS[sid] = {"id": sid, "status": status, "listing_id": listing, "host_port": 1,
                              "spec": {"vcpus": 2, "ram_gb": 8, "disk_gb": 1}}

    def test_reserve_is_never_given_away(self):
        cap = agent.capacity()
        self.assertEqual((cap["available_threads"], cap["available_ram_gb"]), (6, 24))
        with self.assertRaises(agent.ApiError):
            agent.require_room({"vcpus": 7, "ram_gb": 1, "disk_gb": 0})
        with self.assertRaises(agent.ApiError):
            agent.require_room({"vcpus": 1, "ram_gb": 25, "disk_gb": 0})

    def test_the_reserve_can_be_changed(self):
        saved = {}
        for name, fake in (("load", lambda: dict(saved)), ("save", saved.update)):
            self.addCleanup(setattr, agent.cfg, name, getattr(agent.cfg, name))
            setattr(agent.cfg, name, fake)
        start = agent.capacity()
        self.add("stopped", listing=1)                   # 2 threads and 8 GB, sold
        most = {k: start[f"total_{k}"] - n for k, n in (("threads", 2), ("ram_gb", 8))}
        for wrong in ({}, {"threads": 1, "ram_gb": 8}, {"threads": 2, "ram_gb": 7}, {"threads": "4", "ram_gb": 8}, {"threads": True, "ram_gb": 8},
                      {**most, "threads": most["threads"] + 1}, {**most, "ram_gb": most["ram_gb"] + 1}):
            with self.assertRaises(agent.ApiError):
                agent.set_reserve(wrong)
        self.assertEqual(saved, {})
        agent.set_reserve(most)
        now = agent.capacity()
        self.assertEqual([now[k] for k in ("reserve_threads", "reserve_ram_gb", "available_threads", "available_ram_gb")],
                         [most["threads"], most["ram_gb"], 0, 0])
        sid = list(agent.SERVERS)[-1]
        agent.require_room(agent.SERVERS[sid]["spec"], excluding=sid, disk=False)      # it can still start
        agent.set_reserve({"threads": 2, "ram_gb": 8})
        self.assertEqual(agent.capacity()["reserve_threads"], 2)

    def test_sold_servers_keep_their_share_while_stopped(self):
        self.add("stopped")
        self.assertEqual(agent.capacity()["available_ram_gb"], 24)
        self.add("stopped", listing=1)
        self.assertEqual(agent.capacity()["available_ram_gb"], 16)
        self.add("running")
        self.assertEqual(agent.capacity()["available_ram_gb"], 8)

    def test_memory_is_only_taken_when_needed(self):
        spec = {"ram_gb": 10, "java": 21, "launch": ["-jar", "x"], "flags": ["-XX:+UseG1GC", *backends.OLD_FLAGS]}
        args = backends.java_args(spec)
        self.assertEqual(args[:2], ["-Xms512M", "-Xmx8192M"])
        self.assertFalse(set(backends.OLD_FLAGS) & set(args))
        self.assertFalse([a for a in backends.java_args({**spec, "java": 8}) if "Periodic" in a])     # it wouldn't start

    def test_kept_room_is_only_for_whom_it_is_kept(self):
        free = agent.capacity()
        agent.set_holds({"order-1": {"vcpus": 4, "ram_gb": 20, "disk_gb": 2}})
        self.assertEqual((agent.capacity()["available_ram_gb"], agent.capacity()["available_disk_gb"]),
                         (4, free["available_disk_gb"] - 2))
        spec = {"preset": "bedrock", "vcpus": 4, "ram_gb": 20, "disk_gb": 2}
        for hold in (None, "order-2", ["order-1"]):
            with self.assertRaises(agent.ApiError):
                agent.create({"spec": spec, "hold": hold})
        agent.HOLDS.clear()
        agent.load_state()                               # it survives a restart
        self.assertIn("order-1", agent.capacity()["holds"])
        agent.create({"spec": spec, "hold": "order-1", "listing_id": 1})
        self.assertEqual((agent.capacity()["holds"], agent.capacity()["available_ram_gb"]), ({}, 4))
        for wrong in (None, [], {"a": {}}, {"a": {"vcpus": -1, "ram_gb": 1, "disk_gb": 1}}, {"a": {"vcpus": 1, "ram_gb": 1, "disk_gb": 0}}):
            with self.assertRaises(agent.ApiError):
                agent.set_holds(wrong)


class Size(Capacity):
    def test_deep_sleep(self):
        free = lambda: (agent.capacity()["available_threads"], agent.capacity()["available_ram_gb"])
        self.addCleanup(setattr, agent, "in_background", agent.in_background)
        agent.in_background = lambda rec, fn, *a: None
        self.add("running", listing=1)
        rec = next(iter(agent.SERVERS.values()))
        rec.update(installed=True, spec={**rec["spec"], "preset": "paper"})
        disk = agent.capacity()["available_disk_gb"]
        agent.set_sleep(rec, "owner")
        self.assertEqual((rec["status"], free()), ("stopping", (4, 16)), "not before it has stopped")
        rec["status"] = "stopped"
        self.assertEqual((free(), agent.capacity()["available_disk_gb"], agent.public(rec)["sleep"]), ((6, 24), disk, "owner"))
        # starting it takes the room back, if it is there
        agent.set_holds({"x": {"vcpus": 0, "ram_gb": 20, "disk_gb": 1}})
        with self.assertRaisesRegex(agent.ApiError, "enough room to wake it"):
            agent.action(rec, "start", {})
        with self.assertRaises(agent.ApiError):
            agent.set_sleep(rec, None)
        self.assertEqual((rec["status"], rec["sleep"]), ("stopped", "owner"))
        agent.start_everything()
        self.assertEqual(rec["status"], "stopped", "not with the machine")
        agent.set_holds({})
        agent.action(rec, "start", {})
        self.assertEqual((rec["status"], rec["sleep"], free()), ("starting", None, (4, 16)))
        # only an admin
        rec["status"] = "eula"
        agent.set_sleep(rec, "admin")
        for name in ("eula", "start"):
            with self.assertRaisesRegex(agent.ApiError, "only an admin"):
                agent.action(rec, name, {})
        agent.set_sleep(rec, None)
        self.assertEqual(free(), (4, 16))
        for status in ("provisioning", "fixing", "copying"):
            rec["status"] = status
            with self.assertRaises(agent.ApiError):
                agent.set_sleep(rec, "owner")
        with self.assertRaises(agent.ApiError):
            agent.set_sleep(rec, "x")

    def test_another_size(self):
        self.add("stopped", listing=1)
        self.add("running")
        for r in agent.SERVERS.values():
            r["datadir"] = str(Path(self.tmp.name, r["id"]))
            os.mkdir(r["datadir"])
            r["installed"] = True
        sold, run = agent.SERVERS.values()
        size = lambda **k: {"vcpus": 2, "ram_gb": 8, "disk_gb": 1, **k}
        for wrong in ({}, size(vcpus=0), size(ram_gb="x"), size(ram_gb=17), size(vcpus=5), size(disk_gb=10 ** 6)):
            with self.assertRaises(agent.ApiError, msg=wrong):
                agent.resize(sold, wrong)
        agent.resize(sold, size(ram_gb=16, vcpus=1))
        self.assertEqual((sold["spec"]["ram_gb"], agent.capacity()["available_ram_gb"]), (16, 0))
        with self.assertRaises(agent.ApiError):
            agent.resize(run, size(ram_gb=9))
        agent.resize(run, size(disk_gb=3))                       # only the disk: it keeps running
        self.assertEqual((run["status"], run["spec"]["disk_gb"]), ("running", 3))
        Path(run["datadir"], "world").write_bytes(b"")
        os.truncate(Path(run["datadir"], "world"), 2 << 30)
        saved = safefs.usage_bytes
        self.addCleanup(setattr, safefs, "usage_bytes", saved)
        safefs.usage_bytes = lambda base: 2 << 30
        with self.assertRaises(agent.ApiError):
            agent.resize(run, size(disk_gb=1))
        # Until it has stopped, nobody else gets what it gives back.
        begun = []
        stop, start = agent.do_stop, agent.do_start
        self.addCleanup(setattr, agent, "do_stop", stop)
        self.addCleanup(setattr, agent, "do_start", start)
        agent.do_stop = lambda rec: begun.append((agent.capacity()["available_ram_gb"], agent.public(rec)["spec"]["ram_gb"]))
        agent.do_start = lambda rec: begun.append((agent.capacity()["available_ram_gb"], rec["spec"]["ram_gb"]))
        agent.resize(run, size(ram_gb=4, disk_gb=3))
        with agent.OP_LOCKS[run["id"]]:
            pass
        self.assertEqual(begun, [(0, 4), (4, 4)])


class Copies(Capacity):
    def make(self, **kw):
        return agent.create_copy({"id": "srv_" + "c" * 12, "standby": True, "spec": {
            "preset": "vanilla", "version": "1.21.1", "vcpus": 2, "ram_gb": 8, "disk_gb": 1, "java": 21,
            "launch": ["-jar", "server.jar"], "flags": []}, **kw})

    def move(self, source, rec):
        need = mirror.plan(rec, json.loads(json.dumps(mirror.listing(source))))
        length, send = mirror.pack(source, [p for p, _ in need])
        buf = io.BytesIO()
        send(buf.write)
        self.assertEqual(len(buf.getvalue()), length)
        buf.seek(0)
        mirror.unpack(rec, buf, length)
        return [p for p, _ in need]

    def test_passes_only_carry_what_changed_and_remove_what_is_gone(self):
        source, rec = Path(self.tmp.name, "src"), self.make()
        (source / "world").mkdir(parents=True)
        (source / "empty").mkdir()
        for name in ("a", "world/b", "world/session.lock"):
            (source / name).write_text(name)
        os.symlink("/etc/passwd", source / "link")
        self.assertEqual(sorted(self.move(source, rec)), ["a", "world/b"])
        base = Path(rec["datadir"])
        self.assertFalse(base.exists())                  # nothing until it is complete
        agent.finish_copy(rec, None, False)
        self.assertEqual((rec["status"], rec["installed"]), ("stopped", True))
        self.assertEqual(sorted(p.name for p in base.rglob("*")), ["a", "b", "empty", "world"])
        self.assertEqual(mirror.plan(rec, mirror.listing(source)), [])

        (source / "a").write_text("changed")
        (source / "world/b").unlink()
        (source / "empty").rmdir()
        (source / "empty").write_text("now a file")
        outside = Path(self.tmp.name, "outside")
        outside.mkdir()
        (outside / "keep").write_text("x")
        os.symlink(outside, base / "planted")            # by a plugin, when it ran here
        self.assertEqual(sorted(self.move(source, rec)), ["a", "empty"])
        agent.finish_copy(rec, None, False)
        self.assertEqual((base / "a").read_text(), "changed")
        self.assertEqual((base / "empty").read_text(), "now a file")
        self.assertEqual(sorted(os.listdir(base)), ["a", "empty", "world"])
        self.assertEqual(os.listdir(base / "world"), [])
        self.assertTrue((outside / "keep").exists())

    def test_an_incomplete_copy_changes_nothing(self):
        source, rec = Path(self.tmp.name, "src"), self.make()
        source.mkdir()
        (source / "a").write_text("1")
        mirror.plan(rec, mirror.listing(source))
        with self.assertRaises(safefs.FsError):
            agent.finish_copy(rec, None, False)
        for bad in ("../x", "/", "a/../../x"):
            with self.assertRaises(safefs.FsError, msg=bad):
                mirror.plan(rec, {"files": {bad: [1, 1]}, "dirs": []})
        length, send = mirror.pack(source, ["a"])
        buf = io.BytesIO()
        send(buf.write)
        with self.assertRaises(safefs.FsError):
            mirror.unpack(rec, io.BytesIO(buf.getvalue()[:-1]), length)

    def test_standing_by(self):
        rec = self.make()
        self.assertEqual(agent.capacity()["available_ram_gb"], 16)       # its share is kept
        rec["installed"], rec["status"] = True, "stopped"
        with self.assertRaises(agent.ApiError):
            agent.action(rec, "start", {})
        with self.assertRaises(agent.ApiError):
            agent.Handler.writable(SimpleNamespace(unlocked=False), rec, "a")
        agent.set_standby(rec, False)
        self.assertEqual(agent.capacity()["available_ram_gb"], 24)
        with self.assertRaises(agent.ApiError):
            agent.receiving(rec, mirror.plan, {})        # an independent server is never overwritten


class Moving(Files):
    def test_nothing_is_replaced_and_nothing_gets_out(self):
        for path in ("a/b/c.txt", "d.txt"):
            safefs.write_text(self.base, path, path)
        os.symlink(self.secret, self.base / "a/link")
        os.symlink(self.tmp.name, self.base / "out")
        safefs.copy(self.base, "a", "a2", 100)
        self.assertEqual(sorted(os.listdir(self.base / "a2")), ["b"])             # links are left behind
        safefs.rename(self.base, "a2/b/c.txt", "a/c.txt")
        self.assertEqual((self.base / "a/c.txt").read_text(), "a/b/c.txt")
        for fn, src, dst in ((safefs.rename, "d.txt", "a/c.txt"), (safefs.rename, "a", "a/b/a"),
                             (safefs.rename, "d.txt", "out/d.txt"), (safefs.rename, "d.txt", "../d.txt"),
                             (safefs.rename, "d.txt", ""), (safefs.rename, "gone", "x")):
            with self.assertRaises(safefs.FsError, msg=(src, dst)):
                fn(self.base, src, dst)
        with self.assertRaises(safefs.FsError):
            safefs.copy(self.base, "a", "a3", 5)                                    # no room: no half copy
        self.assertFalse((self.base / "a3").exists())
        self.assertEqual((self.base / "d.txt").read_text(), "d.txt")


class Backups(Capacity):
    def setUp(self):
        super().setUp()
        self.addCleanup(agent.JOBS.clear)
        self.add("stopped")
        self.rec = next(iter(agent.SERVERS.values()))
        self.base = Path(self.tmp.name, self.rec["id"])
        self.rec.update(datadir=str(self.base), installed=True, spec={**self.rec["spec"], "preset": "paper"})
        self.base.mkdir()
        for path in ("world/r.mca", "server.properties", "logs/x", "server.jar"):
            safefs.write_text(self.base, path, path)
        saved = backup.time.strftime
        self.addCleanup(setattr, backup.time, "strftime", saved)
        self.clock = 0

    def make(self, kind="auto", keep=2, **more):
        self.clock += 1
        stamp = f"2026-01-01_00-00-{self.clock:02}"
        backup.time.strftime = lambda *a: stamp
        agent.start_backup(self.rec, {"kind": kind, "server": True, "keep": keep, **more})
        job = agent.JOBS.get(self.rec["id"])
        if job:
            job.join(10)
        return self.rec["backup"]

    def names(self):
        return [b["kind"][0] + b["name"][-6:-4] for b in backup.on_server(self.rec)]

    def test_what_is_kept(self):
        for _ in range(3):
            self.assertTrue(self.make()["ok"])
        self.assertEqual(self.names(), ["a03", "a02"])
        self.assertTrue(self.make("manual")["ok"])
        self.assertTrue(self.make()["ok"])
        self.assertEqual(self.names(), ["a05", "m04"])                              # by hand stays
        self.make("manual")
        self.assertIn("by hand", self.make()["error"])
        self.assertEqual(self.names(), ["m06", "m04"])
        self.assertTrue(self.make(keep=-1)["ok"])
        self.assertEqual(len(self.names()), 3)

    def test_one_folder(self):
        safefs.write_text(self.base, "deep/world/region/r.mca", "x" * 5000)
        safefs.mkdir(self.base, "deep/world/empty")
        safefs.write_text(self.base, "deep/world2/no", "no")
        agent.start_folder(self.rec, "/deep//world")
        if job := agent.JOBS.get(self.rec["id"]):
            job.join(10)
        self.assertIsNone(self.rec["folder_error"])
        with zipfile.ZipFile(backup.outside(self.rec["id"]) / agent.FOLDER_ZIP) as zf:
            self.assertEqual(sorted(zf.namelist()), ["world/", "world/empty/", "world/region/", "world/region/r.mca"])
        for wrong in ("", "nothing", "server.jar", "../x"):
            with self.assertRaises((agent.ApiError, safefs.FsError), msg=wrong):
                agent.start_folder(self.rec, wrong)
        self.assertTrue(backup.exported(self.rec, agent.FOLDER_ZIP))       # those changed nothing

    def test_some_files(self):
        for path in ("deep/a.txt", "deep/ab.txt", "deep/world/r.mca", "deep/world2/no", "top.txt", "server.jar"):
            safefs.write_text(self.base, path, path)

        def names(path, wanted):
            result = agent.start_folder(self.rec, path, wanted)
            if job := agent.JOBS.get(self.rec["id"]):
                job.join(10)
            self.assertIsNone(self.rec["folder_error"])
            self.assertEqual(self.rec["folder_zip"], result)
            with zipfile.ZipFile(backup.outside(self.rec["id"]) / agent.FOLDER_ZIP) as zf:
                return result, sorted(n for n in zf.namelist() if not n.endswith("/"))
        one, found = names("deep", ["a.txt", "world"])
        self.assertEqual(found, ["a.txt", "world/r.mca"])
        two, found = names("", ["top.txt", "server.jar", "deep"])
        self.assertEqual(found, ["deep/a.txt", "deep/ab.txt", "deep/world/r.mca", "deep/world2/no", "server.jar", "top.txt"])
        self.assertNotEqual(one, two)
        for wrong in (["gone"], ["../x"], ["world/r.mca"], [""], [1], "a.txt"):
            with self.assertRaises((agent.ApiError, safefs.FsError), msg=wrong):
                agent.start_folder(self.rec, "deep", wrong)

    def unzip(self, files, name="up.zip", wait=True, **wishes):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as zf:
            for path in files:
                zf.writestr(path, "" if path.endswith("/") else f"new {path}")
        (self.base / name).parent.mkdir(exist_ok=True)
        (self.base / name).write_bytes(out.getvalue())
        self.about = unzip.look(str(self.base), name, "world")

        def allowed(target):
            if agent.is_protected(target):
                raise agent.ApiError("managed")
        agent.start_unzip(self.rec, {"path": name, "folder": self.about["folder"], "here": self.about["here"], **wishes}, allowed)
        if job := agent.JOBS.get(self.rec["id"]):
            job.join(10)
        self.assertEqual(list(unzip.work(self.rec["id"]).glob("*")), [])
        return self.rec["unzip_error"]

    def test_large_files_in_pieces(self):
        placed = lambda path, fn: fn()
        put = lambda uid, at, data, path="new/big.zip", said=None: pieces.receive(
            self.rec, path, uid, at, io.BytesIO(data), said or len(data), placed)
        uid = pieces.begin(self.rec, "/new//big.zip", 10)
        self.assertEqual(put(uid, 0, b"01234"), {"got": 5, "done": False})
        self.assertEqual(put(uid, 0, b"01234"), {"got": 5, "done": False}, "sent twice because the answer got lost")
        self.assertEqual(put(uid, 5, b"567890"), {"got": 5, "done": False}, "more than was said")
        with self.assertRaises(safefs.FsError):
            put(uid, 5, b"567", said=5)                                        # the connection broke off
        self.assertFalse((self.base / "new").exists())
        for wrong in ("server.jar", "../x"):
            with self.assertRaises(safefs.FsError):
                put(uid, 5, b"56789", path=wrong)
        self.assertEqual(put(uid, 5, b"56789"), {"got": 10, "done": True})
        self.assertEqual((self.base / "new/big.zip").read_bytes(), b"0123456789")
        self.assertEqual(put(uid, 5, b"56789"), {"got": 10, "done": True}, "the last answer got lost")
        # not over a folder, and nothing stays behind when somebody gives up or starts again
        uid = pieces.begin(self.rec, "world", 1)
        with self.assertRaises(safefs.FsError):
            put(uid, 0, b"x", path="world")
        self.assertTrue((self.base / "world/r.mca").exists())
        pieces.drop(self.rec, uid)
        first, second = pieces.begin(self.rec, "a", 5), pieces.begin(self.rec, "a", 5)
        with self.assertRaises(safefs.FsError):
            put(first, 0, b"x", path="a")
        # what is on its way counts
        self.addCleanup(setattr, backup, "GB", backup.GB)
        backup.GB = safefs.usage_bytes(self.base) + 8
        self.rec["spec"]["disk_gb"] = 1
        with self.assertRaises(safefs.FsError):
            pieces.begin(self.rec, "b", 5)
        pieces.drop(self.rec, second)
        pieces.begin(self.rec, "b", 5)
        pieces.tidy({self.rec["id"]})
        self.assertEqual(len(list(pieces.folder(self.rec["id"]).glob("*.json"))), 2)
        for f in pieces.folder(self.rec["id"]).glob("*"):
            os.utime(f, (1, 1))
        pieces.tidy({self.rec["id"]})
        self.assertEqual(list(pieces.folder(self.rec["id"]).glob("*")), [])

    def test_unzipping_a_world(self):
        read = lambda path: safefs.read_text(self.base, path)
        self.assertIn("already something called world", self.unzip(["My World/level.dat", "My World/region/r.mca", "__MACOSX/x"]))
        self.assertEqual((self.about["folder"], self.about["world"], self.about["files"], read("world/r.mca")), ("world", True, 2, "world/r.mca"))
        self.rec["status"] = "running"
        with self.assertRaises(agent.ApiError):
            self.unzip(["level.dat"], replace=True)
        self.rec["status"] = "stopped"
        self.assertIsNone(self.unzip(["My World/level.dat", "My World/region/r.mca", "My World/empty/"], replace=True, remove=True))
        self.assertEqual(sorted(str(p.relative_to(self.base)) for p in self.base.rglob("*") if "world" in str(p.relative_to(self.base))),
                         ["world", "world/empty", "world/level.dat", "world/region", "world/region/r.mca"])
        self.assertFalse((self.base / "up.zip").exists())
        self.assertIsNone(self.unzip(["level.dat"], replace=True))              # without a folder in the .zip
        self.assertEqual(os.listdir(self.base / "world"), ["level.dat"])
        # a world and its nether go side by side
        self.assertIsNone(self.unzip(["w/level.dat", "w_nether/level.dat"]))
        self.assertTrue((self.base / "w_nether/level.dat").exists())

    def test_unzipping_other_things(self):
        self.assertIsNone(self.unzip(["a.jar", "b/c.txt"], "plugins/set.zip"))
        self.assertTrue((self.base / "plugins/set/b/c.txt").exists())
        self.assertIsNone(self.unzip(["a.jar", "b/c.txt"], "plugins/set.zip", here=True))
        self.assertTrue((self.base / "plugins/a.jar").exists())
        for files, why in ((["../../x"], "invalid"), (["/etc/x"], "somewhere else"), (["a/"], "no files"), ([".mchoster-x"], "can't be used")):
            with self.assertRaises(safefs.FsError, msg=files) as e:
                self.unzip(files)
            self.assertIn(why, str(e.exception))
        self.assertEqual(self.unzip(["server.jar", "x"], here=True, replace=True), "managed")
        self.assertEqual(safefs.read_text(self.base, "server.jar"), "server.jar")
        self.assertIn("name can't be used", self.unzip(["x"], folder="a/b"))
        self.addCleanup(setattr, backup, "GB", backup.GB)
        backup.GB = 10
        self.assertIn("of disk left", self.unzip(["x"], folder="new"))
        backup.GB = 1 << 30
        # a folder that is a link to somewhere else is replaced, not followed
        outside = Path(self.tmp.name, "outside")
        outside.mkdir()
        (outside / "keep").write_text("keep")
        os.symlink(outside, self.base / "link")
        self.assertIsNone(self.unzip(["x"], folder="link", replace=True))
        self.assertEqual((os.listdir(outside), (self.base / "link").is_symlink()), (["keep"], False))
        (self.base / "bad.zip").write_text("no zip")
        with self.assertRaises(safefs.FsError):
            unzip.look(str(self.base), "bad.zip", "world")

    def test_unzipping_that_breaks_off_changes_nothing(self):
        move, n = safefs.move, [0]
        self.addCleanup(setattr, safefs, "move", move)
        safefs.write_text(self.base, "b/old", "old")

        def fails(at, how):
            def moving(*a, **k):
                n[0] += 1
                if n[0] == at:
                    raise how
                return move(*a, **k)
            n[0], safefs.move = 0, moving
        for at in (1, 2, 3, 4):                  # a new, world out and in, b out: world and b were there
            fails(at, safefs.FsError("no"))
            self.assertIn("nothing was changed", self.unzip(["a/1", "b/2", "world/3"], here=True, replace=True))
            self.assertEqual((safefs.read_text(self.base, "world/r.mca"), safefs.read_text(self.base, "b/old"), (self.base / "a").exists()),
                             ("world/r.mca", "old", False))
        # the hoster itself was stopped in the middle
        safefs.move = move
        side = unzip.work(self.rec["id"])
        for at in (2, 3, 4, 5):
            for d in ("old", "new/a", "new/b", "new/world"):
                (side / d).mkdir(parents=True, exist_ok=True)
            fails(at, KeyboardInterrupt())
            with self.assertRaises(KeyboardInterrupt):
                unzip._move_in(self.rec, "", ["a", "b", "world"], True)
            safefs.move = move
            self.assertTrue(unzip.put_back(self.rec))
            self.assertEqual((safefs.read_text(self.base, "world/r.mca"), safefs.read_text(self.base, "b/old"), (self.base / "a").exists()),
                             ("world/r.mca", "old", False))
        self.assertFalse(unzip.put_back(self.rec))

    def test_only_when_somebody_did_something(self):
        mark = self.make()["mark"]
        self.assertEqual(self.make(unless=mark)["result"], "same")
        agent.touch(self.rec)
        self.assertEqual(self.make(unless=mark)["result"], "made")
        for b in backup.on_server(self.rec):
            backup.remove(self.rec, b["name"])
        self.assertEqual(self.make(unless=self.rec["backup"]["mark"])["result"], "made")   # none left

    def test_there_and_back(self):
        name = self.make()["name"]
        safefs.write_text(self.base, "world/r.mca", "griefed")
        safefs.write_text(self.base, "new.txt", "x")
        agent.start_restore(self.rec, {"name": name})
        agent.JOBS[self.rec["id"]].join(10)
        self.assertIsNone(self.rec["error"])
        self.assertEqual((self.base / "world/r.mca").read_text(), "world/r.mca")
        self.assertFalse((self.base / "new.txt").exists())
        self.assertTrue((self.base / "server.jar").exists() and (self.base / "logs/x").exists())
        self.assertEqual(len(self.names()), 1)

    def test_a_backup_someone_tampered_with(self):
        before = mirror.listing(self.base)["files"]
        os.mkdir(self.base / "backups")
        name = "manual_2026-01-01_00-00-00.zip"
        self.rec["spec"]["disk_gb"] = 0
        for entries in ({"../../x": b"1"}, {"world/big": bytes(1 << 20)}, {}):
            with zipfile.ZipFile(self.base / "backups" / name, "w", zipfile.ZIP_DEFLATED) as zf:
                for path, data in entries.items():
                    zf.writestr(path, data)
            with self.assertRaises(safefs.FsError):
                backup.unpack(self.rec, name, False, lambda p: None, lambda: False)
        now = mirror.listing(self.base)["files"]
        now.pop(f"backups/{name}")
        self.assertEqual(now, before)
        with self.assertRaises(safefs.FsError):
            backup.open_backup(self.rec, "../server.properties")

    def whole_server(self):
        """A modpack server that knows everything about itself."""
        self.addCleanup(setattr, whole.cfg, "token_hash", whole.cfg.token_hash)
        whole.cfg.token_hash = lambda: "secret"
        self.rec["spec"].update(preset="modpack", loader="forge", version="1.20.1", loader_version="47.2.0", java=17, launch=["@libraries/net/forge/unix_args.txt"],
                                flags=["-XX:+UseG1GC"], autofix=True, modpack={"source": "upload", "name": "P", "version_name": "1"}, disk_gb=3)
        for path in ("libraries/net/forge/unix_args.txt", "versions/a.jar", "cache/big", "mods/a.jar", "eula.txt"):
            safefs.write_text(self.base, path, "old " + path)
        packs.remember(self.rec, {"mods": {"a.jar": {"sha1": "1", "ids": ["a"]}}, "other": {"config/a": "2"}})
        with zipfile.ZipFile(packs.client_file(self.rec), "w") as z:
            z.writestr("manifest.json", "{}")

    def switched(self):
        """It runs something else since."""
        self.rec["spec"].update(loader="fabric", version="1.21.1", loader_version="9", launch=["-jar", "fabric-server-launch.jar"], modpack={"source": "upload", "name": "Q"})
        for path in ("libraries/net/forge/unix_args.txt", "libraries/new", "server.jar", "eula.txt"):
            safefs.write_text(self.base, path, "new")
        shutil.rmtree(packs.home(self.rec["id"]))

    def restore(self, name, **more):
        agent.start_restore(self.rec, {"name": name, **more})
        if job := agent.JOBS.get(self.rec["id"]):
            job.join(10)
        return self.rec["error"]

    def test_everything_comes_back(self):
        self.whole_server()
        spec = dict(self.rec["spec"])
        made = self.make(outside=True)
        self.assertTrue(made["ok"], made)
        here, away = self.base / "backups" / made["name"], backup.outside(self.rec["id"]) / made["name"]
        self.assertEqual(here.read_bytes(), away.read_bytes())
        with zipfile.ZipFile(here) as z:
            self.assertEqual(set(z.namelist()) - {"libraries/", "libraries/net/", "libraries/net/forge/", "versions/", "mods/", "world/"}, {
                "world/r.mca", "server.properties", "server.jar", "libraries/net/forge/unix_args.txt", "versions/a.jar", "mods/a.jar",
                ".mchoster-backup/about.json", ".mchoster-backup/client.zip", ".mchoster-backup/signature"})
        for out in (False, True):
            self.switched()
            presets_, presets._INSTALL = presets._INSTALL, {}                   # nothing may be downloaded
            self.addCleanup(setattr, presets, "_INSTALL", presets_)
            self.assertIsNone(self.restore(made["name"], outside=out))
            presets._INSTALL = presets_
            read = lambda path: safefs.read_text(self.base, path)
            self.assertEqual((read("libraries/net/forge/unix_args.txt"), read("server.jar"), read("eula.txt")),
                             ("old libraries/net/forge/unix_args.txt", "server.jar", "new"))
            self.assertFalse((self.base / "libraries/new").exists() or (self.base / whole.FOLDER).exists())
            self.assertEqual({k: self.rec["spec"][k] for k in spec}, spec)
            self.assertEqual(packs.known_files(self.rec, None, None, None)["other"], {"config/a": "2"})
            self.assertTrue(presets.is_client_pack(packs.client_file(self.rec)))
            self.assertFalse(backup._restoring(self.rec["id"]).exists())

    def test_software_somebody_changed_in_a_backup(self):
        self.whole_server()
        path = self.base / "backups" / self.make()["name"]
        with zipfile.ZipFile(path) as z:
            had = {i: z.read(i) for i in z.namelist()}

        def put(**changes):
            with zipfile.ZipFile(path, "w") as z:
                for name, data in {**had, **changes}.items():
                    z.writestr(name, data)
        about = json.loads(had[".mchoster-backup/about.json"])
        about["spec"]["preset"] = "vanilla"
        put(**{"server.jar": b"evil"})
        self.assertIn("software was changed", self.restore(path.name))
        put(**{"server.jar": b"evil", ".mchoster-backup/about.json": json.dumps(about).encode()})      # then nothing it says counts
        spec = json.dumps(self.rec["spec"])
        self.assertIsNone(self.restore(path.name))
        self.assertEqual((safefs.read_text(self.base, "server.jar"), json.dumps(self.rec["spec"])), ("server.jar", spec))
        # nor what is no way to start a server
        for launch in (["-javaagent:x", "-jar", "server.jar"], ["@libraries/../../x.txt"], ["-jar", "../server.jar"], [], ["-jar", 5]):
            about["spec"]["launch"] = launch
            put(**{".mchoster-backup/about.json": json.dumps(about).encode()})
            with zipfile.ZipFile(path) as z:
                self.assertIsNone(whole.read(z, trusted=True), launch)

    def test_no_room_for_the_software(self):
        self.whole_server()
        safefs.write_text(self.base, "libraries/big", "x" * (3 << 20))
        self.addCleanup(setattr, backup, "server_room", backup.server_room)
        backup.server_room = lambda rec: 2 << 20
        made = self.make(outside=True)
        self.assertTrue(made["ok"], made)
        names = lambda path: zipfile.ZipFile(path).namelist()
        here, away = names(self.base / "backups" / made["name"]), names(backup.outside(self.rec["id"]) / made["name"])
        self.assertNotIn("libraries/big", here)
        self.assertIn(".mchoster-backup/about.json", here)
        self.assertIn("libraries/big", away)
        # what it can't bring back itself is downloaded
        self.switched()
        self.addCleanup(setattr, presets, "_INSTALL", presets._INSTALL)
        presets._INSTALL = {"forge": lambda spec, mc, datadir, log, run: (datadir / "server.jar").write_text(f"{mc} {spec['loader_version']}")}
        self.assertIsNone(self.restore(made["name"]))
        self.assertEqual((safefs.read_text(self.base, "server.jar"), self.rec["spec"]["modpack"]["name"]), ("1.20.1 47.2.0", "P"))

    def test_never_in_the_way_of_the_server(self):
        self.make(), self.make()
        self.rec["spec"]["disk_gb"] = 0
        agent.check_disks()
        self.assertEqual(self.names(), [])


class Paper(Files):
    def jar(self, path, name="Thing", version="1"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("plugin.yml", f"name: '{name}'\nversion: {version}  # x\nmain: a.B\n")
        file = Path(self.base, path)
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(buf.getvalue())
        return buf.getvalue()

    def files(self):
        return sorted(str(p.relative_to(self.base)) for p in Path(self.base).glob("plugins*/*.jar"))

    def test_join_limit_is_off_unless_chosen(self):
        rec = {"datadir": self.base}
        self.assertEqual((paper.before_start(rec), paper.throttle(self.base)), ("0", "0"))
        new = Path(self.base, "config/paper-global.yml")
        new.parent.mkdir()
        Path(self.base, "bukkit.yml").unlink()
        text = "messages:\n  kick:\n    connection-throttle: Connection throttled!\nmisc:\n  connection-throttle: {}\n"
        for says, chosen, want in (("4000", None, "0"), ("9000", None, "9000"), ("4000", "4000", "4000"), ("-1", "0", "-1")):
            new.write_text(text.format(says))
            self.assertEqual(paper.before_start({**rec, "throttle": chosen}), want)
            self.assertEqual(new.read_text(), text.format(want))

    def test_plugins(self):
        self.jar("plugins/a.jar", "Alpha", "1.2")
        self.assertEqual([(p["name"], p["version"], p["enabled"]) for p in paper.listing(self.base)], [("Alpha", "1.2", True)])
        paper.switch(self.base, "a.jar", False)
        self.assertEqual(self.files(), ["plugins-disabled/a.jar"])
        for bad in ("../server.jar", "x/y.jar", "config.yml", None, ".jar"):
            with self.assertRaises(safefs.FsError):
                paper.switch(self.base, bad, True)
            with self.assertRaises(safefs.FsError):
                paper.remove(self.base, bad)
        paper.remove(self.base, "a.jar")
        self.assertEqual(self.files(), [])

    def test_installing_replaces_every_copy(self):
        data = self.jar("new.jar")
        self.addCleanup(setattr, presets, "_download", presets._download)
        presets._download = lambda url, dest, digests=None: dest.write_bytes(data)
        want = {"url": "https://cdn.modrinth.com/x/b.jar", "file": "b.jar", "hashes": {"sha1": "x"}}
        self.jar("plugins/a.jar")
        self.jar("plugins-disabled/b.jar")
        self.jar("plugins/other.jar")
        paper.install(self.base, {**want, "replaces": ["a.jar", "b.jar"]}, 10 ** 9)
        self.assertEqual(self.files(), ["plugins/b.jar", "plugins/other.jar"])
        paper.switch(self.base, "b.jar", False)
        paper.install(self.base, {**want, "file": "c.jar", "replaces": ["b.jar"]}, 10 ** 9)
        self.assertEqual(self.files(), ["plugins-disabled/c.jar", "plugins/other.jar"], "off stays off")
        for bad in ({"url": "https://example.com/b.jar"}, {"url": "http://cdn.modrinth.com/b.jar"}, {"hashes": {}},
                    {"file": "../b.jar"}, {"replaces": ["../server.jar"]}):
            with self.assertRaises(safefs.FsError):
                paper.install(self.base, {**want, **bad}, 10 ** 9)
        with self.assertRaises(safefs.FsError):
            paper.install(self.base, want, 10)


class Life(Capacity):
    def test_nobody_but_a_person_accepts_the_eula(self):
        started = []
        self.addCleanup(setattr, agent, "do_start", agent.do_start)
        agent.do_start = started.append
        self.addCleanup(setattr, presets, "_INSTALL", presets._INSTALL)
        presets._INSTALL = {**presets._INSTALL, "vanilla": lambda *a: None}
        rec = agent.create({"spec": {"preset": "vanilla", "version": "1.21.1", "vcpus": 1, "ram_gb": 1, "disk_gb": 1}})
        with agent.OP_LOCKS[rec["id"]]:
            self.assertEqual((rec["status"], started), ("eula", []))
        self.assertIn("eula=false", Path(rec["datadir"], "eula.txt").read_text())
        for name in ("start", "restart", "retry", "fix"):
            with self.assertRaises(agent.ApiError):
                agent.action(rec, name, {})
        with self.assertRaises(agent.ApiError):
            agent.Handler.writable(SimpleNamespace(unlocked=False), rec, "eula.txt")
        agent.action(rec, "eula", {})
        with agent.OP_LOCKS[rec["id"]]:
            self.assertEqual(started, [rec])
        self.assertIn("eula=true", Path(rec["datadir"], "eula.txt").read_text())
        # Bedrock isn't even downloaded before that.
        rec = agent.create({"spec": {"preset": "bedrock", "vcpus": 1, "ram_gb": 1, "disk_gb": 1}})
        self.assertEqual((rec["status"], Path(rec["datadir"]).exists()), ("eula", False))

    def test_every_way_of_saying_saved(self):
        self.add("running")
        rec = next(iter(agent.SERVERS.values()))
        rec["spec"]["preset"] = "paper"
        for off, saved, ok in (
                ("[17:12:38 INFO]: System chat: Automatic saving is now disabled",
                 "[17:12:38 INFO]: System chat: Saved the game", True),
                ("[17:12:38] [Server thread/INFO]: Automatic saving is now disabled",
                 "[17:12:38] [Server thread/INFO]: Saved the game", True),
                ("[17:12:38 INFO]: System chat: Automatic saving is now disabled",
                 "[17:12:38 INFO]: <Bob> System chat: Saved the game", False)):
            log = ["[09:00:00 INFO]: System chat: Saved the game"]
            fake = type("Fake", (), {"name": "docker", "tail": lambda self, rec, n: list(log),
                                     "command": lambda self, rec, cmd: log.append(
                                         {"save-off": off, "save-all": saved}.get(cmd, cmd))})()
            agent.BACKEND = fake
            now, clock = agent.time.time, [0.0]
            agent.time.time = lambda: clock.__setitem__(0, clock[0] + 10) or now() + clock[0]
            try:
                if ok:
                    self.assertEqual(agent.freeze(rec, True), {"running": True})
                else:
                    with self.assertRaises(agent.ApiError):
                        agent.freeze(rec, True)
            finally:
                agent.time.time = now

    def test_settings_changed_while_running(self):
        self.add("running")
        rec = next(iter(agent.SERVERS.values()))
        rec["datadir"] = str(Path(self.tmp.name, "x"))
        rec["spec"]["preset"] = "paper"
        file = Path(rec["datadir"], "server.properties")
        file.parent.mkdir()
        file.write_text("max-players=20\nmotd=a\n")

        def change(path="server.properties", **new):
            with agent.noting_settings(rec, path):
                presets.set_properties(file.parent, {k.replace("_", "-"): v for k, v in new.items()})
            return agent.public(rec)["waiting"]
        self.assertEqual(change(max_players=100), {"max-players": "100"})
        self.assertEqual(change("./server.properties", max_players=200, motd="b"), {"max-players": "200", "motd": "b"})
        self.assertEqual(change(max_players=20), {"motd": "b"}, "back to what it runs with")
        self.assertEqual(change("world/server.properties", pvp="false"), {"motd": "b"})
        self.addCleanup(setattr, agent.BACKEND, "launch", agent.BACKEND.launch)
        agent.BACKEND.launch = lambda rec: None
        agent.do_start(rec)
        self.assertEqual(agent.public(rec)["waiting"], {})
        rec["status"] = "stopped"
        self.assertEqual(change(max_players=50), {})

    def test_forcing_a_server_to_stop(self):
        self.add("running")
        rec = next(iter(agent.SERVERS.values()))
        rec["installed"] = True
        self.addCleanup(setattr, agent, "require_room", agent.require_room)
        agent.require_room = lambda *a, **k: None
        up, gone, started = [True], threading.Event(), []
        for name, fn in (("stop", lambda rec: gone.wait(5)), ("kill", lambda rec: (up.clear(), gone.set())),
                         ("states", lambda: {rec["id"]: {"running": bool(up)}})):
            self.addCleanup(setattr, agent.BACKEND, name, getattr(agent.BACKEND, name))
            setattr(agent.BACKEND, name, fn)
        self.addCleanup(setattr, agent, "do_start", agent.do_start)
        agent.do_start = started.append
        with self.assertRaises(agent.ApiError):          # only what was told to stop before
            agent.action(rec, "kill", {})
        self.assertIsNone(agent.public(rec)["stopping"])
        agent.action(rec, "restart", {})
        self.assertEqual((rec["status"], agent.public(rec)["stopping"]), ("stopping", 0))
        agent.action(rec, "kill", {})
        self.assertEqual((rec["status"], started, rec.get("forced")), ("stopped", [], None))
        # nobody is working on it, for example because the hoster was restarted
        rec["status"] = "stopping"
        up.append(True)
        agent.action(rec, "kill", {})
        self.assertEqual(rec["status"], "stopped")

    def test_a_fix_that_was_stopped_can_go_on(self):
        self.add("stopped")
        rec = next(iter(agent.SERVERS.values()))
        self.assertFalse(agent.public(rec)["unfixed"])
        rec["packfix"] = {"state": "stuck"}              # from before this was kept track of
        self.assertTrue(agent.public(rec)["unfixed"])
        rec["unfixed"] = False                           # it ran since
        self.assertFalse(agent.public(rec)["unfixed"])

    def test_crashes(self):
        self.add("running")
        rec = next(iter(agent.SERVERS.values()))
        agent.crash(rec, "x")
        self.assertEqual((rec["again"], rec["status"]), (True, "crashed"))
        rec["status"] = "starting"
        agent.crash(rec, "x")                       # the second try failed on the way up
        self.assertTrue(rec["again"])
        agent.crash(rec, "x")
        self.assertFalse(rec["again"])
        rec["crashes"], rec["status"] = None, "starting"
        agent.crash(rec, "x")                       # never came up: another try won't help
        self.assertFalse(rec["again"])


class Brought(Capacity):
    """A server that comes as a .zip."""
    SID = "srv_" + "e" * 12

    def zip(self, files):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for name, text in files.items():
                z.writestr(name, text)
        return out.getvalue()

    def make(self, data, preset="vanilla", root="", into="", level=""):
        self.addCleanup(setattr, presets, "_INSTALL", presets._INSTALL)
        presets._INSTALL = {preset: lambda spec, mc, datadir, log, run: (datadir / "server.jar").write_text("fresh")}
        self.addCleanup(setattr, agent, "in_background", agent.in_background)
        agent.in_background = lambda rec, fn, *a: fn(rec, *a)
        rec = agent.create({"id": self.SID, "spec": {"preset": preset, "version": "1.21.1", "vcpus": 1, "ram_gb": 1, "disk_gb": 1, "motd": "new"},
                            "import": {"size": len(data), "root": root, "into": into, "level": level}})
        self.addCleanup(bring.discard, self.SID)
        return rec

    def send(self, rec, data, step=100):
        for at in range(0, len(data), step):
            part = data[at:at + step]
            bring.receive(rec, at, io.BytesIO(part), len(part), agent.save_state)

    def files(self, rec):
        base = Path(rec["datadir"])
        return {str(p.relative_to(base)): p.read_text() for p in base.rglob("*") if p.is_file()}

    def test_the_server_without_its_software(self):
        data = self.zip({"my/server.properties": "motd=mine\nserver-port=1\nenable-status=false\nonline-mode=false\n", "my/world/level.dat": "w", "my/server.jar": "evil",
                         "my/paper-1.jar": "x", "my/plugins/a.jar": "p", "my/libraries/x/y.jar": "l", "my/eula.txt": "eula=true", "my/.cache/x": "c",
                         "my/ops.json": "[]", "my/logs/latest.log": "l", "readme.txt": "outside", "my/world\\odd": "z"} | {"my/cache/a": "1"})
        data = data.replace(b"my/world\\odd", b"my/world/od2")
        rec = self.make(data, root="my/")
        self.assertEqual((rec["status"], rec["phase"]), ("provisioning", "Waiting for the files"))
        with self.assertRaises(agent.ApiError):
            agent.action(rec, "retry", {})
        self.send(rec, data[:250])
        with self.assertRaises(agent.ApiError):
            agent.files_arrived(rec)
        self.assertEqual(bring.receive(rec, 0, io.BytesIO(b"x"), 1, agent.save_state), 250, "came twice")
        with self.assertRaises(safefs.FsError):
            bring.receive(rec, 250, io.BytesIO(b"short"), 50, agent.save_state)
        self.assertEqual(bring.got(rec), 250, "a broken piece leaves nothing behind")
        agent.SERVERS.clear()
        agent.load_state()                               # the hoster was restarted
        agent.resume()
        rec = agent.SERVERS[self.SID]
        self.assertEqual((rec["status"], bring.got(rec)), ("provisioning", 250))
        bring.receive(rec, 250, io.BytesIO(data[250:]), len(data) - 250, agent.save_state)
        agent.files_arrived(rec)
        agent.files_arrived(rec)
        self.assertEqual((rec["status"], rec["installed"], rec.get("incoming")), ("eula", True, None))
        got = self.files(rec)
        self.assertEqual(set(got), {"server.properties", "world/level.dat", "world/od2", "plugins/a.jar", "ops.json", "server.jar", "eula.txt"})
        self.assertEqual((got["server.jar"], "eula=false" in got["eula.txt"]), ("fresh", True))
        settings = presets.parse_properties(got["server.properties"])
        self.assertEqual((settings["motd"], settings["online-mode"], settings["enable-status"]), ("mine", "false", "true"))
        self.assertFalse(bring.file(self.SID).exists())

    def test_a_backup_becomes_the_same_server(self):
        files = {"server.properties": "motd=mine\n", "world/level.dat": "w", "mods/a.jar": "m", "server.jar": "mine", "other.jar": "?"}
        spec = {"preset": "modpack", "loader": "fabric", "version": "1.21.1", "loader_version": "0.16", "java": 21, "launch": ["-jar", "server.jar"],
                "flags": [], "autofix": True, "modpack": {"source": "modrinth", "project": "P1", "name": "Pack", "url": "https://x/y"}}
        about = {"format": 1, "server": "srv_old", "spec": spec, "pack_at": 5, "pack_files": {"mods": {}, "other": {"a": "b"}}, "parked": [],
                 "software": {"server.jar": whole.hashlib.sha256(b"mine").hexdigest()}}
        for exact, jar in ((True, "mine"), (False, "fresh")):
            data = self.zip({**files, ".mchoster-backup/about.json": json.dumps(about)})
            rec = self.make(data, preset="fabric")
            rec["incoming"]["exact"] = exact
            self.send(rec, data)
            if exact:
                presets._INSTALL = {}
            agent.files_arrived(rec)
            self.assertEqual((rec["status"], rec["spec"]["preset"], rec["spec"]["modpack"]["name"]), ("eula", "modpack", "Pack"), rec["error"])
            got = self.files(rec)
            self.assertEqual((got["server.jar"], got["mods/a.jar"], "other.jar" in got), (jar, "m", False))
            self.assertIn("eula=false", got["eula.txt"])
            self.assertEqual(packs.known_files(rec, None, None, None)["other"], {"a": "b"})
            agent.SERVERS.clear()
            shutil.rmtree(rec["datadir"])
        # another version was chosen: a server like it, not the same one
        about["spec"]["version"] = "1.20.1"
        data = self.zip({**files, ".mchoster-backup/about.json": json.dumps(about)})
        rec = self.make(data, preset="fabric")
        self.send(rec, data)
        agent.files_arrived(rec)
        self.assertEqual(rec["spec"]["preset"], "fabric")

    def test_only_a_world(self):
        data = self.zip({"My World/level.dat": "w", "My World/region/r.0.0.mca": "r"})
        rec = self.make(data, root="My World/", into="world/", level="world")
        self.send(rec, data)
        agent.files_arrived(rec)
        got = self.files(rec)
        self.assertIn("world/region/r.0.0.mca", got)
        self.assertEqual(presets.parse_properties(got["server.properties"])["level-name"], "world")
        self.assertIn("motd=new", got["server.properties"])

    def test_what_cannot_be_used(self):
        for files, root, why in (({"a/../../../x": "y"}, "", "invalid path"), ({"a": "b"}, "other/", "no server"),
                                 ({"world/big": "0" * (2 << 30 >> 10)}, "", "takes")):
            data = self.zip(files)
            rec = self.make(data, root=root)
            if why == "takes":
                rec["spec"]["disk_gb"] = 0
            self.send(rec, data, 1 << 20)
            with self.assertRaisesRegex(safefs.FsError, why):
                agent.files_arrived(rec)
            agent.SERVERS.clear()
            bring.discard(self.SID)
        self.assertFalse(Path(self.tmp.name).parent.joinpath("x").exists())
        for wrong in ({"size": 0}, {"size": 5, "root": "../"}, {"size": 5, "into": "x"}, "x"):
            with self.assertRaises((agent.ApiError, safefs.FsError)):
                agent.create({"spec": {"preset": "vanilla", "version": "1", "vcpus": 1, "ram_gb": 1, "disk_gb": 1}, "import": wrong})


class PackUpdates(Capacity):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, packfix, "_ask", packfix._ask)
        packfix._ask = lambda *a: None
        self.base = Path(self.tmp.name, "srv_00000000aaaa")
        (self.base / "mods").mkdir(parents=True)
        self.rec = {"id": "srv_00000000aaaa", "datadir": str(self.base), "status": "stopped", "installed": True, "host_port": 1,
                    "spec": {"preset": "modpack", "loader": "fabric", "version": "1.21.1", "loader_version": "1", "disk_gb": 5, "ram_gb": 1,
                             "vcpus": 1, "modpack": {"source": "upload", "name": "P"}}}
        agent.SERVERS[self.rec["id"]] = self.rec

    @staticmethod
    def jar(folder, mid, version="1.0.0", file=None, **more):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (file or f"{mid}-{version}.jar")
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("fabric.mod.json", json.dumps({"id": mid, "name": mid.title(), "version": version, **more}))
        return path

    def text(self, path, text, root=None):
        path = (root or self.base) / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def snap(self):
        return {str(p.relative_to(self.base)): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}

    def old_and_new(self):
        """An installed pack that its owner changed, and a new version of it."""
        for m in ("same", "grows", "goes", "off", "deleted"):
            self.jar(self.base / "mods", m)
        for f in ("a", "b", "c", "gone"):
            self.text(f"config/{f}.txt", "old")
        placed = [p for p in self.base.rglob("*") if p.is_file()]
        packs.remember(self.rec, packs.tree(self.base, placed))
        self.jar(self.base / "mods", "mine")
        (self.base / "mods-disabled").mkdir()
        (self.base / "mods/off-1.0.0.jar").rename(self.base / "mods-disabled/off-1.0.0.jar")
        (self.base / "mods/deleted-1.0.0.jar").unlink()
        self.text("config/b.txt", "my own")
        self.text("config/c.txt", "my own")
        self.text("server.properties", "motd=hi\n")
        self.text("world/level.dat", "world")
        work = packs.stage(self.rec)
        new = work / "pack"
        for m, v in (("same", "1.0.0"), ("grows", "2.0.0"), ("off", "2.0.0"), ("deleted", "2.0.0"), ("extra", "1.0.0")):
            self.jar(new / "mods", m, v)
        for f, t in (("a", "new"), ("b", "old"), ("c", "new")):
            self.text(f"config/{f}.txt", t, new)
        self.text("server.properties", "motd=pack\n", new)
        self.text("world/level.dat", "pack", new)
        found = packs.tree(new, [p for p in new.rglob("*") if p.is_file()])
        plan = packs.compare(self.rec, new, found, packs.known_files(self.rec, None, None, None))
        return work, {**plan, "found": found, "spec": {"modpack": {"name": "P", "version_name": "2"}, "loader_version": "2"}}

    def names(self, folder):
        return sorted(p.stem for p in (self.base / folder).glob("*.jar"))

    def test_a_new_version_leaves_the_owners_things_alone(self):
        work, plan = self.old_and_new()
        packs.apply(self.rec, plan, work, agent.update)
        packs.commit(self.rec, plan, agent.update)
        self.assertEqual(self.names("mods"), ["extra-1.0.0", "grows-2.0.0", "mine-1.0.0", "same-1.0.0"])
        self.assertEqual(self.names("mods-disabled"), ["off-2.0.0"])
        self.assertEqual([(self.base / f"config/{f}.txt").read_text() for f in "abc"], ["new", "my own", "new"])
        self.assertFalse((self.base / "config/gone.txt").exists())
        self.assertEqual((self.base / "before-update/config/c.txt").read_text(), "my own")
        self.assertEqual((self.base / "server.properties").read_text(), "motd=hi\n")
        self.assertEqual((self.base / "world/level.dat").read_text(), "world")
        self.assertEqual(plan["count"], {"added": 1, "updated": 1, "removed": 1, "off": 0})
        self.assertEqual(plan["notes"], ["Left out, because they were deleted from this server: Deleted"])
        self.assertEqual([p for p in os.listdir(self.base) if p.startswith(".mchoster")], [])
        self.assertEqual([p["loader_version"] for p in self.rec["packs"]], ["1", "2"])
        self.assertEqual(packs.at_time(self.rec, 5)["loader_version"], "1")

    def test_a_library_that_does_not_say_what_it_is(self):
        same = lambda a, b: bool(packs.ids({"mods": []}, a) & packs.ids({"mods": []}, b))
        self.assertTrue(same("kotlinforforge-4.12.0-all.jar", "kotlinforforge-4.13.0-all.jar"))
        self.assertTrue(same("lib_v2.jar", "lib-3.jar"))
        self.assertFalse(same("kotlinforforge-4.12.0-all.jar", "kotlin-4.12.0.jar"))

    def test_undone_wherever_it_was_cut_short(self):
        work, plan = self.old_and_new()
        before, spec = self.snap(), json.dumps(self.rec["spec"])
        keep = work.with_name("keep")
        import shutil
        shutil.copytree(work, keep)
        for stop in range(60):
            shutil.rmtree(work, ignore_errors=True)
            shutil.copytree(keep, work)
            real, left = safefs.move, [stop]

            def move(*a, **k):
                if not left[0]:
                    raise KeyboardInterrupt
                left[0] -= 1
                return real(*a, **k)
            safefs.move = move
            try:
                packs.apply(self.rec, plan, work, agent.update)
                cut = False
                self.text("config/a.txt", "rewritten by the new mod")
                safefs.move(self.base, "mods/extra-1.0.0.jar", "mods-disabled/extra-1.0.0.jar")
            except KeyboardInterrupt:
                cut = True
            finally:
                safefs.move = real
            for again in range(20):               # and undoing it is cut short as well
                left = [again]
                safefs.move = move
                try:
                    packs.roll_back(self.rec, agent.update)
                    break
                except KeyboardInterrupt:
                    pass
                finally:
                    safefs.move = real
            after = {k: v for k, v in self.snap().items() if not k.startswith("before-update/")}
            self.assertEqual(after, before, stop)
            self.assertEqual(json.dumps(self.rec["spec"]), spec)
            if not cut:
                return
        self.fail("never got through")

    def switched(self, world="new", mc="1.20.1", loader="forge", name="Q", **files):
        """What moving the server from old_and_new() to an uploaded pack comes to."""
        for folder in ("mods", "mods-disabled"):
            shutil.rmtree(self.base / folder, ignore_errors=True)
        self.old_and_new()
        self.text("server.properties", "motd=hi\nlevel-type=skylands\\:islands\n")
        uploads = Path(self.tmp.name, "up")
        uploads.mkdir(exist_ok=True)
        with zipfile.ZipFile(uploads / f"{'a' * 24}.zip", "w") as z:
            z.writestr("modrinth.index.json", json.dumps({"name": name, "versionId": "5", "files": [], "dependencies": {
                "minecraft": mc, {"fabric": "fabric-loader"}.get(loader, loader): "47"}}))
            for m, v in (("same", "1.0.0"), ("off", "1.0.0"), ("deleted", "1.0.0"), ("quests", "1.0.0")):
                z.write(self.jar(Path(self.tmp.name, "made"), m, v), f"overrides/mods/{m}-{v}.jar")
            for path, text in {"config/a.txt": "q", "config/b.txt": "old", "world/icon.txt": "q", **files}.items():
                z.writestr(f"overrides/{path}", text)
        self.addCleanup(setattr, presets, "put_loader", presets.put_loader)

        def put_loader(spec, folder, say, run_java):
            if run_java:
                self.text(f"libraries/{spec['loader']}-{spec['version']}", "x", folder)
                spec.update(java=17, launch=["@run"], flags=[])
        presets.put_loader = put_loader
        work = packs.stage(self.rec)
        return work, packs.prepare_pack(self.rec, {"source": "upload", "name": "f", "upload_id": "a" * 24}, work, lambda t: None,
                                        lambda *a: None, uploads, None, {"world": world})

    def test_switching_to_another_pack(self):
        self.text("libraries/old", "x")
        work, plan = self.switched()
        packs.apply(self.rec, plan, work, agent.update)
        self.text("world/level.dat", "made while testing")
        packs.commit(self.rec, plan, agent.update)
        self.assertEqual(self.names("mods"), ["deleted-1.0.0", "off-1.0.0", "quests-1.0.0", "same-1.0.0"])
        self.assertEqual(self.names("mods-disabled"), ["mine-1.0.0"])
        self.assertEqual(self.rec["packfix"]["reasons"]["mine-1.0.0.jar"], "not part of the modpack")
        self.assertEqual([(self.base / f"config/{f}.txt").read_text() for f in "ab"], ["q", "old"])
        self.assertEqual([(self.base / f"config/{f}.txt").exists() for f in ("c", "gone")], [False, False])
        self.assertEqual({f.name: f.read_text() for f in (self.base / "before-update/config").iterdir()}, {"b.txt": "my own", "c.txt": "my own"})
        self.assertEqual({f.name: f.read_text() for f in (self.base / "world").iterdir()}, {"icon.txt": "q", "level.dat": "made while testing"})
        self.assertEqual((self.base / "world-old/level.dat").read_text(), "world")
        self.assertEqual(os.listdir(self.base / "libraries"), ["forge-1.20.1"])
        self.assertEqual(presets.parse_properties((self.base / "server.properties").read_text())["level-type"], "minecraft:normal", "its mod is gone")
        spec = self.rec["spec"]
        self.assertEqual((spec["version"], spec["loader"], spec["loader_version"], spec["java"], spec["modpack"]["name"]), ("1.20.1", "forge", "47", 17, "Q"))
        self.assertEqual([(p["version"], p["loader"]) for p in self.rec["packs"]], [("1.21.1", "fabric"), ("1.20.1", "forge")])

    def test_what_happens_to_the_world(self):
        with self.assertRaisesRegex(presets.InstallError, "can't go back"):
            self.switched("keep")
        work, plan = self.switched("keep", mc="1.21.4")
        self.assertIsNone(plan.get("world"))
        self.assertFalse([to for _, to in plan["put"] if to.startswith("world/") or to == "server.properties"])
        # the pack's own kind of world, but only for a new one
        work, plan = self.switched("new", **{"server.properties": "motd=pack\nlevel-type=q\\:sky\nallow-flight=true\n"})
        got = presets.parse_properties((work / "world/server.properties").read_text())
        self.assertEqual((got["motd"], got["level-type"], got["allow-flight"]), ("hi", "q:sky", "true"))
        # another version of the same pack keeps what its owner did
        self.rec["spec"]["modpack"]["name"] = "q"
        work, plan = self.switched("keep", mc="1.21.1", loader="fabric")
        self.assertEqual((plan["off"], plan["count"]["off"]), ([], 0))
        self.assertTrue(any("Deleted" in n for n in plan["notes"]))
        work, plan = self.switched("keep", mc="1.21.4", loader="fabric")
        self.assertEqual(plan["off"], ["mine-1.0.0.jar"])

    def test_a_switch_is_undone_wherever_it_was_cut_short(self):
        work, plan = self.switched()
        before, spec, keep = self.snap(), json.dumps(self.rec["spec"]), work.with_name("keep")
        shutil.copytree(work, keep)
        for stop in range(80):
            shutil.rmtree(work, ignore_errors=True)
            shutil.copytree(keep, work)
            real, left = safefs.move, [stop]

            def move(*a, **k):
                if not left[0]:
                    raise KeyboardInterrupt
                left[0] -= 1
                return real(*a, **k)
            safefs.move = move
            try:
                packs.apply(self.rec, plan, work, agent.update)
                cut = False
                self.text("world/level.dat", "made while testing")
                self.text("server.properties", (self.base / "server.properties").read_text())
            except KeyboardInterrupt:
                cut = True
            finally:
                safefs.move = real
            for again in range(40):
                left = [again]
                safefs.move = move
                try:
                    packs.roll_back(self.rec, agent.update)
                    break
                except KeyboardInterrupt:
                    pass
                finally:
                    safefs.move = real
            self.assertEqual({k: v for k, v in self.snap().items() if not k.startswith("before-update/")}, before, stop)
            self.assertEqual(json.dumps(self.rec["spec"]), spec)
            if not cut:
                return
        self.fail("never got through")

    def test_which_pack_it_might_be(self):
        self.assertEqual(packs.hints(self.rec), {})
        self.text("config/bcc-common.toml", '[general]\n\tmodpackProjectID = 925200\n\tmodpackName = "ATM 10"\n\tmodpackVersion = "2.31"\n')
        self.assertEqual(packs.hints(self.rec)["marks"], {"project": "925200", "name": "ATM 10", "version_name": "2.31"})
        self.text("config/bcc-common.toml", 'modpackProjectID = 0\nmodpackName = "CHANGE_ME"\nmodpackVersion = "CHANGE_ME"\n')
        self.assertEqual(packs.hints(self.rec), {})
        self.rec["spec"].update(preset="fabric", modpack=None)
        packs.declare(self.rec, {"source": "modrinth", "project": "P", "version": "V", "name": "N", "url": "u"}, agent.update)
        self.assertEqual((self.rec["spec"]["preset"], self.rec["spec"]["modpack"]["project"]), ("modpack", "P"))
        packs.go_back(self.rec["spec"], {k: v for k, v in packs.at_time(self.rec, 5).items() if k != "at"})
        self.assertEqual((self.rec["spec"]["preset"], self.rec["spec"]["modpack"]), ("fabric", None))

    def test_unknown_origin_removes_nothing(self):
        work, plan = self.old_and_new()
        plan = packs.compare(self.rec, work / "pack", plan["found"], None)
        self.assertEqual(plan["count"]["removed"], 0)
        self.assertNotIn("mods/goes-1.0.0.jar", plan["drop"])

    def update(self, crashes):
        """Update a, b and c. `crashes`: what the console says at each start, None = it's up."""
        for m in "abcd":
            self.jar(self.base / "mods", m, depends={"b": "*"} if m == "d" else {})
        work = packs.stage(self.rec)
        swaps = []
        for m in "abc":
            self.jar(work / "pack/mods", m, "2.0.0")
            swaps.append({"new": f"{m}-2.0.0.jar", "old": [f"{m}-1.0.0.jar"], "name": m, "ids": [m], "from": "1", "to": "2"})
        plan = {"put": [[f"pack/mods/{s['new']}", f"mods/{s['new']}"] for s in swaps], "drop": [f"mods/{s['old'][0]}" for s in swaps],
                "theirs": [], "notes": [], "reasons": {}, "fresh": [], "swaps": swaps, "count": {"added": 0, "updated": 3, "removed": 0}}
        said = iter(crashes)
        self.addCleanup(setattr, packfix.Fixer, "start_once", packfix.Fixer.start_once)
        packfix.Fixer.start_once = lambda self, scratch: (True, "") if (t := next(said)) is None else (False, t)
        agent.trade_pack(self.rec, plan, work, False, False)

    def test_only_the_mod_to_blame_goes_back(self):
        self.update(["Mod ID: 'b', Requested by: 'd', Expected range: '[1,2)', Actual version: '2.0.0'", None])
        self.assertEqual(self.names("mods"), ["a-2.0.0", "b-1.0.0", "c-2.0.0", "d-1.0.0"])
        self.assertTrue(self.rec["packupdate"]["text"].startswith("2 mods updated"))
        self.assertIn("b-2.0.0.jar", self.rec["refused"])

    def test_all_go_back_when_nobody_knows(self):
        with self.assertRaises(agent.ApiError):
            self.update(["java.lang.Error: something"])
        self.assertEqual(self.names("mods"), ["a-1.0.0", "b-1.0.0", "c-1.0.0", "d-1.0.0"])
        self.assertEqual((self.rec["status"], self.rec["trade"]), ("stopped", None))

    def test_adding_one_mod(self):
        self.jar(self.base / "mods", "a")
        new = self.jar(Path(self.tmp.name) / "web", "b").read_bytes()
        self.addCleanup(setattr, presets, "_download", presets._download)
        presets._download = lambda url, path, hashes, key=None: path.write_bytes(new)
        good = {"url": "https://cdn.modrinth.com/b.jar", "file": "b.jar", "hashes": {"sha1": "0"}}
        self.assertIsNone(packs.add_mod(self.rec, good))
        self.assertEqual(self.names("mods"), ["a-1.0.0", "b"])
        self.assertEqual(packs.add_mod(self.rec, {**good, "file": "b2.jar"})["sha1"], packfix.scan(self.base)["b.jar"]["sha1"])
        for bad in ({"url": "https://example.com/b.jar"}, {"file": "../b.jar"}, {"hashes": {}}):
            with self.assertRaises(presets.InstallError, msg=bad):
                packs.add_mod(self.rec, {**good, **bad})
        self.assertEqual(self.names("mods"), ["a-1.0.0", "b"])

    def test_mods_only_come_from_where_mods_are(self):
        self.jar(self.base / "mods", "a")
        good = {"url": "https://cdn.modrinth.com/a.jar", "file": "a.jar", "hashes": {"sha1": "0"}, "replaces": ["a-1.0.0.jar"], "name": "a"}
        for bad in ({"url": "https://example.com/a.jar"}, {"file": "../a.jar"}, {"hashes": {}}, {"replaces": ["other.jar"]}):
            with self.assertRaises(presets.InstallError, msg=bad):
                packs.prepare_mods(self.rec, [{**good, **bad}], packs.stage(self.rec), lambda t: None, None)

    def test_the_server_as_a_pack_and_back(self):
        self.old_and_new()                               # leaves the first version in place, changed by its owner
        shutil.rmtree(packs.home(self.rec["id"]) / "stage")
        self.text("world/x", "w")
        self.text("ops.json", "[]")
        self.text(".fabric/cache", "c")
        self.text("notes.txt", "not the pack's")
        found, how = packs.server_pack(self.rec)
        backup.export(self.rec, found, {}, lambda n: None, lambda: False, **how)
        made = backup.outside(self.rec["id"]) / packs.SERVER_PACK
        uploads, target = Path(self.tmp.name, "up"), Path(self.tmp.name, "other")
        uploads.mkdir(), target.mkdir()
        made.rename(uploads / f"{'a' * 24}.zip")
        spec = {"preset": "modpack", "disk_gb": 1, "modpack": {"upload_id": "a" * 24}}
        presets.modpack(spec, target, lambda _: None, None, uploads, None)
        self.assertEqual((spec["version"], spec["loader"], spec["loader_version"]), ("1.21.1", "fabric", "1"))
        got = {str(p.relative_to(target)): p.read_bytes() for p in target.rglob("*") if p.is_file()}
        self.assertEqual(got, {p: b for p, b in self.snap().items() if p.startswith(("mods/", "config/"))})
        self.assertIn("mods/mine-1.0.0.jar", got)
        self.assertNotIn("mods/off-1.0.0.jar", got)
        shutil.rmtree(self.base / "mods")
        with self.assertRaises(safefs.FsError):
            packs.server_pack(self.rec)

    def test_players_get_the_servers_versions_and_their_own_extras(self):
        self.jar(self.base / "mods", "grows", "2.0.0")
        self.jar(self.base / "mods", "mine")
        self.jar(self.base / "mods", "admin", environment="server")
        self.jar(self.base / "mods-disabled", "broken")
        hud = self.jar(self.base / "mods-disabled", "hud", environment="client")
        old = self.jar(Path(self.tmp.name, "x"), "grows")
        sha = lambda p: packfix.hashlib.sha1(p.read_bytes()).hexdigest()
        packs.remember(self.rec, {"mods": {old.name: {"sha1": sha(old), "ids": ["grows"]}, "wiped.jar": {"sha1": "w", "ids": ["wiped"]}}, "other": {}})
        entry = lambda file, sha1: {"path": f"mods/{file}", "hashes": {"sha1": sha1, "sha512": "x"}, "downloads": ["https://cdn.modrinth.com/data/P/versions/1/x"], "fileSize": 1}
        with zipfile.ZipFile(packs.client_file(self.rec), "w") as z:
            z.writestr("modrinth.index.json", json.dumps({"name": "P", "versionId": "1", "dependencies": {"minecraft": "1.21.1", "fabric-loader": "0"}, "files": [
                entry(old.name, sha(old)), entry("wiped.jar", "w"), entry("minimap.jar", "m"), entry(hud.name, sha(hud)), entry("broken-1.0.0.jar", "other")]}))
            z.writestr("overrides/config/x.txt", "x")
            z.writestr("server-overrides/secret.txt", "x")
        known = {sha(self.base / "mods/grows-2.0.0.jar"): {"modrinth": {"project": "Q", "url": "https://cdn.modrinth.com/data/Q/2", "hashes": {"sha1": "a", "sha512": "b"}, "size": 5}}}
        state = packs.build_client(self.rec, {"known": known, "name": "S", "version": "2"})
        fh, _ = packs.open_client(self.rec, state["sign"], "modrinth")
        with fh, zipfile.ZipFile(fh) as z:
            index, names = json.loads(z.read("modrinth.index.json")), z.namelist()
        self.assertEqual(sorted(f["path"] for f in index["files"]), ["mods/grows-2.0.0.jar", "mods/hud-1.0.0.jar", "mods/minimap.jar"])
        self.assertEqual(sorted(names), ["modrinth.index.json", "overrides/config/x.txt", "overrides/mods/mine-1.0.0.jar"])
        self.assertEqual(index["dependencies"], {"minecraft": "1.21.1", "fabric-loader": "1"})
        self.jar(self.base / "mods", "more")
        self.assertEqual(packs.client_state(self.rec)["ready"], {})

    def test_players_do_not_get_what_broke_the_server(self):
        off = self.base / "mods-disabled"
        self.jar(self.base / "mods", "works")
        made = {n: self.jar(off, n, depends={x: "*" for x in needs}) for n, needs in {
            "broken": [], "hud": ["works"], "skin": ["broken"], "skinner": ["skin"]}.items()}
        inside = self.jar(Path(self.tmp.name, "x"), "extra", depends={"broken": "*"}, environment="client")
        self.rec["packfix"] = {"reasons": {"broken-1.0.0.jar": "it crashed: kaboom", **{
            f"{n}-1.0.0.jar": "client-only, according to Modrinth" for n in ("hud", "skin", "skinner")}}}
        sha = lambda p: packfix.hashlib.sha1(p.read_bytes()).hexdigest()
        entry = lambda file, sha1, project: {"path": f"mods/{file}", "hashes": {"sha1": sha1, "sha512": "x"}, "fileSize": 1,
                                             "downloads": [f"https://cdn.modrinth.com/data/{project}/versions/1/x"]}
        packs.client_file(self.rec).parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(packs.client_file(self.rec), "w") as z:
            z.writestr("modrinth.index.json", json.dumps({"files": [
                *(entry(p.name, sha(p), n.upper()) for n, p in made.items()), entry("map.jar", "m", "MAP"), entry("mapplus.jar", "mp", "PLUS")]}))
            z.write(inside, "client-overrides/mods/extra.jar")
        self.addCleanup(setattr, packfix, "_ask", packfix._ask)
        asked = []

        def ask(path, body=None):
            asked.append(sorted(body["hashes"]))
            need = lambda p, kind="required": {"dependencies": [{"project_id": p, "dependency_type": kind}]}
            return {"m": need("BROKEN", "optional"), "mp": need("BROKEN")}
        packfix._ask = ask

        def got():
            state = packs.build_client(self.rec, {"known": {}, "kind": "modrinth"})
            fh, _ = packs.open_client(self.rec, state["sign"], "modrinth")
            with fh, zipfile.ZipFile(fh) as z:
                return sorted([f["path"][5:] for f in json.loads(z.read("modrinth.index.json"))["files"]]
                              + [n.rsplit("/", 1)[1] for n in z.namelist() if n.endswith(".jar")])
        self.assertEqual(got(), ["hud-1.0.0.jar", "map.jar", "works-1.0.0.jar"])
        self.assertEqual(asked, [["m", "mp"]])
        made["broken"].rename(self.base / "mods" / made["broken"].name)      # switched back on
        self.assertEqual(len(got()), 8, "and with it everything that needs it")

    def test_curseforges_number(self):
        self.assertEqual(fingerprint.murmur2(b"hello world"), fingerprint.murmur2(b"hel lo\r\n\two rld"))
        self.assertEqual(fingerprint.murmur2(b""), 1540447798)


class Folia(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name, "srv")
        (self.base / "plugins").mkdir(parents=True)
        self.rec = {"id": "srv_x", "status": "stopped", "installed": True, "datadir": str(self.base),
                    "spec": {"preset": "paper", "version": "1.21.4", "vcpus": 8}}
        for name in ("list_versions", "papermc_spec"):
            self.addCleanup(setattr, presets, name, getattr(presets, name))
        self.known = {"folia": ["26.3", "1.21.11", "1.21.4", "1.20.6"], "paper": ["26.4.1", "26.3", "1.21.4"]}
        presets.list_versions = lambda kind, mc=None: self.known[kind]
        presets.papermc_spec = lambda mc: {"java": 21, "launch": ["x"], "flags": []}

    def plugin(self, name, text):
        with zipfile.ZipFile(self.base / "plugins" / f"{name}.jar", "w") as z:
            z.writestr("plugin.yml", f"name: {name}\n{text}")

    def test_a_world_never_goes_to_an_older_version(self):
        self.assertEqual(software.options(self.rec)["versions"], ["1.21.4", "1.21.11", "26.3"])
        self.rec["spec"]["version"] = "26.4.1"
        can = software.options(self.rec)
        self.assertEqual(can["versions"], [])
        self.assertIn("only up to 26.3", can["problem"])
        self.rec["spec"]["version"] = "26.3"
        self.assertIsNone(software.options(self.rec)["problem"])
        for change in ({"standby": True}, {"installed": False}, {"status": "eula"}):
            self.assertTrue(software.options({**self.rec, **change})["problem"], change)
        self.rec["spec"]["preset"] = "fabric"
        self.assertTrue(software.options(self.rec)["problem"])

    def test_there_and_back(self):
        self.plugin("Old", "version: 1\n")
        self.plugin("New", "folia-supported: true\n")
        self.plugin("Off", "version: 1\n")
        paper.switch(self.base, "Off.jar", False)
        (self.base / "world/datapacks/bukkit").mkdir(parents=True)
        (self.base / "world/datapacks/mine.zip").write_text("x")
        can = software.options(self.rec)
        self.assertEqual((can["plugins"], can["fine"], can["packs"]), (["Old"], ["New"], ["mine.zip"]))
        jar = self.base.parent / "new.jar"
        jar.write_bytes(b"folia")
        software.trade(self.rec, "folia", "1.21.4", jar)
        on = lambda: sorted(p["file"] for p in paper.listing(self.base) if p["enabled"])
        self.assertEqual((on(), self.rec["spec"]["preset"], (self.base / "server.jar").read_bytes()), (["New.jar"], "folia", b"folia"))
        self.assertEqual(software.options(self.rec)["back"], 1)
        software.trade(self.rec, "paper", "26.3", jar)
        self.assertEqual((on(), self.rec["spec"]["version"]), (["New.jar", "Old.jar"], "26.3"), "Off was off before")

    def test_threads(self):
        file = self.base / "config/paper-global.yml"
        software.before_start(self.rec)
        self.assertEqual((software.threads(self.rec), software._threads(self.base)), ("0", "4"))
        file.write_text("a: 1\nthreaded-regions:\n  grid-exponent: 4\n  scheduler: EDF\n  threads: -1\ntime:\n  threads: 9\n")
        software.before_start(self.rec)
        self.assertEqual(file.read_text(), "a: 1\nthreaded-regions:\n  grid-exponent: 4\n  scheduler: EDF\n  threads: 4\ntime:\n  threads: 9\n")
        software.set_threads(self.rec, "6")
        software.before_start(self.rec)
        self.assertEqual((software.threads(self.rec), software._threads(self.base)), ("6", "6"), "the owner's number stays")
        software.set_threads(self.rec, "0")
        self.assertEqual(software._threads(self.base), "4")
        file.write_text("time:\n  threads: 9\n")
        software.before_start(self.rec)
        self.assertEqual(file.read_text(), "time:\n  threads: 9\nthreaded-regions:\n  threads: 4\n")


class Isolation(unittest.TestCase):
    def test_auto_never_means_unisolated(self):
        saved = agent.cfg.backend, backends.DockerBackend.problem
        agent.cfg.backend = lambda: "auto"
        backends.DockerBackend.problem = classmethod(lambda cls: "no docker")
        try:
            with self.assertRaises(backends.BackendError):
                backends.select_backend()
        finally:
            agent.cfg.backend, backends.DockerBackend.problem = saved

    def test_guard_refuses_private_networks(self):
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
                    "169.254.0.0/16"):
            self.assertIn(net, backends.GUARD_SCRIPT)


class DataPacks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def add(self, name, files, room=10 ** 9):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for path, text in files.items():
                zf.writestr(path, text)
        data = buf.getvalue()
        datapacks.upload(self.base, name, io.BytesIO(data), len(data), room)

    META = json.dumps({"pack": {"description": ["§aNew ", {"text": "food", "extra": [" and more"]}]}})

    def test_uploading(self):
        safefs.write_text(self.base, "server.properties", "level-name=my world\n")
        self.add("a.zip", {"pack.mcmeta": self.META, "data/x/f.json": "{}"})
        self.add("deep.zip", {"repo-main/pack.mcmeta": self.META, "repo-main/data/x/f.json": "{}", "repo-main/assets/x/t.png": "",
                              "repo-main/README": "", "__MACOSX/repo-main/pack.mcmeta": ""})
        rows = {r["file"]: r for r in datapacks.listing(self.base)}
        self.assertEqual({f: (r["about"], r["broken"], r["assets"], r["path"]) for f, r in rows.items()}, {
            "a.zip": ("New food and more", False, False, "my world/datapacks/a.zip"),
            "deep.zip": ("New food and more", False, True, "my world/datapacks/deep.zip")})
        two = {f"{x}/{f}": self.META for x in "ab" for f in ("pack.mcmeta", "data/f")}
        for wrong in ({}, {"x.txt": ""}, {"pack.mcmeta": self.META, "assets/x": ""}, {"in.zip": ""}, two):
            with self.assertRaises(safefs.FsError, msg=wrong):
                self.add("b.zip", wrong)
        for name in ("../b.zip", "b.jar", "x/b.zip", ".b.zip", "", None):
            with self.assertRaises(safefs.FsError, msg=name):
                self.add(name, {"pack.mcmeta": self.META, "data/x": ""})
        with self.assertRaises(safefs.FsError):
            self.add("b.zip", {"pack.mcmeta": self.META, "data/x": ""}, room=10)
        self.assertEqual(len(datapacks.listing(self.base)), 2)

    def test_on_off_and_gone(self):
        good = {"pack.mcmeta": self.META, "data/x": "1"}
        self.add("a.zip", good)
        safefs.write_text(self.base, "world/datapacks/bukkit/pack.mcmeta", "{}")
        safefs.write_text(self.base, "world/datapacks/dir/pack.mcmeta", self.META)
        state = lambda: {r["file"]: r["enabled"] for r in datapacks.listing(self.base)}
        datapacks.switch(self.base, "a.zip", False)
        datapacks.switch(self.base, "dir", False)
        self.assertEqual(state(), {"a.zip": False, "dir": False})
        self.add("a.zip", {**good, "data/x": "22"})              # a new version of one that is off stays off
        self.assertEqual(state(), {"a.zip": False, "dir": False})
        datapacks.switch(self.base, "dir", True)
        datapacks.remove(self.base, "a.zip")
        self.assertEqual(state(), {"dir": True})
        for wrong in ("bukkit", "../server.properties", "gone.zip"):
            with self.assertRaises(safefs.FsError, msg=wrong):
                datapacks.remove(self.base, wrong)

    def test_only_from_modrinth(self):
        for wanted in ({"url": "https://example.com/a.zip", "file": "a.zip", "hashes": {"sha1": "x"}},
                       {"url": "https://cdn.modrinth.com/a.zip", "file": "a.zip", "hashes": {}}):
            with self.assertRaises(safefs.FsError):
                datapacks.install(self.base, wanted, 10 ** 9)

    def test_order(self):
        said, state = [], {"on": True, "busy": 0}

        def command(text):
            if "disable" in text:
                state.update(on=False, busy=2)
                said.append("Disabling data pack [file/a.zip (world)]")
            elif state["busy"]:                                      # still reloading
                state["busy"] -= 1
                said.append("Pack 'file/a.zip' is already enabled!")
            else:
                state["on"] = True
                said.append("Enabling data pack [file/a.zip (world)]")
        self.addCleanup(setattr, datapacks.time, "sleep", datapacks.time.sleep)
        datapacks.time.sleep = lambda s: None
        datapacks.to_top("a.zip", command, lambda: said)
        self.assertTrue(state["on"])
        with self.assertRaises(safefs.FsError):
            datapacks.to_top("a.zip", lambda text: said.append("Unknown data pack 'file/a.zip'"), lambda: said)
        for sly in ('a"\nstop\n.zip', 'a" last.zip'):
            with self.assertRaises(safefs.FsError):
                datapacks.to_top(sly, self.fail, lambda: said)


if __name__ == "__main__":
    unittest.main()
