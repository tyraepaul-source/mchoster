"""Replacing files, and getting back to exactly what was there."""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import updater as up


class Files(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.new = Path(tmp.name, "here"), Path(tmp.name, "new")
        for name, value in (("ROOT", self.root), ("WORK", self.root / ".update"),
                            ("MARK", self.root / ".update/installing.json"),
                            ("LAST", self.root / ".update/last.json")):
            self.addCleanup(setattr, up, name, getattr(up, name))
            setattr(up, name, value)
        self.write(self.root, {"VERSION": "1.0.0", "site/app.py": "old", "same": "x", "site/config.json": "{}",
                               "site-data/world": "precious", "mine.txt": "my own file"})
        self.write(self.new, {"VERSION": "1.1.0", "site/app.py": "new", "same": "x", "site/extra.py": "added"})
        up.WORK.mkdir()

    @staticmethod
    def write(folder, files):
        for path, text in files.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text)

    def here(self):
        return {str(p.relative_to(self.root)): p.read_text() for p in self.root.rglob("*")
                if p.is_file() and ".update" not in p.parts}

    def test_install_and_back(self):
        before = self.here()
        up.install(self.new, "1.1.0")
        self.assertEqual(self.here(), {**before, "VERSION": "1.1.0", "site/app.py": "new",
                                       "site/extra.py": "added"})
        self.assertFalse(up.MARK.exists())
        up.put_back(up.read_json(up.LAST))
        self.assertEqual(self.here(), before)

    def test_files_a_release_dropped_go_and_can_return(self):
        up.install(self.new, "1.1.0")
        (self.new / "site/extra.py").unlink()
        (self.new / "VERSION").write_text("1.2.0")
        middle = self.here()
        up.install(self.new, "1.2.0")
        self.assertNotIn("site/extra.py", self.here())
        self.assertIn("mine.txt", self.here())
        up.put_back(up.read_json(up.LAST))
        self.assertEqual(self.here(), middle)

    def test_power_loss_or_full_disk_halfway(self):
        before, real, count = self.here(), up._put, []

        class PowerLoss(BaseException):
            pass

        def put(source, target):
            count.append(target)
            if len(count) == 3:
                raise PowerLoss
            real(source, target)
        self.addCleanup(setattr, up, "_put", real)
        back, up._put, up.put_back = up.put_back, put, lambda undo: None    # nobody left to undo it
        with self.assertRaises(PowerLoss):
            up.install(self.new, "1.1.0")
        up._put, up.put_back = real, back
        self.assertNotEqual(self.here(), before)
        up.recover()
        self.assertEqual(self.here(), before)

    def test_only_a_sound_release_is_unpacked(self):
        def release(files, sha=None, version="1.1.0"):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                for name, text in files.items():
                    info = tarfile.TarInfo(name)
                    if text is None:
                        info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
                    else:
                        info.size = len(text)
                    tar.addfile(info, io.BytesIO((text or "").encode()))
            up._get = lambda *a: buf.getvalue()
            return {"url": "u", "version": version,
                    "sha256": sha or up.hashlib.sha256(buf.getvalue()).hexdigest()}
        self.addCleanup(setattr, up, "_get", up._get)
        good = {"mchoster/VERSION": "1.1.0", "mchoster/a": "a"}
        self.assertEqual(up.files(up.unpack(release(good))), ["VERSION", "a"])
        for bad in (release(good, sha="0" * 64), release(good, version="1.2.0"),
                    release({**good, "../x": "a"}), release({**good, "/tmp/x": "a"}),
                    release({**good, "mchoster/link": None}),
                    release({**good, "mchoster/site/config.json": "{}"}),
                    release({**good, "mchoster/site-data/mchoster.db": "x"})):
            with self.assertRaises(up.UpdateError):
                up.unpack(bad)

    def test_versions(self):
        self.assertLess(up.number("0.9.0"), up.number("0.10.0"))
        for bad in ("", "1", "1.0", "v1.0.0", "1.0.0; rm -rf", None):
            self.assertEqual(up.number(bad), (0,))


