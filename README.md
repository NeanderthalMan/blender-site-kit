# blender-site-kit

One Blender script that builds and renders a town, city or landscape from a folder of data:
a JSON spec plus a few raw number arrays (a height grid, and rows of buildings). The script
contains no scene of its own. Everything (terrain, walls, terraces, thousands of buildings, a
landmark, cameras, sun) comes from the job folder. A job is data, not code, which makes the
script safe to run as a render service for jobs you didn't write.

![The example job: from the sea, in plan, up the street, and in the harbour](example.jpg)

## What you need

- **Blender 4.2 LTS.** Newer versions usually work, but 4.2 is what the script is tested on, and
  Blender's Python API does change between releases.
- For GPU rendering, a card Blender's Cycles supports (NVIDIA through CUDA or OptiX, AMD through
  HIP, Intel through oneAPI, Apple through Metal).
- Nothing else. numpy comes bundled with Blender.

## Try it

```
python3 make_example_job.py example
blender -b --factory-startup --python-exit-code 1 -P site_scene_blender.py -- \
    example --out example/render --engine CYCLES --samples 16
```

That builds a hill town of 3,000 houses with woods, reed beds, boats and drying racks around
it, and renders four cameras plus a contact sheet into `example/render/`. It takes a minute or
two on a CPU.

Keep `-b` (no window), `--factory-startup` (ignores any Blender settings on the machine) and
`--python-exit-code 1` (a script error becomes a non-zero exit instead of a silent 0).

## Options (everything after `--`)

| Option | Meaning |
|---|---|
| `JOB_DIR` (first, required) | the job folder; nothing is written there when `--out` is given |
| `--out DIR` | where the .blend, the PNGs and `result.json` go |
| `--engine EEVEE\|CYCLES` | EEVEE needs a display; use CYCLES on a headless machine |
| `--device CPU\|GPU\|AUTO` | `GPU` fails (exit 4) if no GPU is found, `AUTO` falls back to CPU, `CPU` is the default |
| `--gpu-api CUDA,OPTIX,...` | GPU backends to try, in order (default `CUDA,OPTIX,HIP,ONEAPI,METAL`) |
| `--samples N` | Cycles samples; more is slower and less noisy |
| `--resolution WxH` | e.g. `1600x900` |
| `--cameras a,b` | render only these cameras, by their names in the spec |
| `--threads N` | cap CPU render threads |
| `--no-render` | build and save the .blend only |

When an option is left out, the job's own setting applies.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | done; `result.json` is written last, so if it exists, the job finished |
| 1 | an error inside Blender; the log has the Python traceback |
| 2 | bad arguments, an unknown camera, or a job that names a file outside its own folder |
| 3 | the job was made for a different kit version |
| 4 | `--device GPU` was asked for and no GPU was found |

Every refusal from the script prints one line starting `SITE_SCENE_ERROR <code>:` to stderr.

## result.json

```json
{
  "status": "ok", "kit_version": 3, "blender": "4.2.3 LTS",
  "place": "example", "commit": "example",
  "engine": "CYCLES", "device": "GPU", "api": "CUDA", "gpus": ["NVIDIA GeForce GTX 1080 Ti"],
  "samples": 16, "resolution": [1280, 720],
  "blend": "example.blend",
  "renders": ["render_from_the_sea.png", "render_plan.png", "render_up_the_street.png",
              "render_the_harbour.png"],
  "contact_sheet": "contact_sheet.png",
  "scatter": {"fir": 720, "oak": 480, "scrub": 250, "reeds": 160, "boat": 6,
              "boat_drawn_up": 6, "rack": 24, "stone_stack": 12, "fire_pit": 10},
  "seconds": {"build": 3.1, "render": 48.0}
}
```

Paths are relative to `--out`. `contact_sheet` is null when the job doesn't ask for one.
`scatter` gives the number of instances of each scatter kind, and is empty when the job has no
scatter.

## Writing jobs

[SPEC.md](SPEC.md) is the job format: every key the script reads, its units and its binary
layouts. `make_example_job.py` uses all of it, in plain Python with no dependencies, and is the
place to start.

## Running it as a render service

- The script reads only `spec.json` and the files it names, and refuses (exit 2) any name that
  points outside the job folder, `..` paths and symlinks included.
- Check that your own unzip step refuses absolute paths and `..` entries (zip-slip). The script
  can't protect files written before it runs.
- Run Blender as a low-privilege account that can write only to its jobs folder.
- Run one GPU job per card. A CPU job can share the machine if you cap it with `--threads`.
- A useful API is small: submit (job zip plus options), status (with the exit code), log, list
  and download outputs (`result.json` already lists them), cancel, delete, and a list of
  machines with their GPUs and installed kit versions.
- [FARM.md](FARM.md) describes the render farm we propose to run the kit on: the pieces, the
  API, how jobs are matched to GPUs, and the render, benchmark and upgrade workflows.

## Versions

- **v4** fixes the render half showing the scatter prototypes: every shot drew each one once at
  the origin. Anything the build hides from render now stays hidden in every camera, with or
  without a `hide` list. A v3 job runs on v4 unchanged once its `kit` version is raised.
- **v3** adds scatter layers: trees, scrub, reeds, hulls and yard clutter (racks, stacked stone,
  fire pits), each kind one prototype instanced onto its points with Geometry Nodes, and each
  layer switched on or off in the spec. See `scatter` in [SPEC.md](SPEC.md). A v2 job runs on
  v3 unchanged once its `kit` version is raised.
- **v2** adds building archetypes to the fill: pitched and hipped roofs, a flat roof behind a
  parapet, a courtyard house, stepped tiers, a round house with a conical roof, a lean-to, an
  awning on posts and a dock on piles, each with parameters and an optional second material
  for its roof. See `fill` in [SPEC.md](SPEC.md).
- **v1** had box and pyramid fill only. A v1 job runs on v2 unchanged once its `kit` version
  is raised, since `box` and `pyramid` are still there; a job that names `"version": 1` is
  refused by v2 (exit 3), as any version mismatch is.

`KIT_VERSION` in the script and the `VERSION` file give the version, and releases are tagged
`v<N>`. A job can name the version it was written for (`"kit": {"version": N}` in its spec). A
different version refuses it with exit 3, so an out-of-date machine fails cleanly instead of
rendering something wrong. Keep each version in its own folder and route jobs by the version
they name.

## License

MIT. See [LICENSE](LICENSE).
