"""Tests of the local Play Shell and room service behind `mioti preview`. Run python3 -B -m unittest -v.

With jsonschema installed (CI installs it), every message is also checked against the vendored
protocol schema in protocol/v1. Set MIOTI_REQUIRE_SCHEMA=1 to fail instead of skipping without it.
"""
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
import urllib.request
import zipfile

import mioti

try:
    import jsonschema
    from referencing import Registry, Resource
except ImportError:
    jsonschema = None
    if os.environ.get("MIOTI_REQUIRE_SCHEMA") == "1":
        raise

PROTOCOL = Path(__file__).parent / "protocol" / "v1"


class Schema:
    """Validates against the vendored protocol schema, or does nothing without jsonschema."""

    def __init__(self):
        self.registry = None
        if jsonschema:
            schemas = [json.loads(p.read_text()) for p in PROTOCOL.glob("*.schema.json")]
            self.registry = Registry().with_resources((s["$id"], Resource.from_contents(s)) for s in schemas)

    def check(self, ref, value):
        if self.registry is None:
            return
        validator = jsonschema.Draft202012Validator({"$ref": ref}, registry=self.registry)
        errors = list(validator.iter_errors(value))
        if errors:
            raise AssertionError(f"{ref}: {value!r}: {errors[0].message}")


