#!/usr/bin/env python3
"""mioti: check, pack, preview and upload browser game builds for MIOTI Games."""
import argparse
import base64
from bisect import bisect_left
import contextlib
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import http.client
import io
import json
import os
import re
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import stat
import tempfile
import threading
import time
import unicodedata
from urllib.parse import parse_qsl, unquote, urlsplit
import webbrowser
from zipfile import BadZipFile, ZipFile, ZipInfo, ZIP_DEFLATED, ZIP_STORED

__version__ = "0.8.0"
GIB = 1 << 30
PREFIX = "/builds/local/demo/"
HTTP_TIMEOUT = 30
MAX_API_RESPONSE = 1 << 20
TOKEN = re.compile(r"mioti_dev_tok_[0-7][0-9A-HJKMNP-TV-Z]{25}_[A-Za-z0-9_-]{43}\Z")
BUILD_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
SECRET_TEXT = re.compile(r"mioti_dev_tok_[A-Za-z0-9_-]+")
URL_TEXT = re.compile(r"https?://[^\s<>'\"]+")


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
    threading = "on" if config["threads"] else "off"
    print(f"Godot web export: threads {threading}, {executable}.wasm {assets[executable + '.wasm'].file_size:,} bytes.")


# ---- mioti.json: the stats and leaderboards a build declares ----
#
# The rules are MIOTI's (mioti-player, .kiro/specs/stats/design.md, "The game file"). The platform
# refuses a declaration that breaks one and runs the build with stats off, so `check` stops on it.

STATS_FILE = "mioti.json"
STATS_FILE_BYTES = 16 * 1024
MAX_STATS = 16
MAX_DECLARED_BOARDS = 8
TITLE_UNITS = 40
AGGREGATES = ("sum", "max", "min", "last", "streak")
STAT_FIELDS = ("aggregate", "maximum")
BOARD_FIELDS = ("id", "stat", "title", "format")
BOARD_FORMATS = ("number", "duration")
STAT_ID = re.compile(r"[a-z0-9-]{1,32}")


class JSONObject(dict):
    """A parsed JSON object that remembers the keys it was given more than once."""

    def __init__(self, pairs):
        super().__init__(pairs)
        seen, self.repeated = set(), []
        for key, _ in pairs:
            if key in seen and key not in self.repeated:
                self.repeated.append(key)
            seen.add(key)


def whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def no_constant(name):
    raise ValueError(f"{name} isn't JSON")


def unpaired_surrogate(value):
    if isinstance(value, str):
        return any("\ud800" <= c <= "\udfff" for c in value)
    if isinstance(value, dict):
        return any(unpaired_surrogate(k) or unpaired_surrogate(v) for k, v in value.items())
    if isinstance(value, list):
        return any(unpaired_surrogate(v) for v in value)
    return False


def read_declaration(data):
    """Validates the bytes of a mioti.json.

    Returns (declaration, errors, warnings). Each problem is (path, message), where the path is a
    field such as `stats.kills.aggregate`, or `mioti.json` for the whole file. The declaration is
    None when there are errors, or else {"capabilities": {...}, "stats": {id: {"aggregate", "maximum"}},
    "boards": [{"id", "stat", "title", "format"}]} with defaults filled in.
    """
    errors, warnings = [], []
    if len(data) > STATS_FILE_BYTES:
        return None, [(STATS_FILE, f"is larger than 16 KiB ({STATS_FILE_BYTES:,} bytes)")], []
    try:
        root = json.loads(data.decode("utf-8"), object_pairs_hook=JSONObject, parse_constant=no_constant)
    except UnicodeDecodeError:
        return None, [(STATS_FILE, "isn't UTF-8 text")], []
    except ValueError as error:
        where = f" at line {error.lineno}, column {error.colno}" if hasattr(error, "lineno") else ""
        return None, [(STATS_FILE, f"isn't valid JSON{where}")], []
    if unpaired_surrogate(root):
        return None, [(STATS_FILE, "isn't valid JSON: it has an unpaired surrogate escape")], []
    if not isinstance(root, dict):
        return None, [(STATS_FILE, "must hold a JSON object")], []

    def field(parent, key):
        return f"{parent}.{key}" if STAT_ID.fullmatch(key) else f"{parent}[{json.dumps(key)}]"

    def repeated(path, value):
        for key in value.repeated:
            warnings.append((field(path, key) if path else key, "is given more than once: MIOTI reads the last one"))

    repeated("", root)
    for key in root:
        if key not in ("mioti", "stats", "boards", "capabilities"):
            warnings.append((key if STAT_ID.fullmatch(key) else json.dumps(key),
                             "isn't a field this version of mioti knows, so MIOTI ignores it"))
    if not (whole(root.get("mioti")) and root["mioti"] == 1):
        errors.append(("mioti", "must be 1"))

    requested, capabilities = root.get("capabilities", JSONObject([])), {}
    if not isinstance(requested, dict):
        errors.append(("capabilities", "must be an object"))
        requested = {}
    else:
        repeated("capabilities", requested)
    for capability in requested:
        if capability != "online_multiplayer":
            errors.append((field("capabilities", capability), "isn't a capability this version of MIOTI can grant"))
    online = requested.get("online_multiplayer")
    if online is not None:
        path = "capabilities.online_multiplayer"
        if not isinstance(online, dict):
            errors.append((path, "must be an object"))
        else:
            repeated(path, online)
            for key in online:
                if key not in ("protocol", "max_players"):
                    errors.append((field(path, key), "isn't a known field: online multiplayer has protocol and max_players"))
            protocol, players = online.get("protocol"), online.get("max_players")
            if not (whole(protocol) and protocol == 1):
                errors.append((f"{path}.protocol", "must be 1"))
            if not (whole(players) and players in (4, 6)):
                errors.append((f"{path}.max_players", "must be 4 or 6"))
            capabilities["online_multiplayer"] = {"protocol": protocol, "max_players": players}

    stats, declared = root.get("stats"), {}
    if stats is None:
        if not requested:
            errors.append(("stats", "is required when no capabilities are declared"))
    elif not isinstance(stats, dict):
        errors.append(("stats", "must be an object"))
    else:
        repeated("stats", stats)
        if not 1 <= len(stats) <= MAX_STATS:
            errors.append(("stats", f"must have 1 to {MAX_STATS} entries"))
        for sid, spec in stats.items():
            path = field("stats", sid)
            if not STAT_ID.fullmatch(sid):
                errors.append((path, "isn't a valid stat ID: use 1 to 32 lowercase letters, digits or hyphens"))
            if not isinstance(spec, dict):
                errors.append((path, "must be an object"))
                continue
            repeated(path, spec)
            for key in spec:
                if key not in STAT_FIELDS:
                    errors.append((field(path, key), "isn't a known field: a stat has aggregate and maximum"))
            aggregate = spec.get("aggregate")
            if "aggregate" not in spec:
                errors.append((f"{path}.aggregate", "is required"))
            elif aggregate not in AGGREGATES:
                errors.append((f"{path}.aggregate", "must be sum, max, min, last or streak"))
            maximum = spec.get("maximum", MAX_SAFE)
            if "maximum" in spec and aggregate == "streak":
                errors.append((f"{path}.maximum", "isn't allowed on a streak"))
            elif not (whole(maximum) and 1 <= maximum <= MAX_SAFE):
                errors.append((f"{path}.maximum", f"must be a whole number from 1 to {MAX_SAFE}"))
            declared[sid] = {"aggregate": aggregate, "maximum": maximum}

    boards, normal = root.get("boards", []), []
    if not isinstance(boards, list):
        errors.append(("boards", "must be an array"))
        boards = []
    elif len(boards) > MAX_DECLARED_BOARDS:
        errors.append(("boards", f"must have at most {MAX_DECLARED_BOARDS} entries"))
    ids, fed = set(), set()
    for i, board in enumerate(boards):
        path = f"boards[{i}]"
        if not isinstance(board, dict):
            errors.append((path, "must be an object"))
            continue
        repeated(path, board)
        for key in board:
            if key not in BOARD_FIELDS:
                errors.append((field(path, key), "isn't a known field: a board has id, stat, title and format"))
        bid, sid, title = board.get("id"), board.get("stat"), board.get("title")
        if "id" not in board:
            errors.append((f"{path}.id", "is required"))
        elif not (isinstance(bid, str) and STAT_ID.fullmatch(bid)):
            errors.append((f"{path}.id", "isn't a valid board ID: use 1 to 32 lowercase letters, digits or hyphens"))
        elif bid in ids:
            errors.append((f"{path}.id", f"`{bid}` is used by another board"))
        else:
            ids.add(bid)
        if "stat" not in board:
            errors.append((f"{path}.stat", "is required"))
        elif not (isinstance(sid, str) and isinstance(stats, dict) and sid in stats):
            errors.append((f"{path}.stat", "must be one of the stats declared in stats"))
        elif sid in fed:
            errors.append((f"{path}.stat", f"`{sid}` already feeds another board: each stat feeds at most one"))
        else:
            fed.add(sid)
        if "title" not in board:
            errors.append((f"{path}.title", "is required"))
        elif not (isinstance(title, str) and 1 <= len(title.encode("utf-16-le")) // 2 <= TITLE_UNITS
                  and not any(unicodedata.category(c) == "Cc" for c in title)):
            errors.append((f"{path}.title", f"must be 1 to {TITLE_UNITS} characters, with no control characters"))
        if board.get("format", "number") not in BOARD_FORMATS:
            errors.append((f"{path}.format", "must be number or duration"))
        normal.append({"id": bid, "stat": sid, "title": title, "format": board.get("format", "number")})
    if errors:
        return None, errors, warnings
    return {"capabilities": capabilities, "stats": declared, "boards": normal}, [], warnings


