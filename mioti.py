#!/usr/bin/env python3
"""mioti: check, pack and preview browser game builds for MIOTI Games."""
import argparse
from bisect import bisect_left
import hashlib
from html.parser import HTMLParser
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import stat
import threading
import unicodedata
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile, ZipFile, ZipInfo, ZIP_DEFLATED, ZIP_STORED

__version__ = "0.2.0"
GIB = 1 << 30
PREFIX = "/builds/local/demo/"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_name(name):
    parts = name.split("/")
    require(len(name.encode()) <= 900 and all(
        p not in ("", ".", "..") and p.lower() != ".complete" and len(p.encode()) <= 255 for p in parts
    ) and not any(c in "\\:" or unicodedata.category(c) == "Cc" for c in name),
            f"Unsafe or oversized path {name!r}")


class References(HTMLParser):
    """Check direct dependencies of index.html. Runtime requests need a browser."""
    def __init__(self, files):
        super().__init__()
        self.files = files
        self.warnings = set()
        self.inline = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "base":
            self.warnings.add("A base URL can break nested hosting.")
        for key in (("href",) if tag == "link" else ("src", "poster")):
            url = attrs.get(key)
            if not url or url.startswith(("#", "data:", "blob:")):
                continue
            parts = urlsplit(url)
            if parts.scheme or parts.netloc or url.startswith("/"):
                self.warnings.add(f"Use a relative, bundled asset for {url!r}")
            elif parts.path:
                local = Path(unquote(parts.path)).as_posix()
                require(local in self.files, f"Missing or mis-cased index.html asset {url!r}")
        if tag == "style" or (tag == "script" and not attrs.get("src")) or "style" in attrs:
            self.inline = True


def archive_files(archive: ZipFile, archive_bytes: int) -> dict[str, ZipInfo]:
    """Check the shared hosting limits before any file extraction, then return file entries."""
    require(22 <= archive_bytes <= GIB, "ZIP must be 22 bytes to 1 GiB")
    entries = archive.infolist()
    require(len(entries) <= 10000, "More than 10,000 entries")
    names, files, total = set(), {}, 0
    for entry in entries:
        directory = entry.is_dir()
        name = entry.orig_filename[:-1] if directory else entry.orig_filename
        check_name(name)
        require(name.isascii() or entry.flag_bits & 0x0800, f"Use UTF-8 for {name!r}")
        require(name.lower() not in names, f"Duplicate path {name!r}")
        names.add(name.lower())
        mode = stat.S_IFMT(entry.external_attr >> 16)
        require(mode in (0, stat.S_IFDIR if directory else stat.S_IFREG),
                f"Link or special entry {name!r}")
        require(not (entry.flag_bits & 0x2041), f"Encrypted entry {name!r}")
        require(entry.compress_type in (ZIP_DEFLATED, ZIP_STORED), f"Use Store or Deflate for {name!r}")
        size = entry.file_size
        total += size
        require(size <= GIB and total <= 2*GIB, f"Expanded size limit at {name!r}")
        require(size <= 200 * entry.compress_size, f"Over 200:1 compression at {name!r}. Use Store.")
        if directory:
            require(not size and not entry.compress_size, f"Nonempty directory entry {name!r}")
            continue
        if name.split("/")[-1] == "index.html":
            require(size, f"Empty {name!r}")
        files[name] = entry
    # In sorted order a file's children begin at the insertion point of "file/".
    # This avoids repeated path joins for deeply nested exports.
    ordered = sorted(names)
    for name in files:
        prefix = name.lower() + "/"
        index = bisect_left(ordered, prefix)
        require(index == len(ordered) or not ordered[index].startswith(prefix),
                f"File used as a directory in {name!r}")
    require("index.html" in files, "Put a nonempty index.html at the root of the web export")
    require(total <= 100 * (1 << 20) or total <= 100 * archive_bytes,
            "Player compression ratio limit above 100 MiB. Use Store.")
    return files


def godot_config(page):
    """The Godot web loader's settings from index.html, or None for other engines."""
    match = re.search(r"const GODOT_CONFIG = (\{.*?\});\s*$", page, re.MULTILINE)
    if not match:
        return None
    try:
        config = json.loads(match.group(1))
    except ValueError:
        config = None
    require(isinstance(config, dict), "This looks like a Godot web export, but its GODOT_CONFIG can't "
            "be read. Export again from Godot without editing index.html's loader script.")
    threads = re.search(r"const GODOT_THREADS_ENABLED = (true|false);", page)
    config["threads"] = threads is not None and threads.group(1) == "true"
    return config


