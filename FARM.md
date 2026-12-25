# Running the kit as a render farm

**Status: proposed.** The worker described here is written and tested on a CPU-only machine,
but no GPU farm runs it yet. The benchmark numbers and the card notes below get filled in
once one does.

This page covers how the kit is meant to run on a machine with several GPUs that somebody
else owns and lends out. It explains which parts run where, what crosses the network, and
the three everyday workflows: rendering, benchmarking and upgrading the kit. The job format
itself is in [SPEC.md](SPEC.md), and the script's options are in [README.md](README.md).

## How it works

The owner of the GPUs installs a fixed program once: Blender, this kit's
`site_scene_blender.py`, and a small HTTP service that queues jobs and hands each one to a
free GPU. After that, everything we send is data: a job folder (`spec.json` plus its binary
grids), the names of the cameras to render, and a few numbers. No job carries code, so the
owner can read everything that will ever run on the machine before agreeing to run it.

## The pieces

```mermaid
flowchart LR
  subgraph ours["Our machine"]
    B["scene builder<br/>(writes spec.json + grids)"]
    C["client<br/>(submit, poll, fetch)"]
    B --> C
  end
  subgraph theirs["The lent GPU machine (one container)"]
    S["HTTP service<br/>queue + GPU scheduler"]
    Q[("/data<br/>blobs, job folders")]
    G0["GPU 0: Blender + kit"]
    G1["GPU 1: Blender + kit"]
    GN["GPU n: Blender + kit"]
    S --- Q
    S --> G0
    S --> G1
    S --> GN
  end
  C -- "HTTPS + bearer token" --> S
```

| Piece | Where it runs | What it does |
|---|---|---|
| Scene builder | our machine | turns a place into a job folder: `spec.json`, a height grid, building and scatter rows. Never sent to the farm |
| Client | our machine | packs the job folder, uploads it, submits it, polls the job and downloads the outputs, checking each file's sha256 |
| HTTP service | the lent machine, in one container | holds the queue, picks a GPU for each job, starts Blender, keeps the job folders, cleans up old ones |
| Blender + `site_scene_blender.py` | the lent machine, one process per GPU | builds the scene from the job folder and renders the cameras asked for |

The service uses only the Python standard library. The container runs as an unprivileged
user and writes only under one data volume.

## What crosses the network

Only the client talks to the service, over one port, with `Authorization: Bearer <token>` on
every request. Put TLS in front of the port if it is reachable from outside the owner's
network. The token and address reach us by a private channel and live in an env file on our
machine, never in a repo, chat or ticket.

The job routes use the same paths and status words as RunPod's serverless API, so one client
can poll either a lent farm or a rented one.

| Route | Does |
|---|---|
| `GET /health` | service version, queued and running counts |
| `GET /inventory` | every GPU: index, name, memory, compute capability, the job on it |
| `HEAD /blobs/<sha256>` | 200 if the farm already holds this upload |
| `PUT /blobs/<sha256>` | upload a job archive; refused unless the bytes hash to the name |
| `POST /run` | `{"input": {"job": "blender_render", "spec_blob": ..., "cameras": [...]}}` returns a job id |
| `GET /status/<id>` | `IN_QUEUE`, `IN_PROGRESS`, `COMPLETED`, `FAILED`, `CANCELLED` or `TIMED_OUT`, with the output or the error |
| `POST /cancel/<id>` | kills the job's whole process group |
| `GET /files/<id>/<name>` | one output file the finished job listed, with its sha256 |

Uploads are addressed by their sha256. A job folder that has not changed since the last run
is not uploaded again, so re-rendering one camera at more samples costs one small request.

## How a job gets a GPU

- **One job per GPU.** The job's Blender process sees only its own card, through
  `CUDA_VISIBLE_DEVICES`. Two jobs never share a card.
- **Jobs say how much memory they need** (`min_vram_mb`, 6,000 MB by default for a render).
  A job waits until a free card has that much.
- **The smallest card that fits.** Of the free cards big enough for a job, the service picks
  the one with the least memory, so the large cards stay free for the jobs only they can hold.
- **Oldest first, without blocking.** Jobs start in the order they arrived, but a big job no
  free card can hold does not hold up a smaller job queued behind it.
- **Time limits.** Every job has a timeout (an hour by default, four hours at most, both set
  by the owner). A job that runs past it is killed and reported `TIMED_OUT`.

## Safety checks on the way in

