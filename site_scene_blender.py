"""blender-site-kit: build and render a site scene from a job folder of data.

    blender -b --factory-startup --python-exit-code 1 -P site_scene_blender.py -- JOB_DIR [options]

Reads JOB_DIR/spec.json and the binary grids it names, builds the scene from nothing (terrain,
swept walls, terraces, the fill, instanced scatter layers, a hero edifice, footprints, points,
cameras, sun), saves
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

KIT_VERSION = 5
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


# ── scatter prototypes (kit v3) ───────────────────────────────────────────────────────────
# The small things a scatter layer instances: trees, reeds, hulls and yard clutter. Each is a
# template like the buildings above, written in shares only (every offset 0), so one prototype
# built at w = d = h = 1 serves every instance through the instance's own scale. All of them
# are closed solids: slot 0 is the wood, stone or stalk, slot 1 the foliage, the deck, the
# hanging hides or the ash.

def _lathe(v, f, s, prof, n, slot, cap_foot=True):
    """A closed solid of revolution about the footprint's centre. ``prof`` is [(r, z)], r a
    share of the half-footprint (1 reaches the edge of w and d), from the foot up; a last r of
    0 closes to an apex, otherwise the top is capped."""
    cs = [(math.cos(2 * math.pi * k / n), math.sin(2 * math.pi * k / n)) for k in range(n)]
    rings = []
    for r, z in prof:
        if r == 0:
            v.append((0, 0, 0, 0, z, 0))
            rings.append(len(v) - 1)
        else:
            rings.append(list(range(len(v), len(v) + n)))
            v += [(.5 * r * c, 0, .5 * r * sn, 0, z, 0) for c, sn in cs]
    if cap_foot and isinstance(rings[0], list):
        f.append(tuple(reversed(rings[0])))
        s.append(slot)
    for lo, hi in zip(rings, rings[1:]):
        for k in range(n):
            j = (k + 1) % n
            if isinstance(hi, int):
                f.append((lo[k], lo[j], hi))
            else:
                f.append((lo[k], lo[j], hi[j], hi[k]))
            s.append(slot)
    if isinstance(rings[-1], list):
        f.append(tuple(rings[-1]))
        s.append(slot)


def _tetra(v, f, s, pts, slot):
    """A closed tetrahedron on four template points, wound outward whatever their order."""
    b = len(v)
    v += pts
    p = [(q[0], q[2], q[4]) for q in pts]            # its shape at w = d = h = 1
    a, c, d, e = p
    u = [c[i] - a[i] for i in range(3)]
    w = [d[i] - a[i] for i in range(3)]
    x = [e[i] - a[i] for i in range(3)]
    vol = (u[0] * (w[1] * x[2] - w[2] * x[1]) - u[1] * (w[0] * x[2] - w[2] * x[0])
           + u[2] * (w[0] * x[1] - w[1] * x[0]))
    tris = [(0, 2, 1), (0, 1, 3), (1, 2, 3), (0, 3, 2)] if vol > 0 else \
           [(0, 1, 2), (0, 3, 1), (1, 3, 2), (0, 2, 3)]
    f += [tuple(b + i for i in t) for t in tris]
    s += [slot] * 4


def _proto_conifer(p):
    """A trunk under ``tiers`` stacked cones (spruce, fir, pine): the crown starts at ``crown``
    of the height, each tier ``taper`` narrower than the one below."""
    n, tiers, cb = int(p.get("seg", 8)), int(p.get("tiers", 3)), p.get("crown", 0.15)
    taper, trunk = p.get("taper", 0.22), p.get("trunk", 0.16)
    v, f, s = [], [], []
    _lathe(v, f, s, [(trunk, 0), (trunk, cb + 0.05)], 6, 0)
    step = (1.0 - cb) / (tiers + 0.6)
    for k in range(tiers):
        zb = cb + k * step
        _lathe(v, f, s, [(1.0 - taper * k, zb), (0, zb + 1.6 * step)], n, 1)
    return v, f, s


def _proto_broadleaf(p):
    """A trunk under a rounded crown (oak, birch, fig, olive); ``flat`` spreads it into a wide
    low dome (an olive, a stone pine, an acacia)."""
    n, cb, trunk = int(p.get("seg", 12)), p.get("crown", 0.35), p.get("trunk", 0.14)
    v, f, s = [], [], []
    _lathe(v, f, s, [(trunk, 0), (trunk * 0.8, cb + 0.08)], 6, 0)
    q = 1.0 - cb
    if p.get("flat"):
        prof = [(0.55, cb), (1.0, cb + 0.45 * q), (0.75, cb + 0.85 * q), (0.3, 1.0)]
    else:
        prof = [(0.55, cb), (1.0, cb + 0.35 * q), (0.85, cb + 0.75 * q), (0, 1.0)]
    _lathe(v, f, s, prof, n, 1)
    return v, f, s


def _proto_palm(p):
    """A slim trunk and ``fronds`` drooping leaves, each a thin closed wedge."""
    n = int(p.get("fronds", 7))
    v, f, s = [], [], []
    _lathe(v, f, s, [(0.09, 0), (0.07, 0.9)], 6, 0)
    for k in range(n):
        a = 2 * math.pi * (k + 0.5) / n
        c, sn = math.cos(a), math.sin(a)
        pc, ps = -sn, c
        top = (0, 0, 0, 0, 1.0, 0)
        b1 = (.5 * (0.18 * c + 0.07 * pc), 0, .5 * (0.18 * sn + 0.07 * ps), 0, 0.93, 0)
        b2 = (.5 * (0.18 * c - 0.07 * pc), 0, .5 * (0.18 * sn - 0.07 * ps), 0, 0.93, 0)
        tip = (.5 * c, 0, .5 * sn, 0, 0.62, 0)
        _tetra(v, f, s, [top, b1, b2, tip], 1)
    return v, f, s


def _proto_shrub(p):
    """A low rounded bush (scrub, maquis, a sapling's crown on no visible stem)."""
    v, f, s = [], [], []
    _lathe(v, f, s, [(0.75, 0), (1.0, 0.45), (0.6, 0.85), (0, 1.0)], int(p.get("seg", 8)), 1)
    return v, f, s


def _proto_reeds(p):
    """A clump of ``blades`` thin stalks spread over the footprint by the golden angle, the
    tallest reaching h; seed heads are not drawn."""
    n = int(p.get("blades", 9))
    v, f, s = [], [], []
    for k in range(n):
        r = 0.85 * math.sqrt((k + 0.5) / n)
        a = k * 2.39996
        cx, cy = .5 * r * math.cos(a), .5 * r * math.sin(a)
        ht = 1.0 if k == 0 else 0.62 + 0.36 * ((k * 0.618) % 1.0)
        lean = 0.12 * ((k * 0.382) % 1.0)
        tw = 0.05
        _tetra(v, f, s, [(cx - tw, 0, cy - tw, 0, 0, 0), (cx + tw, 0, cy - tw, 0, 0, 0),
                         (cx, 0, cy + tw, 0, 0, 0),
                         (cx + lean * math.cos(a), 0, cy + lean * math.sin(a), 0, ht, 0)], 0)
    return v, f, s


_HULL = [(0.5, 0.0), (0.33, 0.40), (0.05, 0.5), (-0.30, 0.44), (-0.5, 0.24)]   # bow → stern, +y side


def _proto_hull(p):
    """A planked hull, length along w and beam across d: a keel strip, a bilge and a gunwale
    with a little sheer, decked over (slot 1). With ``open`` it is an open boat instead (hide
    over a frame): a gunwale band and a floor sunk inside it. With ``mast`` the hull takes
    ``hull`` of the height and a mast stands amidships to the top."""
    hz = p.get("hull", 0.24) if p.get("mast") else 1.0
    sheer = p.get("sheer", 0.2)
    half = _HULL + [(x, -y) for x, y in reversed(_HULL[1:])]
    v, f, s = [], [], []
    rings = []
    for (sx, sy, z) in ((0.86, 0.14, 0.0), (0.94, 0.78, 0.45), (1.0, 1.0, 1.0)):
        rings.append(list(range(len(v), len(v) + len(half))))
        for x, y in half:
            zz = z if z < 1.0 else 1.0 - sheer * (1.0 - abs(x) / 0.5)
            v.append((x * sx, 0, y * sy, 0, zz * hz, 0))
    m = len(half)
    f.append(tuple(reversed(rings[0])))
    s.append(0)
    for lo, hi in zip(rings, rings[1:]):
        for k in range(m):
            j = (k + 1) % m
            f.append((lo[k], lo[j], hi[j], hi[k]))
            s.append(0)
    if p.get("open"):                                # a gunwale band, the inside, a sunk floor
        g = rings[-1]
        inner, floor = len(v), len(v) + m
        for (sx, sy, z) in ((0.9, 0.8, None), (0.82, 0.64, 0.45)):
            for k, (x, y) in enumerate(half):
                zz = v[g[k]][4] if z is None else z * hz
                v.append((x * sx, 0, y * sy, 0, zz, 0))
        for k in range(m):
            j = (k + 1) % m
            f += [(g[k], g[j], inner + j, inner + k), (floor + j, floor + k, inner + k, inner + j)]
            s += [0, 1]
        f.append(tuple(range(floor, floor + m)))
        s.append(1)
    else:
        f.append(tuple(rings[-1]))
        s.append(1)
    if p.get("mast"):
        _closed_box(v, f, s, (-0.012, 0), (0.012, 0), (-0.04, 0), (0.04, 0),
                    (hz * (1 - sheer), 0), (1, 0), 0)
    return v, f, s


def _proto_rack(p):
    """A drying rack: four posts, two rails, and hides or split fish hanging between (slot 1)."""
    v, f, s = [], [], []
    for x in (-.45, .45):
        for y in (-.3, .3):
            _closed_box(v, f, s, (x - .03, 0), (x + .03, 0), (y - .06, 0), (y + .06, 0), (0, 0), (1, 0), 0)
    for y in (-.3, .3):
        _closed_box(v, f, s, (-.5, 0), (.5, 0), (y - .05, 0), (y + .05, 0), (.92, 0), (1, 0), 0)
    for y in (-.3, .3):
        _closed_box(v, f, s, (-.4, 0), (.4, 0), (y - .02, 0), (y + .02, 0), (.35, 0), (.9, 0), 1)
    return v, f, s


def _proto_stone_stack(p):
    """Stacked stone: three courses, each smaller and set off-centre on the one below."""
    v, f, s = [], [], []
    for (x0, x1, y0, y1, z0, z1) in ((-.5, .5, -.5, .5, 0, .45), (-.36, .4, -.4, .3, .45, .78),
                                     (-.2, .16, -.22, .18, .78, 1.0)):
        _closed_box(v, f, s, (x0, 0), (x1, 0), (y0, 0), (y1, 0), (z0, 0), (z1, 0), 0)
    return v, f, s


def _proto_fire_pit(p):
    """A ring of hearth stones (an annulus ``ring`` deep) round a bed of ash (slot 1)."""
    n, ring = int(p.get("seg", 10)), p.get("ring", 0.3)
    cs = [(math.cos(2 * math.pi * k / n), math.sin(2 * math.pi * k / n)) for k in range(n)]
    v, f, s = [], [], []
    for r, z in ((1, 0), (1, 1), (1 - ring, 1), (1 - ring, 0)):
        v += [(.5 * r * c, 0, .5 * r * sn, 0, z, 0) for c, sn in cs]
    ob, ot, it, ib = (list(range(k * n, (k + 1) * n)) for k in range(4))
    for k in range(n):
        j = (k + 1) % n
        f += [(ob[k], ob[j], ot[j], ot[k]), (ot[k], ot[j], it[j], it[k]),
              (it[k], it[j], ib[j], ib[k]), (ib[k], ib[j], ob[j], ob[k])]
        s += [0, 0, 0, 0]
    _lathe(v, f, s, [(1 - ring - 0.02, 0), (1 - ring - 0.02, 0.3)], n, 1)
    return v, f, s


# ── work-yard prototypes (kit v5) ─────────────────────────────────────────────────────────
# The things a place's trades leave lying about: fences, stacked goods, log piles, sledges,
# heaps, kilns, slipways, people, beasts, carts, scaffolding and smoke. Like the scatter
# prototypes above they are written in shares only and instanced from the ``economy`` block.

def _orient(v, f, s, f0):
    """Turn the faces from index ``f0`` on outward if they enclose a negative volume at 1 x 1 x 1
    (signed tetrahedra from the origin: valid for any closed surface)."""
    p = [(q[0] + q[1], q[2] + q[3], q[4] + q[5]) for q in v]
    vol = 0.0
    for face in f[f0:]:
        a = p[face[0]]
        for k in range(1, len(face) - 1):
            b, c = p[face[k]], p[face[k + 1]]
            vol += (a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0])
                    + a[2] * (b[0] * c[1] - b[1] * c[0]))
    if vol < 0:
        f[f0:] = [tuple(reversed(face)) for face in f[f0:]]