class Scripts(unittest.TestCase):
    """The launchers were called start-* before 0.12."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name, "here")
        self.root.mkdir()
        self.addCleanup(setattr, up, "ROOT", up.ROOT)

    def script(self, path, text):
        path.write_text("#!/usr/bin/env bash\n" + text)
        path.chmod(0o755)

    def test_restart_finds_either_name(self):
        up.ROOT = self.root
        self.script(self.root / "start-site", "echo old >&2; exit 1")
        self.assertEqual(up.restart("site"), "old")
        self.script(self.root / "mchoster-site", "exit 0")
        self.assertIsNone(up.restart("site"))

    def test_the_old_names_still_work(self):
        source = Path(__file__).resolve().parent.parent
        for part in ("site", "hoster", "router"):
            shutil.copy2(source / f"start-{part}", self.root)
            self.script(self.root / f"mchoster-{part}", 'echo "$0|$*"')
            r = subprocess.run([str(self.root / f"start-{part}"), "a b", "c"], capture_output=True, text=True, cwd="/")
            self.assertEqual(r.stdout.strip(), f"{self.root}/mchoster-{part}|a b c")

    def test_autostart_knows_lines_of_older_versions(self):
        source, table = Path(__file__).resolve().parent.parent, self.root / "table"
        self.script(self.root / "crontab", f'[[ "$1" == -l ]] && exec cat {table}; cat > {table}.new; mv {table}.new {table}')

        def cron(wish, part):
            return subprocess.run(["bash", "-c", f'NAME=x ROOT=/m SCREEN_NAME=x LOG=x; source "{source}/common.sh"; '
                                   f'autostart {wish} mchoster-{part}'], capture_output=True, text=True, check=True,
                                  env={**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}"}).stdout.strip()
        table.write_text("@daily mine\n@reboot '/m/start-site' boot # mchoster\n@reboot '/m/start-hoster' boot # mchoster\n")
        self.assertEqual((cron("status", "site"), cron("status", "hoster")), ("on", "on"))
        cron("on", "site")
        self.assertEqual(table.read_text(), "@daily mine\n@reboot '/m/start-hoster' boot # mchoster\n"
                                            "@reboot '/m/mchoster-site' boot # mchoster\n")
        cron("off", "hoster")
        cron("off", "site")
        self.assertEqual((table.read_text(), cron("status", "site")), ("@daily mine\n", "off"))
        table.write_text("@reboot cd '/m' && ./start-site\n")
        self.assertEqual(cron("status", "site"), "on")

    def test_a_service(self):
        """With a systemd that only writes down what it is asked."""
        source, home, log = Path(__file__).resolve().parent.parent, self.root / "home", self.root / "asked"
        here = self.root / 'my 100% "own" $folder'
        here.mkdir()
        self.script(self.root / "systemctl", f'echo "$*" >> "{log}"; [[ "$*" != *is-active* ]]')
        self.script(self.root / "screen", "exit 0")

        def run(what, folder=here):
            return subprocess.run(["bash", "-c", 'NAME=site SCREEN_NAME=mchoster-site LOG=x; source "$1/common.sh"; '
                                   'can_service() { :; }; ' + what, "_", str(source)], capture_output=True, text=True,
                                  env={**os.environ, "ROOT": str(folder), "HOME": str(home),
                                       "PATH": f"{self.root}:{os.environ['PATH']}"})
        self.assertNotEqual(run("is_service").returncode, 0)
        r = run("service_write && is_service && autostart status mchoster-site")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "on"), r.stderr)
        unit = (home / ".config/systemd/user/mchoster-site.service").read_text()
        self.assertIn('/my 100%% \\"own\\" $$folder/mchoster-site"\n', unit)
        self.assertIn("--user enable --quiet mchoster-site.service", log.read_text())
        # Another copy leaves it alone, unless this one is gone.
        other = self.root / "other"
        other.mkdir()
        self.script(here / "mchoster-site", "")
        self.assertNotEqual(run("service_write", other).returncode, 0)
        self.assertNotEqual(run("is_service", other).returncode, 0)
        (here / "mchoster-site").unlink()
        self.assertEqual(run("service_write && is_service", other).returncode, 0)

    def test_without_a_home(self):
        """A hoster that someone's own system service started has no HOME."""
        source = Path(__file__).resolve().parent.parent
        for part in ("site", "hoster", "router"):
            r = subprocess.run([str(source / f"mchoster-{part}"), "status"], capture_output=True, text=True,
                               env={"PATH": os.environ["PATH"]}, timeout=60)
            self.assertNotIn("unbound", r.stderr)
            self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(["bash", "-uc", f'NAME=x ROOT=/m SCREEN_NAME=x LOG=x; source "{source}/common.sh"; echo "$HOME"'],
                           capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
        self.assertEqual(r.stdout.strip(), str(Path("~").expanduser()))

    def test_an_update_leaves_the_service_it_restarts(self):
        for group, wanted in (("0::/user.slice/user@1000.service/app.slice/mchoster-site.service\n", "systemd-run"),
                              ("0::/user.slice/user-1000.slice/session-3.scope\n", None)):
            with mock.patch.object(Path, "read_text", return_value=group):
                self.assertEqual((up.apart() or [None])[0], wanted)


if __name__ == "__main__":
    unittest.main()
