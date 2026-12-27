# Changelog

This project follows [semantic versioning](https://semver.org). Versions continue from the MIOTI
upload kit, which was 0.2.0.

## 0.8.0

- `mioti.json` can request an `online_multiplayer` build capability with protocol revision 1 and a
  four- or six-player maximum. `check`, `pack`, and `upload` validate the request locally; only
  MIOTI's upload scanner grants it to the immutable build.
- A capability-only `mioti.json` no longer needs a dummy stats declaration.
- Local output distinguishes capability requests from stats and leaderboards.

## 0.7.0

- Local game previews use the same cross-origin isolation headers as hosted games, allowing
  threaded WebAssembly builds to exercise `SharedArrayBuffer` before upload.

## 0.6.1

- Preview rooms support named matchmaking queues, 2/4-seat capacity and the authoritative `full` event from protocol 1.4.0.

## 0.6.0


- `mioti upload <zip> [--notes TEXT]` checks the build locally, creates a build with its streamed
  SHA-256 and byte count, and streams it to the API's HTTPS upload location. Build creation is never
  retried and redirects are refused.
- `mioti status <build-id>` reports one build's current processing phase or concise failure details
  without polling.
- Developer authentication comes only from `MIOTI_TOKEN`; the API origin comes from
  `MIOTI_API_URL`. Tokens are never accepted on the command line, saved to disk, sent to the upload
  origin, or printed. Token-shaped values and URLs are redacted from errors.

## 0.5.0

- Stats and declared leaderboards (MIOTI protocol revision 1.3.0). `check` and `pack` validate a
  root `mioti.json` against MIOTI's rules and name each broken field; without one, `check` notes that
  the build has no stats. `pack` takes `mioti.json` from the current folder when the export folder
  has none.
- `check` also takes an export folder, and checks it as `pack` would ZIP it.
- `preview` answers `stats.report` and `stats.get` from the build's `mioti.json`, ranks declared
  boards through `leaderboard` (lower first for `min` stats), refuses `score` to a declared board,
  and answers `stats.reportRoom` with `not_supported`. Undeclared stats work in the preview with a
  warning that prints the declaration to paste.
- The vendored protocol schema is revision 1.3.0, from `@mioti/sdk` 0.4.0.

## 0.4.1

- First public release. Release assets now carry GitHub build provenance attestations; check one with `gh attestation verify <file> -R MitoiGames/mioti-cli`. No code changes.

## 0.4.0

- `preview` follows protocol schema revision 1.2.0 (`@mioti/sdk` 0.3.0): rooms send a roster of
  each connected player's name, and the local Play Shell answers `multiplayer.share`,
  `multiplayer.inviteLink` (`null` in a preview), `input.mode` (four a second) and adds the device
  hint to `ready`.

## 0.3.0

- `preview` answers the SDK like the Play Shell: a signed-in local player, saves, scores,
  leaderboards and `multiplayer.config`, in memory while the preview runs. Before, SDK calls in a
  preview waited and then failed with `unavailable`.
- `preview` runs a local room service with MIOTI's room messages, limits and errors, so rooms work
  without uploading. `--players N` opens N tabs, each a different player.
- The tests check every message the local Play Shell and room service send against the protocol
  schema (revision 1.1.0, from `@mioti/sdk` 0.2.0), vendored in `protocol/`.

## 0.2.0

First release from this repository, as the `mioti` command.

- `mioti pack`, `mioti check` and `mioti preview`, from the upload kit 0.2.0.
- Godot 4 web exports: `pack` and `check` recognise them and stop, with the fix, on threaded exports,
  a missing `.wasm` or `.pck`, and absolute paths. They say whether the MIOTI addon is included.
- `preview` serves the build with the same frame sandbox, `allow` list and response headers as the
  MIOTI Play Shell.
- `mioti --version`.
- Beacon Bay, a four-file starter game, and a Godot export preset.
