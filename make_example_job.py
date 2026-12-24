#!/usr/bin/env python3
"""Write a small example job for blender-site-kit: a hill town by the sea.

    python3 make_example_job.py OUT_DIR
    blender -b --factory-startup --python-exit-code 1 -P site_scene_blender.py -- OUT_DIR \
        --out OUT_DIR/render --engine CYCLES --samples 16

Plain Python, no dependencies. It shows every part of the job format (SPEC.md) at a size that
renders in about a minute on a CPU: a terrain grid, a harbour wall, a ring terrace, a street,
a few thousand houses, a tower, a square, a well, and three cameras.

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
    rows, cls = array.array("f"), array.array("B")
    while len(cls) < 3000:
        e, n = rnd.uniform(-650, 650), rnd.uniform(-450, 650)
        z = height(e, n)
        if z < 3.0 or math.hypot(e, n - CY) < 70 or abs(e) < 8 or math.hypot(e, n - CY - 80) < 40:
            continue
        a = rnd.uniform(0, math.pi)
        big = rnd.random() < 0.15
        w, d = (rnd.uniform(14, 22), rnd.uniform(10, 16)) if big else (rnd.uniform(6, 10), rnd.uniform(5, 8))
        rows.extend([e, n, z - 1.0, rnd.uniform(4, 9) + 1.0, w, d, math.cos(a), math.sin(a)])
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
             "target": [0.0, CY, 60.0], "lens": 35}],
        "render": {"engine": "CYCLES", "samples": 32, "resolution": [1280, 720], "stamp": True,
                   "contact_sheet": True},
    }
    with open(os.path.join(out, "spec.json"), "w", encoding="utf-8") as fh:
        json.dump(spec, fh, ensure_ascii=False)
    print("example job:", out, "(%d houses)" % len(cls))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