def _prism(v, f, s, ra, rb, slot):
    """A closed prism between two rings of template points with the same count."""
    b, n, f0 = len(v), len(ra), len(f)
    v += ra + rb
    f.append(tuple(range(b, b + n)))
    f.append(tuple(range(b + 2 * n - 1, b + n - 1, -1)))
    for k in range(n):
        j = (k + 1) % n
        f.append((b + k, b + n + k, b + n + j, b + j))
    s += [slot] * (n + 2)
    _orient(v, f, s, f0)


def _lathe_at(v, f, s, prof, n, slot, cx, cy, rx, ry):
    """``_lathe`` about (cx, cy) instead of the centre, its radii scaled by (rx, ry)."""
    b = len(v)
    _lathe(v, f, s, prof, n, slot)
    v[b:] = [(cx + q[0] * rx, 0, cy + q[2] * ry, 0, q[4], 0) for q in v[b:]]


def _octagon(n=8):
    return [(math.cos(2 * math.pi * k / n), math.sin(2 * math.pi * k / n)) for k in range(n)]


def _proto_fence_run(p):
    """One fence panel along w: ``posts`` posts the full height, two rails between (slot 1).
    A long fence is a row of panels, so a post stays a post at any length."""
    n = max(2, int(p.get("posts", 2)))
    pw = p.get("post", 0.04)
    v, f, s = [], [], []
    for i in range(n):
        x = -.5 + pw + (1 - 2 * pw) * i / (n - 1)
        _closed_box(v, f, s, (x - pw, 0), (x + pw, 0), (-.5, 0), (.5, 0), (0, 0), (1, 0), 0)
    for z in (.35, .8):
        _closed_box(v, f, s, (-.5, 0), (.5, 0), (-.25, 0), (.25, 0), (z, 0), (z + .1, 0), 1)
    return v, f, s


