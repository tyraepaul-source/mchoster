"""The router: Minecraft handshakes, relaying, and the generated web config."""
import asyncio
import json
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "router"))
import minecraft as mc
import web

WEB = dict(http_port=80, https_port=443, max_upload_mb=10, timeout=60, compress=True, hsts=False,
           http3=True, cloudflare=True, redirect_https=True, blocked=[], access_log=False, email="")


def hello(host, state=1):
    raw = host.encode()
    body = mc.varint(0) + mc.varint(767) + mc.varint(len(raw)) + raw + struct.pack(">H", 25565) \
        + mc.varint(state)
    return mc.varint(len(body)) + body


def route(host, **kw):
    return {"kind": "http", "host": host, "path": "", "target": "http://10.0.0.1:80", "tls": "auto",
            "options": {}, **kw}


class Handshake(unittest.TestCase):
    def test_reads_the_name(self):
        for sent in ("Play.Example.com", "play.example.com.", "play.example.com\0FML3\0",
                     "play.example.com?forge=0", "play.example.com.?a=1\0FML3\0"):
            self.assertEqual(mc.parse_handshake(hello(sent)[1:])[1], "play.example.com")

    def test_refuses_nonsense(self):
        for body in (b"", b"\xff" * 9, b"\x00\x01\x7fabc", b"\x05" + hello("a.b")[2:]):
            with self.assertRaises(mc.BadPacket):
                mc.parse_handshake(body)

    def test_exact_then_wildcard_then_rest(self):
        routes = {"a.x.com": 1, "*.x.com": 2, "*": 3}
        self.assertEqual([mc.find(routes, h) for h in ("a.x.com", "b.x.com", "c.d.x.com", "y.com")],
                         [1, 2, 2, 3])
        self.assertIsNone(mc.find({"a.com": 1}, "b.com"))


class Relay(unittest.IsolatedAsyncioTestCase):
    async def test_java(self):
        async def server(r, w):
            w.write(b"got:" + await r.read(99))
            await w.drain()
            w.close()
        up = await asyncio.start_server(server, "127.0.0.1", 0)
        java = mc.Java()
        java.routes = {"on.x.com": {"target": f"127.0.0.1:{up.sockets[0].getsockname()[1]}", "name": "On"},
                       "off.x.com": {"target": "127.0.0.1:1", "name": "Off"}}
        front = await asyncio.start_server(java._client, "127.0.0.1", 0)

        async def ask(host):
            r, w = await asyncio.open_connection(*front.sockets[0].getsockname())
            w.write(hello(host, 2))
            data = await asyncio.wait_for(r.read(999), 5)
            w.close()
            return data
        self.assertEqual(await ask("on.x.com"), b"got:" + hello("on.x.com", 2))
        self.assertIn(b"Off isn't running", await ask("off.x.com"))
        self.assertIn(b"recognise", await ask("else.com"))
        up.close()
        front.close()


class Lost(unittest.IsolatedAsyncioTestCase):
    async def test_a_deleted_servers_address_is_not_everything_else(self):
        java = mc.Java()
        java.names = r"[^.]+\-[^.]+\.play\.x\.com"
        java.routes = {name: {"target": "127.0.0.1:1", "name": label} for name, label in
                       (("*", "Rest"), ("a-on.play.x.com", "On"), ("*.old.play.x.com", "Old"))}
        front = await asyncio.start_server(java._client, "127.0.0.1", 0)
        for host, want in (("a-on.play.x.com", b"On isn't"), ("a-gone.play.x.com", b"no server at"),
                           ("play.x.com", b"Rest isn't"), ("10.0.0.1", b"Rest isn't"),
                           ("x.a-gone.play.x.com", b"Rest isn't"), ("b-c.old.play.x.com", b"Old isn't")):
            for state in (1, 2):
                r, w = await asyncio.open_connection(*front.sockets[0].getsockname())
                w.write(hello(host, state) + b"\1\0")
                self.assertIn(want, await asyncio.wait_for(r.read(999), 5), host)
                w.close()
        front.close()
        self.assertEqual(len(java._lost), 4)


