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
| `classes` | `[{"name": ..., "shape": ..., "material": ..., "material2"?: ..., "params"?: {...}}]` |
| `count` | number of rows (0 skips the fill) |
| `source` | provenance string |

A class's `shape` is one of the archetypes below; an unknown shape exits 2. Every archetype is
fitted to its row: `w` along the axis, `d` across it, `h` from `z0` up to its highest point.
`material2` (default: `material`) colours the faces listed for it. `params` are optional, and
the defaults are given. A length "in m" stays the same whatever the row's size, and a share
scales with it.

| Shape | What it is | `material2` | `params` |
|---|---|---|---|
| `box` | a block, open underneath | the top | none |
| `pyramid` | a square pyramid | none | none |
| `pitched` | walls up to the eave, a gable roof whose ridge runs along `w` | the roof | `eave` 0.6 (the walls' share of `h`) |
| `hipped` | walls up to the eave, a hip roof | the roof | `eave` 0.6; `ridge` 0.4 (the ridge's share of `w`) |
| `parapet` | a flat roof sunk behind a parapet; the parapet's top is `h` | the roof | `thick` 0.4 m (wall); `parapet` 0.9 m (its height above the roof) |
| `courtyard` | four ranges round an open court, flat roofs | the roofs | `wing` in m (one number, or `[along w, along d]`), or `court` `[0.5, 0.5]` (the court's share of `w` and `d`) |
| `stepped` | tiers of equal height, each inset on every side | the treads and top | `steps` 3; `inset` 0.12 (share of `w` and `d` per tier and side); `front_only` false (step back from the front, the −`d` side, only) |
| `roundhouse` | a round wall (an ellipse when `w` ≠ `d`) under a conical roof that overhangs it | the roof | `seg` 12 (sides); `eave` 0.45; `overhang` 0.6 m |
| `leanto` | a shed roof, low at the front (−`d`) and high at the back | the roof | `low` 0.55 (the front wall's share of `h`) |
| `awning` | a canopy on four corner posts, sloping up to the back | the canopy | `low` 0.75; `thick` 0.12 m; `post` 0.18 m; `inset` 0.15 m |
| `dock` | a deck on two rows of piles: `z0` is the piles' foot, `h` the deck's top | the piles | `piles` 6 (per row); `deck` 0.5 m; `pile` 0.35 m; `inset` 0.3 m |

Buildings are open underneath, so set `z0` a little below the ground on a slope. The awning and
the dock are closed solids.

## scatter

Small things that are all alike: trees and scrub, reed beds, hulls, and yard clutter. The fill
bakes every building into one mesh per class. A scatter kind instead builds one prototype and
instances it onto its points with Geometry Nodes, so a hundred thousand trees cost the .blend a
hundred thousand points, not a hundred thousand meshes. Added in kit v3.

| Key | Meaning |
|---|---|
| `rows` | file of float32 rows, `stride` 8: `e n z w d h yaw roll` (where it stands, its length along its heading, its width, its height, the heading in radians anticlockwise from east, and a heel about its own length) |
| `kinds_file` | file of one uint8 kind index per row |
| `kinds` | `[{"name", "layer", "shape", "material", "material2"?, "params"?}]` |
| `layers` | `{"trees": true, "reeds": true, "hulls": true, "clutter": true}`: a layer set to `false` is not built |
| `count` | number of rows (0 skips the scatter) |
| `source`, `band` | provenance strings, tagged on each scatter object |

A kind's `shape` is any shape in the fill table above or one of the prototypes below; an unknown
shape exits 2. A prototype is built once at 1 × 1 × 1 and each point scales it to its own `w`,
`d` and `h`, so a prototype's `params` are shares only. Each layer is its own collection in the
.blend and the prototypes are kept hidden in another. Every prototype is a closed solid.

| Shape | What it is | `material2` | `params` |
|---|---|---|---|
| `conifer` | a trunk under stacked cones | the foliage | `tiers` 3; `crown` 0.15 (where the lowest tier starts, as a share of `h`); `taper` 0.22 (how much narrower each tier is); `trunk` 0.16; `seg` 8 |
| `broadleaf` | a trunk under a rounded crown | the crown | `crown` 0.35; `flat` false (a wide low dome instead); `trunk` 0.14; `seg` 9 |
| `palm` | a slim trunk and drooping fronds | the fronds | `fronds` 7 |
| `shrub` | a low rounded bush | all of it | `seg` 8 |
| `reeds` | a clump of thin stalks | none | `blades` 9 |
| `hull` | a decked hull with a little sheer, its length along `w` | the deck | `mast` false (a mast amidships to `h`, the hull then `hull` 0.24 of `h`); `sheer` 0.2; `open` false (an open boat: a gunwale band over a sunk floor, no deck) |
| `rack` | a drying rack: four posts, two rails, hides hanging between | the hides | none |
| `stone_stack` | three courses of stacked stone | none | none |
| `fire_pit` | a ring of hearth stones round a bed of ash | the ash | `ring` 0.3; `seg` 10 |

## economy

What a place's trades leave on the ground: worked land, tracks, work yards, people, beasts and
smoke. Added in kit v5. Every part is optional.

| Key | Meaning |
|---|---|
| `ground` | `[{"ring", "tones", "pattern", "mix", "axis"?, "strip_m"?, "band_m"?, "plot_m"?}]`: zones painted over the terrain's colouring, no new mesh. `ring` is `[[e, n], ...]`; `pattern` is `plain`, `plots` (a tone per `plot_m` square), `strips` (a tone per `strip_m` band across `axis`, a unit `[e, n]`) or `bands` (a tone per `band_m` of height); `mix` is how much of the zone's tone covers the land colour |
| `tracks` | `[{"name", "mode", "ribbons": [{"material", "rows"}]}]`: each ribbon is a swept strip, `rows` as for `walls` (`[le, ln, re, rn, ztop, zbot]`), and the material `water` uses the sea's material |
| `instances` | as `scatter` (`rows`, `kinds_file`, `stride` 8, `count`, `kinds`), and each kind also carries `show_m`: it is drawn only within that many metres of the camera that is rendering |
| `layers` | `{"production": true, "port": true, "life": true, "wear": true, ...}`: a kind on a layer set to `false` is not built |
| `source`, `manifest`, `results`, `problems` | provenance, tagged on each object or ignored by the script |

The distance cut is made per camera: each instanced kind's Geometry Nodes group takes an `Eye`
input, which the script sets to each camera's position before it renders that camera (and to
the first camera's in the saved .blend). A material listed in the top-level `alpha` map
(`{"smoke": 0.35}` by default) is see-through.

The work-yard prototypes, built and instanced exactly like the scatter prototypes:

| Shape | What it is | `material2` | `params` |
|---|---|---|---|
| `fence_run` | one fence panel along `w`: posts and two rails; a long fence is a row of panels | the rails | `posts` 2; `post` 0.04 |
| `cargo_stack` | stacked goods | the top course of bales | `kind` bale, jar, ingot or basket; `nx` 3, `ny` 2 for jars and baskets |
| `log_pile` | logs along `w`, stacked three, two, one | none | none |
| `sledge` | two runners, a deck and a lashed load | the load | none |
| `mound` | a heap: spoil, slag, a charcoal clamp, a midden | none | `seg` 10 |
| `kiln` | a round body narrowing to an open flue: a kiln or a furnace | none | `seg` 12 |
| `slipway` | a ramp rising along `w` from `low` of `h` | the top | `low` 0.1 |
| `figure` | a standing person | the head | none |
| `smoke` | a column widening as it rises | none | `seg` 10 |
| `post` | a bollard, stump or marker post | none | `seg` 8 |
| `sheerlegs` | two legs splayed along `w`, meeting at the top | none | none |
| `beast` | a four-legged animal facing `+w` | a pack load | `pack` false |
| `cart` | a two-wheeled cart facing `+w` | the load | none |
| `scaffold` | corner poles, ledgers and plank decks | the decks | `levels` 3 |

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