def check_godot(z, assets, config):
    """Checks that a Godot web export can run on MIOTI, and says how to fix it when it can't."""
    require(not config["threads"], "This Godot export needs threads, which MIOTI can't serve: games "
            "aren't cross-origin isolated. In Project > Export > Web, turn off Thread Support and export again.")
    executable = config.get("executable")
    require(isinstance(executable, str) and executable, "The Godot loader names no executable. Export again.")
    parts = urlsplit(executable)
    require(not (parts.scheme or parts.netloc or executable.startswith("/")),
            f"The Godot loader loads {executable!r} from an absolute path. Keep the export's own relative "
            "file names, and export the whole web folder.")
    for suffix in (".js", ".wasm", ".pck"):
        name = executable + suffix
        require(name in assets, f"The Godot export is missing {name}. Export the whole web folder again, "
                "and pack the folder that holds index.html.")
    for name, size in (config.get("fileSizes") or {}).items():
        if name in assets and assets[name].file_size != size:
            print(f"Warning: {name} isn't the size the Godot loader expects. Export the whole web folder again.")
    if config.get("gdextensionLibs"):
        print("Warning: this export loads GDExtension libraries. Check them in the preview: web exports "
              "of GDExtensions need the extensions template.")
    with z.open(assets[executable + ".pck"]) as pck:
        data = pck.read()
    addon = b"res://addons/mioti/" in data
    if addon:
        print("MIOTI addon: included.")
    elif re.search(rb"\bMioti\.", data):
        print("Warning: the game seems to call Mioti, but the MIOTI addon isn't in the export. Enable the "
              "addon under Project > Project Settings > Plugins and export again.")
    print(f"Godot web export: threads off, {executable}.wasm {assets[executable + '.wasm'].file_size:,} bytes.")


def validate(z, archive_bytes):
    assets = archive_files(z, archive_bytes)
    require(z.testzip() is None, "ZIP integrity check failed")
    refs = References(assets)
    with z.open(assets["index.html"]) as page:
        text = page.read(2 << 20).decode("utf-8-sig", "replace")
    refs.feed(text)
    config = godot_config(text)
    if config is not None:
        check_godot(z, assets, config)
    elif refs.inline:
        # Godot's own loader page needs its inline script; for other games it's a choice.
        refs.warnings.add("Inline code or styles run on MIOTI today. Prefer bundled files where you can.")
    for warning in sorted(refs.warnings):
        print("Warning:", warning)
    total = sum(entry.file_size for entry in assets.values())
    print(f"Checked {len(assets)} files, {total:,} expanded bytes. Local preflight only.")
    return assets


def check(path):
    require(path.suffix.lower() == ".zip", "Choose a .zip file")
    require(22 <= path.stat().st_size <= GIB, "ZIP must be 22 bytes to 1 GiB")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        require(stream.read(4) in (b"PK\x03\x04", b"PK\x05\x06"), "Invalid ZIP signature")
        stream.seek(0)
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    with ZipFile(path) as z:
        assets = validate(z, path.stat().st_size)
    print(f"{path.name}  {path.stat().st_size:,} bytes  SHA-256 {digest.hexdigest()}")
    return assets


def pack(source, output, store=False):
    require(source.is_dir() and (source/"index.html").is_file(), "Select the folder containing index.html")
    require(output.suffix.lower() == ".zip", "Output must end in .zip")
    require(source.resolve() not in output.resolve().parents, "Write the ZIP outside the export folder")
    files, total = [], 0
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if any(p in (".DS_Store", "__MACOSX", "Thumbs.db", "__pycache__") for p in relative.parts):
            continue
        require(not path.is_symlink(), f"Remove link {relative}")
        require(not any(p in (".git", ".svn", "node_modules") or p.startswith(".env")
                        for p in relative.parts), f"Use a clean browser export without {relative}")
        if path.is_dir():
            continue
        check_name(relative.as_posix())
        require(path.is_file(), f"Remove special file {relative}")
        size = path.stat().st_size
        total += size
        require(size <= GIB and total <= 2*GIB and len(files) < 10000, f"Size or entry limit at {relative}")
        files.append((path, relative.as_posix()))
    # Exclusive creation keeps an existing build untouched, including on failure.
    with output.open("xb") as stream:
        try:
            method = ZIP_STORED if store else ZIP_DEFLATED
            with ZipFile(stream, "w", method, compresslevel=9) as z:
                for path, name in files:
                    z.write(path, name)
            stream.flush()
            return check(output)
        except BaseException:
            stream.close()
            output.unlink()
            raise