class Shield(unittest.IsolatedAsyncioTestCase):
    async def ask(self, sent, peer="198.178.119.9", proxy=False, direct=False):
        """What a backend receives when `peer` sends this."""
        got = asyncio.get_running_loop().create_future()

        async def server(r, w):
            got.set_result(await r.read(999))
            w.close()
        up = await asyncio.start_server(server, "127.0.0.1", 0)
        java = mc.Java()
        java.shield, java.direct = True, direct
        java.routes = {"a.x.com": {"target": f"127.0.0.1:{up.sockets[0].getsockname()[1]}", "name": "A",
                                   "proxy": proxy}}

        class Writer:
            def __init__(self, w):
                self.w = w

            def get_extra_info(self, key):
                return (peer, 5) if key == "peername" else self.w.get_extra_info(key)

            def __getattr__(self, key):
                return getattr(self.w, key)
        front = await asyncio.start_server(lambda r, w: java._client(r, Writer(w)), "127.0.0.1", 0)
        r, w = await asyncio.open_connection(*front.sockets[0].getsockname())
        w.write(sent)
        done, _ = await asyncio.wait([got], timeout=1)
        w.close()
        up.close()
        front.close()
        return got.result() if done else None

    async def test_player_details_are_unpacked(self):
        for extra in ("", "\0FML3\0"):
            sent = hello("a.x.com///8.8.4.4:555///1700000000///c2ln" + extra)
            self.assertEqual(await self.ask(sent), hello("a.x.com" + extra))
        got = await self.ask(hello("a.x.com///8.8.4.4:555///1///s"), proxy=True)
        self.assertEqual(got[16:20], bytes([8, 8, 4, 4]))

    async def test_proxy_header(self):
        head = mc.proxy_header(("8.8.4.4", 555), ("1.1.1.1", 25565))
        self.assertEqual(await self.ask(head + hello("a.x.com")), hello("a.x.com"))
        got = await self.ask(head + hello("a.x.com"), proxy=True)
        self.assertEqual(got[16:20], bytes([8, 8, 4, 4]))

    async def test_only_tcpshield_and_home(self):
        self.assertIsNone(await self.ask(hello("a.x.com"), peer="9.9.9.9"))
        self.assertEqual(await self.ask(hello("a.x.com"), peer="192.168.0.5"), hello("a.x.com"))
        self.assertEqual(await self.ask(hello("a.x.com"), peer="9.9.9.9", direct=True), hello("a.x.com"))
        self.assertIsNone(await self.ask(hello("a.x.com///8.8.4.4:5///1///s"), peer="9.9.9.9", direct=True))
        # someone at home can't pretend to be TCPShield
        self.assertIsNone(await self.ask(hello("a.x.com///8.8.4.4:5///1///s"), peer="192.168.0.5"))


    async def test_tcpshields_own_ping_shows_no_particular_server(self):
        own = "///127.0.0.1:25565///1///s"
        self.assertEqual(await self.ask(hello("a.x.com" + own)), hello("a.x.com"))      # just this one
        for routes, host in (({"*": 1}, "x.com"), ({"a.x.com": 1, "x.com": 1}, "x.com"),
                             ({"*.x.com": 1}, "b.x.com")):
            self.assertTrue(mc.shared(routes, host))
        java = mc.Java()
        java.shield = True
        java.routes = {"*": {"target": "127.0.0.1:1", "name": "Secret name"}}
        real, mc.TCPSHIELD = mc.TCPSHIELD, [mc.ipaddress.ip_network("127.0.0.1")]
        self.addCleanup(setattr, mc, "TCPSHIELD", real)
        front = await asyncio.start_server(java._client, "127.0.0.1", 0)
        for sent, want in ((hello("x.com" + own), b"Join to play"),
                           (hello("x.com" + own, 2), b"Secret name"),
                           (hello("x.com///8.8.4.4:5///1///s"), b"Secret name")):
            r, w = await asyncio.open_connection(*front.sockets[0].getsockname())
            w.write(sent + b"\1\0")
            self.assertIn(want, await asyncio.wait_for(r.read(999), 5))
            w.close()
        front.close()


class Config(unittest.TestCase):
    def build(self, *routes, **changes):
        return web.build({"web": {**WEB, **changes}, "routes": list(routes)}, "/s", "/l", "/d")

    def servers(self, *routes, **changes):
        return self.build(*routes, **changes)["apps"]["http"]["servers"]

    def test_order_and_404(self):
        got = self.servers(route("*"), route("*.b.com"), route("a.b.com"), route("a.b.com", path="/x"))
        hosts = [r["match"][0] if "match" in r else None for r in got["https"]["routes"]]
        self.assertEqual(hosts[:4], [{"host": ["a.b.com"], "path": ["/x", "/x/*"]}, {"host": ["a.b.com"]},
                                     {"host": ["*.b.com"]}, None])
        last = self.servers(route("a.com"))["https"]["routes"][-1]
        self.assertEqual(last["handle"][0]["status_code"], 404)

    def test_no_redirect_loop_with_cloudflare_flexible(self):
        rule = self.servers(route("a.com"))["http"]["routes"][0]["match"][0]
        self.assertEqual(rule["host"], ["a.com"])
        self.assertEqual(rule["not"][0]["header"], {"X-Forwarded-Proto": ["https"]})
        plain = self.servers(route("a.com", tls="off"))["http"]["routes"]
        self.assertNotIn("not", plain[0]["match"][0])

    def test_placeholders_in_options_stay_text(self):
        text = json.dumps(self.build(route("a.com", options={"request_headers": [["X", "{env.HOME}"]]})))
        self.assertNotIn('"{env.HOME}', text)

    def test_streaming_still_notices_visitors_leaving(self):
        text = json.dumps(self.build(route("a.com", options={"stream": True})))
        self.assertIn('"flush_interval": 1000000', text)


if __name__ == "__main__":
    unittest.main()