SCHEMA = Schema()
BRIDGE = "urn:mioti:protocol:v1:bridge#/$defs/"
ROOMS = "urn:mioti:protocol:v1:rooms#/$defs/"


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.platform = mioti.LocalPlatform("ws://127.0.0.1:9/rooms", self.clock)

    def ask(self, kind, payload, player=1, session="s1"):
        outcome, value = self.platform.bridge(player, session, kind, payload)
        if outcome == "ok":
            SCHEMA.check(BRIDGE + "result." + kind, mioti.encode_bytes(value) if kind != "load" else value_for_schema(value))
        else:
            SCHEMA.check(BRIDGE + "error", value)
        return outcome, value

    def test_ready_and_player(self):
        self.assertEqual(self.ask("ready", {}), ("ok", {"protocol": 1, "signedIn": True, "player": {"displayName": "Player 1"}}))
        self.assertEqual(self.ask("player", {}, player=2), ("ok", {"displayName": "Player 2"}))

    def test_saves_strings_bytes_versions_and_quota(self):
        self.assertEqual(self.ask("save", {"slot": 0, "data": "hé"})[1]["sizeBytes"], 3)
        self.assertEqual(self.ask("load", {"slot": 0})[1]["data"], "hé")
        self.ask("save", {"slot": 1, "data": b"\x00\x01"})
        self.assertEqual(self.ask("load", {"slot": 1})[1]["data"], b"\x00\x01")
        self.assertEqual(self.ask("save", {"slot": 0, "data": "x", "expectedVersion": 0}),
                         ("error", {"code": "version_conflict", "message": "The save changed since it was read.",
                                    "currentVersion": 1}))
        self.assertEqual(self.ask("save", {"slot": 0, "data": "x", "expectedVersion": 1})[1]["version"], 2)
        self.assertEqual([m["slot"] for m in self.ask("list", {})[1]], [0, 1])
        self.ask("save", {"slot": 2, "data": "a" * (mioti.SAVE_BYTES - 10)})
        self.assertEqual(self.ask("save", {"slot": 3, "data": "a" * 20})[1]["code"], "quota_exceeded")
        self.assertEqual(self.ask("delete", {"slot": 2}), ("ok", None))
        self.assertEqual(self.ask("load", {"slot": 2}), ("ok", None))
        self.assertEqual(self.ask("load", {"slot": 0}, player=2), ("ok", None))
        for bad in ({"slot": 5}, {"slot": True}, {"slot": "0"}, {}):
            self.assertEqual(self.ask("load", bad)[1]["code"], "invalid")

    def test_scores_rank_ties_and_stop_in_multiplayer(self):
        self.assertTrue(self.ask("score", {"board": "main", "score": 10})[1]["isNewBest"])
        self.assertEqual(self.ask("score", {"board": "main", "score": 5}), ("ok", {"bestScore": 10, "isNewBest": False}))
        self.clock.now += 1
        self.ask("score", {"board": "main", "score": 10}, player=2)
        self.ask("score", {"board": "main", "score": 3}, player=3)
        rows = self.ask("leaderboard", {"board": "main", "limit": 10})[1]
        self.assertEqual([(r["rank"], r["displayName"]) for r in rows],
                         [(1, "Player 1"), (1, "Player 2"), (3, "Player 3")])
        self.assertEqual(len(self.ask("leaderboard", {"board": "main", "limit": 2})[1]), 2)
        self.assertEqual(self.ask("leaderboard", {"board": "main", "limit": 51})[1]["code"], "invalid")
        self.assertEqual(self.ask("score", {"board": "Main", "score": 1})[1]["code"], "invalid")
        self.ask("multiplayer.config", {"version": 1})
        self.assertEqual(self.ask("score", {"board": "main", "score": 99})[1]["code"], "invalid")
        self.assertEqual(self.ask("ready", {})[1]["player"], None)
        self.assertEqual(self.ask("ready", {}, session="s2")[1]["player"], {"displayName": "Player 1"})

    def test_multiplayer_config_and_invites(self):
        self.assertEqual(self.ask("multiplayer.invite", {"code": "ABCDEFG"})[1]["code"], "invalid")
        config = self.ask("multiplayer.config", {"version": 1})[1]
        self.assertEqual(config["signalingUrl"], "ws://127.0.0.1:9/rooms")
        self.assertRegex(config["ticket"], r"^[A-Za-z0-9_-]{32}$")
        self.assertEqual(self.ask("multiplayer.config", {"version": 2})[1]["code"], "invalid")
        self.assertEqual(self.ask("multiplayer.invite", {"code": "ABCDEFG"}), ("ok", {"code": "ABCDEFG"}))
        self.assertEqual(self.ask("multiplayer.invite", {"code": "abc"})[1]["code"], "invalid")
        self.platform.invite("s1", "HJKMNPQ")
        self.assertEqual(self.ask("multiplayer.invite", {}), ("ok", {"code": "HJKMNPQ"}))
        self.assertEqual(self.ask("multiplayer.invite", {}), ("ok", {"code": None}))

    def test_tickets_are_rate_limited_per_player(self):
        for _ in range(mioti.TICKETS_PER_MINUTE):
            self.assertEqual(self.ask("multiplayer.config", {"version": 1})[0], "ok")
        self.assertEqual(self.ask("multiplayer.config", {"version": 1})[1]["code"], "rate_limited")
        self.assertEqual(self.ask("multiplayer.config", {"version": 1}, player=2)[0], "ok")
        self.clock.now += 61
        self.assertEqual(self.ask("multiplayer.config", {"version": 1})[0], "ok")

    def test_share_invite_link_and_input_mode(self):
        self.assertEqual(self.ask("multiplayer.share", {})[1]["code"], "invalid")
        self.ask("multiplayer.config", {"version": 1})
        self.assertEqual(self.ask("multiplayer.share", {})[1]["code"], "invalid")
        self.ask("multiplayer.invite", {"code": "ABCDEFG"})
        self.assertEqual(self.ask("multiplayer.share", {}), ("ok", None))
        self.assertEqual(self.ask("multiplayer.share", {"url": "x"})[1]["code"], "invalid")
        self.assertEqual(self.ask("multiplayer.inviteLink", {}), ("ok", {"url": None}))
        for mode in ("kbm", "gamepad", "touch", "kbm"):
            self.assertEqual(self.ask("input.mode", {"mode": mode}), ("ok", None))
        self.assertEqual(self.ask("input.mode", {"mode": "kbm"})[1]["code"], "rate_limited")
        self.clock.now += 1
        self.assertEqual(self.ask("input.mode", {"mode": "touch"}), ("ok", None))
        self.assertEqual(self.ask("input.mode", {"mode": "mouse"})[1]["code"], "invalid")
        self.assertEqual(self.ask("input.mode", {})[1]["code"], "invalid")

    def test_unknown_request(self):
        self.assertEqual(self.ask("teleport", {})[1]["code"], "invalid")


def value_for_schema(value):
    # The schema's saveData is a string or an ArrayBuffer (x-mioti-binary): check bytes as a string.
    if isinstance(value, dict) and isinstance(value.get("data"), bytes):
        return {**value, "data": ""}
    return value


