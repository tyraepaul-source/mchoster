"""Prebuilt Minecraft environments.

``install(spec, datadir, log, run_java)`` downloads and prepares a server and
records how to start it:

* ``spec["java"]``    - Java major version this Minecraft version needs
* ``spec["launch"]``  - arguments after the JVM flags (``-jar server.jar`` or
                        ``@libraries/.../unix_args.txt``)

Presets: vanilla, paper, folia, forge, neoforge, fabric, modpack (a Modrinth ``.mrpack``, a
CurseForge pack, or an uploaded zip of either), and bedrock (Mojang's own server for
phones, consoles and Windows, which is not Java: ``spec["java"]`` is 0).

Nothing here accepts Minecraft's EULA. That takes a person, see agent.accept_eula.

Modpacks are untrusted input: download URLs come from inside the archive, so
every fetch goes through ``_open`` (https only, public addresses only, checked
again on each redirect) and every path is confined to the data directory.
"""
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

import curseforge
import safefs

UA = {"User-Agent": "mchoster/0.2 (self-hosted Minecraft hosting)"}
TIMEOUT = 60

PRESETS = ("vanilla", "paper", "folia", "forge", "neoforge", "fabric", "modpack", "bedrock")
WITHOUT_MODS = ("vanilla", "paper", "folia", "bedrock")
LOADERS = ("forge", "neoforge", "fabric")
PAPERMC = {"paper": "Paper", "folia": "Folia"}
PAPERMC_API = "https://fill.papermc.io/v3/projects"
JAVA_VERSIONS = (8, 11, 17, 21, 25)

# Hosts the .mrpack format allows, plus CurseForge's CDN.
PACK_HOSTS = {"cdn.modrinth.com", "github.com", "raw.githubusercontent.com",
              "gitlab.com", "edge.forgecdn.net", "mediafilez.forgecdn.net",
              "mediafiles.forgecdn.net"}

FLAGS = ["-XX:+UseG1GC", "-XX:+ParallelRefProcEnabled", "-XX:MaxGCPauseMillis=200",
         "-XX:+DisableExplicitGC"]
AIKAR_FLAGS = [
    "-XX:+UseG1GC", "-XX:+ParallelRefProcEnabled", "-XX:MaxGCPauseMillis=200",
    "-XX:+UnlockExperimentalVMOptions", "-XX:+DisableExplicitGC",
    "-XX:G1NewSizePercent=30", "-XX:G1MaxNewSizePercent=40", "-XX:G1HeapRegionSize=8M",
    "-XX:G1ReservePercent=20", "-XX:G1HeapWastePercent=5", "-XX:G1MixedGCCountTarget=4",
    "-XX:G1MixedGCLiveThresholdPercent=90",
    "-XX:G1RSetUpdatingPauseTimePercent=5", "-XX:SurvivorRatio=32",
    "-XX:+PerfDisableSharedMem", "-XX:MaxTenuringThreshold=1",
]


class InstallError(RuntimeError):
    pass


# ---------------------------------------------------------------- fetching

def _require_public(url: str):
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or not u.hostname:
        raise InstallError(f"refusing non-https download: {url[:120]}")
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise InstallError(f"could not resolve {u.hostname}") from exc
    for info in infos:
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise InstallError(f"refusing download from a private address: {u.hostname}")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_SafeRedirect)


def _open(url: str, headers=None, data=None):
    _require_public(url)
    req = urllib.request.Request(url, data=data, headers=UA)
    for name, value in (headers or {}).items():
        req.add_unredirected_header(name, value)  # a redirect must not carry a key elsewhere
    for attempt in range(3):
        try:
            return _opener.open(req, timeout=TIMEOUT)
        except urllib.error.HTTPError as exc:
            if exc.code < 500 and exc.code != 429:
                raise InstallError(f"download failed ({exc.code}): {url[:160]}") from exc
            err = exc
        except OSError as exc:
            err = exc
        time.sleep(1 + attempt * 2)
    raise InstallError(f"download failed: {url[:160]} ({err})")


def _json(url: str, headers=None, data=None):
    with _open(url, headers, data) as resp:
        return json.loads(resp.read().decode())


