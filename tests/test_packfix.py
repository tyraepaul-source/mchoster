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
        fixer = self.fixer()
        fixer.remove_client_only()
        self.assertEqual(self.left(), ["content", "lib"])
        self.assertIn("client-only", fixer.report["reasons"]["addon.jar"], "and not only that it needs the other")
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

    def test_a_mod_the_others_wait_for(self):
        """From a real pack: a mod looked up every name under one lock, so starting took over 25 minutes."""
        self.mod("aztecs_core", classes=["dev.aztec.Aliases"])
        self.mod("pots", needs=["aztecs_core"])
        self.mod("busy", classes=["org.busy.Work"])
        self.mod("addon", needs=["busy"])

        def dump(holder):
            wait = "".join(f'"Worker-Main-{n}" #1\n   java.lang.Thread.State: BLOCKED (on object monitor)\n'
                           "\tat dev.aztec.Aliases.resolve(aztecs_core@1.3.0/Aliases.java:52)\n"
                           "\t- waiting to lock <0x01> (a java.lang.Class)\n\n" for n in (1, 2))
            return ("2026-12-31 08:48:55\nFull thread dump OpenJDK\n\n" + wait * holder +
                    '"Worker-Main-3" #1\n   java.lang.Thread.State: RUNNABLE\n\tat java.util.regex.Matcher.match(java.base@25/X)\n' +
                    ("\tat dev.aztec.Aliases.resolve(aztecs_core@1.3.0/Aliases.java:52)\n\t- locked <0x01> (a java.lang.Class)\n" if holder else "\tat net.minecraft.Loader.load(minecraft@1/L.java:1)\n") +
                    "\tat org.busy.Work.run(busy@1/Work.java:1)\n\nJNI global refs: 17, weak refs: 45\n\nHeap\n garbage\n  space\n")
        clock, log, asked = [0], [], []

        class Backend:
            slow = True

            def server_port(self, rec):
                return 25565

            def launch(self, rec, args):
                clock[0] = 0
                log[:] = ["loading"]
                asked.append("launch")

            def kill(self, rec):
                asked.append("kill")

            def states(self):
                return {"x": {"running": clock[0] < 5000, "oom": False}}

            def stats(self, ids):
                return {"x": {"cpu_pct": 100}}

            def tail(self, rec, n):
                return "\n".join(log).splitlines()[-n:]

            def threads(self, rec):
                asked.append("threads")
                log.append(dump(self.slow))
        for name, new in (("sleep", lambda n: clock.__setitem__(0, clock[0] + n)), ("time", lambda: clock[0])):
            self.addCleanup(setattr, packfix.time, name, getattr(packfix.time, name))
            setattr(packfix.time, name, new)
        fixer = self.fixer()
        fixer.backend, fixer.ping = Backend(), lambda port: False
        up, text = fixer.start_once(True)
        self.assertEqual((up, text), (False, packfix.SLOW + "aztecs_core.jar\n"))
        self.assertLess(clock[0], 600)
        self.assertTrue(fixer.fix(text))
        self.assertEqual(self.left(), ["addon", "busy"])
        self.assertIn("takes forever to start", fixer.report["reasons"]["aztecs_core.jar"])
        # Slow, with Minecraft itself at work: nobody is blamed.
        Backend.slow = False
        self.assertEqual(fixer.start_once(True), (False, packfix.STUCK))
        self.assertGreater(clock[0], packfix.START_TIMEOUT)
        # One thread only, and always the same mod at work.
        Backend.threads = lambda self, rec: log.append(
            'Full thread dump\n\n"main" #3\n   java.lang.Thread.State: TIMED_WAITING (parking)\n\tat net.minecraft.Main.main(minecraft@1/M.java:1)\n\n'
            '"Worker-Main-1" #1\n   java.lang.Thread.State: RUNNABLE\n\tat java.util.regex.Matcher.match(java.base@25/X)\n'
            "\tat org.busy.Work.run(busy@1/Work.java:1)\n\nJNI global refs: 1\n")
        self.assertEqual(fixer.start_once(True), (False, packfix.SLOW + "busy.jar\n"))
        # A crash after such looks is read without them.
        self.assertEqual(packfix._DUMP.sub("", "a\n" + dump(True) + "b\n" + dump(False) + "c"), "a\nb\nc")

    def test_minecraft_waits_for_itself(self):
        """From a real pack: hangs by chance while it makes the world, with whatever mod in the picture."""
        self.mod("core", classes=["org.core.Loader"])
        self.mod("addon", needs=["core"])
        hang = (packfix.STUCK + '"Worker-Main-1" #9\n\tat java.util.concurrent.CompletableFuture.join(java.base@25/X)\n'
                "\tat com.mojang.datafixers.types.Type.rewrite(datafixerupper@11/Type.java:196)\n"
                "\tat net.minecraft.StructureTemplateManager.redirect$core$bal000$core$load(minecraft@26.4.1/S.java)\n")
        error = packfix.uncaught("x\n[08:54:46] [Worker-Main-3/ERROR] [minecraft/Util]: Caught exception in thread Thread[#104]\n"
                                 "net.minecraft.ReportedException: Exception generating new chunk\n\tat net.minecraft.ChunkMap.applyStep(ChunkMap.java:642)\n"
                                 "Caused by: java.lang.IllegalStateException: Requested chunk unavailable during world generation\n\t... 18 more\n[08] next\n")
        self.assertTrue(error.rstrip().endswith("18 more"), error)
        self.assertTrue(packfix.Evidence(packfix.STUCK + error, {}).tangled())
        fixer = self.fixer()
        shared = fixer.rec["spec"]["flags"] = ["-Xa"]
        self.assertTrue(fixer.fix(hang))
        self.assertEqual((self.left(), fixer.rec["spec"]["flags"], shared), (["addon", "core"], ["-Xa", packfix.ONE_THREAD], ["-Xa"]))
        self.assertTrue(fixer.fix(hang))                 # still, with one thread: then it is the mod
        self.assertEqual(self.left(), [])
        self.assertEqual(fixer.report["reasons"]["core.jar"], packfix.FREEZES)
        # What was removed before anybody knew comes back, with what needs it.
        fixer.rec["spec"]["flags"] = []
        self.assertTrue(fixer.one_thread())
        self.assertEqual(self.left(), ["addon", "core"])

    def try_out(self, broken, chance=()):
        """A fixer whose server starts if `broken(mods that are on)` says no. Keeps what it tried."""
        fixer, tried = self.fixer(), []
        (self.dir / "server.properties").write_text("max-tick-time=1\n")

        class Backend:
            def kill(self, rec): pass
            def stop(self, rec): pass
            def launch(self, rec, extra=()): pass

        def start(scratch):
            on = set(self.left())
            for f, d in packfix.scan(self.dir).items():
                self.assertLessEqual(set(d["requires"]), on | {"fabricloader"}, f"{f} without what it needs")
            tried.append(on)
            return (True, "") if not broken(on) or len(tried) in chance else (False, "no idea")
        fixer.backend, fixer.start_once = Backend(), start
        return fixer, tried

    def test_mods_known_to_break_packs(self):
        def pack():
            self.mod("nerolandcore")
            self.mod("nerospace", needs=["nerolandcore"])
            self.mod("other")
        everything = ["nerolandcore", "nerospace", "other"]
        pack()
        fixer, tried = self.try_out(lambda on: False)
        rec = fixer.rec
        packfix.note_broken(rec, {"broken": ["Neroland Core", "Gone"]})
        fixer.check_list()
        self.assertEqual(self.left(), ["other"])
        self.assertEqual(fixer.report["reasons"], {"nerolandcore.jar": packfix.BROKEN, "nerospace.jar": "needs Nerolandcore, which was removed"})
        # Nothing brings them back, also not a mod that needs them.
        self.mod("late", needs=["nerolandcore"])
        fixer.complete()
        fixer.download = lambda *a: self.fail("fetched a mod from the list")
        self.assertTrue(fixer.supply("late.jar", "nerolandcore", False, packfix.scan(self.dir)))
        self.assertEqual(self.left(), ["other"])
        # Somebody wants it on this server: it stays, and the rest comes back with it.
        packfix.safefs.move(self.dir, "mods-disabled/nerolandcore.jar", "mods/nerolandcore.jar")
        packfix.switched(rec, "nerolandcore.jar", True)
        again = packfix.Fixer(rec, None, None, lambda t: None, lambda: None, lambda: False)
        again.complete()
        again.check_list()
        self.assertFalse(again.remove_broken())
        self.assertEqual(self.left(), ["late", *everything])
        packfix.safefs.move(self.dir, "mods/nerolandcore.jar", "mods-disabled/nerolandcore.jar")
        packfix.switched(rec, "nerolandcore.jar", False)
        self.assertEqual((rec["wanted"], rec["packfix"]["reasons"]["nerolandcore.jar"]), ([], "switched off by hand"))

    def test_known_to_break_packs_but_in_a_world(self):
        for mid, needs in (("nerolandcore", []), ("nerospace", ["nerolandcore"]), ("other", [])):
            self.mod(mid, needs=needs)
        (self.dir / "world").mkdir()
        for bad, left, starts in ((False, 3, 1), (True, 1, 2)):
            fixer, tried = self.try_out(lambda on: bad and "nerospace" in on)
            fixer.rec["broken"] = ["Neroland Core"]
            fixer.check_list()
            self.assertEqual(len(self.left()), 3)
            self.assertIn("Left in for now", fixer.report["steps"][0])
            self.assertTrue(fixer.repair())
            self.assertEqual((len(self.left()), len(tried)), (left, starts))

    def test_known_to_break_packs_but_somebody_says_no(self):
        self.mod("nerolandcore")
        fixer = self.fixer()
        fixer.rec["broken"] = ["nerolandcore"]
        asked = self.asking(fixer, lambda q: set())
        fixer.check_list()
        fixer.rec["packfix"] = {}
        packfix.Fixer(fixer.rec, None, None, lambda t: None, lambda: None, lambda: False).check_list()
        self.assertEqual((self.left(), len(asked)), (["nerolandcore"], 1))

    def asking(self, fixer, say):
        """Somebody who answers with say(question): the names to do it for."""
        asked = []
        fixer.rec["spec"]["ask"] = True
        self.addCleanup(setattr, packfix.time, "sleep", packfix.time.sleep)

        def sleep(n):
            q = fixer.rec.get("question")
            if q and q["id"] not in packfix.ANSWERS:
                asked.append(q["text"])
                yes = say(q)
                if yes is not None:
                    packfix.ANSWERS["x"] = {"id": q["id"], "accept": [i["key"] for i in q["items"] if i["name"] in yes]}
        packfix.time.sleep = sleep
        return asked

    def test_it_asks_first(self):
        self.mod("hud", env="client")
        self.mod("map", env="client")
        self.mod("core")
        self.mod("addon", needs=["core"])
        fixer = self.fixer()
        asked = self.asking(fixer, lambda q: {"Hud"} if len(q["items"]) > 1 else set())
        fixer.remove_client_only()
        self.assertEqual((self.left(), len(asked)), (["addon", "core", "map"], 1))
        crash = "Suspected Mod: \n\tCore (core), Version: 1\n"
        self.assertFalse(fixer.fix(crash))
        self.assertEqual((self.left(), asked[1:]), (["addon", "core", "map"], ["Remove Core"]))
        self.assertFalse(fixer.fix(crash))                # not again
        self.assertEqual(len(asked), 2)
        self.assertEqual([s for s in fixer.report["steps"] if "Skipped" in s],
                         ["Skipped, as you wanted: Remove mods that a server has no use for (Map)", "Skipped, as you wanted: Remove Core"])
        self.assertNotIn("question", fixer.rec)
        self.assertEqual(packfix.ANSWERS, {})
        # The hoster restarted: what was said no to still counts.
        fixer.rec["packfix"], fixer.rec["resumed"] = json.loads(json.dumps(fixer.report)), True
        again = packfix.Fixer(fixer.rec, None, None, lambda t: None, lambda: None, lambda: False)
        self.assertEqual((again.denied, len(again.report["steps"])), (fixer.denied, len(fixer.report["steps"])))
        # Switched over to automatic while it waits: it does the rest by itself.
        fixer = self.fixer()
        self.asking(fixer, lambda q: fixer.rec["spec"].update(ask=False))
        self.assertTrue(fixer.fix(crash))
        self.assertEqual(self.left(), ["map"])

    def test_nothing_is_tried_without_a_yes(self):
        for n in range(8):
            self.mod(f"m{n}")
        fixer, tried = self.try_out(lambda on: "m3" in on)
        fixer.fix = lambda text: False
        self.asking(fixer, lambda q: set())
        self.assertFalse(fixer.repair())
        self.assertEqual((len(tried), len(self.left())), (1, 8))
        self.assertIn("skipped", fixer.report["summary"])
        fixer, tried = self.try_out(lambda on: "m3" in on)
        fixer.fix = lambda text: False
        self.asking(fixer, lambda q: {i["name"] for i in q["items"]} if "trying" in q["text"] else set())
        self.assertFalse(fixer.repair())
        self.assertIn("you wanted to keep that", fixer.report["summary"])
        self.assertEqual(len(self.left()), 8)

    def test_finding_it_by_halves(self):
        self.mod("lib")
        for n in range(60):
            self.mod(f"m{n:02}", needs=["lib"] if n % 2 else [f"m{n - 1:02}"] if n else [])
        everything = set(self.left())
        fixer, tried = self.try_out(lambda on: "m37" in on)
        self.assertTrue(fixer.repair())
        self.assertEqual(everything - set(self.left()), {"m37", "m38"})      # m38 needs it
        self.assertIn("found by trying", fixer.report["reasons"]["m37.jar"])
        self.assertLess(len(tried), 12)
        self.assertNotIn(packfix.TRYING, fixer.report["reasons"].values())

    def test_several_that_break_it(self):
        for n in range(40):
            self.mod(f"m{n:02}")
        everything = set(self.left())
        fixer, tried = self.try_out(lambda on: "m05" in on or "m30" in on or {"m11", "m12"} <= on)
        self.assertTrue(fixer.repair())
        self.assertEqual(everything - set(self.left()), {"m05", "m12", "m30"})
        self.assertLess(len(tried), 30)

    def test_mods_that_need_each_other(self):
        self.mod("a", needs=["b"])
        self.mod("b", needs=["a"])
        self.mod("c", needs=["a"])
        self.mod("d")
        fixer, _ = self.try_out(lambda on: "b" in on)
        self.assertEqual([u for u in fixer.in_order(packfix.scan(self.dir))], [["d.jar"], ["a.jar", "b.jar"], ["c.jar"]])
        self.assertTrue(fixer.repair())
        self.assertEqual(self.left(), ["d"])

    def test_when_trying_does_not_help(self):
        for n in range(8):
            self.mod(f"m{n}")
        fixer, tried = self.try_out(lambda on: True)          # not a mod
        self.assertFalse(fixer.repair())
        self.assertIn("without any mods", fixer.report["summary"])
        self.assertEqual((len(self.left()), len(tried)), (8, 2))
        # By chance: it does start when making sure.
        fixer, tried = self.try_out(lambda on: "m3" in on, chance=(6,))
        self.assertTrue(fixer.repair())
        self.assertEqual(self.left(), ["m0", "m1", "m2", "m4", "m5", "m6", "m7"])
        self.assertTrue(any("chance" in s for s in fixer.report["steps"]), fixer.report["steps"])

    def test_trying_is_interrupted(self):
        for n in range(8):
            self.mod(f"m{n}")
        fixer, tried = self.try_out(lambda on: "m3" in on)
        start = fixer.start_once

        def stop(scratch):
            if len(tried) == 3:
                raise packfix.Stopped
            return start(scratch)
        fixer.start_once = stop
        with self.assertRaises(packfix.Stopped):
            fixer.repair()
        self.assertEqual(len(self.left()), 8)
        # The hoster ended: the next one puts them back.
        fixer.report["reasons"]["m1.jar"] = packfix.TRYING
        (self.dir / "mods" / "m1.jar").rename(self.dir / "mods-disabled" / "m1.jar")
        packfix.put_back_tried(fixer.rec)
        self.assertEqual((len(self.left()), fixer.report["reasons"]), (8, {}))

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