The archive is checked twice before Blender renders anything:

1. **The service** refuses an archive that holds symlinks, absolute paths or `..` entries
   (zip-slip), before unpacking it.
2. **The kit** refuses any file name in `spec.json` that resolves outside the job folder
   (exit 2), and a job written for another kit version (exit 3).

The saved `.blend` is deleted after the render unless the job asks to keep it. Job folders
and uploads unused for 48 hours are deleted.

## Workflow 1: render a place

1. **Build the job folder on our side.** The scene builder writes `spec.json` and its grids.
   This is the slow, place-specific part, and it never leaves our machine as code.
2. **Submit.** The client tars the folder, `HEAD`s its sha256, uploads it only if the farm
   lacks it, and `POST`s one `blender_render` job per state of the place (a before and an
   after, say), all of them before waiting on any. Cameras, samples and resolution are
   optional; left out, the spec's own settings apply, exactly as a local run would use them.
3. **Wait.** The client polls `/status/<id>` every few seconds, up to a time limit we set.
   The farm renders the jobs in parallel, one per free card.
4. **Fetch and check.** For each finished job the client downloads every file
   `output.files` lists (one PNG per camera, `result.json`, the contact sheet) and checks its
   sha256. Any old PNG for a camera is removed first, so a failed job cannot leave last
   week's render looking new.
5. **Read the verdict.** A job that failed comes back with its status, its error and the end
   of Blender's log. The kit's own `SITE_SCENE_ERROR <code>:` line is in there when the
   refusal was the kit's.

Locally the same command renders with Blender on our own CPU. Switching to the farm is one
flag, and the output lines are the same either way, so scripts that read them need not care
where the render happened.

## Workflow 2: benchmark the cards

A `benchmark` job renders a generated scene of a set size (128 samples, 1920x1080 and
200,000 instances by default) and returns its build and render seconds, along with the GPU
it ran on. Run it once per card class to learn what each one is worth before sending it
real work.

| Machine | Default benchmark |
|---|---|
| Our render box: 20-thread CPU, Blender 4.2.3 | 67 s (2026-12-24) |
| GTX 1080 Ti (11 GB) | not run yet |
| Tesla P100 (16 GB) | not run yet |
| Tesla M60 (8 GB per GPU) | not run yet |

These are the card classes we expect to have on hand. Pascal cards (1080 Ti, P100) would do
most of the work. Maxwell M60 boards can take smaller renders. Remote-desktop boards such as
the M10 are probably not worth the power. NVIDIA's 580 driver branch is the last to support
Maxwell and Pascal, and Blender 4.2 LTS still ships kernels for both.

## Workflow 3: upgrade the kit

The kit on the farm is a pinned copy, bundled into the container image. It is never
downloaded at job time.

1. A change to `site_scene_blender.py` raises `KIT_VERSION` and is tagged `v<N>` here.
2. Every job we pack carries `"kit": {"version": N}` in its spec. A farm still running an
   older kit refuses the job with exit 3, and nothing wrong gets rendered.
3. We send the owner a new bundle: a tarball with a manifest of every file's sha256 and the
   tarball's own sha256 on a separate line, so they can check that what they reviewed is
   what they build. They rebuild the image when they choose to.

The service runs one kit version at a time. Running two side by side would mean two
containers, one per version, and the client picking a farm by the version a job names.

## What the owner controls

- **Which GPUs to lend.** Start the container with only some cards (`--gpus
  '"device=0,1,2,3"'`), or list them by hand in `FARM_GPUS`.
- **Limits.** Largest upload (`FARM_MAX_BLOB_MB`, 2048), longest job (`FARM_MAX_JOB_S`,
  14400), how long finished jobs are kept (`FARM_KEEP_HOURS`, 48), and the GPU backend
  (`FARM_GPU_API`: `CUDA`, or `OPTIX,CUDA` to try OptiX first).
- **When it runs.** Stopping the container stops the farm. The queue lives in memory, so a
  restart forgets every queued and running job, and we resubmit them. Uploads on the data
  volume survive it.
- **The token.** Rotating it locks us out until the new one reaches us.

## Still open

- The farm is not up yet, so none of this has run on a real GPU.
- Whether OptiX works on these cards in Blender 4.2, or whether CUDA alone is the safer
  default.
- How far a single 8 GB card gets with a city-sized fill before it runs out of memory. The
  benchmark's instance count is the knob to find out.