def _proto_cargo_stack(p):
    """Goods stacked on the ground. ``kind``: bale (two courses of bales), jar (a grid of
    jars), ingot (bars in crossed layers) or basket (a grid of round baskets)."""
    kind = p.get("kind", "bale")
    v, f, s = [], [], []
    if kind in ("jar", "basket"):
        nx, ny = int(p.get("nx", 3)), int(p.get("ny", 2))
        prof = ([(.55, 0), (1, .35), (.8, .8), (.45, .88), (.5, 1)] if kind == "jar"
                else [(.85, 0), (1, .75), (1, 1)])
        for i in range(nx):
            for j in range(ny):
                _lathe_at(v, f, s, prof, 8, 0, -.5 + (i + .5) / nx, -.5 + (j + .5) / ny, 1.0 / nx, 1.0 / ny)
    elif kind == "ingot":
        for k in range(4):
            for i in range(3):
                c = -.5 + (i + .5) / 3
                x, y = ((-.5, .5), (c - .12, c + .12)) if k % 2 == 0 else ((c - .12, c + .12), (-.5, .5))
                _closed_box(v, f, s, (x[0], 0), (x[1], 0), (y[0], 0), (y[1], 0), (k / 4, 0), ((k + 1) / 4, 0), 0)
    else:
        for i in range(3):
            for j in range(2):
                _closed_box(v, f, s, (-.5 + i / 3 + .01, 0), (-.5 + (i + 1) / 3 - .01, 0),
                            (-.5 + j / 2 + .01, 0), (-.5 + (j + 1) / 2 - .01, 0), (0, 0), (.5, 0), 0)
        for i in range(2):
            _closed_box(v, f, s, (-.34 + i / 3 + .01, 0), (-.34 + (i + 1) / 3 - .01, 0),
                        (-.3, 0), (.3, 0), (.5, 0), (1, 0), 1)
    return v, f, s


