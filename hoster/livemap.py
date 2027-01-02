"""Where the players of a server are right now, for the live map on its public page.

Minecraft is asked through its own remote console (RCON): what goes through the normal one
ends up in the server's log, a few lines per player each time. Its port stays inside the
server's container, and only somebody who can read the server's files learns the password.
The server is only asked while somebody looks at the map.
"""
import re
import secrets
import select
import struct
import threading
import time

import presets
import safefs

FRESH = 1.5                      # seconds an answer is good for
IDLE = 45                        # without visitors, until the connection is closed
PATIENCE = 6                     # for one answer
PORT = 25575
OURS = "mchoster-"               # how a password that was made here begins
EVERYONE = "@a[gamemode=!spectator]"       # spectators are usually admins who don't want to be noticed
ASK = tuple(f"execute as {EVERYONE} run data get entity @s {what}" for what in ("Pos", "Dimension", "UUID"))
SAID = re.compile(r"(.*?) has the following entity data: (\[[^\]]*\]|\"[^\"]*\"|-?[\d.]+[a-zA-Z]?)", re.S)
LISTED = re.compile(r"([^\s,:()]{1,40}) \(([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\)")
# If a player's data doesn't say which world they are in. A distance only counts within one.
INSIDE = {world: f"execute in {world} as {EVERYONE[:-1]},distance=0..] run data get entity @s UUID"
          for world in ("minecraft:overworld", "minecraft:the_nether", "minecraft:the_end")}
WORLDS = {"0": "minecraft:overworld", "-1": "minecraft:the_nether", "1": "minecraft:the_end"}

_lock = threading.Lock()
_rooms: dict[str, "Room"] = {}


class Lost(Exception):
    pass


def able(rec, backend) -> bool:
    """Bedrock has nothing like it, and Folia and Minecraft before 1.13 lack the command that tells."""
    version = presets._vkey(rec["spec"].get("version") or "")
    return rec["spec"]["preset"] not in ("bedrock", "folia") and hasattr(backend, "wire") and (not version or version >= [1, 13])


def before_start(rec, backend) -> tuple[dict, dict | None]:
    """(what has to be in server.properties, how to reach the remote console). An owner who
    uses it themselves keeps their port and password."""
    now = presets.parse_properties(safefs.read_text(rec["datadir"], "server.properties"))
    password, on = now.get("rcon.password") or "", now.get("enable-rcon") == "true"
    if not (rec.get("live_map") and able(rec, backend)):
        return ({"enable-rcon": "false", "rcon.password": ""} if password.startswith(OURS) else {}), None
    port = now.get("rcon.port") or ""
    port = int(port) if re.fullmatch(r"\d{1,5}", port) and 0 < int(port) < 65536 and port != now.get("server-port") else PORT
    if not (on and password):
        password = OURS + secrets.token_hex(16)
    return {"enable-rcon": "true", "rcon.port": port, "rcon.password": password}, {"port": port, "password": password}


class Wire:
    """A connection to the remote console."""

    def __init__(self, proc, password):
        self.proc, self.n = proc, 1
        try:
            if self.exchange(3, password)[0] != self.n:
                raise Lost("the remote console refused the password")
        except BaseException:
            self.close()
            raise

    def _get(self, size, end) -> bytes:
        out = b""
        while len(out) < size:
            left = end - time.monotonic()
            if left <= 0 or not select.select([self.proc.stdout], [], [], left)[0]:
                raise Lost("the remote console doesn't answer")
            if not (part := self.proc.stdout.read(size - len(out))):
                raise Lost("the remote console hung up")
            out += part
        return out

    def _put(self, kind, text):
        body = struct.pack("<ii", self.n, kind) + text.encode() + b"\0\0"
        try:
            self.proc.stdin.write(struct.pack("<i", len(body)) + body)
        except OSError as exc:
            raise Lost("the remote console hung up") from exc

    def _packet(self, end) -> tuple[int, int, str]:
        size = struct.unpack("<i", self._get(4, end))[0]
        if not 10 <= size <= 1 << 16:
            raise Lost("the remote console makes no sense")
        body = self._get(size, end)
        return (*struct.unpack_from("<ii", body), body[8:-2].decode("utf-8", "replace"))

    def exchange(self, kind, text) -> tuple[int, str]:
        self.n += 1
        end = time.monotonic() + PATIENCE
        self._put(kind, text)
        number, _, out = self._packet(end)
        if kind == 2 and len(out) >= 4096:
            # There may be more. Something it doesn't know is answered last, and must not be sent
            # earlier: Minecraft drops what arrives together with something else.
            asked = self.n
            self.n += 1
            self._put(99, "")
            while (packet := self._packet(end))[0] == asked:
                out += packet[2]
        return number, out

    def ask(self, command) -> str:
        return self.exchange(2, command)[1]

    def close(self):
        for end in (self.proc.stdin, self.proc.stdout):
            try:
                end.close()
            except OSError:
                pass
        self.proc.kill()
        self.proc.wait()


