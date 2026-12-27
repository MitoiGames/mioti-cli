"""Offline tests. Run python3 -B -m unittest -v."""
import contextlib
import io
import json
import os
import stat
import sys
from pathlib import Path
import tempfile
import unittest
import zipfile

import mioti


EXFIL = {
    "mioti": 1,
    "stats": {
        "kills": {"aggregate": "sum", "maximum": 40},
        "exfils": {"aggregate": "sum", "maximum": 10},
        "rounds-won": {"aggregate": "sum", "maximum": 10},
        "match-won": {"aggregate": "streak"},
        "fastest-exfil-ms": {"aggregate": "min", "maximum": 600000},
    },
    "boards": [
        {"id": "rounds-won", "stat": "rounds-won", "title": "Rounds won"},
        {"id": "win-streak", "stat": "match-won", "title": "Best win streak"},
        {"id": "kills", "stat": "kills", "title": "Kills"},
        {"id": "fastest-exfil", "stat": "fastest-exfil-ms", "title": "Fastest exfil", "format": "duration"},
    ],
}
MAX = 9007199254740991


def stats(n, **spec):
    return {f"s{i}": dict(spec or {"aggregate": "sum"}) for i in range(n)}


def boards(n):
    return [{"id": f"b{i}", "stat": f"s{i}", "title": "T"} for i in range(n)]