def problem(kind, path, message):
    return f"{kind}: {STATS_FILE} {message}" if path == STATS_FILE else f"{kind}: {STATS_FILE}: {path} {message}"


def check_declaration(data, quiet=False):
    """Prints a mioti.json's problems and fails on errors. Returns the declaration."""
    declaration, errors, warnings = read_declaration(data)
    for path, message in errors:
        print(problem("Error", path, message))
    if errors:
        raise ValueError(f"{STATS_FILE} has {len(errors)} problem{'s' if len(errors) > 1 else ''}. Fix "
                         f"{'them' if len(errors) > 1 else 'it'}, or remove {STATS_FILE} to publish without declared platform features.")
    if not quiet:
        for path, message in warnings:
            print(problem("Warning", path, message))
        stats, boards = len(declaration["stats"]), len(declaration["boards"])
        grants = ", ".join(declaration["capabilities"]) or "no capabilities"
        print(f"{STATS_FILE}: {stats} stat{'s' if stats != 1 else ''}, {boards} board{'s' if boards != 1 else ''}, {grants}.")
    return declaration


def read_limited(stream):
    """At most one byte past the mioti.json limit, so an oversized file is refused unread."""
    return stream.read(STATS_FILE_BYTES + 1)


def zip_declaration(z, assets, quiet=False):
    """Checks the build's mioti.json. Returns its declaration, or None when it has none."""
    if STATS_FILE not in assets:
        if not quiet:
            for name in assets:
                if name.lower() == STATS_FILE:
                    print(f"Warning: MIOTI reads only a lowercase {STATS_FILE} at the root. Rename {name}.")
            print(f"No {STATS_FILE}: this build requests no platform capabilities and declares no stats or leaderboards.")
        return None
    with z.open(assets[STATS_FILE]) as stream:
        return check_declaration(read_limited(stream), quiet)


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
    zip_declaration(z, assets)
    total = sum(entry.file_size for entry in assets.values())
    print(f"Checked {len(assets)} files, {total:,} expanded bytes. Local preflight only.")
    return assets


def check(path):
    if path.is_dir():
        return check_folder(path)
    require(path.suffix.lower() == ".zip", "Choose a .zip file or a folder")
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


def collect(source):
    """The files `pack` takes from an export folder, as (path, name) in ZIP order."""
    require(source.is_dir() and (source/"index.html").is_file(), "Select the folder containing index.html")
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
    return files


def write_zip(files, stream, store):
    method = ZIP_STORED if store else ZIP_DEFLATED
    with ZipFile(stream, "w", method, compresslevel=9) as z:
        for path, name in files:
            z.write(path, name)
    stream.flush()


def check_folder(source):
    """Checks an export folder as `pack` would ZIP it, without keeping the ZIP."""
    files = collect(source)
    if not any(name == STATS_FILE for _, name in files) and Path(STATS_FILE).is_file():
        print(f"Note: `mioti pack` would add ./{STATS_FILE} from the current folder; this checks only {source}.")
    with tempfile.TemporaryFile() as stream:
        write_zip(files, stream, store=False)
        size = stream.tell()
        stream.seek(0)
        with ZipFile(stream) as z:
            assets = validate(z, size)
    print(f"{source}  folder checked. Pack it to make the ZIP.")
    return assets


def pack(source, output, store=False):
    require(source.is_dir() and (source/"index.html").is_file(), "Select the folder containing index.html")
    require(output.suffix.lower() == ".zip", "Output must end in .zip")
    require(source.resolve() not in output.resolve().parents, "Write the ZIP outside the export folder")
    files = collect(source)
    own = [name for _, name in files if name.lower() == STATS_FILE]
    fallback = Path.cwd() / STATS_FILE
    inside = source.resolve() in fallback.resolve().parents
    if not own and not inside and (fallback.is_file() or fallback.is_symlink()):
        # The declaration often lives beside the project, not in the engine's export folder.
        require(not fallback.is_symlink(), f"Remove link {fallback}")
        require(len(files) < 10000, f"Entry limit at {STATS_FILE}")
        print(f"Including ./{STATS_FILE} from the current folder.")
        files.append((fallback, STATS_FILE))
        files.sort(key=lambda item: source / item[1])
    elif own and own[0] != STATS_FILE and fallback.is_file():
        raise ValueError(f"Rename {own[0]} to {STATS_FILE}, or remove it to use ./{STATS_FILE}: "
                         f"MIOTI reads only a lowercase {STATS_FILE}")
    declared = next((path for path, name in files if name == STATS_FILE), None)
    if declared is not None:
        with declared.open("rb") as stream:
            check_declaration(read_limited(stream), quiet=True)
    # Exclusive creation keeps an existing build untouched, including on failure.
    with output.open("xb") as stream:
        try:
            write_zip(files, stream, store)
            return check(output)
        except BaseException:
            stream.close()
            output.unlink()
            raise