def _cdn_headers(url: str, key) -> dict:
    """CurseForge wants the API key for downloads as well, on this host only."""
    return {"x-api-key": key} if key and \
        urllib.parse.urlparse(url).hostname == "edge.forgecdn.net" else {}


def _download(url: str, dest: Path, digests=None, curseforge_key=None):
    """Download to dest, verifying the strongest digest we were given."""
    digests = {k.lower(): v for k, v in (digests or {}).items() if v}
    algo = next((a for a in ("sha512", "sha256", "sha1", "md5") if a in digests), None)
    h = hashlib.new(algo) if algo else None
    tmp = dest.with_name(dest.name + ".part")
    with _open(url, _cdn_headers(url, curseforge_key)) as resp, open(tmp, "wb") as fh:
        while chunk := resp.read(1 << 20):
            fh.write(chunk)
            if h:
                h.update(chunk)
    if h and h.hexdigest() != digests[algo].lower():
        tmp.unlink(missing_ok=True)
        raise InstallError(f"checksum mismatch for {dest.name}")
    tmp.replace(dest)


# ----------------------------------------------------------------- versions

_cache: dict = {}
_cache_lock = threading.Lock()


def _cached(key, fn, ttl=1800):
    with _cache_lock:
        hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    value = fn()
    with _cache_lock:
        _cache[key] = (time.time(), value)
    return value


def _vkey(v: str):
    return [int(x) for x in re.findall(r"\d+", v)]


def _is_release(v: str) -> bool:
    return bool(re.fullmatch(r"\d+(\.\d+)+", v))


def _manifest():
    return _cached("manifest", lambda: _json(
        "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"))


def _mojang_meta(mc: str) -> dict:
    entry = next((v for v in _manifest()["versions"] if v["id"] == mc), None)
    if not entry:
        raise InstallError(f"unknown Minecraft version {mc!r}")
    return _cached(("meta", mc), lambda: _json(entry["url"]))


def _java_for(mc: str) -> int:
    want = int((_mojang_meta(mc).get("javaVersion") or {}).get("majorVersion") or 8)
    return next((j for j in JAVA_VERSIONS if j >= want), JAVA_VERSIONS[-1])


def _maven(url: str) -> list[str]:
    def load():
        with _open(url + "maven-metadata.xml") as resp:
            root = ET.fromstring(resp.read())
        return [v.text for v in root.iter("version") if v.text]
    return _cached(url, load)


FORGE_MAVEN = "https://maven.minecraftforge.net/net/minecraftforge/forge/"
NEOFORGE_MAVEN = "https://maven.neoforged.net/releases/net/neoforged/neoforge/"


def _forge_versions(mc: str) -> list[str]:
    """Forge builds for mc, newest first, without the '<mc>-' prefix."""
    return sorted((v[len(mc) + 1:] for v in _maven(FORGE_MAVEN) if v.startswith(mc + "-")),
                  key=_vkey, reverse=True)


def _forge_promos() -> dict:
    return _cached("promos", lambda: _json(
        "https://files.minecraftforge.net/net/minecraftforge/forge/promotions_slim.json")["promos"])


def _neoforge_prefix(mc: str) -> str:
    """NeoForge drops the leading '1.': 1.21.1 -> 21.1.x, 26.4.1 -> 26.4.1.x"""
    p = _vkey(mc)
    if p[0] == 1:
        return f"{p[1]}.{p[2] if len(p) > 2 else 0}."
    return ".".join(str(x) for x in (p + [0, 0])[:3]) + "."


def _neoforge_versions(mc: str) -> list[str]:
    vs = [v for v in _maven(NEOFORGE_MAVEN)
          if v.startswith(_neoforge_prefix(mc)) and "alpha" not in v and "+" not in v]
    # Stable builds first, then betas; newest first within each.
    return sorted(vs, key=lambda v: ("beta" not in v, _vkey(v)), reverse=True)


def _neoforge_mc(v: str) -> str | None:
    if "alpha" in v or "+" in v or not re.match(r"\d+\.\d+\.\d+", v):
        return None
    p = _vkey(v)
    if p[0] < 20:
        return None
    parts = [1, p[0], p[1]] if p[0] < 26 else p[:3]
    return ".".join(map(str, parts[:-1] if parts[-1] == 0 else parts))


