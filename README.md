# mioti

Check, pack, preview and upload browser game builds for [MIOTI Games](https://github.com/MitoiGames).
The command is one Python file, runs on Python 3.9 or newer, and has no dependencies. `check`, `pack`
and `preview` stay local; `upload` and `status` connect only when you run them.

```sh
mioti pack ./build/web My-Game-v1.zip               # zip a web export and check it
mioti check My-Game-v1.zip                          # check an existing ZIP
mioti check ./build/web                             # or a folder, as pack would ZIP it
mioti preview My-Game-v1.zip --width 1280 --height 720
mioti upload My-Game-v1.zip --notes "First playtest"
mioti status <build-id>
```

## Install

Download `mioti.py` from a [release](https://github.com/MitoiGames/mioti-cli/releases), check it
against `SHA256SUMS`, and run it with `python3 mioti.py …` (`py -3 mioti.py …` on Windows). Or install
the `mioti` command from the release's source:

```sh
pipx install git+https://github.com/MitoiGames/mioti-cli@v0.4.1
```

## What a game ZIP holds

One playable browser export, with `index.html` at the top level and every script, style, font, image
and sound it needs inside the ZIP:

```text
My-Game-v1.zip
├── index.html
├── game.js
├── game.css
└── assets/
    ├── boat.png
    └── waves.ogg
```

- **HTML5:** ship the static web output. With a bundler, set a relative asset base such as `./`.
- **Godot 4:** export for the Web, with or without Thread Support. See [Godot web exports](godot/README.md).
- **Unity and WebAssembly:** a Web or WebGL export with its launcher, loader, data and `.wasm` files.
  Hosted games and `mioti preview` are cross-origin isolated, so threaded WebAssembly and
  `SharedArrayBuffer` are available. Bundle every script, worker, font, media file and other asset;
  the hosted CSP blocks third-party CDNs, APIs, ads and trackers.
- **Review the folder first.** Everything in the ZIP can reach players. Remove keys, credentials,
  source maps of private code, local saves and development files. `pack` skips desktop metadata and
  refuses some development files, but it can't find every secret.

`pack` never overwrites an existing ZIP, and prints the new one's SHA-256.

## Build capabilities, stats and leaderboards: `mioti.json`

A game requests platform capabilities and declares stats in a `mioti.json` at the ZIP's root, next
to `index.html`. Local checks validate requests, but only MIOTI's upload scanner grants capabilities
for an exact immutable build.

```json
{
  "mioti": 1,
  "capabilities": {
    "online_multiplayer": { "protocol": 1, "max_players": 6 }
  },
  "stats": {
    "kills":      { "aggregate": "sum", "maximum": 40 },
    "match-won":  { "aggregate": "streak" },
    "fastest-exfil-ms": { "aggregate": "min", "maximum": 600000 }
  },
  "boards": [
    { "id": "win-streak", "stat": "match-won", "title": "Best win streak" },
    { "id": "kills", "stat": "kills", "title": "Kills" },
    { "id": "fastest-exfil", "stat": "fastest-exfil-ms", "title": "Fastest exfil", "format": "duration" }
  ]
}
```

| Field | Rule |
| --- | --- |
| File | Up to 16 KiB of UTF-8 JSON |
| `mioti` | `1` |
| `capabilities` | Optional capability requests. `online_multiplayer` requires `protocol: 1` and `max_players: 4` or `6` |
| `stats` | Required unless at least one capability is requested. 1 to 16 stats. IDs are 1 to 32 lowercase letters, digits or hyphens |
| `aggregate` | `sum`, `max`, `min`, `last` or `streak`. A streak is reported as `true` or `false`, the others as whole numbers from 0 |
| `maximum` | Optional, 1 to 9007199254740991: the largest value one report may carry. Not on a streak |
| `boards` | Optional, up to 8, in the order the store page shows them. Each has a unique `id`, the `stat` that feeds it (one board per stat), a `title` of 1 to 40 characters without control characters, and an optional `format` of `number` or `duration` (milliseconds) |

Capability requests are not permissions. The upload scanner validates the archived declaration and
records the granted values against that build ID. Changing a request requires a new build. Listing
tags do not grant capabilities.

Boards rank higher values first, except `min` stats, which rank lower first. Fields that aren't in
the table are refused inside a stat or a board, and only warned about at the top level, where later
versions may add sections. Once a build has declared a stat, later builds can't change its
aggregate: use a new stat ID.

`check` stops on any broken rule and names the field, such as `stats.kills.aggregate`. MIOTI would
publish that build without the affected platform features. Without a `mioti.json`, `check` notes that
the build has no declared platform features. `pack` takes `mioti.json` from the export folder, or else from the folder you run it in,
so the declaration can live in your project rather than the engine's export folder.

## What `check` enforces

| Check | Rule |
| --- | --- |
| Format | One unencrypted `.zip` up to 1 GiB, stored or Deflate |
| Layout | A nonempty lowercase `index.html` at the ZIP's root |
| Size | Up to 10,000 entries including folders, 1 GiB per expanded file and 2 GiB expanded in total |
| Compression | Up to 200∶1 per file, and 100∶1 for the whole ZIP once it expands past 100 MiB. `pack --store` skips compression for very compressible data |
| Paths | Relative UTF-8 paths with forward slashes, up to 900 bytes in total and 255 per part. No empty or dot parts, colons, control characters or backslashes. `.complete` is reserved |
| Entries | Ordinary files and empty folders only: no links, special files, names that differ only in case, or files used as folders |
| Entry page | The assets `index.html` references directly exist, with matching case, and use relative paths |
| Manifest | A root `mioti.json`, if there is one, follows [the rules above](#build-capabilities-stats-and-leaderboards-miotijson) |

`check` reads the ZIP's metadata, verifies CRCs, and reads the first 2 MiB of `index.html`. Given a
folder, it ZIPs it the way `pack` does into a temporary file and checks that. It can't
follow dynamic imports, CSS URLs or requests made at run time, and it isn't a malware scan. MIOTI scans
every upload again.

## Upload and status

Create a developer token in MIOTI, then put it in the process environment. The command never accepts
a token flag and never writes credentials to a configuration file:

```sh
export MIOTI_TOKEN='mioti_dev_tok_…'
export MIOTI_API_URL='https://api.mioti.games'
mioti upload My-Game-v1.zip --notes "First playtest"
mioti status <build-id>
```

`upload` runs the same local checks as `mioti check` before it connects. It then calculates the ZIP's
SHA-256 and byte count while reading the file, creates one build, and streams the ZIP to the HTTPS
upload location MIOTI returns. It does not retry build creation, follow redirects, print signed upload
URLs, or send `MIOTI_TOKEN` to the file host. If creation fails after the server accepts it, use the
MIOTI developer site to check whether a build was created before trying again.

`status` makes one request and prints the build's current processing phase and, for a failed build,
the failure code and message. It does not poll. Both commands return exit status 0 on success, 1 on a
validation, network, API, or upload failure, and 2 for invalid command-line arguments.

`MIOTI_API_URL` must be HTTPS and cannot contain credentials, a query, or a fragment. Plain HTTP is
accepted only for a loopback address such as `127.0.0.1`, for local API development and tests. Treat
developer tokens as passwords. Remove them from shell history and rotate a token if it is exposed.

## Preview

`preview` serves **your own trusted build** on two loopback ports: the game on one, and a page that
frames it on the other. The frame uses the same `sandbox`, `allow` list and referrer policy as the
MIOTI Play Shell, and the game's files get the same response headers, so a build that runs here runs
on MIOTI. It isn't a security boundary for code you don't trust.

The page also answers the SDK the way the Play Shell does, from memory: the player is signed in as
"Player 1", and saves, scores, leaderboards, stats and rooms work until you stop the server. Rooms go
through a local room service with the same messages, limits and errors as MIOTI's. Peers connect
directly on your machine; there's no relay.

To test multiplayer, open more players:

```sh
mioti preview My-Game-v1.zip --players 2
```

That opens one tab per player (up to 6), each signed in as a different player ("Player 1",
"Player 2"…), and rooms send the same roster of names as MIOTI's. Host in one and join
with the room code in another. When a game shows its Invite button, the page shows a link that opens
the room as the next player. You can also open `?player=3` by hand.

`share()` moves focus to that link. `inviteLink()` answers `null` in a preview, since MIOTI's links
are `https://` and a preview has none to share. The page shows the last `setInputMode` value, and
`ready()` includes the same device hint as the Play Shell.

Stats follow the build's `mioti.json`: `stats.report` adds each stat up by its aggregate and moves
the player on its board, `leaderboard` reads declared boards in their order, and `score` to a
declared board is refused, as on MIOTI. A stat the file doesn't declare still works in the preview,
as a `sum` or, for `true` and `false`, a `streak`, and the terminal prints the line to paste into
`mioti.json` once per stat. MIOTI refuses undeclared stats. Like MIOTI, the preview refuses
`stats.report` from a session that opened a room, and answers `stats.reportRoom` with
`not_supported`.

- Use `./assets/boat.png`, not `/assets/boat.png`, and match capitalisation. Check the browser's
  console and network panel for missing files and blocked requests.
- Try a small frame, touch, keyboard focus and muted audio. Start audio after a click or tap.
- Keep the game playable when storage is blocked.

Ports change each run, so browser storage doesn't carry over between previews.

## Starter game

[`starter/`](starter) is **Beacon Bay**, a four-file game to change and upload:

```sh
mioti pack starter Beacon-Bay.zip
mioti preview Beacon-Bay.zip
```

`starter/mioti.js` has two optional helpers that work offline: `localSlot` for versioned
`localStorage` saves and `onSize` for the frame's size. For cloud saves, scores, leaderboards and
rooms, use the [browser SDK](https://github.com/MitoiGames/mioti-sdk-js) or the
[Godot addon](https://github.com/MitoiGames/mioti-godot).

## Develop

```sh
python3 -B -m unittest -v
```

With `jsonschema` installed (`pip install jsonschema`), the tests also check every message the local
Play Shell and room service send against the protocol schema in [`protocol/`](protocol/README.md).

Releases are built by GitHub Actions from a signed `v*` tag on `main`, with `SHA256SUMS`.
[SECURITY.md](SECURITY.md) shows how to verify one and how to report a vulnerability. Changes are in
[CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
