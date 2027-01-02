"""How a Minecraft server is actually run.

* ``docker``    - the real thing. Two containers per server:

    - ``<id>-net``  a tiny *guard* that owns the network namespace, publishes
                    the Minecraft port, and installs firewall rules that
                    refuse every private/LAN address before anything else runs.
    - ``<id>``      Minecraft (Java or Bedrock), joined to the guard's network. No root, no
                    capabilities, read-only image, hard CPU/RAM/pid caps, and
                    only its own data directory mounted. Lacking NET_ADMIN, it
                    cannot see or change the guard's rules.

  A server's owner can upload plugins, i.e. run arbitrary code, so the network
  rules matter as much as the container: a plain bridge network can reach every
  device on the LAN. If the guard does not confirm its rules, the server does
  not start.

  Containers are detached, so restarting the agent does not disturb players.

* ``process``   - plain Java under the hoster's own user. NOT isolated: use it
                  only for servers you run yourself. The site refuses to place
                  customer orders on it.
* ``simulated`` - no Minecraft at all; exercises the control protocol in tests.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import config as cfg

MC_PORT, BEDROCK_PORT = 25565, 19132
STOP_TIMEOUT = 75      # seconds a server gets to save its world

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class BackendError(RuntimeError):
    pass


def log_path(server_id: str) -> Path:
    p = cfg.data_root() / ".logs" / f"{server_id}.log"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def tail_file(path: Path, n: int) -> list[str]:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 512 * 1024))
            data = fh.read()
    except OSError:
        return []
    return clean(data.decode("utf-8", "replace"))[-n:]


def clean(text: str) -> list[str]:
    return [_ANSI.sub("", ln).rstrip("\r") for ln in text.splitlines()]


START_HEAP_MB = 512
QUIET_GC_MS = 60_000             # with 5 minutes, a quiet server's own few collections kept putting it off
# Servers from before 0.15 still have these. The first claims all memory at once, the second
# only makes sense together with it.
OLD_FLAGS = ("-XX:+AlwaysPreTouch", "-XX:InitiatingHeapOccupancyPercent=15")


def heap_mb(spec) -> int:
    """Java needs room beyond the heap, or the kernel kills it at the cap."""
    total = int(spec["ram_gb"]) * 1024
    return max(512, total - max(1024, total // 5))


def java_args(spec, extra=()) -> list[str]:
    heap = heap_mb(spec)
    # Java starts small, takes more when the game needs it, and gives back what it no longer
    # does. It keeps about as much free as it uses, or it would be tidying up all the time.
    flags = [f for f in spec.get("flags", []) if f not in OLD_FLAGS] + ["-XX:MinHeapFreeRatio=50", "-XX:MaxHeapFreeRatio=70"]
    if int(spec.get("java") or 0) >= 12:           # look for unused memory on a quiet server, too
        flags.append(f"-XX:G1PeriodicGCInterval={QUIET_GC_MS}")
    # Without ExitOnOutOfMemoryError, a server that is out of memory may hang instead of stopping.
    return [f"-Xms{min(heap, START_HEAP_MB)}M", f"-Xmx{heap}M", "-XX:+ExitOnOutOfMemoryError", *flags,
            *spec["launch"], "nogui", *extra]


def is_bedrock(spec) -> bool:
    return spec["preset"] == "bedrock"


class Backend:
    name = "base"
    isolated = False

    @classmethod
    def problem(cls) -> str | None:
        """Why this backend can't be used here, or None."""
        return None

    def prepare(self): ...
    def server_port(self, rec) -> int:
        return rec["host_port"]
    def run_java(self, java: int, args, cwd: Path, log): ...
    def launch(self, rec, extra=()): ...
    def stop(self, rec): ...
    def kill(self, rec):
        """Stop without saving; the log stays readable."""
        self.stop(rec)
    def destroy(self, rec):
        self.stop(rec)
        log_path(rec["id"]).unlink(missing_ok=True)
    def command(self, rec, cmd: str): ...
    def threads(self, rec):
        """Have Java write down what every thread is doing, in the console."""
    def states(self) -> dict:
        """{server id: {"running": bool, "exit": int, "oom": bool}}"""
        return {}
    def stats(self, ids) -> dict:
        """{server id: {"cpu_pct": float, "mem_bytes": int}}"""
        return {}
    def tail(self, rec, n: int) -> list[str]:
        return tail_file(log_path(rec["id"]), n)