class Peer:
    def __init__(self, platform):
        self.platform, self.inbox, self.conn = platform, [], object()
        platform.connect(self.conn, self.deliver)
        self.open = True

    def deliver(self, message):
        SCHEMA.check(ROOMS + "serverMessage", message)
        self.inbox.append(message)
        return True

    def send(self, message):
        text = message if isinstance(message, str) else json.dumps(message)
        self.open = self.platform.receive(self.conn, text)
        return self.open

    def last(self):
        """The last message that isn't a roster."""
        return [m for m in self.inbox if m["type"] != "roster"][-1]

    def roster(self):
        """The last roster, as (id, name) pairs."""
        seats = [m for m in self.inbox if m["type"] == "roster"][-1]["seats"]
        return [(s["id"], s["name"]) for s in seats]


class RoomTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.platform = mioti.LocalPlatform("ws://127.0.0.1:9/rooms", self.clock)

    def ticket(self, player):
        return self.platform.bridge(player, f"s{player}", "multiplayer.config", {"version": 1})[1]["ticket"]

    def admit(self, player, **message):
        peer = Peer(self.platform)
        message.setdefault("type", "join")
        peer.send({"ticket": self.ticket(player), **message})
        return peer

    def test_create_join_signal_and_lock(self):
        host = self.admit(1, type="create", directFirst=True, public=False)
        room = host.last()
        self.assertEqual((room["type"], room["id"], room["host"], room["locked"]), ("room", "host", True, False))
        guest = self.admit(2, code=" " + room["code"].lower() + " ", directFirst=True)
        self.assertEqual(guest.last()["type"], "room")
        gid = guest.last()["id"]
        self.assertEqual(host.last(), {"type": "guest", "id": gid, "guest": gid, "directFirst": True})
        host.send({"type": "signal", "to": gid, "data": {"type": "offer", "sdp": "x"}})
        self.assertEqual(guest.last(), {"type": "signal", "from": "host", "to": gid, "data": {"type": "offer", "sdp": "x"}})
        guest.send({"type": "signal", "to": "someone", "data": {"type": "answer"}})
        self.assertEqual(host.last()["from"], gid)
        self.assertEqual(host.last()["to"], "host")
        self.assertTrue(host.send({"type": "signal", "to": "nobody", "data": {}}))
        self.assertEqual(host.last(), {"type": "error", "error": "peer_unavailable"})
        host.send({"type": "lock", "locked": True})
        self.assertEqual(host.last(), {"type": "lock", "locked": True})
        late = self.admit(3, code=room["code"])
        self.assertEqual(late.last(), {"type": "error", "error": "locked"})
        self.assertFalse(late.open)
        self.assertFalse(guest.send({"type": "lock", "locked": False}))
        self.assertEqual(guest.last(), {"type": "error", "error": "forbidden"})
        host.send({"type": "ping"})
        self.assertEqual(host.last(), {"type": "pong"})

    def test_admission_errors(self):
        host = self.admit(1, type="create")
        code = host.last()["code"]
        ticket = self.ticket(2)
        first = Peer(self.platform)
        first.send({"type": "join", "ticket": ticket, "code": code})
        reused = Peer(self.platform)
        reused.send({"type": "join", "ticket": ticket, "code": code})
        self.assertEqual(reused.last()["error"], "ticket")
        self.assertEqual(self.admit(1, code=code).last()["error"], "duplicate")
        self.assertEqual(self.admit(3, code="ZZZZZZZ").last()["error"], "not_found")
        self.assertEqual(self.admit(3, code=7).last()["error"], "not_found")
        self.assertEqual(self.admit(3, code=code, resume="short").last()["error"], "resume_denied")
        stale = Peer(self.platform)
        ticket = self.ticket(3)
        self.clock.now += 61
        stale.send({"type": "join", "ticket": ticket, "code": code})
        self.assertEqual(stale.last()["error"], "ticket")
        for player in (3, 4):
            self.assertEqual(self.admit(player, code=code).last()["type"], "room")
        self.assertEqual(self.admit(5, code=code).last()["error"], "full")
        self.assertEqual(first.send({"type": "join", "ticket": self.ticket(2), "code": code}), False)
        self.assertEqual(first.last()["error"], "ticket")
        bad = Peer(self.platform)
        self.assertFalse(bad.send("not json"))
        self.assertEqual(bad.last()["error"], "invalid")
        early = Peer(self.platform)
        self.assertFalse(early.send({"type": "ping"}))
        self.assertEqual(early.last()["error"], "expired")
        big = Peer(self.platform)
        self.assertFalse(big.send(json.dumps({"type": "ping", "pad": "x" * mioti.ROOM_MESSAGE_BYTES})))
        self.assertEqual(big.last()["error"], "invalid")

    def test_six_seats_and_discovery(self):
        host = self.admit(1, type="create", maxPlayers=6, public=True)
        code = host.last()["code"]
        private = self.admit(2, type="create")
        for player in range(2, 7):
            found = self.admit(player, discover=True)
            self.assertEqual(found.last()["code"], code)
        self.assertEqual(self.admit(2, discover=True).last()["error"], "not_found")
        self.assertNotEqual(private.last()["code"], code)

    def test_leaving_resuming_and_closing(self):
        host = self.admit(1, type="create")
        code, host_resume = host.last()["code"], host.last()["resume"]
        guest = self.admit(2, code=code)
        gid, resume = guest.last()["id"], guest.last()["resume"]
        self.platform.disconnect(guest.conn)
        self.assertEqual(host.last(), {"type": "left", "id": gid})
        back = self.admit(2, code=code, resume=resume)
        self.assertEqual(back.last()["id"], gid)
        self.assertEqual(host.last()["type"], "guest")
        self.assertEqual(self.admit(2, code=code, resume=resume).last()["error"], "resume_denied")
        self.platform.disconnect(host.conn)
        self.assertEqual(self.admit(3, code=code).last()["error"], "host_away")
        host = self.admit(1, code=code, resume=host_resume)
        self.assertEqual(host.inbox[0]["id"], "host")
        self.assertEqual(host.last(), {"type": "guest", "id": gid, "guest": gid})
        host.send({"type": "leave"})
        self.assertEqual(back.last(), {"type": "closed"})
        self.assertEqual(self.admit(3, code=code).last()["error"], "not_found")

    def test_rosters_on_join_leave_and_drop(self):
        host = self.admit(1, type="create")
        code = host.last()["code"]
        self.assertEqual(host.roster(), [("host", "Player 1")])
        guest = self.admit(2, code=code)
        gid = guest.last()["id"]
        self.assertEqual(guest.roster(), [("host", "Player 1"), (gid, "Player 2")])
        self.assertEqual(host.roster(), guest.roster())
        third = self.admit(3, code=code)
        self.assertEqual(len(host.roster()), 3)
        self.platform.disconnect(third.conn)
        self.assertEqual(host.roster(), [("host", "Player 1"), (gid, "Player 2")])
        guest.send({"type": "leave"})
        self.assertEqual(host.roster(), [("host", "Player 1")])

    def test_a_held_seat_expires(self):
        host = self.admit(1, type="create")
        code = host.last()["code"]
        self.platform.disconnect(host.conn)
        self.clock.now += mioti.SEAT_HOLD_SECONDS + 1
        self.assertEqual(self.admit(2, code=code).last()["error"], "not_found")

    def test_messages_are_rate_limited(self):
        host = self.admit(1, type="create")
        for _ in range(mioti.ROOM_MESSAGES_PER_MINUTE):
            self.assertTrue(host.send({"type": "ping"}))
        self.assertFalse(host.send({"type": "ping"}))
        self.assertEqual(host.last(), {"type": "error", "error": "limited"})


