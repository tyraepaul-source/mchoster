"""Minecraft routing.

Java clients send the address the player typed in their first packet, so any
number of servers can share one port and be told apart by name. Bedrock clients
never send it, so every Bedrock route needs a UDP port of its own.
"""
import asyncio
import ipaddress
import json
import re
import time
from collections import Counter

HANDSHAKE_LIMIT = 4096      # bytes; real ones are well under 1 KB
HANDSHAKE_TIMEOUT = 10
PER_VISITOR = 40            # connections, or Bedrock sessions, per address
TOTAL = 2000
BEDROCK_IDLE = 60

# https://tcpshield.com/v4/ - only these may tell us who a player really is
TCPSHIELD = [ipaddress.ip_network(n) for n in ("198.178.119.0/24", "104.234.6.0/25")]
PREVIEW = "Minecraft server on mchoster\nJoin to play"
NOBODYS = "There is no server at this address.\nCopy it again from the server's page."
PROXY_V2 = b"\r\n\r\n\x00\r\nQUIT\n"


class BadPacket(Exception):
    pass


async def _varint(reader) -> tuple[int, bytes]:
    value, raw = 0, b""
    for shift in range(0, 35, 7):
        byte = await reader.readexactly(1)
        raw += byte
        value |= (byte[0] & 0x7F) << shift
        if not byte[0] & 0x80:
            return value, raw
    raise BadPacket


async def _packet(reader) -> tuple[bytes, bytes]:
    """(content, exact bytes received)"""
    size, head = await _varint(reader)
    if not 0 < size <= HANDSHAKE_LIMIT:
        raise BadPacket
    body = await reader.readexactly(size)
    return body, head + body


def _take_varint(data: bytes, at: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 35, 7):
        if at >= len(data):
            raise BadPacket
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, at
    raise BadPacket


def varint(n: int) -> bytes:
    out = b""
    n &= 0xFFFFFFFF
    while True:
        out += bytes([n & 0x7F | (0x80 if n > 0x7F else 0)])
        n >>= 7
        if not n:
            return out


def _string_packet(pid: int, text: str) -> bytes:
    raw = text.encode()
    body = varint(pid) + varint(len(raw)) + raw
    return varint(len(body)) + body


def parse_handshake(body: bytes) -> tuple[int, str, int]:
    """(protocol, hostname, next state). The name may carry extra data after a
    NUL (Forge does this) or a question mark and a trailing dot (from SRV records)."""
    pid, at = _take_varint(body, 0)
    protocol, at = _take_varint(body, at)
    size, at = _take_varint(body, at)
    name = body[at:at + size]
    if pid != 0 or len(name) != size:
        raise BadPacket
    state, _ = _take_varint(body, at + size + 2)
    if state not in (1, 2, 3):
        raise BadPacket
    # CurseForge's own "vanilla" client sends play.example.com?forge=0.
    host = re.split(r"[\0?]", name.decode("utf-8", "replace").strip())[0].strip().rstrip(".").lower()
    return protocol, host, state


def unshield(body: bytes) -> tuple[bytes, tuple | None]:
    """TCPShield turns the name into name///player:port///time///signature (with
    Forge's part still at the end). Returns the packet as the player sent it,
    and the player's address."""
    _, at = _take_varint(body, 0)
    _, at = _take_varint(body, at)
    size, start = _take_varint(body, at)
    name, nul, extra = body[start:start + size].partition(b"\0")
    parts = name.split(b"///")
    if len(parts) != 4:
        return body, None
    try:
        ip, port = parts[1].decode().rsplit(":", 1)
        player = (str(ipaddress.ip_address(ip.strip("[]"))), int(port))
    except ValueError as exc:
        raise BadPacket from exc
    clean = parts[0] + nul + extra
    return body[:at] + varint(len(clean)) + clean + body[start + size:], player


async def read_proxy_header(reader) -> tuple | None:
    """The rest of a PROXY protocol v2 header, after its first two bytes."""
    if await reader.readexactly(10) != PROXY_V2[2:]:
        raise BadPacket
    kind, family, size = (head := await reader.readexactly(4))[0], head[1], \
        int.from_bytes(head[2:], "big")
    if kind >> 4 != 2 or size > 1024:
        raise BadPacket
    data = await reader.readexactly(size)
    length = {1: 4, 2: 16}.get(family >> 4)
    if kind & 15 != 1 or not length or size < 2 * length + 4:
        return None                    # a health check, says nothing about a player
    return str(ipaddress.ip_address(data[:length])), \
        int.from_bytes(data[2 * length:2 * length + 2], "big")