# ---- Developer uploads ----


def redact(value):
    """Keep credentials and upload locations out of every user-visible error."""
    text = SECRET_TEXT.sub("[redacted]", str(value))
    return URL_TEXT.sub("[redacted URL]", text)


def credentials():
    token = os.environ.get("MIOTI_TOKEN", "")
    require(bool(TOKEN.fullmatch(token)), "MIOTI_TOKEN is missing or invalid")
    raw = os.environ.get("MIOTI_API_URL", "")
    require(raw != "", "MIOTI_API_URL is missing")
    parts = urlsplit(raw)
    require(parts.scheme in ("https", "http") and parts.netloc and parts.hostname,
            "MIOTI_API_URL must be an HTTPS URL")
    require(parts.username is None and parts.password is None and "?" not in raw and "#" not in raw,
            "MIOTI_API_URL must not contain credentials, a query, or a fragment")
    loopback = parts.hostname in ("localhost", "127.0.0.1", "::1")
    require(parts.scheme == "https" or loopback,
            "MIOTI_API_URL must use HTTPS (HTTP is allowed only on loopback)")
    require(parts.path == "" or parts.path.startswith("/"), "MIOTI_API_URL has an invalid path")
    base_path = parts.path.rstrip("/")
    return token, parts, base_path


def connection(parts):
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    return cls(parts.hostname, parts.port, timeout=HTTP_TIMEOUT)


def api_json(method, suffix, body=None):
    """Make one API request. Callers decide whether a request is safe to repeat."""
    token, parts, base_path = credentials()
    data = None if body is None else json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "Authorization": "Bearer " + token,
        "User-Agent": f"mioti/{__version__}",
    }
    if data is not None:
        headers.update({"Content-Type": "application/json", "Content-Length": str(len(data))})
    client = connection(parts)
    try:
        client.request(method, base_path + suffix, body=data, headers=headers)
        response = client.getresponse()
        payload = response.read(MAX_API_RESPONSE + 1)
    except (OSError, http.client.HTTPException) as error:
        raise RuntimeError("The MIOTI API could not be reached") from error
    finally:
        client.close()
    require(not 300 <= response.status < 400, "The MIOTI API returned a redirect; redirects are refused")
    require(200 <= response.status < 300, f"The MIOTI API returned HTTP {response.status}")
    require(len(payload) <= MAX_API_RESPONSE, "The MIOTI API response is too large")
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise ValueError("The MIOTI API returned invalid JSON") from error
    require(isinstance(value, dict), "The MIOTI API returned an invalid response")
    return value


def file_digest(path):
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def upload_instruction(value):
    build_id, upload = value.get("build_id"), value.get("upload")
    require(isinstance(build_id, str) and BUILD_ID.fullmatch(build_id),
            "The MIOTI API returned an invalid build ID")
    require(isinstance(upload, dict), "The MIOTI API returned an invalid upload instruction")
    url, method, headers = upload.get("url"), upload.get("method"), upload.get("headers")
    require(isinstance(url, str), "The MIOTI API returned an invalid upload URL")
    parts = urlsplit(url)
    require(parts.scheme == "https" and parts.netloc and parts.hostname and parts.username is None
            and parts.password is None and "#" not in url,
            "The MIOTI API returned a non-HTTPS or invalid upload URL")
    require(method == "PUT", "The MIOTI API returned an unsupported upload method")
    require(isinstance(headers, dict), "The MIOTI API returned invalid upload headers")
    clean = {}
    forbidden = {"authorization", "proxy-authorization", "cookie", "host", "content-length",
                 "transfer-encoding", "connection"}
    for name, header_value in headers.items():
        require(isinstance(name, str) and HEADER_NAME.fullmatch(name) and name.lower() not in forbidden,
                "The MIOTI API returned an unsafe upload header")
        require(isinstance(header_value, str) and "\r" not in header_value and "\n" not in header_value,
                "The MIOTI API returned an unsafe upload header value")
        require(name.lower() not in clean, "The MIOTI API returned duplicate upload headers")
        clean[name.lower()] = (name, header_value)
    return build_id, parts, [item for item in clean.values()]


def stream_upload(path, parts, method, headers, size):
    """Send the ZIP once, without carrying API credentials to the upload origin."""
    client = connection(parts)
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    try:
        client.putrequest(method, target, skip_accept_encoding=True)
        for name, value in headers:
            client.putheader(name, value)
        client.putheader("Content-Length", str(size))
        client.endheaders()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                client.send(chunk)
        response = client.getresponse()
        response.read(MAX_API_RESPONSE + 1)
    except (OSError, http.client.HTTPException) as error:
        raise RuntimeError("The build upload failed") from error
    finally:
        client.close()
    require(not 300 <= response.status < 400, "The upload origin returned a redirect; redirects are refused")
    require(200 <= response.status < 300, f"The upload origin returned HTTP {response.status}")


def upload(path, notes=None):
    # A ZIP can contain credential-shaped names or URLs. Preserve check's useful output while
    # applying the upload command's stricter rule that secrets and signed URLs never reach stdout.
    checked = io.StringIO()
    try:
        with contextlib.redirect_stdout(checked):
            check(path)
    finally:
        print(redact(checked.getvalue()), end="")
    size, digest = file_digest(path)
    request = {"size_bytes": size, "sha256": digest}
    if notes is not None:
        request["notes"] = notes
    value = api_json("POST", "/cli/v1/builds", request)
    build_id, parts, headers = upload_instruction(value)
    stream_upload(path, parts, "PUT", headers, size)
    print(f"Build {redact(build_id)} uploaded.")
    print(f"Check status: mioti status {redact(build_id)}")
    return build_id


def safe_status_text(value, field):
    require(isinstance(value, str) and value and len(value) <= 500 and not any(
        unicodedata.category(char) == "Cc" for char in value), f"The MIOTI API returned an invalid {field}")
    return redact(value)