def _proto_log_pile(p):
    """Logs along w stacked three, two, one, each an eight-sided prism."""
    rz = 1.0 / (2 + 2 * math.sqrt(3))
    oc = _octagon()
    v, f, s = [], [], []
    for t in range(3):
        cz = rz * (1 + t * math.sqrt(3))
        for i in range(3 - t):
            cy = (i - (2 - t) / 2) / 3
            ring = [(cy + c / 6, cz + sn * rz) for c, sn in oc]
            _prism(v, f, s, [(-.5, 0, y, 0, z, 0) for y, z in ring],
                   [(.5, 0, y, 0, z, 0) for y, z in ring], 0)
    return v, f, s


def _proto_sledge(p):
    """A sledge: two runners, a deck across them and a lashed load (slot 1)."""
    v, f, s = [], [], []
    for y0, y1 in ((-.45, -.33), (.33, .45)):
        _closed_box(v, f, s, (-.5, 0), (.5, 0), (y0, 0), (y1, 0), (0, 0), (.25, 0), 0)
    _closed_box(v, f, s, (-.42, 0), (.42, 0), (-.5, 0), (.5, 0), (.25, 0), (.4, 0), 0)
    _closed_box(v, f, s, (-.35, 0), (.3, 0), (-.38, 0), (.38, 0), (.4, 0), (1, 0), 1)
    return v, f, s


def _proto_mound(p):
    """A heap: spoil, slag, a charcoal clamp or a midden, told apart by material alone."""
    v, f, s = [], [], []
    _lathe(v, f, s, [(1, 0), (.8, .45), (.42, .82), (0, 1)], int(p.get("seg", 10)), 0)
    return v, f, s


def _proto_kiln(p):
    """A kiln or furnace: a round clay body narrowing to an open-topped flue."""
    v, f, s = [], [], []
    _lathe(v, f, s, [(1, 0), (1, .5), (.75, .8), (.38, .92), (.38, 1)], int(p.get("seg", 12)), 0)
    return v, f, s


def _proto_slipway(p):
    """A ramp rising along w from ``low`` of h at its foot to h; its top face is slot 1."""
    lo = p.get("low", 0.1)
    v = _ring(.5, 0, .5, 0, 0, 0)
    v += [(-.5, 0, -.5, 0, lo, 0), (.5, 0, -.5, 0, 1, 0), (.5, 0, .5, 0, 1, 0), (-.5, 0, .5, 0, lo, 0)]
    return v, [(4, 5, 6, 7), (3, 2, 1, 0)] + _walls([0, 1, 2, 3], [4, 5, 6, 7]), [1, 0, 0, 0, 0, 0]


def _proto_figure(p):
    """A standing person: a body (slot 0) and a head (slot 1)."""
    v, f, s = [], [], []
    _lathe(v, f, s, [(.6, 0), (.75, .45), (1, .72), (.5, .8)], 8, 0)
    _lathe(v, f, s, [(.35, .82), (.5, .9), (0, 1)], 8, 1)
    return v, f, s


def _proto_smoke(p):
    """A column of smoke widening as it rises."""
    v, f, s = [], [], []
    _lathe(v, f, s, [(.25, 0), (.55, .35), (.9, .7), (1, .88), (0, 1)], int(p.get("seg", 10)), 0)
    return v, f, s


def _proto_post(p):
    """A bollard, a stump or a marker post."""
    v, f, s = [], [], []
    _lathe(v, f, s, [(1, 0), (1, .85), (.8, 1)], int(p.get("seg", 8)), 0)
    return v, f, s


def _proto_sheerlegs(p):
    """Two legs splayed along w and meeting at the top, for lifting a mast or a stone."""
    v, f, s = [], [], []
    for x, xi in ((-.5, -.4), (.5, .4)):
        _tetra(v, f, s, [(x, 0, 0, 0, 0, 0), (xi, 0, .12, 0, 0, 0), (xi, 0, -.12, 0, 0, 0),
                         (0, 0, 0, 0, 1, 0)], 0)
    return v, f, s


