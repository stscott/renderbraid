# Renderbraid

Renderbraid schedules a batch of independent image, audio and video jobs across machines you control. It measures each recipe on the workers that can run it, then uses those times to assign whole jobs. For example, a workstation and a laptop can render separate clips while a local command generates audio.

**Each job must fit on one device.** Renderbraid doesn't pool VRAM, split models or divide a clip into frames. It doesn't install engines, distribute models or start a server.

## Try it without models or a GPU

Use Python 3.11+ with `venv` and pip. The Python runtime uses only the standard library; pip needs setuptools to build the package. The demo also needs `ffmpeg` on `PATH` with `lavfi`, PNG, WAV and `libx264` support. Run these commands in a POSIX shell:

```sh
git clone https://github.com/stscott/renderbraid.git
cd renderbraid
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
mkdir -p local
renderbraid calibrate examples/fleet.json examples/jobs.json --profile local/cpu.json
renderbraid plan examples/fleet.json examples/jobs.json --profile local/cpu.json
renderbraid run examples/fleet.json examples/jobs.json --profile local/cpu.json --out local/demo
```

The demo uses the seed as an FFmpeg time offset. The `orbit` image (480×270) and `ripple` H.264 clip (one second, 320×180) repeat every 1,024 seeds. Their filters wrap the offset to keep large calibration seeds as fast to render as small ones. The one-second `chime` tone repeats every 17 seeds.

The example fleet defines two CPU slots on this machine, not two detected GPUs. The commands generate procedural PNG, WAV and MP4 files in `local/demo/` alongside `report.json`. The example wattages are illustrative. Use a fresh output directory for each run. To repeat with the same timings, skip `calibrate` and reuse `local/cpu.json`.

From the checkout you can use `python3 -m renderbraid` instead of `renderbraid` without installing the package. The example JSON files live in the checkout.

## Commands and profiles

```text
renderbraid calibrate FLEET JOBS --profile FILE [--samples 3] [--timeout 300]
renderbraid plan      FLEET JOBS --profile FILE [--mode fast]
renderbraid run       FLEET JOBS --profile FILE --out NEWDIR [--mode fast] [--timeout 300]
```

- **Calibrate** renders real media. For each compatible worker and workload it uses the first matching job as a template, varies the seed, discards one warm-up and records the median of the timed samples in seconds. Budget for four renders per pair by default. Local calibration artifacts are temporary; engines can keep their own files and history. Choose a new profile filename; existing files aren't overwritten.
- **Plan** doesn't render. It writes a JSON array to stdout with `id`, `worker`, `device`, `start_s` and `end_s`. Times are projections relative to batch start, not reservations. Compare modes against the same profile before spending compute.
- **Run** executes the plan, in sequence per device and concurrently across devices. `--timeout` is in seconds per render, not per batch. Progress goes to stderr. Each success produces `<id>.<ext>` in a new directory. `report.json` records wall time, per-job assignment, elapsed time, status, output or error, and estimated joules where known. A render failure stops that device's queue; remaining jobs there are skipped, other devices finish, and the command exits nonzero. To retry, submit just the unfinished jobs to a fresh directory.

A profile contains measured `seconds` by worker and workload, sample count, workload shapes and a fleet fingerprint. Reuse it for different IDs, seeds, job counts or a subset of measured workloads. Changing the fleet (including recipes), adding a workload or changing its extension or VRAM requirement calls for fresh calibration. Recalibrate after changing hardware, engine versions, model files or network conditions too: the fingerprint can't detect external changes. Warm timings don't predict cold starts, contention or model swaps.

### Choosing a mode

| `--mode` | Assignment rule |
| --- | --- |
| `fast` (default) | Prefer the earliest projected finish, including work already assigned to the device. |
| `eco` | Prefer the lowest estimated joules per job: active watts × measured seconds. Requires wattage. |
| `background` | Use only workers explicitly marked `"background": true`. This doesn't change OS priority. |
| `capacity` | Prefer the most declared VRAM headroom for the job. |
| `next-free` | Comparison policy: prefer the earliest available device, breaking ties by fleet order. |

All modes need compatible measured workers. A job with no eligible worker prevents planning. Energy values are estimates, not meter readings; they don't account for idle power or the rest of the system.

## Define a batch

A jobs file is a JSON array. For example, with a fleet offering a `sky` recipe:

```json
[
  {"id":"dawn", "workload":"sky", "seed":70, "ext":"png", "vram_mb":4096},
  {"id":"dusk", "workload":"sky", "seed":71, "ext":"png", "vram_mb":4096}
]
```

Use unique job IDs, nonnegative integer seeds and extensions without a dot. Worker names, device IDs, workload names and job IDs use only letters `A-Z`, `a-z`, digits, `_` and `-`. A workload is a fixed recipe: keep its model, prompt, dimensions, duration, output format and memory requirement consistent. Give different recipes different names. Only offer the same name across engines if their results are interchangeable for your purpose. The same seed doesn't guarantee identical output across engines.

