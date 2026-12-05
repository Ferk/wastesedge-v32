# Game data

This directory contains all editable Waste's Edge content. It is compiled at
build time into the compact resources used by the Vircon32 ROM; never edit
`generated/` directly.

- `maps/` and `tilesets/` are edited in Tiled. Open `WastesEdge.tiled-project`
  from this directory.
- `entities/`, `dialogue/`, `scripts/`, `schedules/`, `audio/`, and `ui/` are JSONC
  game data; `translations/` contains editable gettext `.po` catalogs.
- `assets/world/` contains scenery, props, and effects; `assets/actors/`
  contains character frames.
- Organize artwork in `assets/world/` by purpose under `interior/`,
  `exterior/`, `terrain/`, or `markers/`. Tilesets can reference the same image
  from any room.
- `manifest.jsonc` lists the content compiled into the game.

`ui_nine_patches` defines named window skins. Each entry points to a PNG
with an optional `rect` in `[x, y, width, height]` order. Set `insets`
to the four border widths in pixels, ordered left, top, right, bottom.
Keep at least one source pixel between opposing borders. Corners keep
their size while the center and edges stretch to fit the window. Set the
PNG's alpha channel for translucent fills or transparent corners.
To skin another window, add a named entry with its artwork and have the
window renderer use the corresponding `generated_runtime_nine_patch_<name>`.