def _fabric_loaders(mc: str) -> list[str]:
    data = _cached(("fabric", mc), lambda: _json(
        f"https://meta.fabricmc.net/v2/versions/loader/{urllib.parse.quote(mc)}"))
    return [d["loader"]["version"] for d in data]


def list_versions(kind: str, mc: str | None = None) -> list[str]:
    """Minecraft versions a preset supports, or loader builds when mc is given."""
    if mc:
        return {"forge": _forge_versions, "neoforge": _neoforge_versions,
                "fabric": _fabric_loaders}.get(kind, lambda _: [])(mc)[:40]
    if kind == "bedrock":
        return [_bedrock_latest()[0]]
    if kind in PAPERMC:
        groups = _cached(kind, lambda: _json(f"{PAPERMC_API}/{kind}"))["versions"]
        found = {v for g in groups.values() for v in g if _is_release(v)}
    elif kind == "forge":
        found = {k.rsplit("-", 1)[0] for k in _forge_promos()}
    elif kind == "neoforge":
        found = {m for v in _maven(NEOFORGE_MAVEN) if (m := _neoforge_mc(v))}
    elif kind == "fabric":
        found = {g["version"] for g in _cached("fabric-games", lambda: _json(
            "https://meta.fabricmc.net/v2/versions/game")) if g["stable"]}
    else:
        found = {v["id"] for v in _manifest()["versions"] if v["type"] == "release"}
    return sorted((v for v in found if _is_release(v)), key=_vkey, reverse=True)


# ------------------------------------------------------------------ loaders

def _vanilla(spec, mc, datadir, log, run_java):
    dl = _mojang_meta(mc).get("downloads", {}).get("server")
    if not dl:
        raise InstallError(f"Mojang does not publish a server for {mc}")
    log(f"Downloading Minecraft {mc} server")
    _download(dl["url"], datadir / "server.jar", {"sha1": dl.get("sha1")})
    spec.update(java=_java_for(mc), launch=["-jar", "server.jar"], flags=FLAGS)


def papermc(project, mc, path: Path, log):
    """Download the newest build of Paper or Folia for a version."""
    name = PAPERMC[project]
    builds = _json(f"{PAPERMC_API}/{project}/versions/{urllib.parse.quote(mc)}/builds")
    if not builds:
        raise InstallError(f"no {name} builds for {mc}")
    build = next((b for b in builds if b.get("channel") == "STABLE"), builds[0])
    app = build["downloads"]["server:default"]
    log(f"Downloading {name} {mc} build {build['id']}")
    _download(app["url"], path, app.get("checksums"))


def papermc_spec(mc) -> dict:
    return {"java": _java_for(mc), "launch": ["-jar", "server.jar"], "flags": AIKAR_FLAGS}


def _paper(spec, mc, datadir, log, run_java):
    papermc(spec["preset"], mc, datadir / "server.jar", log)
    spec.update(papermc_spec(mc))


def _fabric(spec, mc, datadir, log, run_java):
    loader = spec.get("loader_version") or next(iter(_fabric_loaders(mc)), None)
    if not loader:
        raise InstallError(f"Fabric does not support Minecraft {mc}")
    installers = _json("https://meta.fabricmc.net/v2/versions/installer")
    inst = next((i["version"] for i in installers if i["stable"]), installers[0]["version"])
    log(f"Downloading Fabric {loader} for Minecraft {mc}")
    q = urllib.parse.quote
    _download(f"https://meta.fabricmc.net/v2/versions/loader/{q(mc)}/{q(loader)}/{inst}/server/jar",
              datadir / "fabric-server-launch.jar")
    spec.update(java=_java_for(mc), loader_version=loader,
                launch=["-jar", "fabric-server-launch.jar"], flags=AIKAR_FLAGS)


def _run_installer(spec, mc, datadir, log, run_java, url, name):
    java = _java_for(mc)
    jar = datadir / "installer.jar"
    _download(url, jar)
    log(f"Running the {name} installer (this can take a few minutes)")
    run_java(java, ["-jar", "installer.jar", "--installServer"], datadir)
    jar.unlink(missing_ok=True)
    (datadir / "installer.jar.log").unlink(missing_ok=True)
    args = sorted(datadir.glob("libraries/net/*/*forge/*/unix_args.txt"))
    if args:
        launch = ["@" + str(args[-1].relative_to(datadir))]
    else:  # Minecraft 1.16 and older: a runnable jar in the root
        jars = [p for p in sorted(datadir.glob("*forge*.jar")) if "installer" not in p.name]
        if not jars:
            raise InstallError(f"the {name} installer finished but left no server to run")
        launch = ["-jar", jars[-1].name]
    spec.update(java=java, launch=launch, flags=AIKAR_FLAGS)


