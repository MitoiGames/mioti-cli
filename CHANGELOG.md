# Changelog

This project follows [semantic versioning](https://semver.org). Versions continue from the MIOTI
upload kit, which was 0.2.0.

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
