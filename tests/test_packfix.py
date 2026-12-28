"""The pack fixer, on crash texts taken from real Forge and Fabric servers."""
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hoster"))
import packfix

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
               "spec": {"preset": "modpack", "loader": loader, "version": "1.21.1"}}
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

    def test_junk_jars_are_survived(self):
        (self.dir / "mods" / "junk.jar").write_bytes(b"not a zip")
        (self.dir / "mods" / "link.jar").symlink_to("/etc/passwd")
        self.fixer().remove_client_only()
        self.assertIn("junk", self.left())


if __name__ == "__main__":
    unittest.main()