class ServerTests(unittest.TestCase):
    """The real servers on loopback: the page, the bridge's origin check, and a WebSocket."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "game.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("index.html", "<p>game</p>")
        with contextlib.redirect_stdout(io.StringIO()):
            self.game, self.store, self.platform = mioti.serve(path, 960, 600)
        self.addCleanup(mioti.stop, self.game, self.store)

    def post(self, path, body, origin):
        request = urllib.request.Request(f"http://{self.store.host}{path}", data=json.dumps(body).encode(),
                                         headers={"Origin": origin}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, None

    def test_page_and_bridge(self):
        with urllib.request.urlopen(f"http://{self.store.host}/?player=2", timeout=5) as response:
            page = response.read().decode()
        self.assertIn(f'src="http://{self.game.host}{mioti.PREFIX}index.html"', page)
        self.assertIn(f'sandbox="{mioti.SANDBOX}"', page)
        session = "00000000-0000-4000-8000-000000000000"
        shell = f"http://{self.store.host}"
        status, reply = self.post(f"/bridge?player=2&session={session}",
                                  {"type": "save", "payload": {"slot": 0, "data": {"$bytes": "AAE="}}}, shell)
        self.assertEqual((status, reply["ok"]["sizeBytes"]), (200, 2))
        status, reply = self.post(f"/bridge?player=2&session={session}", {"type": "load", "payload": {"slot": 0}}, shell)
        self.assertEqual(reply["ok"]["data"], {"$bytes": "AAE="})
        # The game's own origin can't call the bridge directly.
        self.assertEqual(self.post(f"/bridge?player=2&session={session}", {"type": "ready", "payload": {}},
                                   f"http://{self.game.host}")[0], 403)
        self.assertEqual(self.post(f"/bridge?player=9&session={session}", {"type": "ready", "payload": {}}, shell)[0], 404)

    def connect(self, origin):
        sock = socket.create_connection(("127.0.0.1", self.store.server_port), timeout=5)
        self.addCleanup(sock.close)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET /rooms HTTP/1.1\r\nHost: {self.store.host}\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                      f"Origin: {origin}\r\n\r\n").encode())
        reader = sock.makefile("rb")
        status = reader.readline()
        while reader.readline() not in (b"\r\n", b""):
            pass
        return sock, reader, status, key

    @staticmethod
    def frame(text):
        payload, mask = text.encode(), os.urandom(4)
        head = bytes([0x81, 0x80 | len(payload)]) if len(payload) < 126 else \
            bytes([0x81, 0x80 | 126]) + len(payload).to_bytes(2, "big")
        return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))

    @staticmethod
    def read(reader):
        head = reader.read(2)
        size = head[1] & 0x7F
        if size == 126:
            size = int.from_bytes(reader.read(2), "big")
        return head[0] & 0x0F, reader.read(size)

    def test_rooms_over_a_websocket(self):
        self.assertIn(b" 403 ", self.connect("http://evil.example")[2])
        sock, reader, status, _ = self.connect(self.store.game_origin)
        self.assertIn(b" 101 ", status)
        ticket = self.platform.bridge(1, "s", "multiplayer.config", {"version": 1})[1]["ticket"]
        sock.sendall(self.frame(json.dumps({"type": "create", "ticket": ticket})))
        opcode, payload = self.read(reader)
        self.assertEqual((opcode, json.loads(payload)["type"]), (1, "room"))
        self.assertEqual(json.loads(self.read(reader)[1]), {"type": "roster", "seats": [{"id": "host", "name": "Player 1"}]})
        sock.sendall(self.frame('{"type":"ping"}'))
        self.assertEqual(json.loads(self.read(reader)[1]), {"type": "pong"})
        sock.sendall(self.frame("nonsense"))
        self.assertEqual(json.loads(self.read(reader)[1]), {"type": "error", "error": "invalid"})
        self.assertEqual(self.read(reader)[0], 8)


class SchemaTests(unittest.TestCase):
    @unittest.skipIf(jsonschema is None, "jsonschema isn't installed")
    def test_the_vendored_schema_is_the_pinned_release(self):
        source = json.loads((PROTOCOL.parent / "SOURCE.json").read_text())
        for name, expected in source["sha256"].items():
            self.assertEqual(hashlib.sha256((PROTOCOL / name).read_bytes()).hexdigest(), expected, name)
        self.assertEqual(json.loads((PROTOCOL / "version.json").read_text())["revision"], source["revision"])

    def test_preview_signaling_url_is_in_the_schema(self):
        SCHEMA.check(BRIDGE + "result.multiplayer.config",
                     {"signalingUrl": "ws://127.0.0.1:8123/rooms", "ticket": "A" * 32, "iceServers": []})


if __name__ == "__main__":
    unittest.main()