def _proto_beast(p):
    """A four-legged beast facing +w: body, neck and head, legs; with ``pack`` a load slung
    across its back (slot 1)."""
    v, f, s = [], [], []
    _closed_box(v, f, s, (-.42, 0), (.28, 0), (-.3, 0), (.3, 0), (.42, 0), (.82, 0), 0)
    _closed_box(v, f, s, (.28, 0), (.5, 0), (-.14, 0), (.14, 0), (.62, 0), (1, 0), 0)
    for cx in (-.34, .2):
        for y0, y1 in ((-.28, -.16), (.16, .28)):
            _closed_box(v, f, s, (cx - .05, 0), (cx + .05, 0), (y0, 0), (y1, 0), (0, 0), (.42, 0), 0)
    if p.get("pack"):
        _closed_box(v, f, s, (-.3, 0), (.15, 0), (-.5, 0), (.5, 0), (.6, 0), (.9, 0), 1)
    return v, f, s


def _proto_cart(p):
    """A two-wheeled cart facing +w: eight-sided wheels, a bed, shafts and a load (slot 1)."""
    v, f, s = [], [], []
    oc = _octagon()
    for y0, y1 in ((-.5, -.4), (.4, .5)):
        ring = [(.22 * c, .32 + .32 * sn) for c, sn in oc]
        _prism(v, f, s, [(x, 0, y0, 0, z, 0) for x, z in ring], [(x, 0, y1, 0, z, 0) for x, z in ring], 0)
    _closed_box(v, f, s, (-.45, 0), (.35, 0), (-.38, 0), (.38, 0), (.36, 0), (.52, 0), 0)
    for y0, y1 in ((-.3, -.25), (.25, .3)):
        _closed_box(v, f, s, (.35, 0), (.5, 0), (y0, 0), (y1, 0), (.42, 0), (.48, 0), 0)
    _closed_box(v, f, s, (-.4, 0), (.3, 0), (-.33, 0), (.33, 0), (.52, 0), (1, 0), 1)
    return v, f, s


def _proto_scaffold(p):
    """Poles at four corners, ledgers and a plank deck (slot 1) at each of ``levels``."""
    lv = max(1, int(p.get("levels", 3)))
    v, f, s = [], [], []
    for x in (-.48, .48):
        for y in (-.48, .48):
            _closed_box(v, f, s, (x - .02, 0), (x + .02, 0), (y - .02, 0), (y + .02, 0), (0, 0), (1, 0), 0)
    for k in range(1, lv + 1):
        z = k / lv
        for y in (-.48, .48):
            _closed_box(v, f, s, (-.5, 0), (.5, 0), (y - .015, 0), (y + .015, 0), (z - .03, 0), (z, 0), 0)
        _closed_box(v, f, s, (-.46, 0), (.46, 0), (-.3, 0), (.3, 0), (z - .06, 0), (z - .04, 0), 1)
    return v, f, s


ARCHETYPES = {
    "box": _arch_box, "pyramid": _arch_pyramid,
    "pitched": lambda p: _gabled(p, False), "hipped": lambda p: _gabled(p, True),
    "parapet": _arch_parapet, "courtyard": _arch_courtyard, "stepped": _arch_stepped,
    "roundhouse": _arch_roundhouse, "leanto": _arch_leanto, "awning": _arch_awning,
    "dock": _arch_dock,
    # scatter prototypes (v3)
    "conifer": _proto_conifer, "broadleaf": _proto_broadleaf, "palm": _proto_palm,
    "shrub": _proto_shrub, "reeds": _proto_reeds, "hull": _proto_hull, "rack": _proto_rack,
    "stone_stack": _proto_stone_stack, "fire_pit": _proto_fire_pit,
    # work-yard prototypes (v5)
    "fence_run": _proto_fence_run, "cargo_stack": _proto_cargo_stack, "log_pile": _proto_log_pile,
    "sledge": _proto_sledge, "mound": _proto_mound, "kiln": _proto_kiln, "slipway": _proto_slipway,
    "figure": _proto_figure, "smoke": _proto_smoke, "post": _proto_post, "sheerlegs": _proto_sheerlegs,
    "beast": _proto_beast, "cart": _proto_cart, "scaffold": _proto_scaffold,
}
SCATTER_PROTOS = ("conifer", "broadleaf", "palm", "shrub", "reeds", "hull", "rack",
                  "stone_stack", "fire_pit")