class DeclarationTests(unittest.TestCase):
    """Every rule of mioti.json, from the design's "The game file"."""

    def read(self, value):
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        return mioti.read_declaration(data)

    def errors(self, value):
        return self.read(value)[1]

    def assertProblem(self, value, path, message=""):
        errors = self.errors(value)
        self.assertTrue(any(p == path and message in m for p, m in errors), f"{path} {message!r} not in {errors}")
        self.assertIsNone(self.read(value)[0])

    def test_the_design_example_is_valid_and_normalised(self):
        declaration, errors, warnings = self.read(EXFIL)
        self.assertEqual((errors, warnings), ([], []))
        self.assertEqual(declaration["stats"]["match-won"], {"aggregate": "streak", "maximum": MAX})
        self.assertEqual(declaration["stats"]["kills"], {"aggregate": "sum", "maximum": 40})
        self.assertEqual([b["format"] for b in declaration["boards"]], ["number", "number", "number", "duration"])
        self.assertEqual(self.read({"mioti": 1, "stats": {"a": {"aggregate": "last"}}})[0]["boards"], [])

    def test_file_size_encoding_and_json(self):
        small = json.dumps({"mioti": 1, "stats": {"a": {"aggregate": "max"}}}).encode()
        self.assertEqual(self.errors(small.ljust(16384)), [])
        self.assertProblem(small.ljust(16385), "mioti.json", "larger than 16 KiB")
        self.assertProblem(b"\xff{}", "mioti.json", "isn't UTF-8")
        self.assertProblem(b"\xef\xbb\xbf" + small, "mioti.json", "isn't valid JSON")
        self.assertProblem(b'{"mioti": 1,', "mioti.json", "isn't valid JSON at line 1")
        self.assertProblem(b'{"mioti": NaN, "stats": {"a": {"aggregate": "sum"}}}', "mioti.json", "isn't valid JSON")
        self.assertProblem(b'{"mioti": 1, "x": "\\ud800", "stats": {"a": {"aggregate": "sum"}}}',
                           "mioti.json", "unpaired surrogate")
        for root in ([], "x", 1, None):
            self.assertProblem(root, "mioti.json", "JSON object")

    def test_mioti_version(self):
        for value in (None, 2, 0, "1", True, 1.0):
            with self.subTest(value=value):
                root = {"stats": {"a": {"aggregate": "sum"}}}
                if value is not None:
                    root["mioti"] = value
                self.assertProblem(root, "mioti", "must be 1")

    def test_build_capabilities_are_strict_and_can_stand_without_stats(self):
        capability = {"online_multiplayer": {"protocol": 1, "max_players": 6}}
        declaration, errors, warnings = self.read({"mioti": 1, "capabilities": capability})
        self.assertEqual((errors, warnings), ([], []))
        self.assertEqual(declaration, {"capabilities": capability, "stats": {}, "boards": []})
        for value, path in [
            ({"online_multiplayer": {"protocol": 2, "max_players": 6}}, "capabilities.online_multiplayer.protocol"),
            ({"online_multiplayer": {"protocol": 1, "max_players": 8}}, "capabilities.online_multiplayer.max_players"),
            ({"online_multiplayer": {"protocol": 1, "max_players": 6, "other": True}}, "capabilities.online_multiplayer.other"),
            ({"unknown": {}}, "capabilities.unknown"),
            ([], "capabilities"),
        ]:
            with self.subTest(value=value):
                self.assertProblem({"mioti": 1, "capabilities": value}, path)

    def test_stats_object_and_entry_count(self):
        self.assertProblem({"mioti": 1}, "stats", "is required")
        self.assertProblem({"mioti": 1, "stats": []}, "stats", "must be an object")
        self.assertProblem({"mioti": 1, "stats": {}}, "stats", "1 to 16 entries")
        self.assertEqual(self.errors({"mioti": 1, "stats": stats(16)}), [])
        self.assertProblem({"mioti": 1, "stats": stats(17)}, "stats", "1 to 16 entries")

    def test_stat_ids(self):
        for sid in ("a", "a" * 32, "0-9", "-"):
            self.assertEqual(self.errors({"mioti": 1, "stats": {sid: {"aggregate": "sum"}}}), [], sid)
        for sid in ("", "a" * 33, "Kills", "kills_", "kills\n", "é"):
            with self.subTest(sid=sid):
                self.assertProblem({"mioti": 1, "stats": {sid: {"aggregate": "sum"}}},
                                   f"stats[{json.dumps(sid)}]", "valid stat ID")

    def test_aggregates_and_unknown_stat_fields(self):
        for aggregate in ("sum", "max", "min", "last", "streak"):
            self.assertEqual(self.errors({"mioti": 1, "stats": {"a": {"aggregate": aggregate}}}), [])
        for aggregate in ("avg", "SUM", None, 1, ["sum"]):
            self.assertProblem({"mioti": 1, "stats": {"a": {"aggregate": aggregate}}}, "stats.a.aggregate",
                               "sum, max, min, last or streak")
        self.assertProblem({"mioti": 1, "stats": {"a": {}}}, "stats.a.aggregate", "is required")
        self.assertProblem({"mioti": 1, "stats": {"a": "sum"}}, "stats.a", "must be an object")
        self.assertProblem({"mioti": 1, "stats": {"a": {"aggregate": "sum", "title": "A"}}}, "stats.a.title",
                           "isn't a known field")
        self.assertProblem({"mioti": 1, "stats": {"a": {"aggregate": "sum", "Max": 1}}}, 'stats.a["Max"]',
                           "isn't a known field")

    def test_maximum(self):
        for value in (1, MAX):
            self.assertEqual(self.errors({"mioti": 1, "stats": {"a": {"aggregate": "sum", "maximum": value}}}), [])
        for value in (0, MAX + 1, -1, 1.5, 10.0, "10", True, None):
            with self.subTest(value=value):
                self.assertProblem({"mioti": 1, "stats": {"a": {"aggregate": "max", "maximum": value}}},
                                   "stats.a.maximum", "whole number from 1 to 9007199254740991")
        self.assertProblem({"mioti": 1, "stats": {"a": {"aggregate": "streak", "maximum": 5}}},
                           "stats.a.maximum", "isn't allowed on a streak")

    def test_boards_array_and_count(self):
        self.assertEqual(self.errors({"mioti": 1, "stats": stats(8), "boards": []}), [])
        self.assertEqual(self.errors({"mioti": 1, "stats": stats(8), "boards": boards(8)}), [])
        self.assertProblem({"mioti": 1, "stats": stats(9), "boards": boards(9)}, "boards", "at most 8 entries")
        self.assertProblem({"mioti": 1, "stats": stats(1), "boards": {}}, "boards", "must be an array")
        self.assertProblem({"mioti": 1, "stats": stats(1), "boards": ["b0"]}, "boards[0]", "must be an object")

    def board(self, **fields):
        board = {"id": "b0", "stat": "s0", "title": "T", **fields}
        return {"mioti": 1, "stats": stats(2), "boards": [{k: v for k, v in board.items() if v is not None}]}

    def test_board_ids(self):
        self.assertEqual(self.errors(self.board(id="a" * 32)), [])
        for bid in ("", "a" * 33, "Kills", 7):
            self.assertProblem(self.board(id=bid), "boards[0].id", "valid board ID")
        self.assertProblem(self.board(id=None), "boards[0].id", "is required")
        twice = {"mioti": 1, "stats": stats(2), "boards": [{"id": "b", "stat": "s0", "title": "T"},
                                                            {"id": "b", "stat": "s1", "title": "T"}]}
        self.assertProblem(twice, "boards[1].id", "`b` is used by another board")

    def test_board_stats(self):
        self.assertProblem(self.board(stat="nope"), "boards[0].stat", "declared in stats")
        self.assertProblem(self.board(stat=None), "boards[0].stat", "is required")
        self.assertProblem(self.board(stat=["s0"]), "boards[0].stat", "declared in stats")
        twice = {"mioti": 1, "stats": stats(2), "boards": [{"id": "a", "stat": "s0", "title": "T"},
                                                            {"id": "b", "stat": "s0", "title": "T"}]}
        self.assertProblem(twice, "boards[1].stat", "`s0` already feeds another board")

    def test_board_titles(self):
        for title in ("T", "x" * 40, "é" * 40, "🚣" * 20, "Fastest exfil"):
            self.assertEqual(self.errors(self.board(title=title)), [], title)
        for title in ("", "x" * 41, "🚣" * 21, "a\nb", "\x7f", "\u0085", 5):
            with self.subTest(title=title):
                self.assertProblem(self.board(title=title), "boards[0].title", "1 to 40 characters")
        self.assertProblem(self.board(title=None), "boards[0].title", "is required")

    def test_board_format_and_unknown_fields(self):
        for value in ("number", "duration"):
            self.assertEqual(self.errors(self.board(format=value)), [])
        for value in ("time", "", "Number", 1):
            self.assertProblem(self.board(format=value), "boards[0].format", "number or duration")
        self.assertProblem(self.board(order="lower"), "boards[0].order", "isn't a known field")

    def test_unknown_top_level_fields_and_repeated_keys_only_warn(self):
        declaration, errors, warnings = self.read({**EXFIL, "achievements": {}, "Extra Thing": 1})
        self.assertEqual(errors, [])
        self.assertIsNotNone(declaration)
        self.assertEqual([p for p, _ in warnings], ["achievements", '"Extra Thing"'])
        data = b'{"mioti": 1, "stats": {"a": {"aggregate": "sum"}, "a": {"aggregate": "max"}}}'
        declaration, errors, warnings = self.read(data)
        self.assertEqual((declaration["stats"]["a"]["aggregate"], errors), ("max", []))
        self.assertEqual(warnings, [("stats.a", "is given more than once: MIOTI reads the last one")])

    def test_every_problem_is_reported(self):
        errors = self.errors({"mioti": 2, "stats": {"a": {"aggregate": "streak", "maximum": 3}, "B": {}},
                              "boards": [{"id": "x", "stat": "c", "title": ""}]})
        self.assertEqual([p for p, _ in errors], ["mioti", "stats.a.maximum", 'stats["B"]', 'stats["B"].aggregate',
                                                  "boards[0].stat", "boards[0].title"])


class UploadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.zip = self.root / "build.zip"
        self.game = self.root / "web"
        self.game.mkdir()
        (self.game/"index.html").write_text('<script src="./game.js?v=1"></script>')
        (self.game/"game.js").write_text("console.log('ready')")
        capture = contextlib.redirect_stdout(io.StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def test_pack_root_and_exclude_finder_files(self):
        (self.game/".DS_Store").write_bytes(b"ignore")
        self.assertEqual(set(mioti.pack(self.game, self.zip)), {"index.html", "game.js"})

    def test_no_overwrite(self):
        self.zip.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            mioti.pack(self.game, self.zip)
        self.assertEqual(self.zip.read_bytes(), b"existing")

    def test_missing_asset_cleanup(self):
        (self.game/"game.js").rename(self.game/"Game.js")
        with self.assertRaisesRegex(ValueError, "mis-cased"):
            mioti.pack(self.game, self.zip)
        self.assertFalse(self.zip.exists())

    def test_env_and_destination(self):
        with self.assertRaisesRegex(ValueError, "outside"):
            mioti.pack(self.game, self.game/"build.zip")
        (self.game/".env.local").write_text("dummy")
        with self.assertRaisesRegex(ValueError, "clean browser export"):
            mioti.pack(self.game, self.zip)

    def test_wrapper(self):
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("web/index.html", "ready")
        with self.assertRaisesRegex(ValueError, "at the root"):
            mioti.check(self.zip)

    def test_bad_layouts(self):
        for entries in [
            {"readme.txt": "missing"}, {"index.html": ""}, {"a/b/index.html": "deep"},
            {"web/index.html": "ready", "extra.txt": "wrong folder"},
            {"index.html": "ok", "INDEX.html": "duplicate"},
            {"index.html": "ok", "../bad": "unsafe"},
            {"index.html": "ok", "index.html/file": "conflict"},
        ]:
            with self.subTest(entries=entries):
                with zipfile.ZipFile(self.zip, "w") as z:
                    for name, data in entries.items():
                        z.writestr(name, data)
                with self.assertRaises(ValueError):
                    mioti.check(self.zip)

    def test_preview_archive_files_and_path_boundaries(self):
        valid = "a/" * 449 + "é"
        for name in [valid, valid + "a", ".complete", "assets/.COMPLETE/file", "é" * 128]:
            with self.subTest(name=name), io.BytesIO() as buffer:
                with zipfile.ZipFile(buffer, "w") as z:
                    z.writestr("index.html", "ok")
                    z.writestr(name, "data")
                with zipfile.ZipFile(buffer) as z:
                    if name == valid:
                        self.assertIn(name, mioti.archive_files(z, len(buffer.getvalue())))
                    else:
                        with self.assertRaisesRegex(ValueError, "Unsafe"):
                            mioti.archive_files(z, len(buffer.getvalue()))

    def test_archive_limits_use_exact_ratio(self):
        with io.BytesIO() as buffer:
            with zipfile.ZipFile(buffer, "w") as z:
                z.writestr("index.html", "ok")
            with zipfile.ZipFile(buffer) as z:
                index = z.infolist()[0]
                index.compress_size = 1000000
                index.file_size = 110000000
                self.assertIn("index.html", mioti.archive_files(z, 1100000))
                index.file_size += 1
                with self.assertRaisesRegex(ValueError, "ratio"):
                    mioti.archive_files(z, 1100000)
                with self.assertRaisesRegex(ValueError, "1 GiB"):
                    mioti.archive_files(z, (1 << 30) + 1)

    def test_precompressed_asset_headers(self):
        self.assertEqual(mioti.content_headers("build/GAME.WASM.BR"), ("application/wasm", "br"))
        self.assertEqual(mioti.content_headers("app.js.gz"), ("text/javascript; charset=utf-8", "gzip"))
        self.assertEqual(mioti.content_headers("assets.pck"), ("application/octet-stream", None))

    def test_link(self):
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("index.html", "ready")
            link = zipfile.ZipInfo("link")
            link.external_attr = 0o120777 << 16
            z.writestr(link, "index.html")
        with self.assertRaisesRegex(ValueError, "special"):
            mioti.check(self.zip)

    def test_ratio_and_store(self):
        (self.game/"data").write_bytes(bytes(100000))
        with self.assertRaisesRegex(ValueError, "200:1"):
            mioti.pack(self.game, self.zip)
        self.assertIn("data", mioti.pack(self.game, self.zip, store=True))

    def godot(self, threads=False, executable="index", skip=(), pck=b"GDPC", config=None):
        """A minimal Godot web export: the loader page and the three files it loads."""
        config = config or {"executable": executable, "fileSizes": {}, "gdextensionLibs": []}
        (self.game/"index.html").write_text(
            "<script src=\"index.js\"></script>\n<script>\n"
            f"const GODOT_CONFIG = {json.dumps(config)};\n"
            f"const GODOT_THREADS_ENABLED = {'true' if threads else 'false'};\n</script>")
        (self.game/"game.js").unlink()
        for suffix, data in ((".js", b"var Engine;"), (".wasm", b"\0asm"), (".pck", pck)):
            if suffix not in skip:
                (self.game/(executable + suffix)).write_bytes(data)

    def test_godot_export_passes(self):
        self.godot()
        self.assertIn("index.pck", mioti.pack(self.game, self.zip))
        self.assertIn("Godot web export: threads off", sys.stdout.getvalue())

    def test_godot_threads_are_supported_by_isolated_hosts(self):
        self.godot(threads=True)
        self.assertIn("index.pck", mioti.pack(self.game, self.zip))
        self.assertIn("Godot web export: threads on", sys.stdout.getvalue())

    def test_godot_missing_files_and_absolute_paths(self):
        for suffix in (".wasm", ".pck"):
            with self.subTest(suffix=suffix):
                self.setUp()
                self.godot(skip=(suffix,))
                with self.assertRaisesRegex(ValueError, "missing index" + suffix):
                    mioti.pack(self.game, self.zip)
        self.setUp()
        self.godot(config={"executable": "/game/index"})
        with self.assertRaisesRegex(ValueError, "absolute path"):
            mioti.pack(self.game, self.zip)

    def test_godot_unreadable_config(self):
        self.godot()
        (self.game/"index.html").write_text("<script>\nconst GODOT_CONFIG = {broken};\n</script>")
        with self.assertRaisesRegex(ValueError, "GODOT_CONFIG can't be read"):
            mioti.pack(self.game, self.zip)

    def test_godot_mioti_addon(self):
        self.godot(pck=b"GDPC res://addons/mioti/mioti.gd Mioti.ready")
        mioti.pack(self.game, self.zip)
        self.assertIn("MIOTI addon: included.", sys.stdout.getvalue())
        self.setUp()
        self.godot(pck=b"GDPC Mioti.ready()")
        mioti.pack(self.game, self.zip)
        self.assertIn("isn't in the export", sys.stdout.getvalue())

    def test_pack_includes_the_folders_mioti_json(self):
        (self.game/"mioti.json").write_text(json.dumps(EXFIL))
        self.assertIn("mioti.json", mioti.pack(self.game, self.zip))
        self.assertIn("mioti.json: 5 stats, 4 boards, no capabilities.", sys.stdout.getvalue())

    def in_folder(self, folder):
        cwd = os.getcwd()
        os.chdir(folder)
        self.addCleanup(os.chdir, cwd)

    def test_pack_takes_mioti_json_from_the_current_folder_once(self):
        (self.game/"a.js").write_text("a")
        (self.game/"z").mkdir()
        (self.game/"z"/"b.js").write_text("b")
        (self.root/"mioti.json").write_text(json.dumps(EXFIL))
        self.in_folder(self.root)
        mioti.pack(self.game, self.zip)
        self.assertIn("Including ./mioti.json from the current folder.", sys.stdout.getvalue())
        with zipfile.ZipFile(self.zip) as z:
            names = z.namelist()
            self.assertEqual(json.loads(z.read("mioti.json")), EXFIL)
            self.assertEqual(stat.S_IMODE(z.getinfo("mioti.json").external_attr >> 16),
                             stat.S_IMODE((self.root/"mioti.json").stat().st_mode))
        # The same order as a folder that held the file: sorted, each name once.
        self.assertEqual(names, ["a.js", "game.js", "index.html", "mioti.json", "z/b.js"])
        # The folder's own file wins over the current folder's.
        (self.game/"mioti.json").write_text(json.dumps({"mioti": 1, "stats": {"x": {"aggregate": "sum"}}}))
        other = self.root/"other.zip"
        mioti.pack(self.game, other)
        with zipfile.ZipFile(other) as z:
            self.assertEqual(z.namelist().count("mioti.json"), 1)
            self.assertEqual(list(json.loads(z.read("mioti.json"))["stats"]), ["x"])

    def test_pack_from_inside_the_export_doesnt_copy_it_to_the_root(self):
        (self.game/"sub").mkdir()
        (self.game/"sub"/"mioti.json").write_text(json.dumps(EXFIL))
        self.in_folder(self.game/"sub")
        self.assertNotIn("mioti.json", mioti.pack(self.game, self.zip))

    def test_pack_refuses_an_invalid_mioti_json_before_writing(self):
        for where in ("game", "root"):
            with self.subTest(where=where):
                self.setUp()
                self.in_folder(self.root)
                (getattr(self, where)/"mioti.json").write_text('{"mioti": 1, "stats": {"kills": {"aggregate": "avg"}}}')
                with self.assertRaisesRegex(ValueError, "mioti.json has 1 problem"):
                    mioti.pack(self.game, self.zip)
                self.assertFalse(self.zip.exists())
                self.assertIn("Error: mioti.json: stats.kills.aggregate must be sum, max, min, last or streak",
                              sys.stdout.getvalue())

    def test_pack_refuses_an_oversized_mioti_json(self):
        (self.game/"mioti.json").write_text(json.dumps(EXFIL).ljust(16 * 1024 + 1))
        with self.assertRaisesRegex(ValueError, "mioti.json has 1 problem"):
            mioti.pack(self.game, self.zip)
        self.assertIn("Error: mioti.json is larger than 16 KiB", sys.stdout.getvalue())

    def test_pack_refuses_a_linked_or_mis_cased_declaration(self):
        (self.root/"mioti.json").write_text(json.dumps(EXFIL))
        self.in_folder(self.root)
        (self.game/"Mioti.json").write_text(json.dumps(EXFIL))
        with self.assertRaisesRegex(ValueError, "Rename Mioti.json to mioti.json"):
            mioti.pack(self.game, self.zip)
        (self.game/"Mioti.json").unlink()
        (self.root/"real.json").write_text(json.dumps(EXFIL))
        (self.root/"mioti.json").unlink()
        (self.root/"mioti.json").symlink_to(self.root/"real.json")
        with self.assertRaisesRegex(ValueError, "Remove link"):
            mioti.pack(self.game, self.zip)

    def test_check_reads_mioti_json_in_a_zip(self):
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("index.html", "ok")
        mioti.check(self.zip)
        self.assertIn("No mioti.json: this build requests no platform capabilities", sys.stdout.getvalue())
        self.setUp()
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("index.html", "ok")
            z.writestr("mioti.json", json.dumps({**EXFIL, "achievements": []}))
        mioti.check(self.zip)
        out = sys.stdout.getvalue()
        self.assertIn("Warning: mioti.json: achievements isn't a field", out)
        self.assertIn("mioti.json: 5 stats, 4 boards, no capabilities.", out)
        self.setUp()
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("index.html", "ok")
            z.writestr("mioti.json", '{"stats": {}}')
        with self.assertRaisesRegex(ValueError, "mioti.json has 2 problems"):
            mioti.check(self.zip)
        self.assertIn("Error: mioti.json: mioti must be 1", sys.stdout.getvalue())
        self.assertIn("Error: mioti.json: stats must have 1 to 16 entries", sys.stdout.getvalue())

    def test_check_warns_about_a_mis_cased_declaration_and_ignores_nested_ones(self):
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("index.html", "ok")
            z.writestr("MIOTI.json", "{}")
            z.writestr("data/mioti.json", "broken")
        mioti.check(self.zip)
        self.assertIn("Rename MIOTI.json", sys.stdout.getvalue())
        self.assertIn("No mioti.json", sys.stdout.getvalue())

    def test_check_a_folder(self):
        self.assertEqual(set(mioti.check(self.game)), {"index.html", "game.js"})
        self.assertIn("folder checked", sys.stdout.getvalue())
        (self.game/"mioti.json").write_text('{"mioti": 1, "stats": {"kills": {"aggregate": "sum", "max": 3}}}')
        with self.assertRaisesRegex(ValueError, "mioti.json has 1 problem"):
            mioti.check(self.game)
        self.assertIn("stats.kills.max isn't a known field", sys.stdout.getvalue())
        (self.game/"game.js").rename(self.game/"Game.js")
        with self.assertRaisesRegex(ValueError, "mis-cased"):
            mioti.check(self.game)
        self.assertEqual(sorted(p.name for p in self.game.iterdir()), ["Game.js", "index.html", "mioti.json"])

    def test_check_a_folder_notes_the_current_folders_declaration(self):
        (self.root/"mioti.json").write_text(json.dumps(EXFIL))
        self.in_folder(self.root)
        mioti.check(self.game)
        self.assertIn("would add ./mioti.json", sys.stdout.getvalue())

    def test_starter(self):
        self.assertEqual(len(mioti.pack(Path(__file__).parent/"starter", self.zip)), 4)


if __name__ == "__main__":
    unittest.main()
