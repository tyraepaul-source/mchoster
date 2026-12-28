"""Hoster safety rules. Run with tests/run"""
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hoster"))
import agent
import backends
import mirror
import presets
import safefs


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

    def test_sold_servers_keep_their_share_while_stopped(self):
        self.add("stopped")
        self.assertEqual(agent.capacity()["available_ram_gb"], 24)
        self.add("stopped", listing=1)
        self.assertEqual(agent.capacity()["available_ram_gb"], 16)
        self.add("running")
        self.assertEqual(agent.capacity()["available_ram_gb"], 8)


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
            agent.Handler.writable(rec, "a")
        agent.set_standby(rec, False)
        self.assertEqual(agent.capacity()["available_ram_gb"], 24)
        with self.assertRaises(agent.ApiError):
            agent.receiving(rec, mirror.plan, {})        # an independent server is never overwritten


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


if __name__ == "__main__":
    unittest.main()
