"""Looks into a .zip somebody wants to import, and finds the Minecraft server in it.

Nothing is unpacked here. The answer says where the server is in the .zip, what it most
likely runs, and what its owner should know. It comes from file names, a few small files,
the world's own note of its version, and the server's .jar. People can correct it.
"""
import io
import json
import re
import threading
import zipfile
import zlib

BEDROCK_WORLD = "Bedrock level"
OURS = ".mchoster-backup/about.json"      # see whole.py on the hoster
LOADERS = ("fabric", "forge", "neoforge")
# These stay behind, see bring.py on the hoster. For the size only.
SOFTWARE = {"logs", "crash-reports", "libraries", "versions", "cache", "backups", "simplebackups", "ftbbackups", "ftbbackups2", "definitions",
            "premium_cache", "bedrock_server", "bedrock_server.exe", "server.jar"}
MC = r"(\d+\.\d+(?:\.\d+)?)"
MAX_ENTRIES, MAX_INDEX = 400_000, 96 << 20
_one = threading.Lock()                  # a large .zip's list of files takes memory


class NoServer(ValueError):
    """Says why this file can't be imported."""


def number(version) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", version or ""))


def look(path, backup=False) -> dict:
    """`backup`: it was made here, so it is a server, whatever else is in it."""
    with _one:
        try:
            with open(path, "rb") as fh:
                end = zipfile._EndRecData(fh)            # before a list of millions of files is read
            if not end:
                raise zipfile.BadZipFile
            if end[zipfile._ECD_ENTRIES_TOTAL] > MAX_ENTRIES or end[zipfile._ECD_SIZE] > MAX_INDEX:
                raise NoServer("There are too many files in this .zip.")
            with zipfile.ZipFile(path) as zf:
                return Look(zf, backup).answer()
        except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, EOFError, zlib.error) as exc:
            raise NoServer("This isn't a .zip, or it is damaged. Other kinds, such as .rar or .tar.gz, can't be used.") from exc
        except RuntimeError as exc:                      # also: a compression Python doesn't know
            raise NoServer("This .zip has a password, or uses a compression that can't be read. Pack it again without.") from exc