# ------------------------------------------------------------------- docker

GUARD_IMAGE = "mchoster-guard:2"
GUARD_DOCKERFILE = """\
FROM alpine:3.20
RUN apk add --no-cache iptables ip6tables
COPY guard.sh /guard.sh
ENTRYPOINT ["/bin/sh", "/guard.sh"]
"""
GUARD_SCRIPT = """\
set -eu
iptables -P INPUT DROP
iptables -P FORWARD DROP
iptables -P OUTPUT DROP
iptables -A INPUT -i lo -j ACCEPT
iptables -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
for open in ${OPEN:?}; do iptables -A INPUT -p "${open%/*}" --dport "${open#*/}" -j ACCEPT; done
iptables -A OUTPUT -o lo -j ACCEPT
iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
for net in 0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 \\
           172.16.0.0/12 192.0.0.0/24 192.168.0.0/16 198.18.0.0/15 224.0.0.0/3 \\
           ${BLOCK_EXTRA:-}; do
  iptables -A OUTPUT -d "$net" -j REJECT
done
iptables -A OUTPUT -p tcp --dport 25 -j REJECT
iptables -A OUTPUT -j ACCEPT
# IPv6 is switched off by sysctl; close it here too if the kernel has it.
ip6tables -P OUTPUT DROP 2>/dev/null || true
ip6tables -P INPUT DROP 2>/dev/null || true
iptables -S OUTPUT | grep -q -- '-d 192.168.0.0/16 .*REJECT'
touch /tmp/ready
exec sleep infinity
"""


# Mojang's Bedrock server is a plain Linux program. It needs little, but without
# certificates it can't sign players in and stops itself.
BEDROCK_IMAGE = "mchoster-bedrock:1"
BEDROCK_DOCKERFILE = """\
FROM ubuntu:24.04
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libcurl4t64 \\
    && rm -rf /var/lib/apt/lists/*
"""


def _docker(*args, timeout=60, check=True, input=None) -> str:
    try:
        r = subprocess.run(["docker", *args], capture_output=True, text=True,
                           timeout=timeout, input=input, errors="replace")
    except subprocess.TimeoutExpired as exc:
        raise BackendError(f"docker {args[0]} timed out") from exc
    if check and r.returncode:
        raise BackendError((r.stderr or r.stdout).strip()[-600:] or f"docker {args[0]} failed")
    return r.stdout


def _size(text: str) -> int:
    m = re.match(r"([\d.]+)\s*([kKMGT]?)(i?)B", text.strip())
    if not m:
        return 0
    base = 1024 if m[3] else 1000
    return int(float(m[1]) * base ** " KMGT".index(m[2].upper() or " "))


def own_addresses() -> list[str]:
    """This machine's IPv4 addresses, which servers must not reach."""
    for cmd in (["hostname", "-I"], ["ip", "-4", "-o", "addr"]):     # not every Linux has both
        try:
            out = subprocess.run(cmd, capture_output=True, text=True).stdout
        except OSError:
            continue
        if found := re.findall(r"(?<![\d.:])(\d+\.\d+\.\d+\.\d+)(?=[\s/])", out + " "):
            return found
    return []