def _forge(spec, mc, datadir, log, run_java):
    ver = spec.get("loader_version")
    if not ver:
        promos = _forge_promos()
        ver = promos.get(f"{mc}-recommended") or promos.get(f"{mc}-latest")
    # Some old builds carry a suffix (1.7.10-10.13.4.1614-1.7.10).
    available = _forge_versions(mc)
    full = next((v for v in available if v == ver or v.startswith(f"{ver}-")), None)
    if not full:
        raise InstallError(f"no Forge build {ver or ''} for Minecraft {mc}")
    spec["loader_version"] = full
    log(f"Downloading Forge {full}")
    q = f"{mc}-{full}"
    _run_installer(spec, mc, datadir, log, run_java,
                   f"{FORGE_MAVEN}{q}/forge-{q}-installer.jar", "Forge")


def _neoforge(spec, mc, datadir, log, run_java):
    ver = spec.get("loader_version") or next(iter(_neoforge_versions(mc)), None)
    if not ver:
        raise InstallError(f"no NeoForge build for Minecraft {mc}"
                           + (" - use Forge for 1.20.1" if mc == "1.20.1" else ""))
    spec["loader_version"] = ver
    log(f"Downloading NeoForge {ver}")
    q = urllib.parse.quote(ver)
    _run_installer(spec, mc, datadir, log, run_java,
                   f"{NEOFORGE_MAVEN}{q}/neoforge-{q}-installer.jar", "NeoForge")


# ------------------------------------------------------------------ bedrock

BEDROCK_LINKS = "https://net-secondary.web.minecraft-services.net/api/v1.0/download/links"
# Settings and worlds an update must not touch.
BEDROCK_OWN = ("server.properties", "allowlist.json", "permissions.json", "config", "worlds")


def _bedrock_latest() -> tuple[str, str]:
    """(version, download address)"""
    links = _cached("bedrock", lambda: _json(BEDROCK_LINKS), 600)["result"]["links"]
    url = next((l["downloadUrl"] for l in links if l["downloadType"] == "serverBedrockLinux"), "")
    m = re.search(r"bedrock-server-(\d+(?:\.\d+)+)\.zip$", url)
    if not m or urllib.parse.urlparse(url).hostname != "www.minecraft.net":
        raise InstallError("Mojang's download page for the Bedrock server has changed")
    return m[1], url


def _bedrock(spec, mc, datadir, log, run_java):
    version, url = _bedrock_latest()
    log(f"Downloading the Bedrock server {version}")
    archive = datadir / ".mchoster-bedrock.zip"
    try:
        _download(url, archive)
        with zipfile.ZipFile(archive) as zf:
            _check_size(zf, spec)
            log("Unpacking server files")
            for info in zf.infolist():
                top = info.filename.split("/")[0]
                if info.is_dir() or (top in BEDROCK_OWN and safefs.exists(datadir, info.filename)):
                    continue
                with zf.open(info) as src:         # never follows links someone put in the way
                    safefs.write(datadir, info.filename, src, info.file_size)
    except zipfile.BadZipFile as exc:
        raise InstallError("the Bedrock server download is damaged") from exc
    finally:
        archive.unlink(missing_ok=True)
    spec.update(version=version, java=0, launch=[], flags=[])


def update_bedrock(spec, datadir, log) -> bool:
    """Players' games update by themselves and then refuse an older server, so the
    server follows whenever it starts."""
    if _vkey(_bedrock_latest()[0]) <= _vkey(spec.get("version") or "0"):
        return False
    _bedrock(spec, None, datadir, log, None)
    return True


_INSTALL = {"vanilla": _vanilla, "paper": _paper, "folia": _paper, "forge": _forge,
            "neoforge": _neoforge, "fabric": _fabric, "bedrock": _bedrock}


