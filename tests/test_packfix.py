"""The pack fixer, on crash texts taken from real Forge and Fabric servers."""
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hoster"))
import curseforge
import packfix
import presets

FORGE = """java.lang.Exception: Mod Loading has failed
\tat net.minecraftforge.logging.CrashReportExtender.x(C.java:90) ~[forge-1.20.1-47.4.32-universal.jar%23122!/:?]
-- Head --
Thread: main
-- MOD viahelper --
Details:
\tMod File: /data/mods/viahelper.jar
\tFailure message: Viahelper (viahelper) has failed to load correctly
\t\t§7java.lang.reflect.InvocationTargetException: null
\tException message: java.lang.RuntimeException: helper broke
Stacktrace:
\tat org.helper.Util.run(Util.java:1) ~[viahelper.jar%23112!/:?] {re:classloading}

-- MOD clienty --
Details:
\tMod File: /data/mods/clienty.jar
\tFailure message: Clienty (clienty) has failed to load correctly
\tException message: java.lang.RuntimeException: Attempted to load class net/minecraft/client/Minecraft for invalid dist DEDICATED_SERVER

-- MOD boom --
Details:
\tMod File: /data/mods/boom.jar
\tFailure message: Boom (boom) has failed to load correctly
\tException message: java.lang.IllegalStateException: kaboom
-- Console --
java.lang.RuntimeException: Attempted to load class net/minecraft/client/Minecraft for invalid dist DEDICATED_SERVER
"""