class DockerBackend(Backend):
    name = "docker"
    isolated = True

    def __init__(self):
        self._attached: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()
        # Two hosters on one machine must not adopt each other's containers.
        self.instance = cfg.instance_id()

    @classmethod
    def problem(cls):
        if not shutil.which("docker"):
            return "docker is not installed (./mchoster-hoster can install it)"
        try:
            _docker("info", timeout=15)
        except BackendError:
            return "the docker daemon is not reachable by this user"
        return None

    def server_port(self, rec):
        return BEDROCK_PORT if is_bedrock(rec["spec"]) else MC_PORT

    @staticmethod
    def _names(sid):
        return f"mchoster-{sid}", f"mchoster-{sid}-net"

    def prepare(self):
        """Build the network guard image if this machine doesn't have it."""
        if _docker("images", "-q", GUARD_IMAGE).strip():
            return
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Dockerfile").write_text(GUARD_DOCKERFILE)
            Path(tmp, "guard.sh").write_text(GUARD_SCRIPT)
            _docker("build", "-q", "-t", GUARD_IMAGE, tmp, timeout=300)

    @staticmethod
    def _image(java: int) -> str:
        return f"eclipse-temurin:{int(java)}-jre"

    def _ensure_image(self, java, log=lambda _: None):
        image = self._image(java)
        if not _docker("images", "-q", image).strip():
            log(f"Downloading Java {java} (first time on this machine)")
            _docker("pull", "-q", image, timeout=900)
        return image

    def _ensure_bedrock_image(self):
        if not _docker("images", "-q", BEDROCK_IMAGE).strip():
            _docker("build", "-q", "-t", BEDROCK_IMAGE, "-", timeout=600, input=BEDROCK_DOCKERFILE)
        return BEDROCK_IMAGE

    _LOCKDOWN = ["--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only"]

    def run_java(self, java, args, cwd, log):
        image = self._ensure_image(java, log)
        _docker("run", "--rm", *self._LOCKDOWN, "--user", f"{os.getuid()}:{os.getgid()}",
                "--memory", "3g", "--tmpfs", "/tmp:rw,nosuid,size=512m",
                "-e", "HOME=/tmp", "-v", f"{cwd}:/data", "-w", "/data",
                "--entrypoint", "java", image, *args, timeout=1200)

    def launch(self, rec, extra=()):
        sid, spec = rec["id"], rec["spec"]
        name, net = self._names(sid)
        self.prepare()
        bedrock = is_bedrock(spec)
        image = self._ensure_bedrock_image() if bedrock else self._ensure_image(spec["java"])
        port = self.server_port(rec)
        # Bedrock players say hello over TCP and then play over UDP.
        kinds = ("tcp", "udp") if bedrock else ("tcp",)
        self._remove(sid)
        labels = ["--label", f"mchoster={self.instance}", "--label", f"mchoster.id={sid}"]
        own_ips = own_addresses()
        try:
            _docker("run", "-d", "--name", net, "--label", "mchoster.role=guard", *labels,
                    *self._LOCKDOWN, "--cap-add", "NET_ADMIN", "--cap-add", "NET_RAW",
                    "--tmpfs", "/tmp:rw,noexec,nosuid,size=1m", "--tmpfs", "/run:rw,size=1m",
                    "--memory", "32m", "--pids-limit", "32",
                    "--sysctl", "net.ipv6.conf.all.disable_ipv6=1",
                    "--dns", "1.1.1.1", "--dns", "9.9.9.9", "--hostname", "minecraft",
                    "-e", f"BLOCK_EXTRA={' '.join(own_ips)}",
                    "-e", "OPEN=" + " ".join(f"{k}/{port}" for k in kinds),
                    *(a for k in kinds for a in ("-p", f"{rec['host_port']}:{port}/{k}")), GUARD_IMAGE)
            for _ in range(40):
                if subprocess.run(["docker", "exec", net, "test", "-f", "/tmp/ready"],
                                  capture_output=True).returncode == 0:
                    break
                time.sleep(0.25)
            else:
                raise BackendError("network isolation could not be set up, so the server was "
                                   "not started: " + _docker("logs", net, check=False)[-300:])
            ram = int(spec["ram_gb"])
            _docker("run", "-d", "-i", "--name", name, "--label", "mchoster.role=server", *labels,
                    *self._LOCKDOWN, "--user", f"{os.getuid()}:{os.getgid()}",
                    "--network", f"container:{net}",
                    "--cpus", str(spec["vcpus"]),
                    "--memory", f"{ram}g", "--memory-swap", f"{ram}g",
                    "--pids-limit", "2048",
                    # exec: Java libraries unpack their native half here and load it
                    "--tmpfs", "/tmp:rw,nosuid,exec,size=512m",
                    "--log-opt", "max-size=5m", "--log-opt", "max-file=3",
                    "-e", "TZ=UTC", "-e", "HOME=/tmp",
                    "-v", f"{rec['datadir']}:/data", "-w", "/data",
                    *(["-e", "LD_LIBRARY_PATH=/data", "--entrypoint", "/data/bedrock_server", image] if bedrock else
                      ["--entrypoint", "java", image, "-Duser.home=/tmp", *java_args(spec, extra)]))
        except BackendError:
            self._remove(sid)
            raise

    def _stdin(self, sid):
        """A held-open attach whose stdin is the server console."""
        with self._lock:
            p = self._attached.get(sid)
            if p is None or p.poll() is not None:
                p = subprocess.Popen(
                    ["docker", "attach", "--sig-proxy=false", self._names(sid)[0]],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True)
                self._attached[sid] = p
                time.sleep(0.3)  # attach needs a moment before it forwards input
                if p.poll() is not None:
                    raise BackendError("the server is not running")
            return p.stdin

    def _detach(self, sid):
        with self._lock:
            p = self._attached.pop(sid, None)
        if p:
            p.kill()
            p.wait()

    def command(self, rec, cmd):
        try:
            pipe = self._stdin(rec["id"])
            pipe.write((cmd + "\n").encode())
            pipe.flush()
        except OSError as exc:
            self._detach(rec["id"])
            raise BackendError("the server is not running") from exc

    def wire(self, rec, port):
        """A connection to a port inside the server's container, as a process with pipes. Nothing
        outside of it can reach that port."""
        talk = f"exec 3<>/dev/tcp/127.0.0.1/{int(port)} || exit; cat <&3 & cat >&3; kill $!"
        return subprocess.Popen(["docker", "exec", "-i", self._names(rec["id"])[0], "bash", "-c", talk], bufsize=0,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)

    def threads(self, rec):
        _docker("kill", "--signal", "QUIT", self._names(rec["id"])[0], check=False)

    def _running(self, sid) -> bool:
        return _docker("inspect", "-f", "{{.State.Running}}", self._names(sid)[0],
                       check=False).strip() == "true"

    def stop(self, rec):
        sid = rec["id"]
        if self._running(sid):
            try:
                self.command(rec, "stop")
            except BackendError:
                pass
            deadline = time.time() + STOP_TIMEOUT
            while time.time() < deadline and self._running(sid):
                time.sleep(0.5)
            if self._running(sid):  # e.g. still starting up, or hung
                _docker("stop", "-t", "15", self._names(sid)[0], check=False)
            if self._running(sid):
                raise BackendError("the server did not stop")
        self._detach(sid)
        # Keep the stopped container so its log stays readable; free the port.
        _docker("rm", "-f", self._names(sid)[1], check=False)

    def kill(self, rec):
        _docker("kill", self._names(rec["id"])[0], check=False)
        self._detach(rec["id"])
        _docker("rm", "-f", self._names(rec["id"])[1], check=False)

    def _remove(self, sid):
        self._detach(sid)
        _docker("rm", "-f", *self._names(sid), check=False)

    def destroy(self, rec):
        self._remove(rec["id"])
        if self._running(rec["id"]):
            raise BackendError("the server could not be stopped")
        log_path(rec["id"]).unlink(missing_ok=True)

    def states(self):
        ids = _docker("ps", "-aq", "--filter", f"label=mchoster={self.instance}",
                      "--filter", "label=mchoster.role=server").split()
        if not ids:
            return {}
        out = {}
        for c in json.loads(_docker("inspect", *ids, check=False) or "[]"):
            st = c["State"]
            out[c["Config"]["Labels"]["mchoster.id"]] = {
                "running": st["Running"], "exit": st["ExitCode"], "oom": st["OOMKilled"]}
        return out

    def stats(self, ids):
        if not ids:
            return {}
        out = {}
        raw = _docker("stats", "--no-stream", "--format", "{{json .}}",
                      *(self._names(i)[0] for i in ids), check=False)
        for line in raw.splitlines():
            try:
                d = json.loads(line)
                out[d["Name"].removeprefix("mchoster-")] = {
                    "cpu_pct": float(d["CPUPerc"].rstrip("%")),
                    "mem_bytes": _size(d["MemUsage"].split("/")[0])}
            except (ValueError, KeyError):
                continue
        return out

    def tail(self, rec, n):
        r = subprocess.run(["docker", "logs", "--tail", str(n), self._names(rec["id"])[0]],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=20)
        if r.returncode:
            return super().tail(rec, n)
        return clean(r.stdout.decode("utf-8", "replace"))