def status(build_id):
    require(bool(BUILD_ID.fullmatch(build_id)), "Build ID is invalid")
    value = api_json("GET", "/cli/v1/builds/" + build_id)
    returned = value.get("build_id", build_id)
    require(returned == build_id, "The MIOTI API returned a different build ID")
    phase = safe_status_text(value.get("phase"), "phase")
    print(f"Build {redact(build_id)}: {phase}")
    failure = value.get("failure")
    if failure is not None:
        require(isinstance(failure, dict), "The MIOTI API returned an invalid failure")
        code = safe_status_text(failure.get("code"), "failure code")
        message = safe_status_text(failure.get("message"), "failure message")
        print(f"Failure: {code}: {message}")
    return value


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
ALLOW = "autoplay; fullscreen; gamepad; cross-origin-isolated"
GAME_CSP = "; ".join([
    "sandbox allow-scripts allow-same-origin allow-pointer-lock",
    "default-src 'none'",
    "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'",
    "worker-src 'self' blob:",
    "connect-src 'self' {rooms}",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self' data:",
    "media-src 'self' blob:",
    "manifest-src 'self'",
    "frame-src 'none'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors {shell}",
])
GAME_HEADERS = {
    "Content-Security-Policy": GAME_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "cross-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Embedder-Policy": "require-corp",
}
SHELL_HEADERS = {
    "Content-Security-Policy": "; ".join([
        "default-src 'none'", "script-src 'unsafe-inline'", "style-src 'unsafe-inline'",
        "img-src data:", "frame-src {game}", "connect-src 'self'", "form-action 'none'",
        "frame-ancestors 'none'", "object-src 'none'", "base-uri 'none'",
    ]),
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Embedder-Policy": "require-corp",
}


class LocalHandler(BaseHTTPRequestHandler):
    """Serves the game's files on one port, and the preview page, bridge and rooms on the other."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.headers.get("Host") != self.server.host:
            return self.send_error(400)
        parts = urlsplit(self.path)
        name = unquote(parts.path)
        if self.server.page is not None:
            if name == "/rooms":
                return self.rooms()
            if name != "/":
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            for header, value in SHELL_HEADERS.items():
                self.send_header(header, value.format(game=self.server.game_origin))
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
            self.send_header(header, value.format(shell=self.server.shell, rooms=self.server.rooms))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with self.server.archive.open(entry) as src:
            shutil.copyfileobj(src, self.wfile)

    def do_POST(self):
        # Only the preview page may call the bridge: not the game, which has its own origin.
        if (self.server.page is None or self.headers.get("Host") != self.server.host
                or self.headers.get("Origin") != f"http://{self.server.host}"):
            return self.send_error(403)
        parts = urlsplit(self.path)
        query = dict(parse_qsl(parts.query))
        session = query.get("session", "")
        if not re.fullmatch(r"[0-9a-f-]{36}", session):
            return self.send_error(400)
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 <= size <= 8 * 1024 * 1024:
            return self.send_error(413)
        body = self.rfile.read(size)
        if parts.path == "/invite":
            self.server.platform.invite(session, query.get("code"))
            return self.reply({})
        if parts.path != "/bridge" or query.get("player") not in [str(n) for n in range(1, MAX_PLAYERS + 1)]:
            return self.send_error(404)
        try:
            request = json.loads(body)
            kind, payload = request["type"], decode_bytes(request["payload"])
        except (ValueError, KeyError, TypeError):
            return self.reply({"error": {"code": "invalid", "message": "Invalid request."}})
        outcome, value = self.server.platform.bridge(int(query["player"]), session, kind, payload)
        self.reply({"ok": encode_bytes(value)} if outcome == "ok" else {"error": value})

    def reply(self, value):
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def rooms(self):
        # Like MIOTI's room service, accept sockets only from the game's origin.
        key = self.headers.get("Sec-WebSocket-Key", "")
        if (self.headers.get("Origin") != self.server.game_origin
                or self.headers.get("Upgrade", "").lower() != "websocket" or not key):
            return self.send_error(403)
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True
        socket = WebSocket(self.rfile, self.wfile)
        platform, conn = self.server.platform, object()
        platform.connect(conn, socket.send)
        try:
            while True:
                text = socket.receive()
                if text is None or not platform.receive(conn, text):
                    break
            socket.close()
        except (EOFError, OSError):
            pass
        finally:
            platform.disconnect(conn)


def serve(path, width, height):
    """Starts the preview's two servers and returns (game, store, platform). Stop with `stop`."""
    require(all(240 <= n <= 3840 for n in (width, height)), "Viewport must be 240–3840 per side")
    assets = check(path)
    archive = ZipFile(path)
    game = ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)
    store = ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)
    for server in (game, store):
        server.daemon_threads = True
        server.host = f"127.0.0.1:{server.server_port}"
    game.shell = f"http://{store.host}"
    game.rooms = f"ws://{store.host}"
    game.page, game.assets, game.archive = None, assets, archive
    store.game_origin = f"http://{game.host}"
    declaration = zip_declaration(archive, assets, quiet=True)
    store.platform = LocalPlatform(f"ws://{store.host}/rooms", declaration=declaration)
    store.page = f"""<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MIOTI local preview</title><link rel="icon" href="data:,">
<style>body{{background:#071825;color:#cef6ed;font:16px system-ui;margin:2vw}}a{{color:#8fe3cf}}
main{{max-width:{width}px;margin:auto}}iframe{{width:100%;aspect-ratio:{width}/{height};border:0}}</style>
<main><p>MIOTI / Local preview &nbsp; {width} &times; {height} &nbsp; <span id="who"></span></p>
<iframe title="Game" sandbox="{SANDBOX}" allow="{ALLOW}" referrerpolicy="no-referrer"
src="http://{game.host}{PREFIX}index.html"></iframe>
<p id="invite" hidden><a></a></p><p id="mode"></p>
<p>Signed in as a local test player. Saves, scores, stats and rooms last until you stop the server with Ctrl+C.
Open <code>?player=2</code> in another tab to play as someone else.</p></main>
<script>document.getElementById('who').textContent = 'Player ' + (new URLSearchParams(location.search).get('player') || '1');
{SHELL_SCRIPT}</script>""".encode()
    for server in (game, store):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    return game, store, store.platform


def stop(game, store):
    for server in (game, store):
        server.shutdown()
        server.server_close()
    game.archive.close()


def preview(path, width, height, players=0):
    game, store, _ = serve(path, width, height)
    urls = [f"http://{store.host}/?player={n}" for n in range(1, max(players, 1) + 1)]
    print(f"Open {urls[0]}", flush=True)
    if players:
        print("Players: " + "  ".join(urls), flush=True)
        for url in urls:
            webbrowser.open(url)
    try:
        threading.Event().wait()
    finally:
        stop(game, store)


# ---- A local Play Shell and room service, for `preview` ----
#
# These answer the way MIOTI's Play Shell and room service do, from memory, for one preview. The
# messages follow the protocol schema (mioti-sdk-js, schema/v1); the tests check them against it.

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
ROOM_CODE = re.compile(r"^[A-HJ-NP-Z2-9]{7}$")
SECRET = re.compile(r"^[A-Za-z0-9_-]{32}$")
BOARD = re.compile(r"^[a-z0-9-]{1,32}$")
SAVE_BYTES = 5 * 1024 * 1024
MAX_SAFE = (1 << 53) - 1
MAX_PLAYERS = 6
TICKET_SECONDS = 60
SEAT_HOLD_SECONDS = 45
ROOM_SECONDS = 7200
ROOM_MESSAGE_BYTES = 16000
ROOM_MESSAGES_PER_MINUTE = 120
TICKETS_PER_MINUTE = 12
INPUT_MODES = ("kbm", "gamepad", "touch")
INPUT_MODES_PER_SECOND = 4