YARD_PROTOS = ("fence_run", "cargo_stack", "log_pile", "sledge", "mound", "kiln", "slipway",
               "figure", "smoke", "post", "sheerlegs", "beast", "cart", "scaffold")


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
for _c in ((spec.get("scatter") or {}).get("kinds", [])
           + ((spec.get("economy") or {}).get("instances") or {}).get("kinds", [])):
    if _c.get("shape") not in ARCHETYPES:
        die(2, "scatter kind %r has an unknown shape %r (known: %s)"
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
    # scatter (v3): bark, foliage, reed, ash, a hull's deck. Fill is paler than the named
    # materials, with one exception: foliage may be darker than that, but never below L* 26
    # (conifer, the darkest), so a forest reads as a mass of green and not as a black wall,
    # and a tree never outweighs the named stone it stands beside. Birch bark is the one pale
    # trunk
    "bark": ("#4f4336", 0.9), "conifer": ("#2f4131", 0.9), "pine": ("#3e5034", 0.9),
    "broadleaf": ("#4d5c36", 0.9), "olive_leaf": ("#66704f", 0.9), "holm_leaf": ("#4f5745", 0.9),
    "birch_bark": ("#b8b2a4", 0.85), "birch_leaf": ("#6f7c44", 0.9), "frond": ("#4b5a2e", 0.9),
    "scrub": ("#59603f", 0.95), "reed": ("#80875a", 0.95), "ash": ("#9b968c", 0.95),
    "deck": ("#8a7254", 0.85),
    # work yards (v5): tracks and their verges, ruts, spoil, slag, charcoal, middens, kiln
    # clay, logs, nets, cloth and skin, hung linen, dye and tan liquor, chaff, and smoke
    "track": ("#a29479", 0.95), "verge": ("#7f7a58", 0.95), "rut": ("#5f5445", 0.95),
    "spoil": ("#8a8170", 0.95), "slag": ("#45403b", 0.8), "charcoal": ("#3f3b37", 0.95),
    "midden": ("#6b5e48", 0.95), "waster": ("#a0705a", 0.9), "clay": ("#a4785a", 0.9),
    "furnace": ("#7a5a48", 0.85), "log": ("#8b6a48", 0.85), "net": ("#7d7562", 0.95),
    "cloth": ("#8a7a62", 0.95), "skin": ("#9c7a60", 0.8), "linen": ("#e2dccb", 0.95),
    "dye": ("#5b3f5e", 0.3), "tan_liquor": ("#5a4630", 0.3), "chaff": ("#cdb980", 0.95),
    "bale_cloth": ("#b19a72", 0.95), "smoke": ("#b9b6b0", 1.0),
}
ALPHA = {"smoke": 0.35}                                # see-through materials, by name
ALPHA.update(spec.get("alpha", {}))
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
        if key in ALPHA:                              # smoke: see-through in both engines
            m = MATS[key]
            m.node_tree.nodes["Principled BSDF"].inputs["Alpha"].default_value = ALPHA[key]
            for attr, val in (("blend_method", "BLEND"), ("surface_render_method", "BLENDED")):
                if hasattr(m, attr):
                    try:
                        setattr(m, attr, val)
                    except TypeError:
                        pass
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
# ground use (v5): zones painted over the land colouring: fields, pasture, yards, salt pans
EC = spec.get("economy") or {}


def in_ring(px, py, ring):
    """Even-odd point-in-polygon for arrays of points against one ring of [e, n]."""
    hit = np.zeros(px.shape, bool)
    n_ = len(ring)
    for k in range(n_):
        x1, y1 = ring[k]
        x2, y2 = ring[(k + 1) % n_]
        crosses = (y1 > py) != (y2 > py)
        xs = (x2 - x1) * (py - y1) / ((y2 - y1) or 1e-12) + x1
        hit ^= crosses & (px < xs)
    return hit


for g in EC.get("ground", []):
    ring = np.array(g["ring"], np.float64)
    px_, py_ = X.ravel(), Y.ravel()
    box = ((px_ >= ring[:, 0].min()) & (px_ <= ring[:, 0].max())
           & (py_ >= ring[:, 1].min()) & (py_ <= ring[:, 1].max()))
    sel = np.flatnonzero(box)
    if not len(sel):
        continue
    sel = sel[in_ring(px_[sel], py_[sel], g["ring"])]
    if not len(sel):
        continue
    tones = np.array([hexc(c)[:3] for c in g["tones"]], np.float32)
    pat = g.get("pattern", "plain")
    if pat == "strips":
        ax_, ay_ = g.get("axis", [1.0, 0.0])
        idx = np.floor((px_[sel] * -ay_ + py_[sel] * ax_) / g.get("strip_m", 14.0)).astype(np.int64)
    elif pat == "bands":
        idx = np.floor(H.ravel()[sel] / g.get("band_m", 2.0)).astype(np.int64)
    elif pat == "plots":
        pm = g.get("plot_m", 40.0)
        idx = (np.floor(px_[sel] / pm).astype(np.int64) * 73856093) ^ (np.floor(py_[sel] / pm).astype(np.int64) * 19349663)
    else:
        idx = np.zeros(len(sel), np.int64)
    mix_ = g.get("mix", 0.7)
    col[sel, :3] = col[sel, :3] * (1 - mix_) + tones[idx % len(tones)] * mix_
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

# ── scatter layers: one prototype per kind, instanced onto its points (kit v3) ────────────
def proto_mesh(name, shape, params):
    """A scatter prototype at w = d = h = 1 (its template's shares; offsets are not used)."""
    tv, faces, slots = archetype(shape, params)
    me = bpy.data.meshes.new(name)
    me.from_pydata([(sx + ox, sy + oy, sz + oz) for sx, ox, sy, oy, sz, oz in tv], [],
                   [tuple(f) for f in faces])
    me.update(calc_edges=True)
    sf = me.attributes.new("sharp_face", "BOOLEAN", "FACE")
    sf.data.foreach_set("value", np.ones(len(faces), dtype=bool))
    return me, slots


