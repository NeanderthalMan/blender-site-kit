#!/usr/bin/env python3
"""Write a small example job for blender-site-kit: a hill town by the sea.

    python3 make_example_job.py OUT_DIR
    blender -b --factory-startup --python-exit-code 1 -P site_scene_blender.py -- OUT_DIR \
        --out OUT_DIR/render --engine CYCLES --samples 16

Plain Python, no dependencies. It shows every part of the job format (SPEC.md) at a size that
renders in a minute or two on a CPU: a terrain grid, a harbour wall, a ring terrace, a street,
a few thousand houses, a tower, a square, a well, woods, reed beds, boats and yard clutter
(the scatter layers, kit v3), and four cameras.

MIT License; see LICENSE.
"""
import array
import json
import math
import os
import random
import sys

N, STEP, ORIGIN = 161, 10.0, -800.0          # a 1.6 km square at 10 m
CY = 150.0                                   # the hilltop, north of the grid's centre


def height(e, n):
    """A hill north of centre, falling to a sea in the south (z = 0 is the waterline)."""
    hill = 70.0 * math.exp(-(e * e + (n - CY) ** 2) / (2 * 280.0 ** 2))
    slope = 0.06 * (n + 300.0)
    ripple = 3.0 * math.sin(e / 90.0) * math.cos(n / 120.0)
    return hill + slope + ripple


def shore_n(e, z):
    """How far north the ground at east ``e`` first rises to height ``z``: the beach, from the sea."""
    n = -800.0
    while height(e, n) < z:
        n += 0.5
    return n


# The scatter kinds: (name, layer, prototype shape, material, material2, params)
SCATTER_KINDS = [
    ("fir", "trees", "conifer", "bark", "conifer", {"tiers": 3, "crown": 0.12, "taper": 0.25}),
    ("oak", "trees", "broadleaf", "bark", "broadleaf", {"crown": 0.2}),
    ("scrub", "trees", "shrub", "scrub", "scrub", {}),
    ("reeds", "reeds", "reeds", "reed", "reed", {"blades": 9}),
    ("boat", "hulls", "hull", "wet_timber", "deck", {"mast": True, "hull": 0.24}),
    ("boat_drawn_up", "hulls", "hull", "wet_timber", "deck", {}),
    ("rack", "clutter", "rack", "timber", "hide", {}),
    ("stone_stack", "clutter", "stone_stack", "grey_block", "grey_block", {}),
    ("fire_pit", "clutter", "fire_pit", "basalt", "ash", {}),
]


