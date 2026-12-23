# Job format

A job is a folder holding `spec.json` and the binary files it names. Every file name in the spec
is relative to the job folder and must resolve inside it.

**Units and frame.** Metres. X is east, Y is north, Z is up. The sea, when there is one, is the
plane z = 0. Points are written `[e, n]` (east, north) or `[e, n, z]`.

Only `meta`, `terrain`, `sun` and `cameras` are required.

## meta

| Key | Meaning |
|---|---|
| `place` | short id; the default for the title and the .blend name |
| `title` | name of the root collection |
| `blend` | .blend file name (default `<place>.blend`) |
| `commit`, `rebuild`, `frame` | provenance strings, written into the scene's text block |
| `notes` | list of extra lines for that text block |
| `readme_text`, `readme_name`, `commit_key` | replace the generated text block with your own, named `readme_name`; the commit goes in the scene property `commit_key` (default `site_commit`) |
| `walls_collection` | name of the walls-and-terraces collection |
| `sea_name` | name of the sea object (default `Sea (z = 0)`) |

## kit

`{"version": N}`. Optional. When present it must equal the script's `KIT_VERSION`, or the run
exits 3 before building anything.

## terrain

A regular grid of `nu × nv` heights.

| Key | Meaning |
|---|---|
| `nu`, `nv` | grid size |
| `u0`, `v0`, `step` | grid origin and spacing in the grid's own (u, v) frame, metres |
| `u_axis_en`, `v_axis_en` | the u and v axes as unit `[e, n]` vectors, so the grid can be rotated |
| `heights` | file of `nu*nv` little-endian float32, u-major (index `i*nv + j`) |
| `zones` | file of `nu*nv` uint8 zone ids: 0 land, 1 under a terrace, 2 shelf or beach, 3 river floor |
| `source` | provenance string tagged on the terrain object |
| `shading` | optional overrides of the land colouring, below |

`shading` keys, all optional: `zones` (four hex colours, one per zone id), `mid` and `top`
(`[start_m, ramp_m]`: where land blends to `scrub`, then to `rock`), `steep` (`[slope, ramp]`
where ground turns to `cliff_rock`), `plot` (`[w, d]` of a field plot in metres), `tones` (hex
colours for field plots), `fields` (`[low_m, high_m]` band where plots appear, or `null` for no
fields), `land_zones` (zone ids the height colouring applies to).

## palette, metallic

`palette`: `{"name": ["#rrggbb", roughness]}`, added to or replacing the built-in materials.
`metallic`: `{"name": 0..1}`. Materials are referenced by name everywhere below. The built-in
names are listed at the top of `site_scene_blender.py`. `water` is the sea's material.

## walls, lines

Swept solids. Each is `{"rows": ROWS, "material": ...,
"props": {"name": ..., ...}}`, where ROWS is a list of `[le, ln, re, rn, z_top, z_bottom]`. A row is a cross-section: the left and right edges in plan and the
top and bottom heights. A line with `"props": {"generated": true}` goes in the fill collection,
and a line with material `water` gets the sea's material.

## terraces

A level band with a riser, for stepped ground.

| Key | Meaning |
|---|---|
| `rows` | a list of `[outer_e, outer_n, inner_e, inner_n]` along the terrace |
| `level`, `foot` | top height and riser foot height |
| `closed` | true for a full ring (no end caps) |
| `parapet` | sweep rows for the wall on its edge; a metal cap is added on top |
| `repair` | 0..1, how far the riser's banded stone is mixed toward grey repair block |
| `band_lo`, `band_hi` | heights the riser's colour banding runs between |
| `drowned` | true: kelp-dark, no banding; `dry_wall` lists sweep rows for its dry stretches |
| `props` | `{"name": ...}` and anything else to tag |

## fill

Many simple buildings in one mesh per class.

| Key | Meaning |
|---|---|
| `rows` | file of float32 rows, `stride` 8: `e n z0 h w d ax ay` (centre, base height, height, width along the axis, depth, unit axis) |
| `classes_file` | file of one uint8 class index per row |
| `classes` | `[{"name": ..., "shape": "box" or "pyramid", "material": ...}]` |
| `count` | number of rows (0 skips the fill) |
| `source` | provenance string |

## hero

One landmark built from parts (`temple` is accepted as an older name for this key).
`{"collection": ..., "props": {...}, "parts": [...]}`. Each part has `name`, `material`,
optional `props` and `kind`:

- `box`: `at [e, n]`, `axis [ax, ay]`, `w`, `d`, `z0`, `h`
- `pyramid`: the same keys; a square pyramid on that footprint
- `lathe`: `at`, `seg` (sides), `z0`, `profile`, a list of `[radius, z]` from bottom to top; a radius
  of 0 closes to a point; `cap_top` closes the top

## polys, points

`polys`: footprints extruded upward. `{"ring": RING, "base": z, "height": h,
"material": ..., "props": {"name": ..., "generated"?: true}}`, where RING is a list of `[e, n]` corners.

`points`: single primitives. `{"at": [e, n], "base": z, "shape": "cyl", "dims": [radius, h]}`
or `"shape": "box"` with `"dims": [w, d, h]` and `"rot_deg"`, plus `material` and `props`.

## sun, world

`sun`: `azimuth_deg` (clockwise from north), `elevation_deg`, optional `energy` and `color`.
`world`: optional background `color` and `strength`.

## cameras

`[{"name": ..., "eye": [e, n, z], "target": [e, n, z], "lens": mm}]`, or `ortho_scale` in place
of `lens` for a straight-down orthographic plan. `hide` lists object-name prefixes left out of
that camera's render only, for a cutaway.

## render, sea

`render`: `engine` (`EEVEE` or `CYCLES`), `samples`, `resolution` `[w, h]`, `stamp` (burn the
camera name into the image), `contact_sheet` (all renders on one page). Command-line options
override these.

`sea`: `false` for an inland place, with no sea plane. Default true.

## Outputs

In `--out` (or the job folder): the .blend, `render_<camera>.png` per camera (camera names
reduced to letters, digits, `.`, `_` and `-`), `contact_sheet.png` when asked for, and
`result.json`, written last.
