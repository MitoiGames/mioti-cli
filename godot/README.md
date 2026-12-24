# Godot web exports for MIOTI

MIOTI runs Godot 4 web exports in a sandboxed, cross-origin-isolated frame on each game's own
origin. Threaded and non-threaded exports are supported; every network-loaded resource must be
bundled with the game.

## Set up once

1. **Install the web export templates** for your exact Godot version: *Editor → Manage Export
   Templates → Download and Install*. Without them Godot can't export for the web at all.
2. **Renderer:** *Project Settings → Rendering → Renderer → Rendering Method* = `gl_compatibility`
   (WebGL 2), including the `.mobile` and `.web` overrides.
3. **Texture compression:** *Project Settings → Rendering → Textures → VRAM Compression → Import
   ETC2 ASTC* = on. Godot refuses web exports without it.
4. **Export preset:** copy [`export_presets.cfg`](export_presets.cfg) into your project folder, or
   add a Web preset with both VRAM compression options on. Thread Support may be on or off. The
   [MIOTI Godot addon](https://github.com/MitoiGames/mioti-godot) adds the MIOTI calls.

## Every build

```sh
godot --headless --export-release "Web" build/web/index.html
mioti pack build/web My-Game.zip
mioti preview My-Game.zip --width 1280 --height 720
```

`pack` and `check` recognise a Godot export and stop with the fix when it misses its `.wasm` or
`.pck`, or loads files from an absolute path. They report whether Thread Support is on and whether
the MIOTI addon is in the export. `preview` serves the build with the same frame and headers as the
MIOTI player, so a build that runs there runs on MIOTI.

## Notes

- Pointer lock (mouse look) and fullscreen work in the player frame. Browsers grant pointer lock only
  in answer to a click, so request it from a click handler.
- The export's `index.html` loads the engine with a short inline script. That's expected.
- Set `--width` and `--height` to your project's viewport for a faithful preview.
