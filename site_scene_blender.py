"""blender-site-kit: build and render a site scene from a job folder of data.

    blender -b --factory-startup --python-exit-code 1 -P site_scene_blender.py -- JOB_DIR [options]

Reads JOB_DIR/spec.json and the binary grids it names, builds the scene from nothing (terrain,
swept walls, terraces, instanced fill, a hero edifice, footprints, points, cameras, sun), saves
a .blend, renders one PNG per camera and, when the spec asks, a contact sheet. It owns no
numbers: geometry, heights, camera positions, palette additions and the land colouring all
arrive in the spec, whose format is SPEC.md. The built-in palette and land colours are defaults
that a spec overrides through ``palette`` and ``terrain.shading``.

Render engine: --engine, else $SITE_SCENE_ENGINE, else ``spec.render.engine`` (EEVEE | CYCLES);
EEVEE by default. EEVEE needs a display; on a headless host use CYCLES.

Copyright (c) 2026 Adam Morgan. MIT License; see LICENSE.

Options after JOB_DIR:

    --out DIR                 write the .blend, renders and result.json here instead of JOB_DIR
    --device CPU|GPU|AUTO     Cycles device (default CPU; GPU fails if none; AUTO falls back)
    --gpu-api CUDA,OPTIX,...  backends tried in order for GPU/AUTO (default CUDA,OPTIX,HIP,ONEAPI,METAL)
    --engine EEVEE|CYCLES     overrides the spec and $SITE_SCENE_ENGINE
    --samples N               Cycles samples
    --resolution WxH
    --cameras a,b             render only these cameras (by spec name)
    --threads N               CPU render threads (default: all)

A spec that names ``"kit": {"version": N}`` must match KIT_VERSION, or this exits 3 before
building anything. Exit 4: GPU asked for and none found. Exit 2: bad arguments. On success
``result.json`` lists every file written. Run it with ``--python-exit-code 1`` so an uncaught
error is a non-zero exit too.
"""
import json
import math
import os
import re
import sys
import time

import bmesh
import bpy
import numpy as np
from mathutils import Vector

KIT_VERSION = 2
T0 = time.time()


# ── archetypes (pure Python: no bpy, no numpy; a test can exec this section alone) ────────
# A fill class's ``shape`` names an archetype. Each is a template: vertices written as
# (sx, ox, sy, oy, sz, oz), so that for a row with footprint w × d and height h the local point
# is x = sx*w + ox (along the row's axis), y = sy*d + oy (across it), z = sz*h + oz (up from
# z0). Faces wind counter-clockwise seen from outside. Each face has a material slot: 0 is the
# class's ``material``, 1 is its ``material2`` (the roof, the awning's canopy, the dock's
# piles), which defaults to ``material``. Buildings are open underneath; everything else is
# closed.