# ----------------------------------------------------------------- modpacks

def _pack_path(datadir: Path, rel: str) -> Path:
    p = PurePosixPath(rel.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts or not p.parts or ":" in p.parts[0]:
        raise InstallError(f"modpack contains an unsafe path: {rel[:120]}")
    return datadir.joinpath(*p.parts)


def _extract(zf: zipfile.ZipFile, datadir: Path, prefix: str, skip=()) -> list[Path]:
    placed = []
    for info in zf.infolist():
        if info.is_dir() or not info.filename.startswith(prefix):
            continue
        rel = info.filename[len(prefix):]
        if not rel or rel in skip:
            continue
        dest = _pack_path(datadir, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(dest, "wb") as out:
            shutil.copyfileobj(src, out)
        placed.append(dest)
    return placed


def _check_size(zf, spec):
    total = sum(i.file_size for i in zf.infolist())
    if total > int(spec["disk_gb"]) * 1024 ** 3:
        raise InstallError("modpack is larger than this server's disk allowance")


def _pack_url(url: str) -> str:
    if urllib.parse.urlparse(url).hostname not in PACK_HOSTS:
        raise InstallError(f"modpack download host is not allowed: {url[:120]}")
    return url


def _fetch_all(jobs, log, what="mods"):
    """jobs: argument tuples for _download, run a few at a time."""
    done = 0
    for _, dest, *_ in jobs:
        dest.parent.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(8) as pool:
        for _ in pool.map(lambda j: _download(*j), jobs):
            done += 1
            if done % 10 == 0 or done == len(jobs):
                log(f"Downloaded {done}/{len(jobs)} {what}")
    return [dest for _, dest, *_ in jobs]


def loader_of(index) -> tuple[str | None, str | None, str | None]:
    """(Minecraft version, loader, its version) a .mrpack asks for."""
    deps = index.get("dependencies") or {}
    loader = next((l for l in ("neoforge", "forge") if l in deps), None) \
        or ("fabric" if "fabric-loader" in deps else None)
    return deps.get("minecraft"), loader, deps.get("fabric-loader") or deps.get(loader)


def put_loader(spec, datadir, log, run_java):
    if run_java:                  # None: only the pack's own files are wanted
        _INSTALL[spec["loader"]](spec, spec["version"], datadir, log, run_java)


def _install_mrpack(zf, spec, datadir, log, run_java):
    index = json.loads(zf.read("modrinth.index.json"))
    deps = index.get("dependencies") or {}
    mc, loader, build = loader_of(index)
    mc = mc or spec.get("version")
    if not loader:
        raise InstallError("this modpack needs a loader mchoster does not support "
                           f"({', '.join(k for k in deps if k != 'minecraft') or 'none listed'})")
    spec.update(version=mc, loader=loader, loader_version=build)
    log(f"{index.get('name', 'Modpack')} {index.get('versionId', '')}: "
        f"Minecraft {mc}, {loader} {spec['loader_version']}")
    put_loader(spec, datadir, log, run_java)
    jobs = []
    for f in index.get("files", []):
        if (f.get("env") or {}).get("server") == "unsupported":
            continue
        if not f.get("hashes"):
            raise InstallError(f"modpack file has no checksum: {f.get('path')}")
        jobs.append((_pack_url(f["downloads"][0]), _pack_path(datadir, f["path"]), f["hashes"]))
    return _fetch_all(jobs, log) + _extract(zf, datadir, "overrides/") + _extract(zf, datadir, "server-overrides/")


def _read_cf_manifest(zf) -> dict | None:
    return json.loads(zf.read("manifest.json")) if "manifest.json" in zf.namelist() else None


def _apply_cf_manifest(manifest, spec):
    mc = manifest.get("minecraft") or {}
    primary = next(iter(sorted(mc.get("modLoaders") or [], key=lambda m: not m.get("primary"))), None)
    if primary:
        loader, _, version = primary["id"].partition("-")
        if loader not in LOADERS:
            raise InstallError(f"this modpack needs {loader}, which mchoster does not support")
        # NeoForge for 1.20.1 is listed as "neoforge-1.20.1-47.x"
        spec.update(loader=loader, loader_version=version.removeprefix(f"{mc['version']}-"))
    if mc.get("version"):
        spec["version"] = mc["version"]


def _cf_download_mods(manifest, spec, datadir, log, key):
    if not key:
        raise InstallError("this is a CurseForge client pack; a CurseForge API key is needed to "
                           "download its mods. Add one in Settings, or upload the server pack.")
    ids = [f["fileID"] for f in manifest.get("files", []) if f.get("required", True)]
    found = curseforge.files(ids, key)
    elsewhere, spec["by_hand"] = curseforge.locked(found, key)
    jobs = [(_pack_url(url), _pack_path(datadir, f"mods/{name}"), hashes, None) for name, url, hashes in elsewhere]
    for f in found:
        if not f.get("downloadUrl"):
            continue
        sha1 = next((h["value"] for h in f.get("hashes", []) if h["algo"] == 1), None)
        folder = "mods" if f["fileName"].endswith(".jar") else "resourcepacks"
        jobs.append((_pack_url(f["downloadUrl"]), _pack_path(datadir, f"{folder}/{f['fileName']}"),
                     {"sha1": sha1}, key))
    placed = _fetch_all(jobs, log)
    if n := len(spec["by_hand"]):
        log(f"{n} {'mod' if n == 1 else 'mods'} of this pack can only be downloaded from curseforge.com by hand. "
            "The list is under Mods")
    return placed


def _install_zip(zf, spec, datadir, log, run_java, key, manifest=None):
    """A CurseForge client pack (manifest.json) or a server pack (plain files)."""
    own = _read_cf_manifest(zf)
    if manifest or own:
        _apply_cf_manifest(manifest or own, spec)
    loader, mc = spec.get("loader"), spec.get("version")
    if loader not in LOADERS or not mc:
        raise InstallError("this zip does not say which loader it needs - choose the loader and "
                           "Minecraft version yourself")
    log(f"Modpack: Minecraft {mc}, {loader} {spec.get('loader_version') or '(latest)'}")
    put_loader(spec, datadir, log, run_java)
    if own and not manifest:
        return _cf_download_mods(own, spec, datadir, log, key) \
            + _extract(zf, datadir, (own.get("overrides") or "overrides").rstrip("/") + "/")
    names = [n for n in zf.namelist() if not n.startswith("__MACOSX/")]
    tops = {n.split("/")[0] for n in names}
    prefix = ""
    if len(tops) == 1 and all("/" in n for n in names):
        prefix = tops.pop() + "/"
        if prefix == "mods/":
            prefix = ""
    log("Unpacking server files")
    return _extract(zf, datadir, prefix, skip={"server.jar", "eula.txt", "fabric-server-launch.jar"})


def is_client_pack(path) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            return bool({"modrinth.index.json", "manifest.json"} & set(zf.namelist()))
    except (zipfile.BadZipFile, OSError):
        return False


def modpack(spec, datadir, log, run_java, uploads: Path, key, client_to: Path | None = None) -> list[Path]:
    """Install a pack. Returns the files that came with it. What players install, where
    the pack has that, is kept as `client_to`."""
    pack = spec.get("modpack") or {}
    spec.pop("by_hand", None)
    work = datadir / ".mchoster-pack.zip"
    manifest = None
    try:
        if pack.get("upload_id"):
            if not re.fullmatch(r"[0-9a-f]{24}", pack["upload_id"]):
                raise InstallError("invalid upload")
            src = uploads / f"{pack['upload_id']}.zip"
            if not src.exists():
                raise InstallError("the uploaded modpack has expired - upload it again")
            shutil.copyfile(src, work)
        elif pack.get("url"):
            log(f"Downloading {pack.get('name') or 'modpack'}")
            _download(_pack_url(pack["url"]), work, pack.get("hashes"), key)
        else:
            raise InstallError("no modpack selected")
        if pack.get("manifest_url"):  # CurseForge server packs don't name their loader
            client = datadir / ".mchoster-client.zip"
            try:
                _download(_pack_url(pack["manifest_url"]), client, None, key)
                with zipfile.ZipFile(client) as cz:
                    manifest = _read_cf_manifest(cz)
                if client_to and manifest:
                    shutil.copyfile(client, client_to)
            finally:
                client.unlink(missing_ok=True)
        with zipfile.ZipFile(work) as zf:
            _check_size(zf, spec)
            if "modrinth.index.json" in zf.namelist():
                placed = _install_mrpack(zf, spec, datadir, log, run_java)
            else:
                placed = _install_zip(zf, spec, datadir, log, run_java, key, manifest)
        if client_to and not manifest and is_client_pack(work):
            shutil.copyfile(work, client_to)
        return placed
    except zipfile.BadZipFile as exc:
        raise InstallError("that file is not a valid .zip or .mrpack") from exc
    finally:
        work.unlink(missing_ok=True)


# --------------------------------------------------------------- properties

def parse_properties(text: str, plain=False) -> dict:
    """`plain`: Bedrock reads and writes values as they are, without escapes."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip() if plain else _unescape(v.strip())
    return out


def _unescape(value: str) -> str:
    text = re.sub(r"\\(u[0-9a-fA-F]{4}|.)",
                  lambda m: chr(int(m[1][1:], 16)) if len(m[1]) == 5 else m[1], value)
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")  # join pairs


def _escape(value: str) -> str:
    """Older versions read server.properties as latin-1: use \\uXXXX instead."""
    units = value.replace("\\", "\\\\").encode("utf-16-be", "replace")
    codes = [int.from_bytes(units[i:i + 2], "big") for i in range(0, len(units), 2)]
    return "".join(chr(c) if 32 <= c < 127 else f"\\u{c:04x}" for c in codes)


def set_properties(datadir: Path, changes: dict, plain=False):
    """Update keys in server.properties, keeping everything else as it is."""
    changes = {k: str(v).replace("\r", " ").replace("\n", " ") for k, v in changes.items()}
    if not plain:
        changes = {k: _escape(v) for k, v in changes.items()}
    lines, seen = [], set()
    for line in safefs.read_text(datadir, "server.properties").splitlines():
        key = line.partition("=")[0].strip()
        if key in changes and not line.lstrip().startswith("#"):
            if key not in seen:
                lines.append(f"{key}={changes[key]}")
                seen.add(key)
        else:
            lines.append(line)
    lines += [f"{k}={v}" for k, v in changes.items() if k not in seen]
    safefs.write_text(datadir, "server.properties", "\n".join(lines) + "\n")


def set_eula(datadir: Path, accepted: bool):
    safefs.write_text(datadir, "eula.txt", "# https://aka.ms/MinecraftEULA\n"
                                           f"eula={'true' if accepted else 'false'}\n")


# ------------------------------------------------------------------- public

def install(spec: dict, datadir: Path, log, run_java, uploads: Path, curseforge_key=None, client_to=None, level=None, there=None) -> list[Path]:
    """Returns the files that came with a modpack. `level`: the server's own files are there
    already (see bring.py), and this is what its world is called if they don't say.
    `there`: the software came along too, and this is how it is started."""
    datadir.mkdir(parents=True, exist_ok=True)
    preset, placed = spec["preset"], []
    brought = level is not None and safefs.exists(datadir, "server.properties")
    if there:
        spec.update({k: there[k] for k in ("java", "launch", "flags", "version", "loader_version")})
    elif preset == "modpack":
        placed = modpack(spec, datadir, log, run_java, uploads, curseforge_key, client_to)
    else:
        _INSTALL[preset](spec, spec["version"], datadir, log, run_java)
    if level and not brought:
        set_properties(datadir, {"level-name": level}, plain=preset == "bedrock")
    if brought:                   # its owner's settings, except for what mchoster has to rely on
        if preset != "bedrock":
            set_eula(datadir, False)
            set_properties(datadir, {"enable-status": "true"})
        log("Installation complete")
        return placed
    if preset == "bedrock":
        set_properties(datadir, {
            "server-name": (spec.get("motd") or "A Minecraft Server").replace(";", " "), "allow-list": "false",
            "online-mode": "true" if spec.get("online_mode", True) else "false"}, plain=True)
        log("Installation complete")
        return placed
    set_eula(datadir, False)
    # A modpack may ship its own server.properties: keep it, set only ours.
    set_properties(datadir, {
        "motd": spec.get("motd") or "A Minecraft Server",
        "online-mode": "true" if spec.get("online_mode", True) else "false",
    })
    log("Installation complete")
    return placed
