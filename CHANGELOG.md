# Changelog

This project follows [semantic versioning](https://semver.org). Versions continue from the MIOTI
upload kit, which was 0.2.0.

## 0.2.0

First release from this repository, as the `mioti` command.

- `mioti pack`, `mioti check` and `mioti preview`, from the upload kit 0.2.0.
- Godot 4 web exports: `pack` and `check` recognise them and stop, with the fix, on threaded exports,
  a missing `.wasm` or `.pck`, and absolute paths. They say whether the MIOTI addon is included.
- `preview` serves the build with the same frame sandbox, `allow` list and response headers as the
  MIOTI Play Shell.
- `mioti --version`.
- Beacon Bay, a four-file starter game, and a Godot export preset.