def scatter_group(name, proto):
    """Instance on Points: ``proto`` on every point, rotated by its ``rot`` (Euler XYZ: roll,
    0, yaw) and scaled by its ``scl`` (w, d, h). The instances are never realised, so the .blend
    keeps one prototype and the points."""
    ng = bpy.data.node_groups.new(name, "GeometryNodeTree")
    ng.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    ng.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    nd, ln = ng.nodes, ng.links
    gi, go = nd.new("NodeGroupInput"), nd.new("NodeGroupOutput")
    iop, oi = nd.new("GeometryNodeInstanceOnPoints"), nd.new("GeometryNodeObjectInfo")
    oi.inputs["Object"].default_value = proto
    attrs = []
    for nm in ("rot", "scl"):
        a = nd.new("GeometryNodeInputNamedAttribute")
        a.data_type = "FLOAT_VECTOR"
        a.inputs["Name"].default_value = nm
        attrs.append(a)
    ln.new(gi.outputs[0], iop.inputs["Points"])
    ln.new(oi.outputs["Geometry"], iop.inputs["Instance"])
    ln.new(attrs[0].outputs["Attribute"], iop.inputs["Rotation"])
    ln.new(attrs[1].outputs["Attribute"], iop.inputs["Scale"])
    ln.new(iop.outputs[0], go.inputs[0])
    return ng


SC = spec.get("scatter")
SCATTER_COUNTS = {}
if SC and SC.get("count"):
    srows = np.fromfile(job_file(SC["rows"]), dtype=np.float32).reshape(-1, SC["stride"])
    skind = np.fromfile(job_file(SC["kinds_file"]), dtype=np.uint8)
    layers_on = SC.get("layers", {})
    c_scatter = collection("Scatter — trees, reeds, hulls, clutter (generated, instanced)", root)
    c_proto = collection("Scatter prototypes (not rendered)", c_scatter)
    c_layer = {}
    for ki, kd in enumerate(SC["kinds"]):
        R = srows[skind == ki]
        if not len(R) or layers_on.get(kd["layer"], True) is False:
            continue
        if kd["layer"] not in c_layer:
            c_layer[kd["layer"]] = collection("Scatter: " + kd["layer"], c_scatter)
        me, slots = proto_mesh("proto — " + kd["name"], kd["shape"], kd.get("params"))
        po = link(bpy.data.objects.new("Proto — " + kd["name"], me), c_proto, mat(kd["material"]))
        if 1 in slots:
            me.materials.append(mat(kd.get("material2", kd["material"])))
            me.polygons.foreach_set("material_index", np.array(slots, np.int32))
        po.hide_render = po.hide_viewport = True
        pts = bpy.data.meshes.new("points — " + kd["name"])
        pts.vertices.add(len(R))
        pts.vertices.foreach_set("co", np.ascontiguousarray(R[:, 0:3]).ravel())
        rot = np.zeros((len(R), 3), np.float32)
        rot[:, 0], rot[:, 2] = R[:, 7], R[:, 6]
        a = pts.attributes.new("rot", "FLOAT_VECTOR", "POINT")
        a.data.foreach_set("vector", rot.ravel())
        a = pts.attributes.new("scl", "FLOAT_VECTOR", "POINT")
        a.data.foreach_set("vector", np.ascontiguousarray(R[:, 3:6]).ravel())
        o = bpy.data.objects.new("Scatter — %s (%d)" % (kd["name"], len(R)), pts)
        c_layer[kd["layer"]].objects.link(o)
        o.modifiers.new("instance " + kd["name"], "NODES").node_group = \
            scatter_group("scatter — " + kd["name"], po)
        tag(o, {"source": SC.get("source", ""), "generated": True, "count": len(R),
                "layer": kd["layer"], "kind": kd["name"], "shape": kd["shape"],
                "band": SC.get("band") or ""})
        SCATTER_COUNTS[kd["name"]] = len(R)
    print("scatter:", json.dumps(SCATTER_COUNTS), flush=True)

# ── the economy (v5): tracks, then work yards, people, beasts and smoke, instanced ────────
def culled_group(name, proto, reach):
    """Instance on Points like ``scatter_group``, but only the points within ``reach`` metres of
    the group's ``Eye`` input, which the render loop sets to each camera's position in turn, so
    a small thing far off is never drawn (distance discipline)."""
    ng = bpy.data.node_groups.new(name, "GeometryNodeTree")
    ng.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    eye = ng.interface.new_socket("Eye", in_out="INPUT", socket_type="NodeSocketVector")
    ng.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    nd, ln = ng.nodes, ng.links
    gi, go = nd.new("NodeGroupInput"), nd.new("NodeGroupOutput")
    iop, oi = nd.new("GeometryNodeInstanceOnPoints"), nd.new("GeometryNodeObjectInfo")
    oi.inputs["Object"].default_value = proto
    attrs = []
    for nm in ("rot", "scl"):
        a = nd.new("GeometryNodeInputNamedAttribute")
        a.data_type = "FLOAT_VECTOR"
        a.inputs["Name"].default_value = nm
        attrs.append(a)
    pos = nd.new("GeometryNodeInputPosition")
    dist = nd.new("ShaderNodeVectorMath")
    dist.operation = "DISTANCE"
    lt = nd.new("ShaderNodeMath")
    lt.operation = "LESS_THAN"
    lt.inputs[1].default_value = float(reach)
    ln.new(pos.outputs[0], dist.inputs[0])
    ln.new(gi.outputs[1], dist.inputs[1])
    ln.new(dist.outputs["Value"], lt.inputs[0])
    ln.new(gi.outputs[0], iop.inputs["Points"])
    ln.new(lt.outputs[0], iop.inputs["Selection"])
    ln.new(oi.outputs["Geometry"], iop.inputs["Instance"])
    ln.new(attrs[0].outputs["Attribute"], iop.inputs["Rotation"])
    ln.new(attrs[1].outputs["Attribute"], iop.inputs["Scale"])
    ln.new(iop.outputs[0], go.inputs[0])
    return ng, eye.identifier


