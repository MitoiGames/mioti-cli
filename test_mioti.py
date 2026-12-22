"""Offline tests. Run python3 -B -m unittest -v."""
import contextlib
import io
import json
import sys
from pathlib import Path
import tempfile
import unittest
import zipfile

import mioti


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

    def test_godot_threads_are_refused_with_the_fix(self):
        self.godot(threads=True)
        with self.assertRaisesRegex(ValueError, "turn off Thread Support"):
            mioti.pack(self.game, self.zip)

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

    def test_starter(self):
        self.assertEqual(len(mioti.pack(Path(__file__).parent/"starter", self.zip)), 4)


if __name__ == "__main__":
    unittest.main()
