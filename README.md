# mioti

Check, pack and preview browser game builds for [MIOTI Games](https://github.com/MitoiGames), before
you upload them. One Python file, Python 3.9 or newer, no dependencies, no network calls and no
credentials.

```sh
mioti pack ./build/web My-Game-v1.zip               # zip a web export and check it
mioti check My-Game-v1.zip                          # check an existing ZIP
mioti preview My-Game-v1.zip --width 1280 --height 720
```

## Install

Download `mioti.py` from a [release](https://github.com/MitoiGames/mioti-cli/releases), check it
against `SHA256SUMS`, and run it with `python3 mioti.py …` (`py -3 mioti.py …` on Windows). Or install
the `mioti` command from the release's source:

```sh
pipx install git+https://github.com/MitoiGames/mioti-cli@v0.4.0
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
- **Godot 4:** export for the Web with threads off. See [Godot web exports](godot/README.md).
- **Unity and WebAssembly:** a Web or WebGL export with its launcher, loader, data and `.wasm` files.
  Games aren't cross-origin isolated, so builds that need threads or `SharedArrayBuffer` won't run.
- **Review the folder first.** Everything in the ZIP can reach players. Remove keys, credentials,
  source maps of private code, local saves and development files. `pack` skips desktop metadata and
  refuses some development files, but it can't find every secret.

`pack` never overwrites an existing ZIP, and prints the new one's SHA-256.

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

`check` reads the ZIP's metadata, verifies CRCs, and reads the first 2 MiB of `index.html`. It can't
follow dynamic imports, CSS URLs or requests made at run time, and it isn't a malware scan. MIOTI scans
every upload again.

## Preview

`preview` serves **your own trusted build** on two loopback ports: the game on one, and a page that
frames it on the other. The frame uses the same `sandbox`, `allow` list and referrer policy as the
MIOTI Play Shell, and the game's files get the same response headers, so a build that runs here runs
on MIOTI. It isn't a security boundary for code you don't trust.

The page also answers the SDK the way the Play Shell does, from memory: the player is signed in as
"Player 1", and saves, scores, leaderboards and rooms work until you stop the server. Rooms go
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