def nonce():
    return base64.urlsafe_b64encode(secrets.token_bytes(24)).decode()


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class BridgeError(Exception):
    def __init__(self, code, message, current=None):
        super().__init__(message)
        self.code, self.current = code, current


class LocalPlatform:
    """The Play Shell's answers and the room service, for the players of one preview.

    Player n (1 to 6) is signed in as "Player n". Saves, stats and boards last while the preview
    runs. `declaration` is the build's checked mioti.json (see read_declaration), or None.
    """

    def __init__(self, signaling_url, clock=time.time, declaration=None):
        self.signaling_url, self.clock = signaling_url, clock
        self.lock = threading.RLock()
        self.saves, self.boards, self.multiplayer = {}, {}, set()
        self.declared = declaration["stats"] if declaration else {}
        # Board ID -> (stat, order), and stat -> board ID, for the declared boards.
        self.fed = {b["id"]: (b["stat"], "lower" if self.declared[b["stat"]]["aggregate"] == "min" else "higher")
                    for b in (declaration["boards"] if declaration else [])}
        self.board_of = {stat: board for board, (stat, _) in self.fed.items()}
        self.stats, self.discovered = {}, {}
        self.invites, self.tickets, self.ticket_times = {}, {}, {}
        self.hosting, self.mode_times = {}, {}
        self.rooms, self.conns = {}, {}

    # -- Bridge requests, as the Play Shell answers them --

    def bridge(self, player, session, kind, payload):
        """Answers one request: ("ok", value) or ("error", {code, message[, currentVersion]})."""
        with self.lock:
            try:
                return "ok", self._answer(player, session, kind, payload)
            except BridgeError as error:
                result = {"code": error.code, "message": str(error)}
                if error.current is not None:
                    result["currentVersion"] = error.current
                return "error", result

    def _answer(self, player, session, kind, p):
        if kind == "stats.reportRoom":
            # In the protocol so games can write the call; MIOTI can't verify room results yet.
            raise BridgeError("not_supported", "Room results aren't supported yet.")
        if not isinstance(p, dict):
            raise BridgeError("invalid", "Invalid request.")
        info = {"displayName": f"Player {player}"}
        playing = session in self.multiplayer
        if kind == "ready":
            return {"protocol": 1, "signedIn": True, "player": None if playing else info}
        if kind == "player":
            return None if playing else info
        if kind == "multiplayer.config":
            if p != {"version": 1}:
                raise BridgeError("invalid", "Invalid request.")
            times = [t for t in self.ticket_times.get(player, []) if t > self.clock() - 60]
            if len(times) >= TICKETS_PER_MINUTE:
                raise BridgeError("rate_limited", "Too many requests. Try again in a minute.")
            self.ticket_times[player] = times + [self.clock()]
            self.multiplayer.add(session)
            ticket = nonce()
            self.tickets[ticket] = (player, self.clock() + TICKET_SECONDS)
            return {"signalingUrl": self.signaling_url, "ticket": ticket, "iceServers": []}
        if kind == "multiplayer.invite":
            if not p:
                return {"code": self.invites.pop(session, None)}
            code = p.get("code")
            if list(p) != ["code"] or not (code is None or (isinstance(code, str) and ROOM_CODE.match(code))):
                raise BridgeError("invalid", "Invalid request.")
            if code and not playing:
                raise BridgeError("invalid", "Start multiplayer first.")
            self.hosting[session] = code
            return {"code": code}
        if kind in ("multiplayer.share", "multiplayer.inviteLink"):
            if p:
                raise BridgeError("invalid", "Invalid request.")
            hosting = playing and self.hosting.get(session)
            if kind == "multiplayer.share":
                if not hosting:
                    raise BridgeError("invalid", "Host a room first.")
                return None
            # MIOTI's links are https://. A preview has none to share: the page shows a local link.
            return {"url": None}
        if kind == "input.mode":
            if list(p) != ["mode"] or p["mode"] not in INPUT_MODES:
                raise BridgeError("invalid", "Invalid request.")
            now = self.clock()
            times = [t for t in self.mode_times.get(session, []) if now - t < 1]
            if len(times) >= INPUT_MODES_PER_SECOND:
                raise BridgeError("rate_limited", "Too many input mode changes.")
            self.mode_times[session] = times + [now]
            return None
        if kind == "stats.report":
            return self._report(player, playing, p)
        if kind == "stats.get":
            if p:
                raise BridgeError("invalid", "Invalid request.")
            return self._stats_result(player)
        saves = self.saves.setdefault(player, {})
        if kind in ("save", "load", "delete"):
            slot = p.get("slot")
            if not (isinstance(slot, int) and not isinstance(slot, bool) and 0 <= slot <= 4):
                raise BridgeError("invalid", "Invalid request.")
        if kind == "save":
            data, expected = p.get("data"), p.get("expectedVersion")
            if not (isinstance(data, (str, bytes)) and len(data) <= SAVE_BYTES):
                raise BridgeError("invalid", "Invalid request.")
            if expected is not None and not (isinstance(expected, int) and 0 <= expected <= MAX_SAFE):
                raise BridgeError("invalid", "Invalid request.")
            current = saves.get(slot)
            version = current["meta"]["version"] if current else 0
            if expected is not None and expected != version:
                raise BridgeError("version_conflict", "The save changed since it was read.", version)
            size = len(data.encode()) if isinstance(data, str) else len(data)
            others = sum(s["meta"]["sizeBytes"] for n, s in saves.items() if n != slot)
            if others + size > SAVE_BYTES:
                raise BridgeError("quota_exceeded", "Over the save quota.")
            meta = {"slot": slot, "version": version + 1, "updatedAt": utc(self.clock()), "sizeBytes": size}
            saves[slot] = {"meta": meta, "data": data}
            return meta
        if kind == "load":
            return saves.get(slot)
        if kind == "list":
            return [saves[n]["meta"] for n in sorted(saves)]
        if kind == "delete":
            saves.pop(slot, None)
            return None
        if kind in ("score", "leaderboard"):
            board = p.get("board")
            if not (isinstance(board, str) and BOARD.match(board)):
                raise BridgeError("invalid", "Invalid request.")
            entries = self.boards.setdefault(board, {})
        if kind == "score":
            score = p.get("score")
            if not (isinstance(score, int) and not isinstance(score, bool) and 0 <= score <= MAX_SAFE):
                raise BridgeError("invalid", "Invalid request.")
            if board in self.fed:
                raise BridgeError("invalid", f"`{board}` is fed by the stat `{self.fed[board][0]}`; report stats instead.")
            if playing:
                raise BridgeError("invalid", "Peer-hosted sessions are unranked.")
            best = entries.get(player)
            if best and best[0] >= score:
                return {"bestScore": best[0], "isNewBest": False}
            entries[player] = (score, self.clock())
            return {"bestScore": score, "isNewBest": True}
        if kind == "leaderboard":
            limit = p.get("limit")
            if not (isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= 50):
                raise BridgeError("invalid", "Invalid request.")
            lower = board in self.fed and self.fed[board][1] == "lower"
            ranked = sorted(entries.items(), key=lambda e: (e[1][0] if lower else -e[1][0], e[1][1]))
            rows, rank = [], 0
            for i, (who, (score, at)) in enumerate(ranked[:limit]):
                rank = rank if rows and rows[-1]["score"] == score else i + 1
                rows.append({"rank": rank, "displayName": f"Player {who}", "score": score, "achievedAt": utc(at)})
            return rows
        raise BridgeError("invalid", "Unknown request.")

    def _report(self, player, playing, p):
        """`stats.report`: checks every stat against the declaration, then applies them all."""
        stats = p.get("stats")
        if list(p) != ["stats"] or not isinstance(stats, dict) or not 1 <= len(stats) <= MAX_STATS:
            raise BridgeError("invalid", f"stats must have 1 to {MAX_STATS} entries.")
        for sid, value in stats.items():
            if not STAT_ID.fullmatch(sid):
                raise BridgeError("invalid", "Stat IDs must match ^[a-z0-9-]{1,32}$.")
            if not (isinstance(value, bool) or (whole(value) and 0 <= value <= MAX_SAFE)):
                raise BridgeError("invalid", f"`{sid}` must be an integer from 0 to {MAX_SAFE} or a boolean.")
        if playing:
            raise BridgeError("invalid", "Peer-hosted sessions are unranked.")
        new = {}
        for sid, value in stats.items():
            spec = self.declared.get(sid)
            if spec is None:
                # Discovery: the preview takes an undeclared stat, MIOTI won't. A boolean is a streak.
                aggregate = self.discovered.get(sid, "streak" if isinstance(value, bool) else "sum")
                spec, new[sid] = {"aggregate": aggregate, "maximum": MAX_SAFE}, aggregate
            if spec["aggregate"] == "streak" and not isinstance(value, bool):
                raise BridgeError("invalid", f"`{sid}` is a streak: report true or false.")
            if spec["aggregate"] != "streak" and isinstance(value, bool):
                raise BridgeError("invalid", f"`{sid}` takes a number, not true or false.")
            if not isinstance(value, bool) and value > spec["maximum"]:
                raise BridgeError("invalid", f"`{sid}` is over its maximum of {spec['maximum']}.")
        for sid, aggregate in new.items():
            if sid not in self.discovered:
                self.discovered[sid] = aggregate
                snippet = json.dumps({sid: {"aggregate": aggregate}})[1:-1]
                how = ("counts it as a streak" if aggregate == "streak"
                       else "adds it up as a sum (the aggregate can be sum, max, min or last)")
                print(f"Warning: the game reported `{sid}`, which {STATS_FILE} doesn't declare. The preview {how}, "
                      f"but MIOTI refuses undeclared stats. Declare it in \"stats\" in {STATS_FILE}:\n    {snippet}",
                      flush=True)
        record = self.stats.setdefault(player, {"values": {}, "current": {}})
        values, current = record["values"], record["current"]
        for sid, value in stats.items():
            aggregate = (self.declared.get(sid) or {}).get("aggregate") or self.discovered[sid]
            old = values.get(sid)
            if aggregate == "sum":
                value = min((old or 0) + value, MAX_SAFE)
            elif aggregate == "max":
                value = value if old is None else max(old, value)
            elif aggregate == "min":
                value = value if old is None else min(old, value)
            elif aggregate == "streak":
                current[sid] = current.get(sid, 0) + 1 if value else 0
                value = max(old or 0, current[sid])
            values[sid] = value
            board = self.board_of.get(sid)
            if board and value != old:
                # A player is on a higher-first board once above 0, and on a lower-first one at once.
                entries = self.boards.setdefault(board, {})
                if self.fed[board][1] == "lower" or value > 0:
                    entries[player] = (value, self.clock())
                else:
                    entries.pop(player, None)
        return self._stats_result(player)

    def _stats_result(self, player):
        record = self.stats.get(player, {"values": {}, "current": {}})
        result = {}
        for sid in sorted(record["values"]):
            result[sid] = {"value": record["values"][sid]}
            if sid in record["current"]:
                result[sid]["current"] = record["current"][sid]
        return {"stats": result}

    def invite(self, session, code):
        """The shell page opened an invite link for `code`: the game reads it with `multiplayer.invite`."""
        with self.lock:
            if ROOM_CODE.match(code or ""):
                self.invites[session] = code

    # -- The room service --

    def connect(self, conn, send):
        """A socket opened. `send(message)` delivers to it; returning False from it is fine."""
        with self.lock:
            self.conns[conn] = {"send": send, "seat": None, "minute": None, "hits": 0}

    def receive(self, conn, text):
        """One text frame from `conn`. Returns True to keep the socket open."""
        with self.lock:
            state = self.conns.get(conn)
            if state is None:
                return False
            try:
                if len(text.encode()) > ROOM_MESSAGE_BYTES:
                    raise BridgeError("invalid", "")
                try:
                    m = json.loads(text)
                except ValueError:
                    raise BridgeError("invalid", "") from None
                if not isinstance(m, dict):
                    raise BridgeError("invalid", "")
                if m.get("type") in ("create", "join"):
                    self._admit(conn, state, m)
                elif m.get("type") in ("signal", "lock", "leave", "ping"):
                    self._active(conn, state, m)
                else:
                    raise BridgeError("invalid", "")
                return True
            except BridgeError as error:
                state["send"]({"type": "error", "error": error.code})
                if error.code == "peer_unavailable":
                    return True
                self.disconnect(conn)
                return False

    def disconnect(self, conn):
        with self.lock:
            state = self.conns.pop(conn, None)
            if state and state["seat"]:
                self._leave(state["seat"], hold=SEAT_HOLD_SECONDS)

    def _post(self, seat, message):
        if seat.get("conn") in self.conns:
            self.conns[seat["conn"]]["send"](message)

    def _live(self, room):
        now = self.clock()
        room["seats"] = [s for s in room["seats"] if s["id"] == "host" or s.get("until") is None or s["until"] > now]
        return room["seats"]

    def _alive(self, room):
        now = self.clock()
        host = room["seats"][0] if room and room["seats"] else None
        return bool(host) and room["expires"] > now and (host.get("until") is None or host["until"] > now)

    def _admit(self, conn, state, m):
        if state["seat"] or not (isinstance(m.get("ticket"), str) and SECRET.match(m["ticket"])):
            raise BridgeError("ticket", "")
        player, expires = self.tickets.pop(m["ticket"], (None, 0))
        if player is None or expires <= self.clock():
            raise BridgeError("ticket", "")
        resume = m.get("resume")
        if resume is not None and not (isinstance(resume, str) and SECRET.match(resume)):
            raise BridgeError("resume_denied", "")
        create = m["type"] == "create" and not resume
        queue = m.get("queue")
        if queue is not None and not (isinstance(queue, str) and BOARD.fullmatch(queue)):
            raise BridgeError("invalid", "")
        if create and queue is not None and (m.get("public") is not True or m.get("capacity") not in (2, 4)
                                              or "maxPlayers" in m):
            raise BridgeError("invalid", "")
        if not create and queue is not None and (m.get("discover") is not True or m.get("code") is not None
                                                  or m.get("room") is not None):
            raise BridgeError("invalid", "")
        given = m.get("code", m.get("room"))
        if not create and given is not None and not isinstance(given, str):
            raise BridgeError("not_found", "")
        key = "".join(secrets.choice(ALPHABET) for _ in range(7)) if create else (given or "").strip().upper()
        if not key and not resume and m.get("discover") is True:
            open_rooms = [r for r in self.rooms.values() if self._alive(r) and r["public"] and not r["locked"]
                          and r.get("queue") == queue and r["seats"][0].get("conn") and len(self._live(r)) < r["max"]
                          and not any(s["owner"] == player for s in r["seats"])]
            key = secrets.choice(open_rooms)["code"] if open_rooms else ""
        if not ROOM_CODE.match(key):
            raise BridgeError("not_found", "")
        if create:
            while key in self.rooms:
                key = "".join(secrets.choice(ALPHABET) for _ in range(7))
            room = {"code": key, "seats": [],
                    "max": m["capacity"] if queue is not None else 6 if m.get("maxPlayers") == 6 else 4,
                    "queue": queue, "public": m.get("public") is True, "locked": False, "full_sent": False,
                    "expires": self.clock() + ROOM_SECONDS}
            self.rooms[key] = room
        else:
            room = self.rooms.get(key)
            if not self._alive(room):
                raise BridgeError("not_found", "")
        seats = self._live(room)
        if resume:
            seat = next((s for s in seats if s["owner"] == player and s["secret"] == digest(resume)), None)
            if seat is None:
                raise BridgeError("resume_denied", "")
            if seat.get("conn") in self.conns:
                self.conns[seat["conn"]]["seat"] = None
        else:
            if room["locked"]:
                raise BridgeError("locked", "")
            if not create and not seats[0].get("conn"):
                raise BridgeError("host_away", "")
            if len(seats) >= room["max"]:
                raise BridgeError("full", "")
            if any(s["owner"] == player for s in seats):
                raise BridgeError("duplicate", "")
            seat = {"id": "host" if create else nonce()[:12], "owner": player, "room": key}
            seats.append(seat)
        secret = nonce()
        seat.update(secret=digest(secret), conn=conn, until=None, directFirst=m.get("directFirst") is True,
                    name=f"Player {player}")
        state["seat"] = seat
        state["send"]({"type": "room", "code": key, "room": key, "id": seat["id"], "host": seat["id"] == "host",
                       "resume": secret, "locked": room["locked"]})
        host = seats[0]

        def notify(guest):
            note = {"type": "guest", "id": guest["id"], "guest": guest["id"]}
            if host["directFirst"] and guest["directFirst"]:
                note["directFirst"] = True
            self._post(host, note)

        if seat is host:
            for guest in seats[1:]:
                if guest.get("conn"):
                    notify(guest)
        elif host.get("conn"):
            notify(seat)
        self._roster(room)
        if room.get("queue") is not None and len(self._live(room)) >= room["max"] and not room["full_sent"]:
            room["locked"], room["full_sent"] = True, True
            for member in room["seats"]:
                self._post(member, {"type": "full"})

    def _roster(self, room):
        """Tells every connected member who is in the room, as MIOTI's room service does."""
        present = [s for s in room["seats"] if s.get("conn") in self.conns]
        message = {"type": "roster", "seats": [{"id": s["id"], "name": s["name"]} for s in present]}
        for seat in present:
            self._post(seat, message)

    def _active(self, conn, state, m):
        seat = state["seat"]
        if seat is None:
            raise BridgeError("expired", "")
        minute = int(self.clock() // 60)
        if state["minute"] != minute:
            state["minute"], state["hits"] = minute, 0
        state["hits"] += 1
        if state["hits"] > ROOM_MESSAGES_PER_MINUTE:
            raise BridgeError("limited", "")
        room = self.rooms.get(seat["room"])
        if not self._alive(room) or seat not in room["seats"]:
            raise BridgeError("expired", "")
        host = seat["id"] == "host"
        if m["type"] == "signal":
            to = m.get("to", m.get("guest")) if host else "host"
            peer = next((s for s in room["seats"] if s["id"] == to and s.get("conn")), None)
            if peer is None or peer is seat:
                raise BridgeError("peer_unavailable", "")
            data = m.get("data", m.get("signal"))
            if not isinstance(data, dict):
                raise BridgeError("invalid", "")
            self._post(peer, {"type": "signal", "from": seat["id"], "to": to, "data": data})
        elif m["type"] == "ping":
            state["send"]({"type": "pong"})
        elif m["type"] == "lock":
            if not host:
                raise BridgeError("forbidden", "")
            locked = m.get("locked", m.get("lock", True))
            if not isinstance(locked, bool):
                raise BridgeError("invalid", "")
            room["locked"] = locked
            state["send"]({"type": "lock", "locked": locked})
        else:
            state["seat"] = None
            self._leave(seat, hold=0)

    def _leave(self, seat, hold):
        room = self.rooms.get(seat["room"])
        seat["conn"] = None
        seat["until"] = self.clock() + hold
        if room is None:
            return
        if seat["id"] == "host":
            if hold == 0:
                room["expires"] = self.clock()
                for guest in room["seats"][1:]:
                    self._post(guest, {"type": "closed"})
        elif room["seats"] and room["seats"][0].get("conn"):
            self._post(room["seats"][0], {"type": "left", "id": seat["id"]})
        self._live(room)
        if not (seat["id"] == "host" and hold == 0):
            self._roster(room)


WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WebSocket:
    """The server side of RFC 6455, enough for the room service: text frames, ping, close."""

    def __init__(self, rfile, wfile):
        self.rfile, self.wfile, self.lock = rfile, wfile, threading.Lock()

    def _read(self, n):
        data = self.rfile.read(n)
        if len(data) != n:
            raise EOFError
        return data

    def receive(self):
        """The next text message, or None once the socket closes."""
        while True:
            head = self._read(2)
            fin, opcode, masked, size = head[0] & 0x80, head[0] & 0x0F, head[1] & 0x80, head[1] & 0x7F
            if size == 126:
                size = int.from_bytes(self._read(2), "big")
            elif size == 127:
                size = int.from_bytes(self._read(8), "big")
            if not masked or size > 65536 or not fin:
                self.close(1002 if not masked else 1009 if size > 65536 else 1003)
                return None
            mask = self._read(4)
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._read(size)))
            if opcode == 1:
                try:
                    return payload.decode()
                except UnicodeDecodeError:
                    self.close(1007)
                    return None
            if opcode == 8:
                self.close(1000)
                return None
            if opcode == 9:
                self._frame(10, payload)
            elif opcode != 10:
                self.close(1003)
                return None

    def _frame(self, opcode, payload):
        size = len(payload)
        head = bytes([0x80 | opcode])
        if size < 126:
            head += bytes([size])
        elif size < 65536:
            head += bytes([126]) + size.to_bytes(2, "big")
        else:
            head += bytes([127]) + size.to_bytes(8, "big")
        with self.lock:
            try:
                self.wfile.write(head + payload)
                return True
            except OSError:
                return False

    def send(self, message):
        return self._frame(1, json.dumps(message, separators=(",", ":")).encode())

    def close(self, code=1000):
        self._frame(8, code.to_bytes(2, "big"))