def find(routes: dict, host: str):
    """Exact name first, then the closest wildcard, then "everything else"."""
    if host in routes:
        return routes[host]
    rest = host
    while "." in rest:
        rest = rest.split(".", 1)[1]
        if "*." + rest in routes:
            return routes["*." + rest]
    return routes.get("*")


def shared(routes: dict, host: str) -> bool:
    """Whether what this name shows would be shown for other servers too."""
    return host not in routes or any(name.endswith("." + host) for name in routes)


def proxy_header(peer, local) -> bytes:
    """PROXY protocol v2, for backends that are set up to read it."""
    src, dst = ipaddress.ip_address(peer[0]), ipaddress.ip_address(local[0])
    src, dst = (getattr(a, "ipv4_mapped", None) or a for a in (src, dst))
    if src.version != dst.version:       # a header holds one kind; ours is the less useful one
        dst = ipaddress.ip_address("127.0.0.1" if src.version == 4 else "::1")
    addr = src.packed + dst.packed + peer[1].to_bytes(2, "big") + local[1].to_bytes(2, "big")
    family = b"\x11" if src.version == 4 else b"\x21"
    return b"\r\n\r\n\x00\r\nQUIT\n\x21" + family + len(addr).to_bytes(2, "big") + addr


class _Pushed:
    """A reader with a few bytes put back in front."""

    def __init__(self, first, reader):
        self.first, self.reader = first, reader

    async def readexactly(self, n):
        out, self.first = self.first[:n], self.first[n:]
        return out + (await self.reader.readexactly(n - len(out)) if len(out) < n else b"")


async def _pipe(reader, writer):
    while data := await reader.read(1 << 16):
        writer.write(data)
        await writer.drain()


def split_target(target: str) -> tuple[str, int]:
    host, port = target.rsplit(":", 1)
    return host.strip("[]"), int(port)


