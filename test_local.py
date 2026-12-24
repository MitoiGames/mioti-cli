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
# Stats requests, and the not_supported error, arrive in schema revision 1.3.0.
REVISION = tuple(int(n) for n in json.loads((PROTOCOL / "version.json").read_text())["revision"].split("."))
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


DECLARATION = mioti.read_declaration(json.dumps({
    "mioti": 1,
    "stats": {
        "kills": {"aggregate": "sum", "maximum": 40},
        "best-round": {"aggregate": "max"},
        "last-score": {"aggregate": "last"},
        "match-won": {"aggregate": "streak"},
        "fastest-exfil-ms": {"aggregate": "min", "maximum": 600000},
    },
    "boards": [
        {"id": "win-streak", "stat": "match-won", "title": "Best win streak"},
        {"id": "kills", "stat": "kills", "title": "Kills"},
        {"id": "fastest-exfil", "stat": "fastest-exfil-ms", "title": "Fastest exfil", "format": "duration"},
        {"id": "last", "stat": "last-score", "title": "Last"},
    ],
}).encode())[0]


class StatsTests(unittest.TestCase):
    """`stats.*` in the local Play Shell, and declared boards through `score` and `leaderboard`."""

    def setUp(self):
        self.clock = Clock()
        self.platform = mioti.LocalPlatform("ws://127.0.0.1:9/rooms", self.clock, DECLARATION)
        self.out = io.StringIO()
        capture = contextlib.redirect_stdout(self.out)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def ask(self, kind, payload, player=1, session="s1"):
        outcome, value = self.platform.bridge(player, session, kind, payload)
        if kind.startswith("stats.") and REVISION < (1, 3, 0):
            return outcome, value
        SCHEMA.check(BRIDGE + ("result." + kind if outcome == "ok" else "error"), value)
        return outcome, value

    def report(self, stats, player=1, **kwargs):
        return self.ask("stats.report", {"stats": stats}, player, **kwargs)

    def board(self, board, limit=10):
        return [(r["rank"], r["displayName"], r["score"]) for r in self.ask("leaderboard", {"board": board, "limit": limit})[1]]

    def test_each_aggregate(self):
        self.assertEqual(self.ask("stats.get", {}), ("ok", {"stats": {}}))
        self.report({"kills": 7, "best-round": 5, "last-score": 9, "match-won": True, "fastest-exfil-ms": 900})
        outcome, value = self.report({"kills": 3, "best-round": 2, "last-score": 4, "match-won": True,
                                      "fastest-exfil-ms": 1200})
        self.assertEqual(outcome, "ok")
        self.assertEqual(value, {"stats": {
            "best-round": {"value": 5}, "fastest-exfil-ms": {"value": 900}, "kills": {"value": 10},
            "last-score": {"value": 4}, "match-won": {"value": 2, "current": 2}}})
        self.report({"match-won": False, "fastest-exfil-ms": 800})
        self.report({"match-won": True})
        stats = self.ask("stats.get", {})[1]["stats"]
        self.assertEqual((stats["match-won"], stats["fastest-exfil-ms"]), ({"value": 2, "current": 1}, {"value": 800}))
        self.assertEqual(self.ask("stats.get", {}, player=2), ("ok", {"stats": {}}))

    def test_a_losing_streak_has_a_value_of_zero_and_no_row(self):
        self.assertEqual(self.report({"match-won": False})[1], {"stats": {"match-won": {"value": 0, "current": 0}}})
        self.assertEqual(self.board("win-streak"), [])

    def test_sums_stop_at_the_largest_safe_integer(self):
        platform = mioti.LocalPlatform("ws://x", self.clock)
        for _ in range(2):
            platform.bridge(1, "s1", "stats.report", {"stats": {"total": mioti.MAX_SAFE}})
        self.assertEqual(platform.bridge(1, "s1", "stats.get", {})[1]["stats"]["total"]["value"], mioti.MAX_SAFE)

    def test_declared_boards_rank_both_ways(self):
        self.report({"kills": 5, "fastest-exfil-ms": 9000}, player=1)
        self.clock.now += 1
        self.report({"kills": 9, "fastest-exfil-ms": 4000}, player=2)
        self.clock.now += 1
        self.report({"kills": 5, "fastest-exfil-ms": 9000}, player=3)
        self.report({"kills": 0, "fastest-exfil-ms": 0}, player=4)
        self.assertEqual(self.board("kills"), [(1, "Player 2", 9), (2, "Player 1", 5), (2, "Player 3", 5)])
        # Lower first, and a player is on it from their first report, even at 0.
        self.assertEqual(self.board("fastest-exfil"),
                         [(1, "Player 4", 0), (2, "Player 2", 4000), (3, "Player 1", 9000), (3, "Player 3", 9000)])
        self.assertEqual(self.board("fastest-exfil", limit=2), [(1, "Player 4", 0), (2, "Player 2", 4000)])
        self.report({"fastest-exfil-ms": 10}, player=1)
        self.assertEqual(self.board("fastest-exfil")[1], (2, "Player 1", 10))

    def test_a_last_board_follows_the_stored_value(self):
        self.report({"last-score": 8})
        self.assertEqual(self.board("last"), [(1, "Player 1", 8)])
        self.report({"last-score": 0})
        self.assertEqual(self.board("last"), [])

    def test_score_to_a_declared_board_is_refused(self):
        self.assertEqual(self.ask("score", {"board": "kills", "score": 3}),
                         ("error", {"code": "invalid", "message": "`kills` is fed by the stat `kills`; report stats instead."}))
        self.assertEqual(self.ask("score", {"board": "main", "score": 3})[0], "ok")
        self.assertEqual(self.board("main"), [(1, "Player 1", 3)])

    def test_reports_are_checked_against_the_declaration_and_change_nothing_when_refused(self):
        self.report({"kills": 1})
        for stats, message in [
            ({"kills": 41}, "`kills` is over its maximum of 40."),
            ({"kills": True}, "`kills` takes a number, not true or false."),
            ({"match-won": 1}, "`match-won` is a streak: report true or false."),
            ({"kills": 1, "fastest-exfil-ms": 600001}, "`fastest-exfil-ms` is over its maximum of 600000."),
        ]:
            with self.subTest(stats=stats):
                self.assertEqual(self.report(stats), ("error", {"code": "invalid", "message": message}))
        self.assertEqual(self.report({"kills": 40})[1]["stats"]["kills"], {"value": 41})

    def test_report_shapes(self):
        many = {f"s{i}": 1 for i in range(17)}
        for payload in ({}, {"stats": {}}, {"stats": many}, {"stats": []}, {"stats": {"kills": 1}, "x": 1},
                        {"stats": {"Kills": 1}}, {"stats": {"kills": -1}}, {"stats": {"kills": 1.5}},
                        {"stats": {"kills": mioti.MAX_SAFE + 1}}, {"stats": {"kills": "1"}}, {"stats": {"kills": None}}):
            with self.subTest(payload=payload):
                self.assertEqual(self.ask("stats.report", payload)[1]["code"], "invalid")
        self.assertEqual(self.ask("stats.report", {"stats": {f"s{i}": 1 for i in range(16)}})[0], "ok")
        self.assertEqual(self.ask("stats.get", {"x": 1})[1]["code"], "invalid")
        self.assertEqual(self.ask("stats.get", [])[1]["code"], "invalid")

    def test_undeclared_stats_are_discovered_with_one_warning_each(self):
        self.assertEqual(self.report({"exfils": 2, "flawless": True})[0], "ok")
        self.report({"exfils": 3, "flawless": True})
        self.assertEqual(self.ask("stats.get", {})[1]["stats"],
                         {"exfils": {"value": 5}, "flawless": {"value": 2, "current": 2}})
        out = self.out.getvalue()
        self.assertEqual(out.count("Warning: the game reported `exfils`"), 1)
        self.assertEqual(out.count("Warning: the game reported `flawless`"), 1)
        self.assertIn('\n    "exfils": {"aggregate": "sum"}\n', out)
        self.assertIn('\n    "flawless": {"aggregate": "streak"}\n', out)
        # The first report fixed each one's type.
        self.assertEqual(self.report({"exfils": True})[1]["message"], "`exfils` takes a number, not true or false.")
        self.assertEqual(self.report({"flawless": 1})[1]["code"], "invalid")

    def test_a_refused_report_warns_about_nothing(self):
        self.assertEqual(self.report({"newstat": 1, "kills": 99})[0], "error")
        self.assertEqual(self.out.getvalue(), "")
        self.assertNotIn("newstat", self.ask("stats.get", {})[1]["stats"])

    def test_without_a_declaration_every_stat_is_discovered(self):
        platform = mioti.LocalPlatform("ws://x", self.clock)
        self.assertEqual(platform.bridge(1, "s1", "stats.report", {"stats": {"kills": 3}}),
                         ("ok", {"stats": {"kills": {"value": 3}}}))
        self.assertEqual(platform.bridge(1, "s1", "score", {"board": "kills", "score": 3})[0], "ok")
        self.assertIn("doesn't declare", self.out.getvalue())

    def test_sessions_that_open_a_room_cant_report(self):
        self.ask("multiplayer.config", {"version": 1})
        self.assertEqual(self.report({"kills": 1}),
                         ("error", {"code": "invalid", "message": "Peer-hosted sessions are unranked."}))
        self.assertEqual(self.report({"kills": 1}, session="s2")[0], "ok")
        self.assertEqual(self.ask("stats.get", {}), ("ok", {"stats": {"kills": {"value": 1}}}))

    def test_room_results_are_not_supported(self):
        for payload in ({"results": [{"seat": "host", "stats": {"kills": 1}}]}, {}, None):
            self.assertEqual(self.ask("stats.reportRoom", payload),
                             ("error", {"code": "not_supported", "message": "Room results aren't supported yet."}))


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

    def test_named_queue_capacity_and_full(self):
        host = self.admit(1, type="create", public=True, queue="casual-1v1", capacity=2)
        code = host.last()["code"]
        wrong = self.admit(2, discover=True, queue="ranked-1v1")
        self.assertEqual(wrong.last()["error"], "not_found")
        guest = self.admit(2, discover=True, queue="casual-1v1")
        joined = next(message for message in guest.inbox if message["type"] == "room")
        self.assertEqual(joined["code"], code)
        self.assertEqual(host.last(), {"type": "full"})
        self.assertEqual(guest.last(), {"type": "full"})
        self.assertEqual(self.admit(3, code=code).last()["error"], "locked")
        for message in [
            {"type": "create", "public": False, "queue": "casual", "capacity": 2},
            {"type": "create", "public": True, "queue": "Casual", "capacity": 2},
            {"type": "create", "public": True, "queue": "casual", "capacity": 3},
        ]:
            self.assertEqual(self.admit(4, **message).last()["error"], "invalid")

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
            self.assertEqual(response.headers["Cross-Origin-Opener-Policy"], "same-origin")
            self.assertEqual(response.headers["Cross-Origin-Embedder-Policy"], "require-corp")
        with urllib.request.urlopen(
                f"http://{self.game.host}{mioti.PREFIX}index.html", timeout=5) as response:
            self.assertEqual(response.headers["Cross-Origin-Resource-Policy"], "cross-origin")
            self.assertEqual(response.headers["Cross-Origin-Embedder-Policy"], "require-corp")
            self.assertIn(f"connect-src 'self' ws://{self.store.host}",
                          response.headers["Content-Security-Policy"])
        self.assertIn(f'src="http://{self.game.host}{mioti.PREFIX}index.html"', page)
        self.assertIn(f'sandbox="{mioti.SANDBOX}"', page)
        self.assertIn(f'allow="{mioti.ALLOW}"', page)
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

    def test_preview_uses_the_builds_declaration(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "stats.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("index.html", "<p>game</p>")
            z.writestr("mioti.json", json.dumps({"mioti": 1, "stats": {"fastest": {"aggregate": "min"}},
                                                 "boards": [{"id": "fast", "stat": "fastest", "title": "Fast"}]}))
        with contextlib.redirect_stdout(io.StringIO()):
            game, store, platform = mioti.serve(path, 960, 600)
        self.addCleanup(mioti.stop, game, store)
        session, shell = "00000000-0000-4000-8000-000000000000", f"http://{store.host}"
        for value in (90, 30):
            status, reply = self.post_to(store, f"/bridge?player=1&session={session}",
                                         {"type": "stats.report", "payload": {"stats": {"fastest": value}}}, shell)
        self.assertEqual((status, reply), (200, {"ok": {"stats": {"fastest": {"value": 30}}}}))
        status, reply = self.post_to(store, f"/bridge?player=1&session={session}",
                                     {"type": "score", "payload": {"board": "fast", "score": 1}}, shell)
        self.assertEqual(reply["error"]["code"], "invalid")
        self.assertEqual(platform.fed, {"fast": ("fastest", "lower")})

    def post_to(self, store, path, body, origin):
        request = urllib.request.Request(f"http://{store.host}{path}", data=json.dumps(body).encode(),
                                         headers={"Origin": origin}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())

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
