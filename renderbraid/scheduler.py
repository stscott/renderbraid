"""Plan whole jobs against measured recipe times, with one queue per device."""

from heapq import nsmallest
from math import isfinite
from typing import NamedTuple


class _Option(NamedTuple):
    worker: str
    device: str
    duration: float


def compatible(worker: dict, job: dict) -> bool:
    """Check recipe and memory before either calibration or placement."""
    return (job["workload"] in worker["workloads"]
            and worker.get("vram_mb", 0) >= job.get("vram_mb", 0))


def _options(workers, job, seconds, mode) -> list[_Option]:
    options = []
    best_cost = None
    workload = job["workload"]
    for worker in workers:
        if not compatible(worker, job):
            continue
        if mode == "background" and not worker.get("background", False):
            continue
        if mode == "eco" and "watts" not in worker:
            continue
        name = worker["name"]
        timings = seconds.get(name, {})
        if workload not in timings:
            continue
        duration = timings[workload]
        if (type(duration) not in (int, float) or not isfinite(duration)
                or duration <= 0):
            raise ValueError(f"Invalid seconds for {name}/{workload}")

        # These objectives are independent of queue length. Keep ties so
        # equivalent choices can still share the batch across devices.
        cost = 0
        if mode == "eco":
            cost = worker["watts"] * duration
        elif mode == "capacity":
            cost = -worker.get("vram_mb", -1)
        if best_cost is None or cost < best_cost:
            options.clear()
            best_cost = cost
        if cost == best_cost:
            options.append(_Option(name, worker["device"], duration))
    if not options:
        raise ValueError(f"No eligible calibrated worker for job {job['id']} "
                         f"({workload}, {job.get('vram_mb', 0)} MB, mode {mode})")
    return options


def _priority(options):
    # Multiple engines on one device are not independent alternatives.
    fastest = {}
    for option in options:
        if option.device not in fastest or option.duration < fastest[option.device]:
            fastest[option.device] = option.duration
    times = nsmallest(2, fastest.values())
    penalty = times[-1] - times[0]
    return len(fastest), -penalty, -times[0]


def plan(workers: list[dict], jobs: list[dict], seconds: dict[str, dict[str, float]],
         mode: str = "fast") -> list[dict]:
    """Favor fewer devices, then larger slowdowns, then longer recipes.

    Greedy earliest finish estimates makespan, not a global optimum. The
    next-free baseline instead uses input order and ignores service time
    when picking a worker. Fleet order breaks placement ties.
    """
    if mode not in ("fast", "eco", "background", "capacity", "next-free"):
        raise ValueError(f"Unknown mode: {mode}")

    def recipe(job):
        return job["workload"], job.get("vram_mb", 0)

    choices = {}
    priority = {}
    for job in jobs:
        key = recipe(job)
        if key not in choices:
            options = _options(workers, job, seconds, mode)
            choices[key] = options
            if mode != "next-free":
                priority[key] = _priority(options)
    if mode != "next-free":
        jobs = sorted(jobs, key=lambda job: priority[recipe(job)])

    free = {worker["device"]: 0.0 for worker in workers}
    result = []
    for job in jobs:
        options = choices[recipe(job)]
        if mode == "next-free":
            chosen = min(options, key=lambda o: free[o.device])
        else:
            chosen = min(options, key=lambda o: free[o.device] + o.duration)
        start = free[chosen.device]
        end = start + chosen.duration
        free[chosen.device] = end
        result.append({"id": job["id"], "worker": chosen.worker,
                       "device": chosen.device, "start_s": start, "end_s": end})
    return result