def encode_bytes(value):
    """Bytes as `{"$bytes": base64}`, the way the preview page carries ArrayBuffers."""
    if isinstance(value, bytes):
        return {"$bytes": base64.b64encode(value).decode()}
    if isinstance(value, dict):
        return {k: encode_bytes(v) for k, v in value.items()}
    if isinstance(value, list):
        return [encode_bytes(v) for v in value]
    return value


def decode_bytes(value):
    if isinstance(value, dict):
        if list(value) == ["$bytes"] and isinstance(value["$bytes"], str):
            return base64.b64decode(value["$bytes"], validate=True)
        return {k: decode_bytes(v) for k, v in value.items()}
    if isinstance(value, list):
        return [decode_bytes(v) for v in value]
    return value


# The preview page's side of the bridge: it posts `init` to the game frame like the Play Shell, and
# relays each request to the preview server, which answers as the Play Shell would.
SHELL_SCRIPT = """
const frame = document.querySelector('iframe'), game = new URL(frame.src).origin;
const query = new URLSearchParams(location.search), player = query.get('player') || '1';
const session = crypto.randomUUID();
const invite = document.getElementById('invite');
let acked = false, timer;
const toB64 = b => { let s = ''; for (const x of new Uint8Array(b)) s += String.fromCharCode(x); return btoa(s); };
const fromB64 = s => Uint8Array.from(atob(s), c => c.charCodeAt(0)).buffer;
const enc = v => v instanceof ArrayBuffer ? {$bytes: toB64(v)} : Array.isArray(v) ? v.map(enc)
  : v && typeof v === 'object' ? Object.fromEntries(Object.entries(v).map(([k, x]) => [k, enc(x)])) : v;
const dec = v => v && typeof v === 'object' && !Array.isArray(v) && Object.keys(v).join() === '$bytes' ? fromB64(v.$bytes)
  : Array.isArray(v) ? v.map(dec) : v && typeof v === 'object' ? Object.fromEntries(Object.entries(v).map(([k, x]) => [k, dec(x)])) : v;
const post = (m, t) => frame.contentWindow.postMessage(m, game, t || []);
frame.addEventListener('load', () => {
  acked = false; clearInterval(timer);
  timer = setInterval(() => acked ? clearInterval(timer) : post({mioti: 1, type: 'init'}), 500);
  post({mioti: 1, type: 'init'});
});
if (/^#[A-Z2-9]{7}$/.test(location.hash)) fetch('/invite?' + new URLSearchParams({session, code: location.hash.slice(1)}), {method: 'POST'});
addEventListener('message', async e => {
  if (e.source !== frame.contentWindow || e.origin !== game) return;
  const m = e.data;
  if (!m || m.mioti !== 1) return;
  if (m.type === 'init-ack') { acked = true; clearInterval(timer); return; }
  if (typeof m.id !== 'string' || m.id.length > 64 || typeof m.type !== 'string') return;
  let reply;
  try {
    const r = await fetch('/bridge?' + new URLSearchParams({player, session}), {method: 'POST',
      body: JSON.stringify({type: m.type, payload: enc(m.payload)})});
    reply = await r.json();
  } catch { reply = {error: {code: 'unavailable', message: 'The preview server stopped.'}}; }
  if (reply.error) return post({mioti: 1, id: m.id, ok: false, error: reply.error});
  if (m.type === 'ready' && reply.ok) reply.ok.input = {touch: navigator.maxTouchPoints > 0,
    pointer: matchMedia('(pointer: coarse)').matches ? 'coarse' : 'fine',
    gamepads: Math.min(navigator.getGamepads ? navigator.getGamepads().filter(Boolean).length : 0, 16)};
  if (m.type === 'multiplayer.share' && reply.ok !== undefined) {
    if (document.fullscreenElement) await document.exitFullscreen().catch(() => {});
    invite.querySelector('a').focus();
  }
  if (m.type === 'input.mode' && reply.ok !== undefined) document.getElementById('mode').textContent = 'Input: ' + m.payload.mode;
  const payload = dec(reply.ok);
  post({mioti: 1, id: m.id, ok: true, payload}, payload && payload.data instanceof ArrayBuffer ? [payload.data] : []);
  if (m.type === 'multiplayer.invite' && m.payload && 'code' in m.payload) {
    const code = m.payload.code;
    invite.hidden = !code;
    if (code) invite.querySelector('a').href = '/?player=' + (Number(player) % 6 + 1) + '#' + code;
    if (code) invite.querySelector('a').textContent = 'Join room ' + code + ' as another player';
  }
});
"""


