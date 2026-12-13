"""Plan whole jobs against measured recipe times, with one queue per device."""

from heapq import nsmallest
from sys import float_info
from typing import NamedTuple


class _Option(NamedTuple):
    worker: str
    device: str
    duration: float
    joules: float


def compatible(worker: dict, job: dict) -> bool:
    """Check recipe and memory before either calibration or placement."""
    return (job["workload"] in worker["workloads"]
            and worker.get("vram_mb", 0) >= job.get("vram_mb", 0))


def _positive(value, unit, name, workload):
    if type(value) not in (int, float) or not 0 < value <= float_info.max:
        raise ValueError(f"Invalid {unit} for {name}/{workload}")


def _options(workers, job, seconds, mode, joules, fleet_eco) -> list[_Option]:
    options = []
    best_cost = None
    workload = job["workload"]
    for worker in workers:
        if not compatible(worker, job):
            continue
        if mode == "background" and not worker.get("background", False):
            continue
        name = worker["name"]
        if mode == "eco":
            energies = joules.get(name) if joules is not None else None
            measured = energies is not None and workload in energies
            if not measured and "watts" not in worker:
                continue
        timings = seconds.get(name)
        if timings is None or workload not in timings:
            continue
        duration = timings[workload]
        _positive(duration, "seconds", name, workload)

        energy = cost = 0
        if mode == "eco":
            energy = energies[workload] if measured else worker["watts"] * duration
            _positive(energy, "joules", name, workload)
            # With fleet power, even a more expensive render can save idle energy.
            if not fleet_eco:
                cost = energy
        elif mode == "capacity":
            cost = -worker.get("vram_mb", -1)
        if best_cost is None or cost < best_cost:
            options.clear()
            best_cost = cost
        if cost == best_cost:
            options.append(_Option(name, worker["device"], duration, energy))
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


def _recipe(job):
    return job["workload"], job.get("vram_mb", 0)


def _ordered(jobs, choices):
    priority = {key: _priority(options) for key, options in choices.items()}
    return sorted(jobs, key=lambda job: priority[_recipe(job)])


def _schedule(jobs, choices, policy, idle):
    free = {}
    span = active = 0.0
    fleet_watts = sum(idle.values())

    def available(option):
        return free.get(option.device, 0.0)

    def finish(option):
        return available(option) + option.duration

    def marginal(option):
        # Extending the batch adds idle time everywhere; this render
        # replaces idle time on its own device.
        end = finish(option)
        delta = (option.joules - idle.get(option.device, 0) * option.duration
                 + fleet_watts * max(0, end - span))
        return delta, end

    if policy == "next-free":
        rank = available
    else:
        rank = marginal if policy == "marginal" else finish

    result = []
    for job in jobs:
        chosen = min(choices[_recipe(job)], key=rank)
        start = available(chosen)
        end = start + chosen.duration
        free[chosen.device] = end
        if idle:
            span = max(span, end)
            active += chosen.joules
        result.append({"id": job["id"], "worker": chosen.worker,
                       "device": chosen.device, "start_s": start, "end_s": end})

    # Each device queue is contiguous from zero, so free also gives busy time.
    waiting = sum(watts * (span - free.get(device, 0.0)) for device, watts in idle.items())
    return (active + waiting, span), result


def plan(workers: list[dict], jobs: list[dict], seconds: dict[str, dict[str, float]],
         mode: str = "fast", *, joules: dict[str, dict[str, float]] | None = None,
         idle_watts: dict[str, float] | None = None) -> list[dict]:
    """Favor fewer devices, then larger slowdowns, then longer recipes.

    Greedy earliest finish estimates makespan, not a global optimum. The
    next-free baseline instead uses input order and ignores service time
    when picking a worker. Fleet order breaks placement ties.
    Eco uses each worker's measured joules for the recipe when available,
    otherwise estimating that candidate's energy from watts and duration.
    With idle power, compare active-only, earliest-finish and marginal
    fleet energy schedules by total projected joules, then makespan.
    """
    if mode not in ("fast", "eco", "background", "capacity", "next-free"):
        raise ValueError(f"Unknown mode: {mode}")

    idle = (idle_watts or {}) if mode == "eco" else {}
    for device, watts in idle.items():
        _positive(watts, "idle watts", device, "idle")

    choices = {}
    fleet_eco = bool(idle)
    for job in jobs:
        key = _recipe(job)
        if key not in choices:
            choices[key] = _options(workers, job, seconds, mode, joules, fleet_eco)

    ordered = jobs if mode == "next-free" else _ordered(jobs, choices)
    if not fleet_eco:
        return _schedule(ordered, choices, mode, idle)[1]

    cheapest = {}
    for key, options in choices.items():
        minimum = min(o.joules for o in options)
        cheapest[key] = [o for o in options if o.joules == minimum]

    def candidates():
        yield _schedule(_ordered(jobs, cheapest), cheapest, "fast", idle)
        yield _schedule(ordered, choices, "fast", idle)
        yield _schedule(ordered, choices, "marginal", idle)

    return min(candidates(), key=lambda candidate: candidate[0])[1]