def _arch_box(p):
    v = [(sx * .5, 0, sy * .5, 0, 0, 0) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
    v += [(x, 0, y, 0, 1, 0) for x, _o, y, _p, _z, _q in v]
    f = [(4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
    return v, f, [1, 0, 0, 0, 0]


def _arch_pyramid(p):
    v = [(sx * .5, 0, sy * .5, 0, 0, 0) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
    v.append((0, 0, 0, 0, 1, 0))
    return v, [(0, 1, 4), (1, 2, 4), (2, 3, 4), (3, 0, 4)], [0, 0, 0, 0]


def _ring(sx, ox, sy, oy, sz, oz):
    """Four corners (-,-) (+,-) (+,+) (-,+) of a rectangle at one height."""
    return [(a * sx, a * ox, b * sy, b * oy, sz, oz) for a, b in ((-1, -1), (1, -1), (1, 1), (-1, 1))]


def _walls(lo, hi):
    """Quads between two corner rings (indices of four vertices each), facing out."""
    return [(lo[k], lo[(k + 1) % 4], hi[(k + 1) % 4], hi[k]) for k in range(4)]


def _inner_walls(lo, hi):
    """Quads between two corner rings, facing in (a court, a roof well)."""
    return [(lo[(k + 1) % 4], lo[k], hi[k], hi[(k + 1) % 4]) for k in range(4)]


def _band(outer, inner):
    """The flat band between an outer and an inner ring of corners, facing up."""
    return [(outer[k], outer[(k + 1) % 4], inner[(k + 1) % 4], inner[k]) for k in range(4)]


def _gabled(p, hip):
    eave = p.get("eave", 0.6)
    ridge = p.get("ridge", 0.4) if hip else 1.0      # the ridge's share of the length w
    v = _ring(.5, 0, .5, 0, 0, 0) + _ring(.5, 0, .5, 0, eave, 0)
    v += [(-.5 * ridge, 0, 0, 0, 1, 0), (.5 * ridge, 0, 0, 0, 1, 0)]
    f = _walls([0, 1, 2, 3], [4, 5, 6, 7])
    f += [(5, 6, 9), (7, 4, 8), (4, 5, 9, 8), (6, 7, 8, 9)]
    end = 1 if hip else 0                            # a hip end is roof; a gable end is wall
    return v, f, [0, 0, 0, 0, end, end, 1, 1]


def _arch_parapet(p):
    t, ph = p.get("thick", 0.4), p.get("parapet", 0.9)
    v = (_ring(.5, 0, .5, 0, 0, 0) + _ring(.5, 0, .5, 0, 1, 0)
         + _ring(.5, -t, .5, -t, 1, 0) + _ring(.5, -t, .5, -t, 1, -ph))
    o0, o1, i1, i0 = [0, 1, 2, 3], [4, 5, 6, 7], [8, 9, 10, 11], [12, 13, 14, 15]
    f = _walls(o0, o1) + _band(o1, i1) + _inner_walls(i0, i1) + [tuple(i0)]
    return v, f, [0] * 12 + [1]


def _arch_courtyard(p):
    if "wing" in p:                                  # wings of fixed depth in metres
        wx, wy = (p["wing"], p["wing"]) if isinstance(p["wing"], (int, float)) else p["wing"]
        inner = (.5, -wx, .5, -wy)
    else:                                            # or a court that is a share of the plot
        cx, cy = p.get("court", (0.5, 0.5))
        inner = (.5 * cx, 0, .5 * cy, 0)
    v = (_ring(.5, 0, .5, 0, 0, 0) + _ring(.5, 0, .5, 0, 1, 0)
         + _ring(*inner, 0, 0) + _ring(*inner, 1, 0))
    o0, o1, i0, i1 = [0, 1, 2, 3], [4, 5, 6, 7], [8, 9, 10, 11], [12, 13, 14, 15]
    f = _walls(o0, o1) + _band(o1, i1) + _inner_walls(i0, i1)
    return v, f, [0] * 4 + [1] * 4 + [0] * 4


def _arch_stepped(p):
    """Tiers of equal height, each inset by ``inset`` of the plot on every side; with
    ``front_only`` they step back from the front (-d side) alone, a stair profile run along w."""
    n, ins = int(p.get("steps", 3)), p.get("inset", 0.12)
    if p.get("front_only"):
        prof = [(-.5, 0.0)]                          # (y, z) up the stair, then down the back
        for k in range(n):
            prof += [(-.5 + k * ins, (k + 1) / n), (-.5 + (k + 1) * ins, (k + 1) / n)]
        prof[-1] = (.5, 1.0)
        prof.append((.5, 0.0))
        m = len(prof)
        v = [(-.5, 0, y, 0, z, 0) for y, z in prof] + [(.5, 0, y, 0, z, 0) for y, z in prof]
        f = [tuple(range(m)), tuple(range(2 * m - 1, m - 1, -1))]     # the two stair ends
        s = [0, 0]
        for i in range(m - 1):                       # the treads (roof) and risers along w
            f.append((m + i, m + i + 1, i + 1, i))
            s.append(1 if prof[i][1] == prof[i + 1][1] else 0)
        return v, f, s
    v, f, s = [], [], []
    prev = None
    for k in range(n):
        lo = len(v)
        v += _ring(.5 - k * ins, 0, .5 - k * ins, 0, k / n, 0)
        v += _ring(.5 - k * ins, 0, .5 - k * ins, 0, (k + 1) / n, 0)
        foot, head = [lo, lo + 1, lo + 2, lo + 3], [lo + 4, lo + 5, lo + 6, lo + 7]
        f += _walls(foot, head)
        s += [0] * 4
        if prev:                                     # the tread round this tier's foot
            f += _band(prev, foot)
            s += [1] * 4
        prev = head
    f.append(tuple(prev))
    s.append(1)
    return v, f, s


def _arch_roundhouse(p):
    n, eave, o = int(p.get("seg", 12)), p.get("eave", 0.45), p.get("overhang", 0.6)
    cs = [(math.cos(2 * math.pi * k / n), math.sin(2 * math.pi * k / n)) for k in range(n)]
    v = [(.5 * c, 0, .5 * s, 0, 0, 0) for c, s in cs]                    # 0..n-1 the wall foot
    v += [(.5 * c, 0, .5 * s, 0, eave, 0) for c, s in cs]                # n..2n-1 the wall head
    v += [(.5 * c, o * c, .5 * s, o * s, eave, -.5 * o) for c, s in cs]  # 2n..3n-1 the eave lip
    v.append((0, 0, 0, 0, 1, 0))                                         # 3n the apex
    f, sl = [], []
    for k in range(n):
        j = (k + 1) % n
        f += [(k, j, n + j, n + k), (n + k, n + j, 2 * n + j, 2 * n + k), (2 * n + k, 2 * n + j, 3 * n)]
        sl += [0, 1, 1]
    return v, f, sl


def _arch_leanto(p):
    low = p.get("low", 0.55)                          # the front (-d side) wall's share of h
    v = _ring(.5, 0, .5, 0, 0, 0)
    v += [(-.5, 0, -.5, 0, low, 0), (.5, 0, -.5, 0, low, 0), (.5, 0, .5, 0, 1, 0), (-.5, 0, .5, 0, 1, 0)]
    return v, [(4, 5, 6, 7)] + _walls([0, 1, 2, 3], [4, 5, 6, 7]), [1, 0, 0, 0, 0]


def _closed_box(v, f, s, x0, x1, y0, y1, z0, z1, slot):
    """Append a closed box; each bound is a (scale, offset) pair, so it can follow w, d, h."""
    b = len(v)
    for z in (z0, z1):
        for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            v.append((x[0], x[1], y[0], y[1], z[0], z[1]))
    lo, hi = [b, b + 1, b + 2, b + 3], [b + 4, b + 5, b + 6, b + 7]
    f += [tuple(hi), (b + 3, b + 2, b + 1, b)] + _walls(lo, hi)
    s += [slot] * 6


def _arch_awning(p):
    """A sloped canopy on four corner posts: posts are slot 0, the canopy slot 1."""
    low, t, ps, ins = p.get("low", 0.75), p.get("thick", 0.12), p.get("post", 0.18), p.get("inset", 0.15)
    v, f, s = [], [], []
    for sx in (-1, 1):
        for sy in (-1, 1):
            cx, cy = (.5 * sx, -sx * (ins + ps / 2)), (.5 * sy, -sy * (ins + ps / 2))
            top = (low, -t) if sy < 0 else (1, -t)
            _closed_box(v, f, s, (cx[0], cx[1] - ps / 2), (cx[0], cx[1] + ps / 2),
                        (cy[0], cy[1] - ps / 2), (cy[0], cy[1] + ps / 2), (0, 0), top, 0)
    b = len(v)                                       # the canopy: a slab sloping up to the back
    for dz in (-t, 0):
        v += [(-.5, 0, -.5, 0, low, dz), (.5, 0, -.5, 0, low, dz), (.5, 0, .5, 0, 1, dz), (-.5, 0, .5, 0, 1, dz)]
    lo, hi = [b, b + 1, b + 2, b + 3], [b + 4, b + 5, b + 6, b + 7]
    f += [tuple(hi), (b + 3, b + 2, b + 1, b)] + _walls(lo, hi)
    s += [1] * 6
    return v, f, s


def _arch_dock(p):
    """A deck on two rows of piles: z0 is the piles' foot (the bed), h the deck's top above it.
    The deck is slot 0, the piles slot 1."""
    n, t, ps, ins = int(p.get("piles", 6)), p.get("deck", 0.5), p.get("pile", 0.35), p.get("inset", 0.3)
    v, f, s = [], [], []
    _closed_box(v, f, s, (-.5, 0), (.5, 0), (-.5, 0), (.5, 0), (1, -t), (1, 0), 0)
    for i in range(n):
        cx = -.5 + (i + .5) / n
        for sy in (-1, 1):
            cy = (.5 * sy, -sy * (ins + ps / 2))
            _closed_box(v, f, s, (cx, -ps / 2), (cx, ps / 2), (cy[0], cy[1] - ps / 2),
                        (cy[0], cy[1] + ps / 2), (0, 0), (1, -t), 1)
    return v, f, s


ARCHETYPES = {
    "box": _arch_box, "pyramid": _arch_pyramid,
    "pitched": lambda p: _gabled(p, False), "hipped": lambda p: _gabled(p, True),
    "parapet": _arch_parapet, "courtyard": _arch_courtyard, "stepped": _arch_stepped,
    "roundhouse": _arch_roundhouse, "leanto": _arch_leanto, "awning": _arch_awning,
    "dock": _arch_dock,
}


def archetype(shape, params=None):
    """(vertices, faces, slots) for a fill class's shape and params; KeyError for an unknown one."""
    return ARCHETYPES[shape](params or {})
# ── end archetypes ──────────────────────────────────────────────────────────────────────


def die(code, msg):
    print("SITE_SCENE_ERROR %d: %s" % (code, msg), file=sys.stderr, flush=True)
    sys.exit(code)


def parse_args(argv):
    if not argv or argv[0].startswith("--"):
        die(2, "usage: blender -b --factory-startup -P site_scene_blender.py -- JOB_DIR [options]")
    o = {"job": os.path.abspath(argv[0]), "render": True}
    vals = {"--out", "--device", "--gpu-api", "--engine", "--samples", "--resolution",
            "--cameras", "--threads"}
    i = 1
    while i < len(argv):
        k = argv[i]
        if k == "--no-render":
            o["render"] = False
        elif k in vals:
            if i + 1 >= len(argv):
                die(2, "%s needs a value" % k)
            o[k[2:].replace("-", "_")] = argv[i + 1]
            i += 1
        else:
            die(2, "unknown option %s" % k)
        i += 1
    try:
        if "samples" in o:
            o["samples"] = int(o["samples"])
        if "threads" in o:
            o["threads"] = int(o["threads"])
        if "resolution" in o:
            w, h = o["resolution"].lower().split("x")
            o["resolution"] = [int(w), int(h)]
    except ValueError as exc:
        die(2, "bad value: %s" % exc)
    o["device"] = o.get("device", "CPU").upper()
    if o["device"] not in ("CPU", "GPU", "AUTO"):
        die(2, "--device must be CPU, GPU or AUTO")
    return o


ARGS = parse_args(sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])
JOB = os.path.realpath(ARGS["job"])
OUT = os.path.abspath(ARGS.get("out", JOB))
os.makedirs(OUT, exist_ok=True)
if os.path.exists(os.path.join(OUT, "result.json")):   # a stale one would read as done
    os.remove(os.path.join(OUT, "result.json"))
RENDER = ARGS["render"]
with open(os.path.join(JOB, "spec.json"), encoding="utf-8") as _fh:
    spec = json.load(_fh)
_want = spec.get("kit", {}).get("version")
if _want is not None and _want != KIT_VERSION:
    die(3, "job wants render kit v%s, this is v%d" % (_want, KIT_VERSION))
for _c in (spec.get("fill") or {}).get("classes", []):
    if _c.get("shape", "box") not in ARCHETYPES:
        die(2, "fill class %r has an unknown shape %r (known: %s)"
            % (_c.get("name"), _c.get("shape"), ", ".join(sorted(ARCHETYPES))))
ONLY = [c.strip() for c in ARGS.get("cameras", "").split(",") if c.strip()]
_unknown = sorted(set(ONLY) - {c["name"] for c in spec["cameras"]})
if _unknown:
    die(2, "--cameras names no camera in the spec: %s" % ", ".join(_unknown))


def job_file(name):
    """A data file the spec names, which must sit inside the job folder (no absolute paths, no
    ``..``): a render box runs jobs it did not write."""
    p = os.path.realpath(os.path.join(JOB, name))     # realpath: a symlink out counts as out
    if os.path.isabs(name) or os.path.commonpath([p, JOB]) != JOB:
        die(2, "spec names a file outside the job folder: %r" % name)
    return p


def safe_name(s):
    """A camera name as a file name any OS accepts."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("._") or "camera"


def hexc(h, a=1.0):
    h = h.lstrip("#")
    srgb = [int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in srgb]
    return (*lin, a)


# The default palette: chalk white, basalt black, iron red, grey repair block, rose-gold,
# verdigris, kelp brown, cedar amber, and no blue except the water. Dwelling fill is paler and
# flatter than any named material, so generated massing never competes with named buildings.
PALETTE = {
    "white_stone": ("#e9e3d6", 0.7), "basalt": ("#2b2a2a", 0.6), "iron_red": ("#8e3b26", 0.7),
    "grey_block": ("#8d8a84", 0.8), "living_rock": ("#77736c", 0.85), "seawall": ("#7c7972", 0.8),
    "orichalcum": ("#c98a62", 0.3), "bronze": ("#5e8a72", 0.45), "kelp": ("#3a3424", 0.9),
    "timber": ("#a8763f", 0.75), "scaffold": ("#d9b44a", 0.8), "paving": ("#c9bfae", 0.85),
    "cemetery": ("#8f927d", 0.9), "tenement": ("#a49f95", 0.85),
    "dwelling": ("#d8d4cc", 0.95), "water": ("#2f5f6e", 0.08),
    # fill classes: warm limewash compounds, wet grey sealed blocks, kelp-stained ruin stone,
    # sun-bleached canvas, kitchen-garden green, olive-dark trees, farm daub
    "compound": ("#cdbf9f", 0.9), "sealed": ("#6f6c66", 0.7), "ruin": ("#5d5a4b", 0.85),
    "tent": ("#cbbd9a", 0.95), "garden": ("#5f7034", 0.95), "tree": ("#3f4f2a", 0.9),
    "farm": ("#bfae8a", 0.9),
    # roofs (v2): straw-grey thatch, smoked hide, weathered timber shingle, sun-faded canopy
    "thatch": ("#887a5c", 0.95), "hide": ("#7d6450", 0.9), "shingle": ("#5c4a38", 0.85),
    "canopy": ("#c7b48a", 0.95), "wet_timber": ("#4a3c2a", 0.8),
    # metal sheathing for a hero edifice
    "silver": ("#d7dadc", 0.28), "gold": ("#d9ad4b", 0.25),
}
for _k, _v in spec.get("palette", {}).items():       # the place's own materials
    PALETTE[_k] = tuple(_v)
METALLIC = {"orichalcum": 0.8, "bronze": 0.8, "silver": 0.95, "gold": 0.95}
METALLIC.update(spec.get("metallic", {}))
MATS = {}


def principled(name, color, rough, metal=0.0):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    b = m.node_tree.nodes["Principled BSDF"]
    b.inputs["Base Color"].default_value = hexc(color)
    b.inputs["Roughness"].default_value = rough
    b.inputs["Metallic"].default_value = metal
    return m


def mat(key):
    if key not in MATS:
        c, r = PALETTE[key]
        MATS[key] = principled(key, c, r, METALLIC.get(key, 0.0))
    return MATS[key]


def ringwall_material(repair):
    """White over black over red up the riser face, read from the mesh's `band` attribute (0 at
    the terrace below, 1 at its own level — baked per vertex, interpolated exactly up a vertical
    face), mixed toward the grey repair
    block by `repair` (lowest tiers most rebuilt). Kelp-black at the foot, below band_lo."""
    key = "ringwall_%.2f" % repair
    if key in MATS:
        return MATS[key]
    m = bpy.data.materials.new(key)
    m.use_nodes = True
    nt = m.node_tree
    b = nt.nodes["Principled BSDF"]
    b.inputs["Roughness"].default_value = 0.75
    band = nt.nodes.new("ShaderNodeAttribute"); band.attribute_name = "band"
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.interpolation = "CONSTANT"
    els = ramp.color_ramp.elements
    els[0].position, els[0].color = 0.0, hexc("#2e2a1f")       # kelp-black foot
    els[1].position, els[1].color = 0.10, hexc(PALETTE["iron_red"][0])
    e = els.new(0.38); e.color = hexc(PALETTE["basalt"][0])
    e = els.new(0.60); e.color = hexc(PALETTE["white_stone"][0])
    mix = nt.nodes.new("ShaderNodeMix")
    mix.data_type = "RGBA"
    mix.inputs["Factor"].default_value = repair
    mix.inputs["B"].default_value = hexc(PALETTE["grey_block"][0])
    nt.links.new(band.outputs["Fac"], ramp.inputs["Fac"])
    nt.links.new(ramp.outputs["Color"], mix.inputs["A"])
    nt.links.new(mix.outputs["Result"], b.inputs["Base Color"])
    MATS[key] = m
    return m


def collection(name, parent=None):
    c = bpy.data.collections.new(name)
    (parent or bpy.context.scene.collection).children.link(c)
    return c


def tag(obj, props):
    for k, v in props.items():
        obj[k] = v if isinstance(v, (int, float, str)) else json.dumps(v)


def link(obj, coll, m):
    coll.objects.link(obj)
    if m is not None:
        obj.data.materials.append(m)
    return obj


# ── reset ──────────────────────────────────────────────────────────────────────────────
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.unit_settings.system = "METRIC"
META = spec["meta"]
root = collection(META.get("title", META.get("place", "Site")))
c_ground = collection("Ground", root)
c_walls = collection(META.get("walls_collection", "Walls and terraces"), root)
c_canon = collection("Named canon features", root)
c_fill = collection("Generated fill (illustrative)", root)
c_cams = collection("Cameras + light", root)

# ── terrain ────────────────────────────────────────────────────────────────────────────
T = spec["terrain"]
nu, nv = T["nu"], T["nv"]
H = np.fromfile(job_file(T["heights"]), dtype=np.float32).reshape(nu, nv)
Z = np.fromfile(job_file(T["zones"]), dtype=np.uint8).reshape(nu, nv)
uu = T["u0"] + np.arange(nu) * T["step"]
vv = T["v0"] + np.arange(nv) * T["step"]
UG, VG = np.meshgrid(uu, vv, indexing="ij")
ue, un = T["u_axis_en"]
ve, vn = T["v_axis_en"]
X = UG * ue + VG * ve
Y = UG * un + VG * vn
verts = np.stack([X, Y, H], axis=-1).reshape(-1, 3)
ii, jj = np.meshgrid(np.arange(nu - 1), np.arange(nv - 1), indexing="ij")
a = (ii * nv + jj).ravel()
quads = np.stack([a, a + nv, a + nv + 1, a + 1], axis=-1)   # wound for +Z normals in the EN frame
me = bpy.data.meshes.new("terrain")
me.vertices.add(len(verts))
me.vertices.foreach_set("co", verts.astype(np.float32).ravel())
me.loops.add(quads.size)
me.loops.foreach_set("vertex_index", quads.astype(np.int32).ravel())
me.polygons.add(len(quads))
me.polygons.foreach_set("loop_start", (np.arange(len(quads)) * 4).astype(np.int32))
me.polygons.foreach_set("loop_total", np.full(len(quads), 4, dtype=np.int32))
me.update(calc_edges=True)
me.validate()
if me.polygons and me.polygons[len(me.polygons) // 2].normal.z < 0:
    me.flip_normals()
# The land colouring. These are defaults; a spec overrides any of them through
# spec["terrain"]["shading"] (hex colours, metres, slopes). "fields": null switches the field
# patchwork off, for a place with no farmed belt.
SH = {"zones": ["#6f7444", "#a29a6c", "#a99a76", "#55603a"],   # 0 land, 1 under a terrace, 2 shelf / beach, 3 river floor
      "mid": [150.0, 350.0], "top": [650.0, 400.0], "scrub": "#8f8458", "rock": "#4a4640",
      "steep": [0.45, 0.5], "cliff_rock": "#3b3733", "plot": [170.0, 120.0],
      "tones": ["#7a7a45", "#8c8650", "#6a733f", "#9a8f5e", "#626b3b"], "fields": [2.0, 520.0],
      "land_zones": [0]}
SH.update(T.get("shading", {}))
zone_cols = np.array([hexc(c) for c in SH["zones"]], dtype=np.float32)
col = zone_cols[Z.ravel()]
# Land by height: green-olive low down, drier scrub higher, bare dark rock toward the crest.
h = H.ravel()[:, None]
mid = np.clip((h - SH["mid"][0]) / SH["mid"][1], 0, 1)
top = np.clip((h - SH["top"][0]) / SH["top"][1], 0, 1)
scrub = np.array(hexc(SH["scrub"])[:3])
rock = np.array(hexc(SH["rock"])[:3])
land = col[:, :3] * (1 - mid) + scrub * mid
land = land * (1 - top) + rock * top
# steep ground is bare rock (cliffs, crags)
gu, gv = np.gradient(H, T["step"])
steep = np.clip((np.hypot(gu, gv).ravel()[:, None] - SH["steep"][0]) / SH["steep"][1], 0, 1)
cliff_rock = np.array(hexc(SH["cliff_rock"])[:3])
# the field patchwork below the scrub line: a tone per plot, picked by a hash of the plot index
if SH["fields"]:
    pi_ = np.floor(UG.ravel() / SH["plot"][0]).astype(np.int64)
    pj_ = np.floor((VG.ravel() + 37.0 * np.sin(UG.ravel() / 900.0)) / SH["plot"][1]).astype(np.int64)
    hsh = ((pi_ * 73856093) ^ (pj_ * 19349663)) % len(SH["tones"])
    tones = np.array([hexc(c)[:3] for c in SH["tones"]], dtype=np.float32)
    fields = (h[:, 0] > SH["fields"][0]) & (h[:, 0] < SH["fields"][1])
    land = np.where(fields[:, None], land * 0.45 + tones[hsh] * 0.55, land)
land = land * (1 - steep) + cliff_rock * steep
col[:, :3] = np.where(np.isin(Z.ravel(), SH["land_zones"])[:, None], land, col[:, :3])
attr = me.color_attributes.new("zone", "FLOAT_COLOR", "POINT")
attr.data.foreach_set("color", col.ravel())
tmat = bpy.data.materials.new("terrain")
tmat.use_nodes = True
nt = tmat.node_tree
ca = nt.nodes.new("ShaderNodeVertexColor")
ca.layer_name = "zone"
nt.links.new(ca.outputs["Color"], nt.nodes["Principled BSDF"].inputs["Base Color"])
nt.nodes["Principled BSDF"].inputs["Roughness"].default_value = 0.95
if hasattr(me, "shade_smooth"):
    me.shade_smooth()
terrain = link(bpy.data.objects.new("Terrain", me), c_ground, tmat)
tag(terrain, {"source": T.get("source", "spec.json terrain"), "generated": True})

# sea at z = 0. An inland place sets spec["sea"] = false; the water material stays for rivers
wm = principled("sea", PALETTE["water"][0], 0.22)
wm.node_tree.nodes["Principled BSDF"].inputs["Alpha"].default_value = 0.88
if spec.get("sea", True):
    sx = (np.max(np.abs(X)) + 2000)
    bpy.ops.mesh.primitive_plane_add(size=1, location=(0, 0, 0))
    sea = bpy.context.active_object
    sea.name = META.get("sea_name", "Sea (z = 0)")
    sea.scale = (sx * 2.2, sx * 2.2, 1)
    for c in sea.users_collection:
        c.objects.unlink(sea)
    link(sea, c_ground, None)
    sea.data.materials.append(wm)


# ── sweeps (walls, moles, quays, ribbons) ──────────────────────────────────────────────
def sweep_mesh(name, rows):
    """rows: [le, ln, re, rn, ztop, zbot] → closed solid strip."""
    bm = bmesh.new()
    rings = []
    for le, ln, re_, rn, zt, zb in rows:
        rings.append([bm.verts.new((le, ln, zt)), bm.verts.new((re_, rn, zt)),
                      bm.verts.new((re_, rn, zb)), bm.verts.new((le, ln, zb))])
    for r0, r1 in zip(rings, rings[1:]):
        for k in range(4):
            bm.faces.new((r0[k], r0[(k + 1) % 4], r1[(k + 1) % 4], r1[k]))
    bm.faces.new(rings[0][::-1])
    bm.faces.new(rings[-1])
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    return bpy.data.objects.new(name, me)


for w in spec.get("walls", []):
    o = sweep_mesh(w["props"]["name"], w["rows"])
    link(o, c_walls, mat(w.get("material", "kelp")))
    tag(o, w["props"])

# Terrace top: a walkable street-and-garden surface.
terrace_top = principled("terrace_top", "#a59b77", 0.95)
for t in spec.get("terraces", []):
    bm = bmesh.new()
    zt, zf = t["level"], t["foot"]
    ot = [bm.verts.new((r[0], r[1], zt)) for r in t["rows"]]
    it = [bm.verts.new((r[2], r[3], zt)) for r in t["rows"]]
    of = [bm.verts.new((r[0], r[1], zf)) for r in t["rows"]]
    inf = [bm.verts.new((r[2], r[3], zf)) for r in t["rows"]]
    tops, sides = [], []
    for i in range(len(ot) - 1):
        q = [ot[i], ot[i + 1], it[i + 1], it[i]]
        if len(set(q)) == 4 and (it[i].co - it[i + 1].co).length > 1e-3:
            tops.append(bm.faces.new(q))
        else:                                         # the summit sector: inner arc collapses
            tops.append(bm.faces.new([ot[i], ot[i + 1], it[i]]))
        sides.append(bm.faces.new([of[i], of[i + 1], ot[i + 1], ot[i]]))       # the riser
        if (it[i].co - it[i + 1].co).length > 1e-3:
            sides.append(bm.faces.new([inf[i + 1], inf[i], it[i], it[i + 1]]))
    for end in (0, len(ot) - 1):
        if not t.get("closed") and (it[end].co - ot[end].co).length > 1e-3:
            sides.append(bm.faces.new([of[end], ot[end], it[end], inf[end]]))
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=0.01)
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    for f in bm.faces:
        f.material_index = 0 if f.normal.z > 0.7 else 1
    me = bpy.data.meshes.new(t["props"]["name"])
    bm.to_mesh(me)
    bm.free()
    o = bpy.data.objects.new(t["props"]["name"], me)
    c_walls.objects.link(o)
    tag(o, t["props"])
    if t.get("drowned"):                              # kelp-black floor and wall under the sea
        me.materials.append(mat("kelp"))
        me.materials.append(mat("kelp"))
        if t["parapet"]:
            link(sweep_mesh(t["props"]["name"] + " — wall", t["parapet"]), c_walls, mat("kelp"))
        for di, rows in enumerate(t.get("dry_wall", [])):  # dry-land stretches of a drowned wall
            link(sweep_mesh(t["props"]["name"] + " — wall on the isthmus %d" % di, rows),
                 c_walls, mat("grey_block"))
        continue
    me.materials.append(terrace_top)
    me.materials.append(ringwall_material(t["repair"]))
    lo, hi = t["band_lo"], t["band_hi"]
    ba = me.attributes.new("band", "FLOAT", "POINT")
    ba.data.foreach_set("value", [(v.co.z - lo) / max(hi - lo, 0.1) for v in me.vertices])
    pp = sweep_mesh(t["props"]["name"] + " — parapet", t["parapet"])
    link(pp, c_walls, mat("white_stone"))
    cap = [[r[0], r[1], r[2], r[3], r[4] + 0.35, r[4]] for r in t["parapet"]]
    link(sweep_mesh(t["props"]["name"] + " — orichalcum cap", cap), c_walls, mat("orichalcum"))

# ── the fill: one mesh per class, built in numpy ─────────────────────────────────────────
FL = spec.get("fill")
if FL and FL["count"]:
    rows = np.fromfile(job_file(FL["rows"]), dtype=np.float32).reshape(-1, FL["stride"])
    cls = np.fromfile(job_file(FL["classes_file"]), dtype=np.uint8)
    c_fillb = collection("Generated fill — buildings, ruins, camps, gardens (illustrative)", root)
    for ci, cdef in enumerate(FL["classes"]):
        R = rows[cls == ci]
        if not len(R):
            continue
        e, n, z0, hh, w, d, ax, ay = (c[:, None] for c in R.T)
        px, py = -ay, ax
        N = len(R)
        tv, faces, slots = archetype(cdef["shape"], cdef.get("params"))
        TV = np.array(tv, np.float64)                  # (k, 6): sx ox sy oy sz oz
        lx = TV[:, 0] * w + TV[:, 1]
        ly = TV[:, 2] * d + TV[:, 3]
        nv_ = len(tv)
        V = np.empty((N, nv_, 3), np.float32)
        V[..., 0] = e + ax * lx + px * ly
        V[..., 1] = n + ay * lx + py * ly
        V[..., 2] = z0 + TV[:, 4] * hh + TV[:, 5]
        base = (np.arange(N) * nv_)[:, None]
        loops = np.concatenate([np.array(f)[None, :] + base for f in faces], axis=1).ravel()
        sizes = np.tile([len(f) for f in faces], N)
        me = bpy.data.meshes.new("fill — " + cdef["name"])
        me.vertices.add(N * nv_)
        me.vertices.foreach_set("co", V.ravel())
        me.loops.add(len(loops))
        me.loops.foreach_set("vertex_index", loops.astype(np.int32))
        me.polygons.add(len(sizes))
        starts = np.concatenate([[0], np.cumsum(sizes)[:-1]])
        me.polygons.foreach_set("loop_start", starts.astype(np.int32))
        me.polygons.foreach_set("loop_total", sizes.astype(np.int32))
        me.update(calc_edges=True)
        # Blender 4.1+ shades a face smooth unless it is marked sharp: a box must be flat
        sf = me.attributes.new("sharp_face", "BOOLEAN", "FACE")
        sf.data.foreach_set("value", np.ones(len(sizes), dtype=bool))
        o = link(bpy.data.objects.new("Fill — %s (%d)" % (cdef["name"], N), me), c_fillb,
                 mat(cdef["material"]))
        if 1 in slots:                                 # the roof (canopy, piles) material
            me.materials.append(mat(cdef.get("material2", cdef["material"])))
            me.polygons.foreach_set("material_index", np.tile(np.array(slots, np.int32), N))
        tag(o, {"source": FL["source"], "generated": True, "count": N, "shape": cdef["shape"]})

# ── the hero edifice (``hero``; ``temple`` is read as an older name for it) ───────────────
TP = spec.get("hero") or spec.get("temple")
if TP:
    c_temple = collection(TP.get("collection", "Hero edifice"), c_canon)
    for p in TP["parts"]:
        bm = bmesh.new()
        e, n = p["at"]
        if p["kind"] == "box":
            ax, ay = p["axis"]
            px, py = -ay, ax
            w, d, z0, hh = p["w"], p["d"], p["z0"], p["h"]
            vs = []
            for z in (z0, z0 + hh):
                for sw, sd in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
                    vs.append(bm.verts.new((e + ax * sw * w / 2 + px * sd * d / 2,
                                            n + ay * sw * w / 2 + py * sd * d / 2, z)))
            for f in ((0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)):
                bm.faces.new([vs[i] for i in f])
        elif p["kind"] == "pyramid":                  # a square pyramid set on its axis
            ax, ay = p["axis"]
            px, py = -ay, ax
            w, d, z0, hh = p["w"], p["d"], p["z0"], p["h"]
            vs = [bm.verts.new((e + ax * sw * w / 2 + px * sd * d / 2,
                                n + ay * sw * w / 2 + py * sd * d / 2, z0))
                  for sw, sd in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
            apex = bm.verts.new((e, n, z0 + hh))
            bm.faces.new((vs[0], vs[3], vs[2], vs[1]))
            for k in range(4):
                bm.faces.new((vs[k], vs[(k + 1) % 4], apex))
        else:
            seg, rings_ = p["seg"], []
            for r, z in p["profile"]:
                if r < 1e-3:
                    rings_.append([bm.verts.new((e, n, p["z0"] + z))])
                    continue
                rings_.append([bm.verts.new((e + r * math.cos(2 * math.pi * k / seg),
                                             n + r * math.sin(2 * math.pi * k / seg), p["z0"] + z))
                               for k in range(seg)])
            for r0, r1 in zip(rings_, rings_[1:]):
                if len(r1) == 1:
                    for k in range(len(r0)):
                        bm.faces.new((r0[k], r0[(k + 1) % len(r0)], r1[0]))
                elif len(r0) == len(r1):
                    for k in range(len(r0)):
                        bm.faces.new((r0[k], r0[(k + 1) % len(r0)], r1[(k + 1) % len(r1)], r1[k]))
            if len(rings_[0]) > 2:
                bm.faces.new(rings_[0][::-1])
            if p.get("cap_top") and len(rings_[-1]) > 2:   # a drum's roof (opt-in)
                bm.faces.new(rings_[-1])
        bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
        me = bpy.data.meshes.new(p["name"])
        bm.to_mesh(me)
        bm.free()
        if p["kind"] == "lathe" and hasattr(me, "shade_smooth"):
            me.shade_smooth()
        elif hasattr(me, "shade_flat"):
            me.shade_flat()
        o = link(bpy.data.objects.new(p["name"], me), c_temple, mat(p["material"]))
        tag(o, dict(TP["props"], **p.get("props", {})))   # a part may carry its own source

for ln in spec.get("lines", []):
    o = sweep_mesh(ln["props"]["name"], ln["rows"])
    m = wm if ln["material"] == "water" else mat(ln["material"])
    link(o, c_fill if ln["props"].get("generated") else c_canon, m)
    tag(o, ln["props"])

# ── footprints ─────────────────────────────────────────────────────────────────────────
for p in spec.get("polys", []):
    bm = bmesh.new()
    z0 = p["base"] - 1.5                              # bury the foot so a slope never shows a gap
    base = [bm.verts.new((e, n, z0)) for e, n in p["ring"]]
    f = bm.faces.new(base)
    bmesh.ops.recalc_face_normals(bm, faces=[f])
    if f.normal.z > 0:
        f.normal_flip()
    ext = bmesh.ops.extrude_face_region(bm, geom=[f])
    top = [g for g in ext["geom"] if isinstance(g, bmesh.types.BMVert)]
    bmesh.ops.translate(bm, verts=top, vec=(0, 0, p["height"] + 1.5))
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    me = bpy.data.meshes.new(p["props"]["name"])
    bm.to_mesh(me)
    bm.free()
    o = bpy.data.objects.new(p["props"]["name"], me)
    link(o, c_fill if p["props"].get("generated") else c_canon, mat(p["material"]))
    tag(o, dict(p["props"], massing_height_m=p["height"]))

for pt in spec.get("points", []):
    e, n = pt["at"]
    if pt["shape"] == "cyl":
        r, h = pt["dims"]
        bpy.ops.mesh.primitive_cylinder_add(radius=r, depth=h + 1.0, vertices=24,
                                            location=(e, n, pt["base"] + h / 2 - 0.5))
    else:
        w, d, h = pt["dims"]
        bpy.ops.mesh.primitive_cube_add(size=1, location=(e, n, pt["base"] + h / 2 - 0.5))
        o = bpy.context.active_object
        o.scale = (w, d, h + 1.0)
        o.rotation_euler.z = math.radians(pt["rot_deg"])
    o = bpy.context.active_object
    o.name = pt["props"]["name"]
    for c in o.users_collection:
        c.objects.unlink(o)
    link(o, c_fill if pt["props"].get("generated") else c_canon, mat(pt["material"]))
    tag(o, pt["props"])

# ── light, world, cameras ──────────────────────────────────────────────────────────────
sun_d = bpy.data.lights.new("Sun", "SUN")
sun_d.energy = spec["sun"].get("energy", 7.0)
if "color" in spec["sun"]:
    sun_d.color = hexc(spec["sun"]["color"])[:3]
sun_d.angle = math.radians(1.5)
sun = bpy.data.objects.new("Sun", sun_d)
c_cams.objects.link(sun)
az, el = math.radians(spec["sun"]["azimuth_deg"]), math.radians(spec["sun"]["elevation_deg"])
to_sun = Vector((math.sin(az) * math.cos(el), math.cos(az) * math.cos(el), math.sin(el)))
sun.rotation_euler = (-to_sun).to_track_quat("-Z", "Y").to_euler()

world = bpy.data.worlds.new("World")
scene.world = world
world.use_nodes = True
bg = world.node_tree.nodes["Background"]
bg.inputs["Color"].default_value = hexc(spec.get("world", {}).get("color", "#c9d3d6"))
bg.inputs["Strength"].default_value = spec.get("world", {}).get("strength", 0.35)
mist = scene.world.mist_settings
mist.start, mist.depth = 4000, 30000

cams = []
for c in spec["cameras"]:
    cd = bpy.data.cameras.new(c["name"])
    cd.clip_start, cd.clip_end = 1.0, 120000.0
    if "ortho_scale" in c:
        cd.type = "ORTHO"
        cd.ortho_scale = c["ortho_scale"]
    else:
        cd.lens = c["lens"]
    co = bpy.data.objects.new("CAM " + c["name"], cd)
    c_cams.objects.link(co)
    co.location = Vector(c["eye"])
    d = Vector(c["target"]) - Vector(c["eye"])
    up = "Y" if abs(d.normalized().z) < 0.99 else "Y"
    co.rotation_euler = d.to_track_quat("-Z", up).to_euler()
    if "ortho_scale" in c:
        co.rotation_euler = (0, 0, 0)
    for k in ("eye_m", "serves", "why"):              # an eye-height camera: its height and what it serves
        if k in c:
            co[k] = c[k]
    cams.append(co)
scene.camera = cams[0]


# ── provenance ─────────────────────────────────────────────────────────────────────────
m = META
if "readme_text" in m:                                # the spec writes its own provenance text
    txt = bpy.data.texts.new(m.get("readme_name", "%s_README" % m.get("place", "SITE").upper()))
    txt.write(m["readme_text"])
    scene[m.get("commit_key", "site_commit")] = m["commit"]
else:
    txt = bpy.data.texts.new("%s_README" % m.get("place", "SITE").upper())
    txt.write(
        "%s — generated scene. DO NOT EDIT; rebuild instead.\n\n"
        "Built from commit %s.\nRebuild: %s\n\nFrame: %s\n\n%s\n"
        "Every object carries name/source/description custom properties (Object > Custom Properties).\n"
        % (m.get("title", m.get("place")), m["commit"], m["rebuild"], m["frame"],
           "\n".join(m.get("notes", []))))
    scene["site_commit"] = m["commit"]

# ── render settings + save ─────────────────────────────────────────────────────────────
def enable_gpu(apis):
    """Switch Cycles to the first backend in ``apis`` that has a GPU. Returns (api, [names]) or
    (None, []). --factory-startup leaves the device list empty, so it is refreshed here."""
    prefs = bpy.context.preferences.addons["cycles"].preferences
    for api in apis:
        try:
            prefs.compute_device_type = api
        except TypeError:                             # not built into this Blender
            continue
        prefs.get_devices()
        gpus = [d for d in prefs.devices if d.type == api]
        if gpus:
            for d in prefs.devices:
                d.use = d.type == api
            return api, [d.name for d in gpus]
    return None, []


RS = spec.get("render", {})
engine = (ARGS.get("engine") or os.environ.get("SITE_SCENE_ENGINE") or RS.get("engine")
          or "EEVEE").upper()
DEVICE = {"device": "CPU", "api": None, "gpus": []}
if engine == "CYCLES":
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    if ARGS["device"] in ("GPU", "AUTO"):
        apis = [a.strip().upper() for a in
                ARGS.get("gpu_api", "CUDA,OPTIX,HIP,ONEAPI,METAL").split(",") if a.strip()]
        api, gpus = enable_gpu(apis)
        if api:
            scene.cycles.device = "GPU"
            DEVICE = {"device": "GPU", "api": api, "gpus": gpus}
        elif ARGS["device"] == "GPU":
            die(4, "--device GPU but no GPU found through %s" % ",".join(apis))
        else:
            print("no GPU found through %s; rendering on CPU" % ",".join(apis), flush=True)
    scene.cycles.samples = int(ARGS.get("samples") or RS.get("samples", 48))
    scene.cycles.use_denoising = True
    scene.cycles.max_bounces = 4
    if ARGS.get("threads"):
        scene.render.threads_mode = "FIXED"
        scene.render.threads = ARGS["threads"]
    else:
        scene.render.threads_mode = "AUTO"
    print("cycles device:", json.dumps(DEVICE), flush=True)
else:
    for eng in ("BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"):
        try:
            scene.render.engine = eng
            break
        except TypeError:
            continue
scene.render.resolution_x, scene.render.resolution_y = ARGS.get("resolution") or RS.get("resolution", [1600, 900])
scene.view_settings.view_transform = "AgX" if "AgX" in [i.identifier for i in scene.view_settings.bl_rna.properties["view_transform"].enum_items] else "Filmic"
try:
    scene.view_settings.look = "AgX - Medium High Contrast"
except TypeError:
    pass
if RS.get("stamp"):                                   # burn the camera's name into each render
    r = scene.render
    r.use_stamp = True
    for f in ("date", "time", "render_time", "frame", "frame_range", "memory", "hostname",
              "camera", "lens", "scene", "marker", "filename", "sequencer_strip"):
        if hasattr(r, "use_stamp_" + f):
            setattr(r, "use_stamp_" + f, False)
    r.use_stamp_note = True
    r.stamp_font_size = 22
blend = os.path.join(OUT, safe_name(os.path.basename(m.get("blend", "%s.blend" % m.get("place", "site")))))
bpy.ops.wm.save_as_mainfile(filepath=blend)
print("saved", blend)


def contact_sheet(paths, names, thumb_w=800):
    """Every render on one page, 2 columns, at half size — built from the PNGs in numpy (no PIL
    inside Blender). The camera names are already stamped into each render."""
    ims = []
    for p in paths:
        im = bpy.data.images.load(p)
        w, h = im.size
        px = np.empty(w * h * 4, np.float32)
        im.pixels.foreach_get(px)
        px = px.reshape(h, w, 4)
        step = max(1, int(round(w / float(thumb_w))))
        ims.append(px[::step, ::step])
        bpy.data.images.remove(im)
    th, tw = ims[0].shape[0], ims[0].shape[1]
    cols = 2
    rows = (len(ims) + cols - 1) // cols
    gap = 6
    W, Hh = cols * tw + (cols + 1) * gap, rows * th + (rows + 1) * gap
    sheet = np.zeros((Hh, W, 4), np.float32)
    sheet[..., :3] = 0.09
    sheet[..., 3] = 1.0
    for i, px in enumerate(ims):
        r_, c_ = i // cols, i % cols
        y0 = Hh - gap - (r_ + 1) * th - r_ * gap             # Blender's pixels run bottom-up
        x0 = gap + c_ * (tw + gap)
        sheet[y0:y0 + px.shape[0], x0:x0 + px.shape[1]] = px[:th, :tw]
    out = bpy.data.images.new("contact_sheet", W, Hh, alpha=False)
    out.pixels.foreach_set(sheet.ravel())
    path = os.path.join(OUT, "contact_sheet.png")
    out.filepath_raw = path
    out.file_format = "PNG"
    out.save()
    return path


def hide_for(cam_spec):
    """A camera's optional ``hide``: object-name prefixes left out of its render only (a
    cutaway can drop the terrain and the sea to show what lies underground)."""
    pre = tuple(cam_spec.get("hide", ()))
    for ob in scene.objects:
        ob.hide_render = bool(pre) and ob.name.startswith(pre)


T_BUILT = time.time()
shots, sheet = [], None
if RENDER:
    for co, cs in zip(cams, spec["cameras"]):
        if ONLY and cs["name"] not in ONLY:
            continue
        hide_for(cs)
        scene.camera = co
        scene.render.stamp_note_text = co.name[4:] + (
            "  ·  eye %.1f m  ·  %s" % (cs["eye_m"], cs["serves"]) if "eye_m" in cs else "")
        path = os.path.join(OUT, "render_%s.png" % safe_name(co.name[4:]))
        scene.render.filepath = path
        bpy.ops.render.render(write_still=True)
        shots.append(path)
        print("rendered", path, flush=True)
    print("RENDERS", json.dumps(shots))
    if RS.get("contact_sheet") and shots:
        sheet = contact_sheet(shots, [c.name[4:] for c in cams])
        print("contact sheet:", sheet)

# ── result.json: what a render service reads back (written last, so its presence means done) ──
_rel = lambda p: os.path.relpath(p, OUT).replace(os.sep, "/")
result = {"status": "ok", "kit_version": KIT_VERSION, "blender": bpy.app.version_string,
          "place": META.get("place"), "commit": META.get("commit"), "engine": scene.render.engine,
          "samples": getattr(scene.cycles, "samples", None) if engine == "CYCLES" else None,
          "resolution": [scene.render.resolution_x, scene.render.resolution_y],
          "blend": _rel(blend), "renders": [_rel(p) for p in shots],
          "contact_sheet": _rel(sheet) if sheet else None,
          "seconds": {"build": round(T_BUILT - T0, 1), "render": round(time.time() - T_BUILT, 1)}}
result.update(DEVICE)
with open(os.path.join(OUT, "result.json"), "w", encoding="utf-8") as _fh:
    json.dump(result, _fh, indent=2)
print("RESULT", json.dumps(result), flush=True)