def scatter(out, houses):
    """The scatter layers: woods round the town and in its gaps, reeds where the beach is wet,
    boats moored in the lee of the mole and drawn up on the shore, and drying racks, stacked
    stone and fire pits along the top of the beach. ``houses`` is [(e, n, radius)], kept clear."""
    rnd = random.Random(11)              # its own stream, so the houses stay where they were
    kind_ix = {k[0]: i for i, k in enumerate(SCATTER_KINDS)}
    rows, kinds = array.array("f"), array.array("B")
    cell = 25.0
    grid = {}
    for e, n, r in houses:
        grid.setdefault((int(e // cell), int(n // cell)), []).append((e, n, r))

    def clear(e, n, gap):
        """No house within ``gap`` of its wall, and off the street and the square."""
        if abs(e) < 10 or math.hypot(e, n - CY - 80) < 45 or math.hypot(e, n - CY) < 75:
            return False
        ci, cj = int(e // cell), int(n // cell)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for he, hn, hr in grid.get((ci + di, cj + dj), ()):
                    if math.hypot(e - he, n - hn) < hr + gap:
                        return False
        return True

    def add(kind, e, n, z, w, d, h, yaw, roll=0.0):
        rows.extend([e, n, z, w, d, h, yaw, roll])
        kinds.append(kind_ix[kind])

    # woods on the margins (fir on the high ground, oak below), scrub at their edge, and a few
    # trees in the gaps between houses
    while kinds.count(kind_ix["fir"]) + kinds.count(kind_ix["oak"]) < 1200:
        e, n = rnd.uniform(-790, 790), rnd.uniform(-400, 790)
        z = height(e, n)
        town = abs(e) < 660 and n < 660
        if z < 4.0 or (town and rnd.random() > 0.15) or not clear(e, n, 4.0):
            continue
        if n > 500 or (z > 30 and rnd.random() < 0.5):
            h = rnd.uniform(12, 20)
            add("fir", e, n, z - 0.3, h * 0.4, h * 0.4, h, rnd.uniform(0, 6.283))
        else:
            h = rnd.uniform(8, 14)
            add("oak", e, n, z - 0.3, h * 0.8, h * 0.8 * rnd.uniform(0.85, 1.0), h, rnd.uniform(0, 6.283))
    while kinds.count(kind_ix["scrub"]) < 250:
        e, n = rnd.uniform(-790, 790), rnd.uniform(-420, 790)
        z = height(e, n)
        if 3.0 < z and clear(e, n, 2.0) and (abs(e) > 600 or n > 620 or rnd.random() < 0.1):
            s = rnd.uniform(1.8, 3.5)
            add("scrub", e, n, z - 0.2, s * 1.4, s * 1.2, s, rnd.uniform(0, 6.283))

    # reed beds where the beach is wet, away from the harbour
    while kinds.count(kind_ix["reeds"]) < 160:
        e, n = rnd.uniform(-780, 780), rnd.uniform(-460, -260)
        z = height(e, n)
        if abs(e) > 380 and 0.1 < z < 1.4:
            s = rnd.uniform(2.0, 4.0)
            add("reeds", e, n, z - 0.3, s, s * rnd.uniform(0.7, 1.0), rnd.uniform(1.6, 2.6),
                rnd.uniform(0, 6.283))

    # boats: masted hulls riding at z = 0 in the lee of the mole, open-decked ones drawn up
    # on the beach, bows to the land and heeled over a little
    for e in (-170, -95, -20, 60, 140, 210):
        L = rnd.uniform(13, 18)
        beam = L * rnd.uniform(0.24, 0.3)
        depth = beam * 0.45
        add("boat", e + rnd.uniform(-15, 15), rnd.uniform(-525, -495), -0.45 * depth, L, beam,
            depth / 0.24 * rnd.uniform(0.9, 1.1), rnd.uniform(-0.25, 0.25))
    for e in (-205, -160, -120, 95, 130, 175):
        L = rnd.uniform(7, 11)
        beam = L * rnd.uniform(0.26, 0.32)
        n = shore_n(e, 1.0) - L * 0.15
        add("boat_drawn_up", e, n, height(e, n) - 0.15, L, beam, beam * 0.42,
            math.pi / 2 + rnd.uniform(-0.3, 0.3), rnd.uniform(-0.15, 0.15))

    # yard clutter along the top of the beach: racks, stacked stone, fire pits
    for kind, want, size in (("rack", 24, (3.0, 1.3, 2.1)), ("stone_stack", 12, (1.6, 1.2, 1.0)),
                             ("fire_pit", 10, (1.8, 1.8, 0.4))):
        got = 0
        while got < want:
            e = rnd.uniform(-330, 330)
            n = shore_n(e, rnd.uniform(1.8, 3.4))
            if not clear(e, n, 2.5):
                continue
            w, d, h = (s * rnd.uniform(0.85, 1.15) for s in size)
            add(kind, e, n, height(e, n) - 0.1, w, d, h, rnd.uniform(-0.4, 0.4))
            got += 1

    with open(os.path.join(out, "scatter.f32"), "wb") as fh:
        rows.tofile(fh)
    with open(os.path.join(out, "scatter_kind.u8"), "wb") as fh:
        kinds.tofile(fh)
    return {"rows": "scatter.f32", "stride": 8, "kinds_file": "scatter_kind.u8",
            "count": len(kinds), "source": "make_example_job.py (random, seed 11)",
            "band": "an example wood: fir above, oak below",
            "layers": {"trees": True, "reeds": True, "hulls": True, "clutter": True},
            "kinds": [{"name": k, "layer": lay, "shape": sh, "material": m1, "material2": m2,
                       "params": p} for k, lay, sh, m1, m2, p in SCATTER_KINDS]}


def main(out):
    os.makedirs(out, exist_ok=True)
    rnd = random.Random(7)
    hs, zs = array.array("f"), array.array("B")
    for i in range(N):
        for j in range(N):
            e, n = ORIGIN + i * STEP, ORIGIN + j * STEP
            h = height(e, n)
            hs.append(h)
            zs.append(2 if 0.0 < h < 2.5 else 0)
    with open(os.path.join(out, "terrain_h.f32"), "wb") as fh:
        hs.tofile(fh)
    with open(os.path.join(out, "terrain_zone.u8"), "wb") as fh:
        zs.tofile(fh)

    # houses: scattered on dry, gentle ground, kept off the square and the street
    rows, cls, houses = array.array("f"), array.array("B"), []
    while len(cls) < 3000:
        e, n = rnd.uniform(-650, 650), rnd.uniform(-450, 650)
        z = height(e, n)
        if z < 3.0 or math.hypot(e, n - CY) < 70 or abs(e) < 8 or math.hypot(e, n - CY - 80) < 40:
            continue
        a = rnd.uniform(0, math.pi)
        big = rnd.random() < 0.15
        w, d = (rnd.uniform(14, 22), rnd.uniform(10, 16)) if big else (rnd.uniform(6, 10), rnd.uniform(5, 8))
        rows.extend([e, n, z - 1.0, rnd.uniform(4, 9) + 1.0, w, d, math.cos(a), math.sin(a)])
        houses.append((e, n, math.hypot(w, d) / 2))
        cls.append(1 if big else (2 if rnd.random() < 0.1 else 0))
    with open(os.path.join(out, "fill.f32"), "wb") as fh:
        rows.tofile(fh)
    with open(os.path.join(out, "fill_cls.u8"), "wb") as fh:
        cls.tofile(fh)

    # a ring terrace around the hilltop, with a parapet
    ring_r, ring_w, k = 180.0, 30.0, 96
    level = max(height(ring_r * math.cos(2 * math.pi * t / k), CY + ring_r * math.sin(2 * math.pi * t / k))
                for t in range(k)) + 2.0
    t_rows, parapet = [], []
    for t in range(k + 1):
        c, s = math.cos(2 * math.pi * t / k), math.sin(2 * math.pi * t / k)
        ro, ri = ring_r + ring_w / 2, ring_r - ring_w / 2
        t_rows.append([ro * c, CY + ro * s, ri * c, CY + ri * s])
        parapet.append([ro * c, CY + ro * s, (ro + 1.2) * c, CY + (ro + 1.2) * s, level + 1.4, level - 0.5])

    # a harbour mole and a street, as sweeps
    mole = [[x, -560.0, x, -572.0, 4.0, -6.0] for x in range(-250, 251, 25)]
    street = [[-4.0, n, 4.0, n, height(0, n) + 0.3, height(0, n) - 1.0]
              for n in range(-460, -20, 20)]

    tower = {"name": "Tower — shaft", "kind": "lathe", "at": [0.0, CY], "seg": 24,
             "z0": height(0, CY) - 1.0, "material": "white_stone",
             "profile": [[9.0, 0.0], [8.0, 34.0], [6.5, 36.0], [6.5, 44.0]], "cap_top": True}
    spire = {"name": "Tower — spire", "kind": "lathe", "at": [0.0, CY], "seg": 24,
             "z0": tower["z0"] + 44.0, "material": "gold", "profile": [[6.5, 0.0], [0.0, 16.0]]}
    hall = {"name": "Hall", "kind": "box", "at": [45.0, CY + 25.0], "axis": [1.0, 0.0], "w": 30.0,
            "d": 18.0, "z0": height(45, CY + 25) - 1.0, "h": 11.0, "material": "iron_red"}

    spec = {
        "meta": {"place": "example", "title": "Example hill town", "commit": "example",
                 "rebuild": "python3 make_example_job.py OUT_DIR",
                 "frame": "X east, Y north, Z up; metres; the hilltop is at (0, 150)",
                 "notes": ["An example job for blender-site-kit."]},
        "terrain": {"nu": N, "nv": N, "u0": ORIGIN, "v0": ORIGIN, "step": STEP,
                    "u_axis_en": [1, 0], "v_axis_en": [0, 1], "heights": "terrain_h.f32",
                    "zones": "terrain_zone.u8", "source": "make_example_job.height()",
                    "shading": {"mid": [40.0, 60.0], "top": [90.0, 40.0], "fields": [3.0, 45.0],
                                "plot": [60.0, 40.0]}},
        "walls": [{"rows": mole, "material": "seawall", "props": {"name": "Harbour mole"}}],
        "lines": [{"rows": street, "material": "paving", "props": {"name": "High street"}}],
        "terraces": [{"rows": t_rows, "level": level, "foot": level - 12.0, "closed": True,
                      "parapet": parapet, "repair": 0.2, "band_lo": level - 12.0,
                      "band_hi": level, "props": {"name": "Ring terrace"}}],
        "fill": {"rows": "fill.f32", "stride": 8, "classes_file": "fill_cls.u8", "count": len(cls),
                 "source": "make_example_job.py (random, seed 7)",
                 "classes": [{"name": "house", "shape": "pitched", "material": "compound",
                              "material2": "shingle", "params": {"eave": 0.6}},
                             {"name": "hall", "shape": "parapet", "material": "tenement",
                              "params": {"thick": 0.5, "parapet": 1.0}},
                             {"name": "shrine", "shape": "pyramid", "material": "white_stone"}]},
        "scatter": scatter(out, houses),
        "hero": {"collection": "The tower", "props": {"source": "example"},
                 "parts": [tower, spire, hall]},
        "polys": [{"ring": [[-30, CY + 60], [30, CY + 60], [30, CY + 100], [-30, CY + 100]],
                   "base": height(0, CY + 80),
                   "height": 0.6, "material": "paving", "props": {"name": "Square"}}],
        "points": [{"at": [0.0, CY + 80.0], "base": height(0, CY + 80) + 0.6, "shape": "cyl",
                    "dims": [2.0, 1.2], "material": "basalt", "props": {"name": "Well"}}],
        "sun": {"azimuth_deg": 135, "elevation_deg": 35},
        "cameras": [
            {"name": "from_the_sea", "eye": [-300.0, -1000.0, 110.0], "target": [0.0, CY, 50.0], "lens": 40},
            {"name": "plan", "eye": [0.0, 0.0, 3000.0], "target": [0.0, 0.0, 0.0], "ortho_scale": 1700.0},
            {"name": "up_the_street", "eye": [0.0, -430.0, height(0, -430) + 14.0],
             "target": [0.0, CY, 60.0], "lens": 35},
            {"name": "the_harbour", "eye": [-240.0, -552.0, 10.0], "target": [-110.0, -440.0, 4.0],
             "lens": 28}],
        "render": {"engine": "CYCLES", "samples": 32, "resolution": [1280, 720], "stamp": True,
                   "contact_sheet": True},
    }
    with open(os.path.join(out, "spec.json"), "w", encoding="utf-8") as fh:
        json.dump(spec, fh, ensure_ascii=False)
    print("example job:", out, "(%d houses, %d scatter items)" % (len(cls), spec["scatter"]["count"]))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