# The MIME types MIOTI serves game files with.
# Host MIME defaults differ by operating system, particularly for WASM and JS.
CONTENT_TYPES = {
    "html": "text/html; charset=utf-8", "htm": "text/html; charset=utf-8",
    "js": "text/javascript; charset=utf-8", "mjs": "text/javascript; charset=utf-8",
    "css": "text/css; charset=utf-8", "json": "application/json", "wasm": "application/wasm",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "webp": "image/webp", "svg": "image/svg+xml", "ico": "image/x-icon",
    "mp3": "audio/mpeg", "ogg": "audio/ogg", "oga": "audio/ogg", "wav": "audio/wav",
    "mp4": "video/mp4", "webm": "video/webm", "woff": "font/woff", "woff2": "font/woff2",
    "ttf": "font/ttf", "otf": "font/otf", "txt": "text/plain; charset=utf-8",
    "md": "text/markdown; charset=utf-8", "xml": "application/xml",
}


def content_headers(name):
    """Return the browser MIME type and optional content encoding."""
    name = name.lower()
    encoding = {".gz": "gzip", ".br": "br"}.get(name[-3:])
    if encoding:
        name = name[:-3]
    return CONTENT_TYPES.get(name.rpartition(".")[2] if "." in name else "",
                             "application/octet-stream"), encoding


# The game frame and response headers of the MIOTI Play Shell.
SANDBOX = "allow-scripts allow-same-origin allow-pointer-lock"
ALLOW = "autoplay; fullscreen; gamepad"
GAME_HEADERS = {
    "Content-Security-Policy": "frame-ancestors {shell}",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "cross-origin",
}


class LocalHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get("Host") != self.server.host:
            return self.send_error(400)
        name = unquote(urlsplit(self.path).path)
        if self.server.page is not None:
            if name != "/":
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(self.server.page)
            return
        if not name.startswith(PREFIX) or name[len(PREFIX):] not in self.server.assets:
            return self.send_error(404)
        entry = self.server.assets[name[len(PREFIX):]]
        mime, encoding = content_headers(name)
        self.send_response(200)
        self.send_header("Content-Type", mime)
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Content-Length", str(entry.file_size))
        # The same headers as MIOTI's game hosts, so a build that runs here runs there. HSTS is left
        # out: loopback is plain HTTP.
        for header, value in GAME_HEADERS.items():
            self.send_header(header, value.format(shell=self.server.shell))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with self.server.archive.open(entry) as src:
            shutil.copyfileobj(src, self.wfile)


def preview(path, width, height):
    require(all(240 <= n <= 3840 for n in (width, height)), "Viewport must be 240–3840 per side")
    assets = check(path)
    with ZipFile(path) as archive, ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler) as game, \
            ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler) as store:
        for server in (game, store):
            server.host = f"127.0.0.1:{server.server_port}"
        game.shell = f"http://{store.host}"
        game.page, game.assets, game.archive = None, assets, archive
        store.page = f"""<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MIOTI local preview</title><link rel="icon" href="data:,">
<style>body{{background:#071825;color:#cef6ed;font:16px system-ui;margin:2vw}}
main{{max-width:{width}px;margin:auto}}iframe{{width:100%;aspect-ratio:{width}/{height};border:0}}</style>
<main><p>MIOTI / Local preview &nbsp; {width} &times; {height}</p>
<iframe title="Game" sandbox="{SANDBOX}" allow="{ALLOW}" referrerpolicy="no-referrer"
src="http://{game.host}{PREFIX}index.html"></iframe>
<p>Resize the window to check small screens. Stop the server with Ctrl+C.</p></main>""".encode()
        threading.Thread(target=game.serve_forever, daemon=True).start()
        print(f"Open http://{store.host}/", flush=True)
        try:
            store.serve_forever()
        finally:
            game.shutdown()


def main():
    parser = argparse.ArgumentParser(prog="mioti", description=__doc__)
    parser.add_argument("--version", action="version", version=f"mioti {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("pack", help="Package a browser export and check it")
    build.add_argument("--store", action="store_true", help="Skip compression for highly compressible data")
    build.add_argument("folder", type=Path)
    build.add_argument("zip", type=Path)
    commands.add_parser("check", help="Check an existing build").add_argument("zip", type=Path)
    run = commands.add_parser("preview", help="Serve your own trusted build on loopback")
    run.add_argument("zip", type=Path)
    run.add_argument("--width", type=int, default=960)
    run.add_argument("--height", type=int, default=600)
    args = parser.parse_args()
    try:
        if args.command == "pack":
            pack(args.folder, args.zip, args.store)
        elif args.command == "check":
            check(args.zip)
        else:
            preview(args.zip, args.width, args.height)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, BadZipFile, RuntimeError, EOFError) as error:
        parser.exit(1, f"Check failed: {error}\n")


if __name__ == "__main__":
    main()