class Look:
    def __init__(self, zf, backup=False):
        self.zf, self.files, self.backup = zf, {}, backup
        for info in zf.infolist():
            name = info.filename if "/" in info.filename else info.filename.replace("\\", "/")
            if not info.is_dir() and not name.endswith("/") and not name.startswith("__MACOSX/"):
                self.files[name] = info
        self.notes: list[str] = []
        self.into = self.level = ""
        self.root = self._root()
        self.names = [n[len(self.root):] for n in self.files if n.startswith(self.root)]

    # ------------------------------------------------------- where it is

    @staticmethod
    def _folder(name) -> str:
        return name.rpartition("/")[0] + "/" if "/" in name else ""

    def _shallowest(self, names) -> str | None:
        return min((self._folder(n) for n in names), key=lambda f: (f.count("/"), len(f), f), default=None)

    def _named(self, *endings) -> list[str]:
        return [n for n in self.files if n.rpartition("/")[2] in endings]

    def _is_pack(self) -> bool:
        """Servers made from a modpack often still have its list of mods lying around, so that alone doesn't tell."""
        if "server.properties" in self.files or any(re.fullmatch(r"(?!overrides/)[^/]+/level\.dat", n) for n in self.files):
            return False
        if OURS in self.files:
            return False
        return "modrinth.index.json" in self.files or '"minecraftModpack"' in self._read("manifest.json", whole=True)

    def _root(self) -> str:
        if not self.backup and self._is_pack():
            raise NoServer("This is a modpack, not a server. Choose Modpack and then Upload.")
        if ours := min((n for n in self.files if n == OURS or n.endswith("/" + OURS)), key=len, default=""):
            return ours[:-len(OURS)]
        if (root := self._shallowest(self._named("server.properties"))) is not None:
            return root
        world = self._shallowest(self._named("level.dat"))
        if world is not None:
            parent = self._folder(world[:-1]) if world else ""
            inside = {n[len(parent):].split("/")[0] for n in self.files if n.startswith(parent)}
            name = world[len(parent):-1]
            if world and parent.endswith("worlds/"):     # a Bedrock server without its settings
                self.level = name
                return self._folder(parent[:-1])
            if world and inside & {"mods", "plugins", "bukkit.yml", "libraries", "ops.json", "usercache.json", f"{name}_nether"}:
                self.level = name
                return parent
            bedrock = f"{world}db/CURRENT" in self.files
            self.level = BEDROCK_WORLD if bedrock else "world"
            self.into = f"worlds/{BEDROCK_WORLD}/" if bedrock else "world/"
            self.notes.append("There is only a world in this file, so the server gets the usual settings.")
            return world
        for name in ("mods", "plugins"):
            tops = [n[:n.index(f"{name}/")] for n in self.files if n.startswith(f"{name}/") or f"/{name}/" in n]
            tops = [t for t in tops if not t or t.endswith("/")]
            if tops:
                self.notes.append("There is no world in this file, so a new one is made.")
                return min(tops, key=lambda f: (f.count("/"), len(f)))
        raise NoServer("There is no Minecraft server in this file. It should have server.properties or a world in it.")

    # ---------------------------------------------------- what it runs

    def _read(self, name, limit=1 << 20, whole=False) -> str:
        info = self.files.get(name if whole else self.root + name)
        if not info:
            return ""
        with self.zf.open(info) as fh:
            return fh.read(limit).decode("utf-8", "replace")

    def _jar(self, name) -> zipfile.ZipFile | None:
        info = self.files.get(self.root + name)
        if not info or info.file_size > 200 << 20:
            return None
        try:
            with self.zf.open(info) as fh:
                return zipfile.ZipFile(io.BytesIO(fh.read(200 << 20)))
        except zipfile.BadZipFile:
            return None

    def _world_version(self, level) -> str:
        """Minecraft writes the version into level.dat, since 1.9."""
        info = self.files.get(self.root + (level.strip("/") + "/" if not self.into else "") + "level.dat")
        if not info:
            return ""
        with self.zf.open(info) as fh:
            data = fh.read(32 << 20)
        try:
            data = zlib.decompressobj(47).decompress(data, 64 << 20) if data[:2] == b"\x1f\x8b" else data
        except zlib.error:
            return ""
        at = data.find(b"\x0a\x00\x07Version")
        m = re.search(rb"\x08\x00\x04Name\x00(.)", data[at:at + 400], re.S) if at >= 0 else None
        name = data[at + m.end():at + m.end() + m[1][0]].decode("utf-8", "replace") if m else ""
        if name and not re.fullmatch(MC, name):
            self.notes.append(f"The world was last played on {name}, which isn't a normal release. Choose a newer version.")
            return ""
        return name

    def _best(self, pattern) -> tuple:
        """The newest match among the paths of the server's files."""
        found = {m.groups() for n in self.names if (m := re.match(pattern, n))}
        return max(found, key=lambda g: number(g[-1]), default=())

    def _software(self) -> tuple[str, str, str]:
        """(what, Minecraft version, loader version), as far as it can be told."""
        tops = {n.split("/")[0] for n in self.names}
        mc = (self._best(rf"libraries/net/minecraft/server/{MC}[-/]") or self._best(rf"versions/{MC}/") or ("",))[-1]
        if hit := self._best(r"libraries/net/neoforged/neoforge/(\d[\w.+-]*)/"):
            return "neoforge", mc, hit[0]
        if hit := self._best(rf"libraries/net/neoforged/forge/{MC}-([\d.]+)/"):
            return "neoforge", hit[0], hit[1]
        if hit := self._best(rf"libraries/net/minecraftforge/forge/{MC}-([\d.]+)[^/]*/") or self._best(rf"(?:minecraft)?forge-{MC}-([\d.]+)[^/]*\.jar$"):
            return "forge", hit[0], hit[1]
        if jar := self._jar("fabric-server-launch.jar"):
            with jar:
                text = jar.read("install.properties").decode("utf-8", "replace") if "install.properties" in jar.namelist() else ""
            info = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
            if info.get("game-version"):
                return "fabric", info["game-version"].strip(), info.get("fabric-loader-version", "").strip()
        loader = (self._best(r"libraries/net/fabricmc/fabric-loader/(\d[\w.+-]*)/") or ("",))[0]
        if loader or ".fabric" in tops:
            return "fabric", mc or (self._best(rf"libraries/net/fabricmc/intermediary/{MC}/") or ("",))[-1], loader
        if ".quilt" in tops or any(n.startswith(("libraries/org/quiltmc/", "quilt-server")) for n in self.names):
            self.notes.append("This server runs on Quilt, which mchoster doesn't have. Fabric runs most of the same mods.")
            return "fabric", mc, ""

        if m := re.search(rf"MC: {MC}", self._read("version_history.json")):
            mc = m[1]
        jars = sorted((n for n in self.names if "/" not in n and n.lower().endswith(".jar")), key=lambda n: n != "server.jar")
        text = " ".join(jars).lower() + " " + self._read("version_history.json").lower()
        for name in jars[:3]:
            if not (jar := self._jar(name)):
                continue
            with jar:
                inside = set(jar.namelist())
                if "META-INF/versions.list" in inside:   # Paper and what is made from it
                    text += " " + jar.read("META-INF/versions.list")[:10_000].decode("utf-8", "replace").lower()
                if "version.json" in inside:
                    try:
                        about = json.loads(jar.read("version.json"))
                        mc = mc or next((v for v in (about.get("id"), about.get("name")) if re.fullmatch(MC, str(v))), "")
                    except (ValueError, AttributeError):
                        pass
                if "patch.properties" in inside:         # Paper before 1.18
                    text += " paper"
                    if m := re.search(rf"^version={MC}", jar.read("patch.properties").decode("utf-8", "replace"), re.M):
                        mc = mc or m[1]
                if any(n.startswith(("org/bukkit/", "net/minecraftforge/")) for n in inside):
                    text += " bukkit" if "org/bukkit/Bukkit.class" in inside else ""
        if m := re.search(rf"(?:folia|purpur|pufferfish|leaf|paper|spigot|craftbukkit|minecraft_server|server)[-_.]{MC}", text):
            mc = mc or m[1]
        if "folia" in text:
            return "folia", mc, ""
        for other in ("purpur", "pufferfish", "leaf", "spigot", "craftbukkit"):
            if re.search(rf"\b{other}\b", text) or other == "purpur" and "purpur.yml" in tops:
                self.notes.append(f"This server runs on {other.title().replace('Craftb', 'CraftB')}. It continues on Paper, which runs the same plugins.")
                return "paper", mc, ""
        if re.search(r"\b(paper|bukkit)\b", text) or tops & {"bukkit.yml", "spigot.yml", "paper.yml", "plugins"} \
                or "config/paper-global.yml" in self.names:
            return "paper", mc, ""
        return self._by_mods() or "vanilla", mc, ""

    def _ours(self) -> dict | None:
        """What a backup or export from mchoster says about its server."""
        try:
            spec = json.loads(self._read(OURS, 64 << 20))["spec"]
            out = {"preset": spec.get("loader") or spec["preset"], "version": spec.get("version") or "", "loader_version": spec.get("loader_version") or ""}
            if out["preset"] not in ("vanilla", "paper", "folia", "bedrock", *LOADERS) or not all(re.fullmatch(r"[\w.+\-]{0,64}", v) for v in out.values()):
                return None
            return {**out, "pack": str((spec.get("modpack") or {}).get("name") or "")[:80] if spec["preset"] == "modpack" else None}
        except (ValueError, KeyError, TypeError, AttributeError):
            return None

    def _by_mods(self) -> str:
        seen = {}
        for n in [n for n in self.names if re.fullmatch(r"mods/[^/]+\.jar", n)][:40]:
            jar = self._jar(n)
            if not jar:
                continue
            with jar:
                inside = set(jar.namelist())
            for sign, loader in (("META-INF/neoforge.mods.toml", "neoforge"), ("fabric.mod.json", "fabric"),
                                 ("META-INF/mods.toml", "forge"), ("mcmod.info", "forge")):
                if sign in inside:
                    seen[loader] = seen.get(loader, 0) + 1
        return max(seen, key=seen.get) if seen else ""

    # ------------------------------------------------------ the answer

    def answer(self) -> dict:
        props = dict(line.split("=", 1) for line in self._read("server.properties").splitlines()
                     if "=" in line and not line.lstrip().startswith("#")) if not self.into else {}
        props = {k.strip(): v.strip() for k, v in props.items()}
        level = props.get("level-name") or self.level or "world"
        bedrock = any(n in ("bedrock_server", "bedrock_server.exe") or re.match(r"worlds/[^/]+/db/", n) for n in self.names) \
            or self.into.startswith("worlds/")
        ours = self._ours()
        kept = [n for n in self.names if self.into or not (
            n.split("/")[0] in SOFTWARE or n.startswith(".") or "/" not in n and n.lower().endswith((".jar", ".exe")))]
        out = {"root": self.root, "into": self.into, "level": self.level, "size": sum(self.files[self.root + n].file_size for n in kept),
               "online": props.get("online-mode", "true").lower() != "false", "world": "", "version": "", "loader_version": ""}
        if bedrock:
            return {**out, "preset": "bedrock", "notes": self.notes}
        out["world"] = self._world_version(level)
        if ours:
            out["ours"], version = True, ours["version"]
            out["preset"], out["loader_version"] = ours["preset"], ours["loader_version"]
            if ours["pack"] is not None:
                self.notes.append(f"Its modpack comes along{': ' + ours['pack'] if ours['pack'] else ''}.")
        else:
            out["preset"], version, out["loader_version"] = self._software()
        out["version"] = max(version, out["world"], key=number)
        if not self.into and not out["world"] and not any(n.startswith(level + "/region/") or n == f"{level}/level.dat" for n in self.names):
            if not any("no world" in n for n in self.notes):
                self.notes.append(f"The world “{level[:60]}” is not in this file, so a new one is made.")
        if not out["online"]:
            self.notes.append("Online mode is off in this server's settings, so anyone can join under any name. You can turn it on under Settings.")
        if "bungeecord: true" in self._read("spigot.yml") or re.search(r"velocity:\s+(?:#.*\s+)*enabled: true", self._read("config/paper-global.yml")):
            self.notes.append("This server only lets players in through a proxy (BungeeCord or Velocity). To join it directly, turn that "
                              "off in spigot.yml or config/paper-global.yml.")
        if out["preset"] in LOADERS and any(n.startswith("plugins/") for n in self.names):
            self.notes.append("It has plugins and mods. Plugins don't run on " + {"forge": "Forge", "neoforge": "NeoForge"}.get(out["preset"], "Fabric") + ".")
        return {**out, "notes": self.notes}
