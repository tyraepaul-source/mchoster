#!/usr/bin/env python3
"""mchoster router: sends domains to websites and Minecraft servers.

A separate program from the site, so restarting the site never disconnects
players or other websites. The site writes what it wants to
site-data/routing.json; this follows that file and reports back in
site-data/router-status.json. It has no settings and no network API of its own.
"""
import asyncio
import errno
import hashlib
import json
import os
import shutil
import signal
import time
from pathlib import Path

from minecraft import Bedrock, Java
from web import Caddy

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "site-data" / "routing.json"
STATUS = ROOT / "site-data" / "router-status.json"
RETRY = 5            # seconds between attempts to open a port that is taken

# Which version of itself is running, so that an update knows if a restart is due.
FILES = hashlib.sha256(b"".join(p.read_bytes() for p in sorted(Path(__file__).parent.glob("*.py")))).hexdigest()


def explain(exc, port) -> dict:
    if exc is None:
        return {"ok": True, "port": port}
    code = {errno.EADDRINUSE: "busy", errno.EACCES: "permission"}.get(exc.errno, "other")
    text = {"busy": f"Another program is using port {port}.",
            "permission": f"Linux doesn't let mchoster use port {port} yet."}.get(code, str(exc))
    return {"ok": False, "port": port, "code": code, "error": text}


class Router:
    def __init__(self):
        self.state = None
        self.mtime = None
        self.java, self.caddy = Java(), Caddy(ROOT)
        self.bedrock: dict[int, Bedrock] = {}
        self.stopping = asyncio.Event()
        self._written = None

    def read(self) -> bool:
        """True if the site asked for something new."""
        try:
            mtime = STATE.stat().st_mtime_ns
            if mtime == self.mtime:
                return False
            self.state = json.loads(STATE.read_text())
            self.mtime = mtime
            return True
        except (OSError, ValueError) as exc:
            if self.state is None:
                print(f"[router] waiting for the site: {exc}", flush=True)
            return False

    async def apply(self):
        s = self.state
        minecraft, websites = s["mode"] in ("minecraft", "all"), s["mode"] == "all"
        self.java.routes = s["java"] if minecraft else {}
        self.java.names = s.get("java_names")
        self.java.shield, self.java.direct = s.get("tcpshield", False), s.get("java_direct", False)
        await self.java.listen(s["java_port"] if minecraft else None)

        wanted = {r["port"]: r["target"] for r in s["routes"] if r["kind"] == "bedrock"} \
            if minecraft else {}
        for port, relay in list(self.bedrock.items()):
            if wanted.get(port) != relay.target or relay.error:
                self.bedrock.pop(port).stop()
        for port, target in wanted.items():
            if port not in self.bedrock:
                self.bedrock[port] = await Bedrock(port, target).start()

        if websites:
            await self.caddy.apply(s)
        elif self.caddy.running() or self.caddy.error:
            await self.caddy.stop()

    def failing(self) -> bool:
        return bool(self.java.error or self.caddy.error or any(b.error for b in self.bedrock.values())
                    or (self.state["mode"] == "all" and not self.caddy.running()))

    def report(self):
        s = self.state
        out = {"pid": os.getpid(), "files": FILES, "mode": s["mode"], "seen": self.mtime, "java": None, "web": None,
               "bedrock": {str(p): explain(b.error, p) for p, b in self.bedrock.items()},
               "connections": {k: v for k, v in self.java.open.items() if v}}
        if s["mode"] in ("minecraft", "all"):
            out["java"] = explain(self.java.error, s["java_port"])
        if s["mode"] == "all":
            c = self.caddy
            out["web"] = {"ok": c.running() and not c.error and not c.phase, "phase": c.phase,
                          "error": c.error, "code": c.code, "certificates": c.certificates(),
                          "certificate_errors": c.cert_errors}
        out["at"] = int(time.time())
        tmp = STATUS.with_suffix(".tmp")
        tmp.write_text(json.dumps(out))
        tmp.replace(STATUS)

    async def heartbeat(self):
        while True:                      # its own task: a download must not look like a crash
            if self.state:
                for relay in self.bedrock.values():
                    relay.sweep()
                self.report()
            await asyncio.sleep(2)

    async def run(self):
        beat = asyncio.create_task(self.heartbeat())
        last = 0.0
        while not self.stopping.is_set():
            changed = self.read()
            if self.state and (changed or (self.failing() and time.monotonic() - last > RETRY)):
                try:
                    await self.apply()
                except Exception as exc:        # a bad route must not take the rest down
                    print(f"[router] {exc!r}", flush=True)
                last = time.monotonic()
                self.report()
            try:
                await asyncio.wait_for(self.stopping.wait(), 0.5)
            except asyncio.TimeoutError:
                pass
        beat.cancel()
        await self.caddy.stop()
        shutil.rmtree(self.caddy._dir, ignore_errors=True)
        STATUS.unlink(missing_ok=True)


async def main():
    router = Router()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        loop.add_signal_handler(sig, router.stopping.set)
    print(f"[router] started, following {STATE}", flush=True)
    await router.run()
    print("[router] stopped", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