def read(places, worlds, ids, listed, inside=None) -> list[dict] | None:
    """What the answers say. None if it isn't clear who is in which world: then `inside` is
    needed, the answers to INSIDE."""
    rows = [SAID.findall(text) for text in (places, worlds, ids)]
    who = [[label for label, _ in r] for r in rows]
    if inside:
        there = {said: world for world, text in inside.items() for said in SAID.findall(text)}
        if who[0] != who[2]:                        # somebody came or went in between
            return None
        rows[1] = [(label, there.get((label, uuid), "?")) for label, uuid in rows[2]]
    elif who[0] != who[1]:
        return None
    names, out = {uuid.replace("-", "").lower(): name for name, uuid in LISTED.findall(listed)}, []
    for i, (label, place) in enumerate(rows[0]):
        numbers = re.findall(r"-?\d+(?:\.\d+)?(?:[eE]-?\d+)?", place)
        if len(numbers) != 3:
            continue
        name = None
        if who[2] == who[0]:                        # since 1.16; the label may have a rank or a team in it
            number = re.findall(r"-?\d+", rows[2][i][1].partition(";")[2])
            if len(number) == 4:
                name = names.get("".join(f"{int(n) & 0xffffffff:08x}" for n in number))
        world = rows[1][i][1].strip('"')
        x, y, z = (float(n) for n in numbers)
        if max(abs(x), abs(y), abs(z)) < 4e7:
            out.append({"name": (name or label.strip())[:60], "x": round(x, 1), "y": round(y, 1), "z": round(z, 1), "world": WORLDS.get(world, world)[:100]})
    return out


class Room:
    """The connection to one server, and what it said last."""

    def __init__(self):
        self.lock, self.wire, self.start = threading.Lock(), None, None
        self.at = self.asked = 0.0
        self.last = {"state": "waiting", "players": []}

    def hang_up(self):
        if self.wire:
            self.wire.close()
            self.wire = None

    def look(self, rec, backend):
        if self.start != rec.get("started_at"):     # another run of the server
            self.hang_up()
            self.start = rec.get("started_at")
        try:
            if not self.wire:
                self.wire = Wire(backend.wire(rec, rec["rcon"]["port"]), rec["rcon"]["password"])
            own = "minecraft:" if rec["spec"]["preset"] == "paper" else ""      # plugins replace some
            for _ in range(3):
                said = [*(self.wire.ask(own + a) for a in ASK), self.wire.ask(f"{own}list uuids")]
                found = read(*said)
                if found is None:
                    found = read(*said, {world: self.wire.ask(own + a) for world, a in INSIDE.items()})
                if found is not None:
                    self.last = {"state": "live", "players": found}
                    return
        except (Lost, OSError, struct.error):
            self.hang_up()
            self.last = {"state": "waiting", "players": []}


def now(rec, backend) -> dict:
    """{"state", "players"}. live, waiting: no answer yet, off: the server isn't running,
    restart: it has to be restarted once before it tells, unable: it never will."""
    if not able(rec, backend):                      # it was moved to Folia since
        return {"state": "unable", "players": []}
    if rec["status"] != "running":
        return {"state": "off", "players": []}
    if not rec.get("rcon"):
        return {"state": "restart", "players": []}
    with _lock:
        room = _rooms.setdefault(rec["id"], Room())
    room.asked = time.monotonic()
    # Never more than one question at a time, however many want to know.
    if time.monotonic() - room.at > FRESH and room.lock.acquire(blocking=False):
        try:
            room.look(rec, backend)
            room.at = time.monotonic()
        finally:
            room.lock.release()
    return room.last


def tidy(servers):
    """Close the connections nobody needs any more."""
    with _lock:
        rooms = list(_rooms.items())
    for sid, room in rooms:
        rec = servers.get(sid)
        if rec and rec["status"] == "running" and rec.get("live_map") and time.monotonic() - room.asked < IDLE:
            continue
        with room.lock:
            room.hang_up()
        with _lock:
            _rooms.pop(sid, None)


def run(servers, log):
    while True:
        time.sleep(10)
        try:
            tidy(servers)
        except Exception as exc:                    # never the end of it
            log(f"live maps: {exc!r}")
