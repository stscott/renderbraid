"""Calibrate fixed recipes, plan batches and execute one queue per device."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import secrets
from statistics import median
import sys
from tempfile import TemporaryDirectory
from threading import TIMEOUT_MAX, Event
from time import perf_counter

from . import discovery, telemetry
from .backends import MEDIA_EXTENSIONS, render
from .config import load_fleet, load_jobs, read_json
from .scheduler import compatible, plan


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="renderbraid", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    discovery.add_parser(commands)
    for name, help_text in (
        ("calibrate", "measure each compatible worker and recipe"),
        ("plan", "print the predicted schedule as JSON without rendering"),
        ("run", "render the batch and write report.json"),
    ):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("fleet", type=Path)
        sub.add_argument("jobs", type=Path)
        sub.add_argument("--profile", type=Path, required=True,
                         help="new profile file" if name == "calibrate" else "saved profile file")
        if name == "calibrate":
            sub.add_argument("--samples", type=int, default=3,
                             help="timed renders after one warmup (default: 3)")
        else:
            sub.add_argument("--mode", default="fast",
                             choices=("fast", "eco", "background", "capacity", "next-free"))
        if name != "plan":
            sub.add_argument("--timeout", type=float, default=300,
                             help="seconds allowed per render (default: 300)")
        if name == "run":
            sub.add_argument("--out", type=Path, required=True, help="new output directory")
    return parser


def _save(path: Path, data: dict) -> None:
    # Publish a complete private file without replacing a racing writer's file.
    with TemporaryDirectory(dir=path.parent) as directory:
        tmp = Path(directory) / "data.json"
        with tmp.open("x", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, allow_nan=False)
            stream.write("\n")
        tmp.chmod(0o600)
        os.link(tmp, path)


def _fingerprint(workers: list[dict], workloads: dict) -> str:
    canonical = json.dumps([workers, workloads], sort_keys=True, separators=(",", ":"),
                           allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _targets(workers: list[dict], workloads: dict) -> dict[str, list[str]]:
    targets = {worker["name"]: [] for worker in workers}
    for name, shape in workloads.items():
        job = {"workload": name, **shape}
        eligible = [worker["name"] for worker in workers if compatible(worker, job)]
        if not eligible:
            raise ValueError(f"No compatible worker for workload {name}")
        for worker in eligible:
            targets[worker].append(name)
    return targets


def _positive(value) -> bool:
    return type(value) in (int, float) and 0 < value <= sys.float_info.max


def _load_profile(path: Path, workers: list[dict], workloads: dict) -> tuple[dict, dict, dict]:
    profile = read_json(path)
    fields = {"version", "fingerprint", "workloads", "samples", "seconds"}
    metered = {worker["name"] for worker in workers if "telemetry" in worker}
    if metered:
        fields.add("joules")
    if (not isinstance(profile, dict) or profile.keys() not in (fields, fields | {"idle_watts"})
            or type(profile["version"]) is not int or profile["version"] != 1
            or type(profile["samples"]) is not int or profile["samples"] < 1):
        raise ValueError("Invalid or unsupported calibration profile")

    # Check the original calibration set, not just the current (possibly smaller) batch.
    saved = profile["workloads"]
    if not isinstance(saved, dict) or any(
        not isinstance(shape, dict) or shape.keys() != {"ext", "vram_mb"}
        or not isinstance(shape["ext"], str) or not shape["ext"].isascii()
        or shape["ext"].lower() not in MEDIA_EXTENSIONS
        or type(shape["vram_mb"]) is not int or shape["vram_mb"] < 0
        for shape in saved.values()
    ):
        raise ValueError("Invalid profile workloads")
    if (profile["fingerprint"] != _fingerprint(workers, saved)
            or any(saved.get(name) != shape for name, shape in workloads.items())):
        raise ValueError("Profile does not match fleet or workload shapes; recalibrate")

    seconds = profile["seconds"]
    joules = profile.get("joules", {})
    targets = _targets(workers, saved)
    if not isinstance(seconds, dict) or seconds.keys() != targets.keys():
        raise ValueError("Invalid profile workers")
    if not isinstance(joules, dict) or joules.keys() != metered:
        raise ValueError("Invalid profile metered workers")
    idle_watts = profile.get("idle_watts", {})
    if "idle_watts" in profile:
        devices = {worker["device"] for worker in workers if "telemetry" in worker}
        if (not isinstance(idle_watts, dict) or idle_watts.keys() != devices
                or not all(_positive(value) for value in idle_watts.values())):
            raise ValueError("Invalid profile idle_watts")
    for worker, names in targets.items():
        expected = set(names)
        metrics = ("seconds", "joules") if worker in metered else ("seconds",)
        for field in metrics:
            values = profile[field][worker]
            if (not isinstance(values, dict) or values.keys() != expected
                    or not all(_positive(value) for value in values.values())):
                raise ValueError(f"Invalid profile {field} for {worker}")
    return seconds, joules, idle_watts


def _readings(stats: dict) -> str:
    if not stats:
        return ""
    return (f" {stats['measured_joules']:.3f}J peak {stats['peak_c']}C"
            f" cooldown {stats['cooldown_s']:.3f}s")


def _calibrate(args, workers, examples, workloads, seeds) -> None:
    if os.path.lexists(args.profile):
        raise FileExistsError(f"Profile already exists: {args.profile}")
    targets = _targets(workers, workloads)
    seconds = {}
    joules = {}
    with TemporaryDirectory(dir=args.profile.parent) as directory:
        for worker in workers:
            name = worker["name"]
            seconds[name] = {}
            if "telemetry" in worker:
                joules[name] = {}
            for recipe in targets[name]:
                job = examples[recipe]
                times = []
                energies = []
                for index in range(args.samples + 1):
                    # Do not time a cache hit or prime the queue's actual seeds.
                    seed = secrets.randbits(31)
                    while seed in seeds:
                        seed = secrets.randbits(31)
                    seeds.add(seed)
                    output = Path(directory) / f"{seed}.{job['ext']}"
                    step = f"sample {index}/{args.samples}" if index else "warmup"
                    print(f"{name}: {recipe} {step}", file=sys.stderr)
                    with telemetry.measure(worker) as stats:
                        start = perf_counter()
                        render(worker, {**job, "seed": seed}, output, args.timeout)
                        duration = perf_counter() - start
                    if stats:
                        print(f"{name}: {recipe}{_readings(stats)}", file=sys.stderr)
                    output.unlink()
                    if index:
                        times.append(duration)
                        if name in joules:
                            energies.append(stats["measured_joules"])
                seconds[name][recipe] = median(times)
                if energies:
                    joules[name][recipe] = median(energies)
        idle_watts = telemetry.idle_watts(workers)
    profile = {"version": 1, "fingerprint": _fingerprint(workers, workloads),
               "workloads": workloads, "samples": args.samples, "seconds": seconds}
    if joules:
        profile.update(joules=joules, idle_watts=idle_watts)
        for device, watts in idle_watts.items():
            print(f"{device}: idle {watts:.3f}W", file=sys.stderr)
    _save(args.profile, profile)


def _run(args, workers, jobs, schedule) -> int:
    by_worker = {worker["name"]: worker for worker in workers}
    by_job = {job["id"]: job for job in jobs}
    queues = {}
    for row in schedule:
        row["measured_joules"] = None
        queues.setdefault(row["device"], []).append(row)
    stop = Event()

    def consume(queue):
        # A timed-out endpoint might still be rendering. Never dispatch another
        # job to that device, even through a different worker.
        failure = None
        for row in queue:
            job = by_job[row["id"]]
            worker = by_worker[row["worker"]]
            if stop.is_set():
                break
            label = f"{worker['name']}: {job['id']}"
            if failure:
                row.update(status="skipped", elapsed_s=0, estimated_joules=0, error=failure)
                print(f"{label} skipped", file=sys.stderr)
                continue
            output = args.out / f"{job['id']}.{job['ext']}"
            elapsed = 0.0
            try:
                with telemetry.measure(worker, stop=stop) as stats:
                    if stop.is_set():  # Interrupted during cooldown.
                        raise InterruptedError
                    print(f"{label} started", file=sys.stderr)
                    start = perf_counter()
                    try:
                        render(worker, job, output, args.timeout)
                    finally:
                        elapsed = perf_counter() - start
                    # The artifact is published even if the final sensor read fails.
                    row["output"] = output.name
            except (ValueError, RuntimeError, OSError) as exc:
                if isinstance(exc, InterruptedError) and stop.is_set() and not elapsed:
                    break
                row.update(status="failed", error=str(exc))
                failure = f"Earlier job {job['id']} failed on this device"
            else:
                row.update(stats, status="ok")
                label += _readings(stats)
            row.update(elapsed_s=elapsed, estimated_joules=(
                worker["watts"] * elapsed if "watts" in worker else None))
            print(f"{label} {row['status']} {elapsed:.3f}s {row.get('error', '')}".rstrip(),
                  file=sys.stderr)

    args.out.mkdir(mode=0o700)
    with telemetry.fleet_energy(workers) as fleet_stats:
        start = perf_counter()
        with ThreadPoolExecutor(max_workers=len(queues)) as pool:
            try:
                futures = [pool.submit(consume, queue) for queue in queues.values()]
                for future in futures:
                    future.result()
            except KeyboardInterrupt:
                stop.set()
                print("Interrupted; finishing active renders", file=sys.stderr)
        wall = perf_counter() - start

    def total(field):
        result = 0.0
        for row in schedule:
            if row[field] is None:
                return None
            result += row[field]
        return result

    for row in schedule:
        # An interrupt during pool submission can leave entire queues unstarted.
        if stop.is_set() and "status" not in row:
            row.update(status="skipped", elapsed_s=0, estimated_joules=0, error="Interrupted")
    _save(args.out / "report.json", {"mode": args.mode, "wall_s": wall, "jobs": schedule,
                                     "estimated_joules": total("estimated_joules"),
                                     "measured_joules": total("measured_joules"),
                                     **fleet_stats})
    if stop.is_set():
        return 130
    return int(any(row["status"] != "ok" for row in schedule))


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "discover":
            return discovery.run(args)
        if args.command != "plan" and not 0 < args.timeout <= TIMEOUT_MAX:
            raise ValueError(f"--timeout must be positive and no greater than {TIMEOUT_MAX}s")
        if args.command == "calibrate" and args.samples < 1:
            raise ValueError("--samples must be positive")
        workers = load_fleet(args.fleet)
        jobs = load_jobs(args.jobs)
        examples = {}
        for job in jobs:
            examples.setdefault(job["workload"], job)
        workloads = {name: {"ext": job["ext"], "vram_mb": job["vram_mb"]}
                     for name, job in examples.items()}
        if args.command == "calibrate":
            _calibrate(args, workers, examples, workloads, {job["seed"] for job in jobs})
            return 0
        seconds, joules, idle_watts = _load_profile(args.profile, workers, workloads)
        schedule = plan(workers, jobs, seconds, args.mode, joules=joules, idle_watts=idle_watts)
        if args.command == "plan":
            print(json.dumps(schedule, indent=2, allow_nan=False))
            return 0
        return _run(args, workers, jobs, schedule)
    except (ValueError, RuntimeError, OSError, OverflowError) as exc:
        print(f"renderbraid: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