# ------------------------------------------------------------------ process

# Whose systemd limits the servers: that of the machine for root, else the user's.
USER = ["--user"] if os.getuid() else []


class ProcessBackend(Backend):
    name = "process"

    def __init__(self):
        self._procs: dict[str, subprocess.Popen] = {}

    @classmethod
    def problem(cls):
        return None if shutil.which("java") else "java is not installed"

    def run_java(self, java, args, cwd, log):
        r = subprocess.run(["java", *args], cwd=cwd, capture_output=True, text=True, timeout=1200)
        if r.returncode:
            raise BackendError((r.stdout + r.stderr)[-600:])

    @staticmethod
    def _unit(sid):
        return f"mchoster-{sid}.scope"

    def prepare(self):
        """Servers can't outlive the agent here (it holds their console), so
        clear anything a killed agent left behind."""
        if shutil.which("systemctl"):
            for whose in {(), tuple(USER)}:
                subprocess.run(["systemctl", *whose, "stop", "mchoster-srv_*.scope"], capture_output=True)

    def launch(self, rec, extra=()):
        spec, sid = rec["spec"], rec["id"]
        cmd = ["./bedrock_server"] if is_bedrock(spec) else ["java", *java_args(spec, extra)]
        env = {**os.environ, "LD_LIBRARY_PATH": "."} if is_bedrock(spec) else None
        if shutil.which("systemd-run"):
            cmd = ["systemd-run", *USER, "--scope", "--quiet", "--collect",
                   f"--unit={self._unit(sid)}",
                   "-p", f"CPUQuota={int(spec['vcpus']) * 100}%",
                   "-p", f"MemoryMax={int(spec['ram_gb'])}G", "-p", "MemorySwapMax=0",
                   "-p", "TasksMax=2048", "--", *cmd]
        with open(log_path(sid), "wb") as logf:
            self._procs[sid] = subprocess.Popen(
                cmd, cwd=rec["datadir"], env=env, stdin=subprocess.PIPE, stdout=logf,
                stderr=subprocess.STDOUT, start_new_session=True)

    def command(self, rec, cmd):
        p = self._procs.get(rec["id"])
        if not p or p.poll() is not None:
            raise BackendError("the server is not running")
        p.stdin.write((cmd + "\n").encode())
        p.stdin.flush()

    def stop(self, rec):
        p = self._procs.get(rec["id"])
        if not p or p.poll() is not None:
            return
        try:
            self.command(rec, "stop")
            p.wait(timeout=STOP_TIMEOUT)
        except (OSError, BackendError, subprocess.TimeoutExpired):
            os.killpg(p.pid, signal.SIGKILL)
            p.wait(timeout=10)

    def kill(self, rec):
        p = self._procs.get(rec["id"])
        if p and p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait(timeout=10)

    def states(self):
        return {sid: {"running": p.poll() is None, "exit": p.returncode or 0, "oom": False}
                for sid, p in list(self._procs.items())}