ECON_COUNTS, ECON_EYES = {}, []                        # (modifier, socket id) per culled kind
if EC:
    c_econ = collection("Economy — tracks, work yards, people, smoke (generated)", root)
    c_tracks = collection("Economy: tracks", c_econ)
    for ti, t in enumerate(EC.get("tracks", [])):
        for ri, rb in enumerate(t.get("ribbons", [])):
            if len(rb["rows"]) < 2:
                continue
            o = sweep_mesh("Track %d.%d — %s" % (ti, ri, t["name"]), rb["rows"])
            link(o, c_tracks, wm if rb["material"] == "water" else mat(rb["material"]))
            tag(o, {"source": EC.get("source", ""), "generated": True, "mode": t["mode"],
                    "length_m": t.get("length_m", 0.0)})
    EI = EC.get("instances") or {}
    if EI.get("count"):
        erows = np.fromfile(job_file(EI["rows"]), dtype=np.float32).reshape(-1, EI["stride"])
        ekind = np.fromfile(job_file(EI["kinds_file"]), dtype=np.uint8)
        layers_on = EC.get("layers", {})
        c_eproto = collection("Economy prototypes (not rendered)", c_econ)
        c_elayer = {}
        for ki, kd in enumerate(EI["kinds"]):
            R = erows[ekind == ki]
            if not len(R) or layers_on.get(kd["layer"], True) is False:
                continue
            if kd["layer"] not in c_elayer:
                c_elayer[kd["layer"]] = collection("Economy: " + kd["layer"], c_econ)
            me, slots = proto_mesh("eproto — " + kd["name"], kd["shape"], kd.get("params"))
            po = link(bpy.data.objects.new("EProto — " + kd["name"], me), c_eproto, mat(kd["material"]))
            if 1 in slots:
                me.materials.append(mat(kd.get("material2", kd["material"])))
                me.polygons.foreach_set("material_index", np.array(slots, np.int32))
            po.hide_render = po.hide_viewport = True
            pts = bpy.data.meshes.new("epoints — " + kd["name"])
            pts.vertices.add(len(R))
            pts.vertices.foreach_set("co", np.ascontiguousarray(R[:, 0:3]).ravel())
            rot = np.zeros((len(R), 3), np.float32)
            rot[:, 0], rot[:, 2] = R[:, 7], R[:, 6]
            a = pts.attributes.new("rot", "FLOAT_VECTOR", "POINT")
            a.data.foreach_set("vector", rot.ravel())
            a = pts.attributes.new("scl", "FLOAT_VECTOR", "POINT")
            a.data.foreach_set("vector", np.ascontiguousarray(R[:, 3:6]).ravel())
            o = bpy.data.objects.new("Economy — %s (%d)" % (kd["name"], len(R)), pts)
            c_elayer[kd["layer"]].objects.link(o)
            md = o.modifiers.new("instance " + kd["name"], "NODES")
            ng, sock = culled_group("economy — " + kd["name"], po, kd.get("show_m", 1e9))
            md.node_group = ng
            ECON_EYES.append((md, sock))
            tag(o, {"source": EC.get("source", ""), "generated": True, "count": len(R),
                    "layer": kd["layer"], "kind": kd["name"], "shape": kd["shape"],
                    "show_m": kd.get("show_m", 0)})
            ECON_COUNTS[kd["name"]] = len(R)
    print("economy:", json.dumps(ECON_COUNTS), flush=True)


def set_eye(loc):
    """Point every culled economy kind at the camera about to render."""
    for md, sock in ECON_EYES:
        md[sock] = tuple(loc)
        md.id_data.update_tag()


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
set_eye(cams[0].location)                             # the saved .blend culls from the first camera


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


ALWAYS_HIDDEN = {ob.name for ob in scene.objects if ob.hide_render}   # recorded once, before any camera


def hide_for(cam_spec):
    """A camera's optional ``hide``: object-name prefixes left out of its render only (a
    cutaway can drop the terrain and the sea to show what lies underground)."""
    pre = tuple(cam_spec.get("hide", ()))
    for ob in scene.objects:
        if ob.name in ALWAYS_HIDDEN:        # hidden by the build (scatter prototypes): never shown
            ob.hide_render = True
        else:
            ob.hide_render = bool(pre) and ob.name.startswith(pre)


T_BUILT = time.time()
shots, sheet = [], None
if RENDER:
    for co, cs in zip(cams, spec["cameras"]):
        if ONLY and cs["name"] not in ONLY:
            continue
        hide_for(cs)
        scene.camera = co
        set_eye(co.location)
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
          "contact_sheet": _rel(sheet) if sheet else None, "scatter": SCATTER_COUNTS,
          "economy": ECON_COUNTS,
          "seconds": {"build": round(T_BUILT - T0, 1), "render": round(time.time() - T_BUILT, 1)}}
result.update(DEVICE)
with open(os.path.join(OUT, "result.json"), "w", encoding="utf-8") as _fh:
    json.dump(result, _fh, indent=2)
print("RESULT", json.dumps(result), flush=True)