class PackFix(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "mods").mkdir()
        self.addCleanup(setattr, packfix, "_ask", packfix._ask)
        packfix._ask = lambda *a: None      # no network

    def mod(self, mid, needs=(), env="*", version="1.0.0", file=None, classes=()):
        with zipfile.ZipFile(self.dir / "mods" / (file or f"{mid}.jar"), "w") as z:
            z.writestr("fabric.mod.json", json.dumps({
                "id": mid, "name": mid.title(), "version": version, "environment": env,
                "depends": {n: "*" for n in needs}}))
            for c in classes:
                z.writestr(c.replace(".", "/") + ".class", "")

    def fixer(self, loader="fabric"):
        rec = {"id": "x", "datadir": str(self.dir),
               "host_port": 1, "spec": {"preset": "modpack", "loader": loader, "version": "1.21.1"}}
        return packfix.Fixer(rec, None, None, lambda t: None, lambda: None, lambda: False)

    def left(self):
        return sorted(p.stem for p in (self.dir / "mods").iterdir())

    def test_client_only_goes_unless_needed(self):
        self.mod("hud", env="client")
        self.mod("lib", env="client")
        self.mod("content", needs=["lib", "minecraft"])
        self.mod("addon", needs=["hud"], env="client")
        self.fixer().remove_client_only()
        self.assertEqual(self.left(), ["content", "lib"])
        self.assertEqual(len(list((self.dir / "mods-disabled").iterdir())), 2)  # kept, not deleted

    def test_newest_duplicate_stays(self):
        self.mod("a", version="1.9.0", file="old.jar")
        self.mod("a", version="1.10.0", file="new.jar")
        self.fixer().remove_client_only()
        self.assertEqual(self.left(), ["new"])

    def test_each_mod_gets_its_own_reason(self):
        for m in ("viahelper", "clienty", "boom"):
            self.mod(m)
        named = dict(packfix.Evidence(FORGE, packfix.scan(self.dir)).named())
        self.assertIn("helper broke", named["viahelper.jar"])
        self.assertIn("game client", named["clienty.jar"])
        self.assertIn("kaboom", named["boom.jar"])

    def test_client_only_crash_is_fixed_first(self):
        for m in ("viahelper", "clienty", "boom", "fine"):
            self.mod(m)
        f = self.fixer()
        self.assertTrue(f.fix(FORGE))
        self.assertEqual(self.left(), ["boom", "fine", "viahelper"])
        self.assertTrue(f.fix(FORGE))
        self.assertEqual(self.left(), ["boom", "fine"])

    def test_missing_dependency_takes_dependents_along(self):
        self.mod("lonely", needs=["ghost"])
        self.mod("child", needs=["lonely"])
        self.mod("fine")
        self.assertTrue(self.fixer().fix("Mod ID: 'ghost', Requested by: 'lonely', "
                                         "Expected range: '[1,)', Actual version: '[MISSING]'"))
        self.assertEqual(self.left(), ["fine"])

    def test_fabric_solver(self):
        self.mod("waystones", needs=["balm"])
        self.mod("hater")
        self.mod("libx")
        ev = packfix.Evidence("Immediate reason: [NEG_HARD_DEP hater 1.0.0 {breaks libx @ [*]}, "
                              "HARD_DEP_NO_CANDIDATE waystones 21.1 {depends balm @ [>=21]}]",
                              packfix.scan(self.dir))
        self.assertEqual(ev.conflicts(), [("hater.jar", "libx.jar")])
        self.assertEqual(ev.missing(), [("waystones.jar", "balm", False)])

    def test_stack_trace_finds_the_jar(self):
        self.mod("deep", classes=["org.deep.Core"])
        self.mod("other", classes=["org.other.Core"])
        ev = packfix.Evidence("java.lang.Error: x\n\tat net.minecraft.Foo.run(Foo.java:1)\n"
                              "\tat org.other.Core.a(Core.java:1)\nCaused by: java.lang.Error: y\n"
                              "\tat knot//org.deep.Core.tick(Core.java:2)\n", packfix.scan(self.dir))
        self.assertEqual([f for f, _ in ev.traced()], ["deep.jar", "other.jar"])

    def test_widely_needed_library_is_not_blamed(self):
        self.mod("lib", classes=["org.lib.Core"])
        for n in range(8):
            self.mod(f"m{n}", needs=["lib"])
        self.assertFalse(self.fixer().fix("java.lang.Error: x\n\tat org.lib.Core.a(Core.java:1)"))
        self.assertEqual(len(self.left()), 9)

    def jar(self, mid):
        self.mod(mid, file="tmp.jar")
        path = self.dir / "mods" / "tmp.jar"
        data = path.read_bytes()
        path.unlink()
        return data

    def curseforge(self, project, files, listed=()):
        """A CurseForge that has these."""
        for module, name in ((presets, "_download"), (presets, "_json"), (curseforge, "attempt"), (curseforge, "files")):
            self.addCleanup(setattr, module, name, getattr(module, name))
        presets._json = lambda *a: {}
        data = {f["fileName"]: self.jar(f.pop("holds", "x")) for f in files}
        presets._download = lambda url, path, hashes, key=None: path.write_bytes(data[url.rsplit("/", 1)[1]])

        def attempt(path, key, body=None):
            if path.startswith("/fingerprints"):
                return {"exactMatches": [{"file": {"id": 1, "modId": 9, "dependencies": [{"modId": project["id"], "relationType": 2}]}}]}
            return [project] if path == "/mods" else files if "/files" in path else []
        curseforge.attempt, curseforge.files = attempt, lambda ids, key: list(listed)

    def test_a_missing_mod_comes_from_curseforge(self):
        self.mod("casino", needs=["core"])
        f = {"id": 5, "fileName": "thecore-2.jar", "downloadUrl": "https://edge.forgecdn.net/thecore-2.jar", "releaseType": 1, "holds": "core"}
        self.curseforge({"id": 7, "name": "The Base", "slug": "base"}, [f])
        fixer = self.fixer()
        fixer.key = "k"
        text = "Mod ID: 'core', Requested by: 'casino', Expected range: '[1,)', Actual version: '[MISSING]'"
        self.assertTrue(fixer.fix(text))
        self.assertEqual(self.left(), ["casino", "thecore-2"])

    def test_one_that_only_a_person_can_download(self):
        self.mod("casino", needs=["core"])
        f = {"id": 5, "modId": 7, "fileName": "core-forge-2.jar", "downloadUrl": None, "releaseType": 1, "hashes": [{"algo": 1, "value": "AB"}]}
        self.curseforge({"id": 7, "name": "The Core", "slug": "the-core", "links": {"websiteUrl": "https://www.curseforge.com/minecraft/mc-mods/the-core"}}, [f], [f])
        with zipfile.ZipFile(self.dir / "client.zip", "w") as z:
            z.writestr("manifest.json", json.dumps({"files": [{"projectID": 7, "fileID": 5}]}))
        fixer = self.fixer()
        fixer.key, fixer.client = "k", self.dir / "client.zip"
        fixer.complete()                                 # installed by a version that didn't keep track
        waiting = packfix.by_hand(fixer.rec)
        self.assertEqual([(w["name"], w["page"]) for w in waiting], [("The Core", "https://www.curseforge.com/minecraft/mc-mods/the-core/files/5")])
        self.assertTrue(fixer.fix("Mod ID: 'core', Requested by: 'casino', Expected range: '[1,)', Actual version: '[MISSING]'"))
        self.assertEqual(self.left(), [])
        self.assertIn("needs The Core, which has to be downloaded from CurseForge by hand", fixer.report["reasons"]["casino.jar"])
        fixer.finish(True, "Fine.")
        self.assertIn("1 mod of the pack", fixer.report["summary"])
        self.mod("core", file="core-forge-2.jar")        # somebody uploads it, and presses the button again
        again = packfix.Fixer(fixer.rec, None, None, lambda t: None, lambda: None, lambda: False, "k", fixer.client)
        again.complete()
        self.assertEqual((self.left(), packfix.by_hand(fixer.rec)), (["casino", "core-forge-2"], []))

    def test_a_mod_with_data_the_game_cannot_read(self):
        self.mod("datamod")
        self.mod("fine")
        text = ("> Errors in registry minecraft:advancement:\n>> Errors in element other:a/b:\n"
                "java.lang.IllegalStateException: Failed to parse other:a/b from pack mod:datamod\n"
                "[main/WARN]: Failed to load datapacks, can't proceed with server load. You can either fix your datapacks")
        self.assertTrue(packfix.FATAL.search(text))      # the process stays, so this is how one can tell
        self.assertTrue(self.fixer().fix(text))
        self.assertEqual(self.left(), ["fine"])

    def test_done_is_not_enough(self):
        """A mod can freeze the server right after it said it is done."""
        done = '[main/INFO]: Done (39.719s)! For help, type "help"'
        self.mod("everything")
        self.addCleanup(setattr, packfix.time, "sleep", packfix.time.sleep)
        packfix.time.sleep = lambda n: None
        for says, up in (("There are 0 of a max of 20 players online:", True), (None, False)):
            log, asked = [done], []

            class Backend:
                def server_port(self, rec):
                    return 25565

                def launch(self, rec, args):
                    pass

                def kill(self, rec):
                    pass

                def states(self):
                    return {"x": {"running": bool(says) or len(asked) < 2, "oom": False}}

                def tail(self, rec, n):
                    if asked:
                        asked.append("later")
                    return log

                def command(self, rec, text):
                    asked.append(text)
                    if says:
                        log.append(says)
            fixer = self.fixer()
            fixer.backend = Backend()
            fixer.crash_report = lambda since: "Suspected Mod: \n\tJust Everything (everything), Version: 1\n"
            got, text = fixer.start_once(True)
            self.assertEqual((got, asked[0]), (up, "list"))
        self.assertEqual([f for f, _ in packfix.Evidence(text, packfix.scan(self.dir)).named()], ["everything.jar"])

    def test_a_start_that_waits_forever(self):
        self.mod("core", classes=["org.core.Loader"])
        self.mod("watcher", classes=["org.watch.Files"])
        self.mod("addon", needs=["core"])
        dump = ("old line\nFull thread dump OpenJDK\n\n"
                '"Files watcher" #5 daemon\n\tat org.watch.Files.run(watcher@1.0/Files.java:1)\n\n'
                '"Worker-Main-1" #9 daemon\n   java.lang.Thread.State: WAITING (parking)\n\tat java.util.concurrent.X.join(java.base@25/X.java:1)\n'
                "\tat net.minecraft.Structures.redirect$core$znm000$core$load(minecraft@26.4.1/Structures.java)\n\n"
                '"Server thread" #8\n\tat net.minecraft.Server.run(minecraft@26.4.1/Server.java:2)\n')
        clock, asked = [0], []

        class Backend:
            def server_port(self, rec):
                return 25565

            def launch(self, rec, args):
                pass

            def kill(self, rec):
                asked.append("kill")

            def states(self):
                return {"x": {"running": True, "oom": False}}

            def stats(self, ids):
                return {"x": {"cpu_pct": 300 if clock[0] < 100 else 4}}

            def tail(self, rec, n):
                return dump.splitlines() if asked else ["loading"]

            def threads(self, rec):
                asked.append("threads")
        for name, new in (("sleep", lambda n: clock.__setitem__(0, clock[0] + n)), ("time", lambda: clock[0])):
            self.addCleanup(setattr, packfix.time, name, getattr(packfix.time, name))
            setattr(packfix.time, name, new)
        fixer = self.fixer()
        fixer.backend, fixer.ping = Backend(), lambda port: False
        up, text = fixer.start_once(True)
        self.assertEqual((up, asked), (False, ["threads", "kill"]))
        self.assertLess(clock[0], 300)
        self.assertTrue(fixer.fix(text))
        self.assertEqual(self.left(), ["watcher"])
        self.assertIn("makes the server freeze", fixer.report["reasons"]["core.jar"])
        self.assertTrue(fixer.fix(packfix.STUCK))        # nobody to blame: once more, and then no more
        self.assertFalse(fixer.fix(packfix.STUCK))

    def test_stopping_it(self):
        self.mod("lib")
        fixer = self.fixer()
        fixer.cancelled = lambda: True
        with self.assertRaises(packfix.Stopped):
            fixer.remove_client_only()
        fixer.finish(False, "Stopped.")                  # still gets written down
        self.assertEqual((fixer.rec["unfixed"], fixer.report["state"]), (True, "stuck"))
        fixer.finish(True, "Fine.")
        self.assertFalse(fixer.rec["unfixed"])

    def test_junk_jars_are_survived(self):
        (self.dir / "mods" / "junk.jar").write_bytes(b"not a zip")
        (self.dir / "mods" / "link.jar").symlink_to("/etc/passwd")
        self.fixer().remove_client_only()
        self.assertIn("junk", self.left())


if __name__ == "__main__":
    unittest.main()