def main():
    parser = argparse.ArgumentParser(prog="mioti", description=__doc__)
    parser.add_argument("--version", action="version", version=f"mioti {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("pack", help="Package a browser export and check it")
    build.add_argument("--store", action="store_true", help="Skip compression for highly compressible data")
    build.add_argument("folder", type=Path)
    build.add_argument("zip", type=Path)
    commands.add_parser("check", help="Check a build ZIP or export folder").add_argument(
        "zip", type=Path, metavar="zip_or_folder")
    run = commands.add_parser("preview", help="Serve your own trusted build on loopback")
    run.add_argument("zip", type=Path)
    run.add_argument("--width", type=int, default=960)
    run.add_argument("--height", type=int, default=600)
    run.add_argument("--players", type=int, default=0, choices=range(1, MAX_PLAYERS + 1), metavar="N",
                     help=f"Open N tabs, each a different signed-in player (1 to {MAX_PLAYERS}), to test rooms")
    send = commands.add_parser("upload", help="Check and upload a build ZIP")
    send.add_argument("zip", type=Path)
    send.add_argument("--notes", metavar="TEXT")
    state = commands.add_parser("status", help="Show a build's processing status")
    state.add_argument("build_id")
    args = parser.parse_args()
    try:
        if args.command == "pack":
            pack(args.folder, args.zip, args.store)
        elif args.command == "check":
            check(args.zip)
        elif args.command == "preview":
            preview(args.zip, args.width, args.height, args.players)
        elif args.command == "upload":
            upload(args.zip, args.notes)
        else:
            status(args.build_id)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, BadZipFile, RuntimeError, EOFError) as error:
        label = {"upload": "Upload", "status": "Status"}.get(args.command, "Check")
        parser.exit(1, f"{label} failed: {redact(error)}\n")


if __name__ == "__main__":
    main()