# ---------------------------------------------------------------- simulated

class SimulatedBackend(Backend):
    name = "simulated"

    def __init__(self):
        self._up: dict[str, bool] = {}

    def _say(self, sid, text):
        with open(log_path(sid), "a") as fh:
            fh.write(text + "\n")

    def launch(self, rec, extra=()):
        self._up[rec["id"]] = True
        self._say(rec["id"], "[simulated] server started (no Minecraft is running)")

    def stop(self, rec):
        if self._up.get(rec["id"]):
            self._up[rec["id"]] = False
            self._say(rec["id"], "[simulated] server stopped")

    def command(self, rec, cmd):
        self._say(rec["id"], f"[simulated] > {cmd}")

    def states(self):
        return {k: {"running": v, "exit": 0, "oom": False} for k, v in self._up.items()}


_BACKENDS = {b.name: b for b in (DockerBackend, ProcessBackend, SimulatedBackend)}


def select_backend() -> Backend:
    """'auto' means docker. It never quietly falls back to something without
    isolation; the other backends have to be asked for by name."""
    wanted = cfg.backend()
    cls = DockerBackend if wanted == "auto" else _BACKENDS.get(wanted)
    if cls is None:
        raise BackendError(f"unknown backend {wanted!r}")
    if problem := cls.problem():
        raise BackendError(f"backend {cls.name!r} is unavailable: {problem}")
    return cls()