class Java:
    def __init__(self):
        self.routes: dict[str, dict] = {}
        self.shield = False          # players come through TCPShield
        self.direct = False          # ... but may also join without it
        self.names = None            # what servers' addresses look like
        self._lost: set = set()      # names that led nowhere, already in the log
        self.port = None
        self.error = None
        self.open = Counter()        # by route name, for the status page
        self._visitors = Counter()
        self._server = None

    async def listen(self, port):
        """Open, move or (None) close the port. Players already on stay on."""
        if port == self.port and self._server:
            return
        if self._server:
            self._server.close()
            self._server = None
        self.port, self.error = port, None
        if port:
            try:
                self._server = await asyncio.start_server(self._client, None, port, backlog=256)
            except OSError as exc:
                self.error = exc

    async def _client(self, reader, writer):
        peer = writer.get_extra_info("peername")
        addr = ipaddress.ip_address(peer[0].split("%")[0])
        addr = getattr(addr, "ipv4_mapped", None) or addr
        ip = str(addr)
        shielded = self.shield and any(addr in net for net in TCPSHIELD)
        if self.shield and not self.direct and not shielded and not addr.is_private:
            writer.close()
            return
        # Everyone behind TCPShield shares a few addresses, so those only count in total.
        if (not shielded and self._visitors[ip] >= PER_VISITOR) or self._visitors.total() >= TOTAL:
            writer.close()
            return
        self._visitors[ip] += 1
        try:
            await self._serve(reader, writer, (ip, peer[1]), shielded)
        except (BadPacket, OSError, EOFError, asyncio.TimeoutError):
            pass
        finally:
            self._visitors[ip] -= 1
            if not self._visitors[ip]:
                del self._visitors[ip]
            writer.close()

    async def _serve(self, reader, writer, player, shielded):
        async with asyncio.timeout(HANDSHAKE_TIMEOUT):
            if shielded:
                first = await reader.readexactly(2)
                if first == PROXY_V2[:2]:
                    player = await read_proxy_header(reader) or player
                    body, raw = await _packet(reader)
                else:
                    body, raw = await _packet(_Pushed(first, reader))
                body, real = unshield(body)
                raw, player = varint(len(body)) + body, real or player
            else:
                body, raw = await _packet(reader)
        protocol, host, state = parse_handshake(body)
        # The site's own test, which must not end up at a catch-all.
        route = None if host.startswith("mchoster-check-") else find(self.routes, host)
        if not route:
            return await self._answer(reader, writer, protocol, state,
                                      "We don't recognise this address yet.")
        # TCPShield never passes on a player's server list ping. It asks by itself
        # and shows the one answer for every address under the domain, so that
        # answer must not be any single server's.
        if shielded and state == 1 and ipaddress.ip_address(player[0]).is_loopback \
                and shared(self.routes, host):
            return await self._answer(reader, writer, protocol, state, PREVIEW, "mchoster")
        if route is self.routes.get("*") and host != "*":
            nobodys = bool(self.names and re.fullmatch(self.names, host))
            if state != 1:
                self._note(host, "was told so" if nobodys else f"went to {route['target']}")
            # A deleted or renamed server's address. "Everything else" is another
            # server, which would only complain about the player's version or mods.
            if nobodys:
                return await self._answer(reader, writer, protocol, state, NOBODYS)
        try:
            async with asyncio.timeout(5):
                up_reader, up_writer = await asyncio.open_connection(*split_target(route["target"]))
        except (OSError, asyncio.TimeoutError):
            return await self._answer(reader, writer, protocol, state,
                                      route.get("note") or f"{route['name']} isn't running right now.")
        name = route["name"]
        self.open[name] += 1
        try:
            if route.get("proxy"):
                up_writer.write(proxy_header(player, writer.get_extra_info("sockname")))
            up_writer.write(raw)
            tasks = [asyncio.create_task(_pipe(reader, up_writer)),
                     asyncio.create_task(_pipe(up_reader, writer))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                # Let the last bytes out, such as a kick message.
                async with asyncio.timeout(2):
                    await writer.drain()
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self.open[name] -= 1
            up_writer.close()

    def _note(self, host, what):
        """For whoever wonders why somebody ended up on the wrong server."""
        if host not in self._lost and len(self._lost) < 500:
            self._lost.add(host)
            print(f"[router] {time.strftime('%F %T')} a player used {host[:100]!r}, which is no server's "
                  f"address, and {what}", flush=True)

    async def _answer(self, reader, writer, protocol, state, text, version="offline"):
        """Show a message in the server list, or on the disconnect screen."""
        async with asyncio.timeout(HANDSHAKE_TIMEOUT):
            if state != 1:
                writer.write(_string_packet(0, json.dumps({"text": text})))
                return await writer.drain()
            await _packet(reader)
            writer.write(_string_packet(0, json.dumps({
                "version": {"name": version, "protocol": protocol},
                "players": {"max": 0, "online": 0}, "description": {"text": text}})))
            await writer.drain()
            _, ping = await _packet(reader)
            writer.write(ping)
            await writer.drain()


class _Upstream(asyncio.DatagramProtocol):
    def __init__(self, relay, visitor):
        self.relay, self.visitor = relay, visitor

    def datagram_received(self, data, addr):
        if self.relay.transport:
            self.relay.transport.sendto(data, self.visitor)

    def error_received(self, exc):
        pass                          # target is down; the session just times out


class Bedrock(asyncio.DatagramProtocol):
    """One public UDP port, relayed to one server."""

    def __init__(self, port, target):
        self.port, self.target = port, target
        self.transport = None
        self.error = None
        self.sessions: dict = {}      # visitor -> [upstream transport, last seen]
        self._waiting: dict = {}      # visitor -> packets held while it opens
        self._visitors = Counter()

    async def start(self):
        loop = asyncio.get_running_loop()
        try:
            await loop.create_datagram_endpoint(lambda: self, ("0.0.0.0", self.port))
        except OSError as exc:
            self.error = exc
        return self

    def stop(self):
        for visitor in list(self.sessions):
            self._drop(visitor)
        if self.transport:
            self.transport.close()
            self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def error_received(self, exc):
        pass

    def datagram_received(self, data, visitor):
        if session := self.sessions.get(visitor):
            session[1] = time.monotonic()
            session[0].sendto(data)
        elif visitor in self._waiting:
            if len(self._waiting[visitor]) < 16:
                self._waiting[visitor].append(data)
        elif self._visitors[visitor[0]] < PER_VISITOR and self._visitors.total() < TOTAL:
            self._visitors[visitor[0]] += 1
            self._waiting[visitor] = [data]
            asyncio.get_running_loop().create_task(self._open(visitor))

    async def _open(self, visitor):
        try:
            async with asyncio.timeout(5):
                transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                    lambda: _Upstream(self, visitor), remote_addr=split_target(self.target))
        except (OSError, asyncio.TimeoutError):
            self._waiting.pop(visitor, None)
            self._forget(visitor)
            return
        self.sessions[visitor] = [transport, time.monotonic()]
        for data in self._waiting.pop(visitor):
            transport.sendto(data)

    def _forget(self, visitor):
        self._visitors[visitor[0]] -= 1
        if not self._visitors[visitor[0]]:
            del self._visitors[visitor[0]]

    def _drop(self, visitor):
        self.sessions.pop(visitor)[0].close()
        self._forget(visitor)

    def sweep(self):
        cutoff = time.monotonic() - BEDROCK_IDLE
        for visitor in [v for v, s in self.sessions.items() if s[1] < cutoff]:
            self._drop(visitor)