A fleet file lists workers. Here's a standalone audio example:

```json
{
  "workers": [{
    "name": "audio", "device": "cpu0", "kind": "command",
    "background": true,
    "workloads": {
      "tone": {"argv": ["ffmpeg", "-nostdin", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "{output}"]}
    }
  }]
}
```

Pair it with `[{"id":"note","workload":"tone","seed":0,"ext":"wav"}]`. This deterministic command ignores the seed. For a mixed batch, combine workers in one `workers` array and jobs in one jobs array. See [the FFmpeg fleet](examples/fleet.json) and [its jobs](examples/jobs.json) for seed-dependent image, audio and video recipes.

- `name` uniquely identifies a worker. `device` identifies the resource it occupies across the **whole fleet**. Give two engines sharing a GPU the same device ID; give GPUs on different hosts distinct IDs. This serializes jobs within one run, not across processes. You must bind engines to the intended hardware yourself.
- Optional worker `vram_mb` is declared capacity, not live free memory. Job `vram_mb` defaults to zero. A positive requirement excludes workers with unknown or insufficient capacity. Optional `watts` is a positive active power estimate.
- `kind: command` runs a trusted local argument list without shell expansion. Use `{output}` as an entire argument for the absolute output path and optionally `{seed}` for the decimal seed. Embedded placeholders aren't expanded. The program must finish with one media file at that path; command stdout and stderr are discarded.

## Use existing render engines

Start the engine separately and reserve its endpoint for Renderbraid. The examples require an installed SD 1.5 checkpoint. Copy **one** fleet, replace `LOCAL_CHECKPOINT.safetensors` in the copy with the installed checkpoint filename or WebUI model title, then run:

```sh
mkdir -p local
cp examples/comfy.json local/engine.json  # or copy examples/sdwebui.json instead
# Edit local/engine.json before continuing.
renderbraid calibrate local/engine.json examples/sky.json --profile local/sky-profile.json
renderbraid plan local/engine.json examples/sky.json --profile local/sky-profile.json
renderbraid run local/engine.json examples/sky.json --profile local/sky-profile.json --out local/sky
```

- **ComfyUI** ([example](examples/comfy.json), port 8188): use an API-format prompt graph, not the editor workflow. Set `node` to the output node ID as a string and `field` to the history field holding the file, usually `images`. Place the exact string `"{seed}"` in an upstream seed input that affects that output. Cached output nodes aren't accepted. For audio or video, supply the required models and nodes on the engine and select the corresponding output field (for example `audio` or `gifs`). Choose a node producing one saved file, not a preview stream or frame sequence.
- **Stable Diffusion WebUI** ([example](examples/sdwebui.json), port 7860): enable `--api`. `params` is a `/sdapi/v1/txt2img` request for one image. Renderbraid overrides the seed. Configure the engine to return the requested format.

In HTTP templates, JSON strings equal to `"{seed}"` become integers, including in nested objects and arrays. Inputs referenced by a workflow must already be accessible to that engine. Renderbraid retrieves the output; it doesn't sync assets.

### Reach a remote engine over SSH

Keep the remote service bound to its own loopback interface. From the scheduling machine, forward an unused local port and leave the SSH session open:

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18188:127.0.0.1:8188 user@render-host
```

Set the worker `url` to `http://127.0.0.1:18188` before calibration. Use a different local port per endpoint. Verify the SSH host key. Only numeric loopback HTTP origins are supported, not `localhost`, LAN addresses, credentials in URLs, reverse-proxy paths or redirects. Ambient HTTP proxies aren't used. A client timeout **doesn't cancel a remote render**; check the engine before retrying.

## Trust and media limits

Treat the fleet like executable code. Review commands, graphs, custom nodes and engines before use. Jobs select configured workloads; they don't supply commands or arbitrary prompts. Run as an unprivileged user, keep profiles and outputs in a private directory and review job counts and resource use. Don't expose unauthenticated render APIs to the network. The ignored `local/` directory is a convenient place for machine-specific files, not a security boundary.

Each job produces one artifact, up to 1 GiB. HTTP JSON limits are 16 MiB (128 MiB for WebUI). Format checks inspect file structure, not full decodability or content quality. `ext` selects the expected type, not a conversion step:

| Media | Extensions |
| --- | --- |
| Image | `png`, `jpg`, `jpeg`, `webp`, `gif`, `bmp`, `tif`, `tiff`, `avif` |
| Audio | `wav`, `flac`, `mp3`, `ogg`, `opus`, `m4a`, `aac` |
| Video | `mp4`, `mov`, `mkv`, `webm`, `avi` |

## Development

Run `python3 -m unittest discover -s tests` from the checkout. Renderbraid is [MIT licensed](LICENSE). No models or third-party media are included.
