"""Opt-in local NVIDIA temperature gating and device-wide energy measurements."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import ctypes as c
import re
import sys
from threading import Event, TIMEOUT_MAX
import time


DEFAULTS = {'pause_c': 82, 'resume_c': 75, 'wait_s': 120}
_INTERVAL = 0.2
# Fleet validation and the per-device queue serialize access to each UUID.
_hot = set()


def validate(value) -> None:
    """Check a telemetry object without loading the driver or touching hardware."""
    if not isinstance(value, dict):
        raise ValueError('telemetry: expected an object')
    for key in value:
        if key != 'gpu' and key not in DEFAULTS:
            raise ValueError(f'telemetry: unknown field {key!r}')
    gpu = value.get('gpu')
    if not isinstance(gpu, str) or not re.fullmatch(
            r'GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', gpu):
        raise ValueError('telemetry.gpu: expected a full GPU- UUID')
    policy = DEFAULTS | value
    pause, resume = policy['pause_c'], policy['resume_c']
    if type(pause) is not int or type(resume) is not int or not 0 <= resume < pause <= 100:
        raise ValueError('telemetry: expected integers 0 <= resume_c < pause_c <= 100')
    wait = policy['wait_s']
    if type(wait) not in (int, float) or not 0 < wait <= TIMEOUT_MAX:
        raise ValueError(f'telemetry.wait_s: expected a positive number up to {TIMEOUT_MAX}')


class _Device:
    def __init__(self):
        if sys.platform != 'linux':
            raise RuntimeError('NVML telemetry requires Linux')
        try:
            lib = c.CDLL('libnvidia-ml.so.1')
            lib.nvmlInit_v2.argtypes = []
            lib.nvmlShutdown.argtypes = []
            lib.nvmlErrorString.argtypes = [c.c_int]
            lib.nvmlErrorString.restype = c.c_char_p
            lib.nvmlDeviceGetHandleByUUID.argtypes = [c.c_char_p, c.POINTER(c.c_void_p)]
            lib.nvmlDeviceGetTemperature.argtypes = [c.c_void_p, c.c_int, c.POINTER(c.c_uint)]
            lib.nvmlDeviceGetTotalEnergyConsumption.argtypes = [c.c_void_p, c.POINTER(c.c_ulonglong)]
        except (OSError, AttributeError) as exc:
            raise RuntimeError(f'NVML telemetry unavailable: {exc}') from exc
        self.lib = lib
        self.handle = c.c_void_p()

    def _call(self, name, *args):
        status = getattr(self.lib, name)(*args)
        if status:
            reason = self.lib.nvmlErrorString(status) or b'unknown error'
            raise RuntimeError(f'NVML {name} failed ({status}): {reason.decode(errors="replace")}')

    @contextmanager
    def open(self, gpu):
        # NVML reference-counts concurrent init/shutdown pairs across device queues.
        self._call('nvmlInit_v2')
        try:
            self._call('nvmlDeviceGetHandleByUUID', gpu.encode('ascii'), c.byref(self.handle))
            if not self.handle.value:
                raise RuntimeError('NVML returned an invalid GPU handle')
            yield self
        finally:
            self._call('nvmlShutdown')

    def temperature(self):
        reading = c.c_uint(-1)
        self._call('nvmlDeviceGetTemperature', self.handle, 0, c.byref(reading))
        if reading.value > 150:
            raise RuntimeError('NVML returned an invalid GPU temperature')
        return reading.value

    def energy_mj(self):
        reading = c.c_ulonglong(-1)
        self._call('nvmlDeviceGetTotalEnergyConsumption', self.handle, c.byref(reading))
        if reading.value == (1 << 64) - 1:
            raise RuntimeError('NVML energy counter unavailable')
        return reading.value


def _temperature(device, policy, name):
    temp = device.temperature()
    gpu = policy['gpu']
    if temp >= policy['pause_c'] and gpu not in _hot:
        _hot.add(gpu)
        print(f"{name}: warning: GPU at {temp} C; holding new renders until "
              f"{policy['resume_c']} C or cooler", file=sys.stderr, flush=True)
    elif temp <= policy['resume_c']:
        _hot.discard(gpu)
    return temp


def _ready(device, policy, name, stop):
    temp = _temperature(device, policy, name)
    if policy['gpu'] not in _hot:
        return temp, 0.0
    start = time.monotonic()
    deadline = start + policy['wait_s']
    while (remaining := deadline - time.monotonic()) > 0:
        delay = min(_INTERVAL, remaining)
        if stop is None:
            time.sleep(delay)
        elif stop.wait(delay):
            raise InterruptedError('Interrupted during GPU cooldown')
        if time.monotonic() >= deadline:
            break
        temp = _temperature(device, policy, name)
        now = time.monotonic()
        if policy['gpu'] not in _hot and now <= deadline:
            return temp, now - start
    raise RuntimeError(f"GPU did not cool to {policy['resume_c']} C within {policy['wait_s']}s")


@contextmanager
def measure(worker: dict, stop: Event | None = None):
    """Gate dispatch and fill the yielded dict on successful exit, or {} if disabled.

    A sampler failure stops further dispatch by raising *after* the render returns.
    The caller owns any output the renderer has already published. Real render
    errors propagate without being replaced by sampler errors.
    """
    if 'telemetry' not in worker:
        yield {}
        return

    policy = DEFAULTS | worker['telemetry']
    name = worker['name']
    stats = {}
    with _Device().open(policy['gpu']) as device:
        peak, wait = _ready(device, policy, name, stop)
        done = Event()
        start = previous = device.energy_mj()

        def sample():
            nonlocal peak, previous
            peak = max(peak, _temperature(device, policy, name))
            current = device.energy_mj()
            if current < previous:
                raise RuntimeError('NVML energy counter went backwards')
            previous = current

        def watch():
            try:
                while not done.wait(_INTERVAL):
                    sample()
            except RuntimeError as exc:
                print(f'{name}: telemetry failed; waiting for active render: {exc}',
                      file=sys.stderr, flush=True)
                raise

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                monitor = pool.submit(watch)
                yield stats
            finally:
                done.set()
            monitor.result()
        sample()
        if previous == start:
            raise RuntimeError('NVML energy counter did not advance')
    stats.update(measured_joules=(previous - start) / 1000, peak_c=peak, cooldown_s=wait)


def idle_watts(workers) -> dict[str, float]:
    """Sample warm idle power once per metered board over one shared pause."""
    with ExitStack() as stack:
        devices = {}
        for worker in workers:
            if 'telemetry' in worker and worker['device'] not in devices:
                devices[worker['device']] = stack.enter_context(
                    _Device().open(worker['telemetry']['gpu']))
        if not devices:
            return {}

        # Exclude driver setup and use each counter's actual elapsed time.
        starts = {key: (device.energy_mj(), time.monotonic())
                  for key, device in devices.items()}
        time.sleep(1)
        readings = {}
        for key, device in devices.items():
            start_mj, start_s = starts[key]
            delta = device.energy_mj() - start_mj
            elapsed = time.monotonic() - start_s
            if elapsed <= 0:
                raise RuntimeError(f'{key}: invalid idle measurement interval')
            watts = delta / 1000 / elapsed
            if not 0 < watts <= sys.float_info.max:
                raise RuntimeError(f'{key}: invalid idle reading from NVML energy counter')
            readings[key] = watts
        return readings


@contextmanager
def fleet_energy(workers):
    """Measure all configured devices over the same batch, including idle time.

    One device ID corresponds to one board in a validated fleet. A missing
    reading leaves that device and the total unknown, without stopping work.
    """
    stats = {}
    readings = {}
    meters = {}
    stack = ExitStack()
    try:
        for worker in workers:
            key = worker['device']
            if key in readings:
                continue
            readings[key] = None
            if 'telemetry' not in worker:
                continue
            try:
                device = stack.enter_context(_Device().open(worker['telemetry']['gpu']))
                meters[key] = device, device.energy_mj()
            except RuntimeError:
                continue
        try:
            yield stats
        finally:
            total_mj = 0
            for key, (device, start) in meters.items():
                try:
                    delta = device.energy_mj() - start
                except RuntimeError:
                    continue
                if delta > 0:
                    readings[key] = delta / 1000
                    total_mj += delta
            complete = readings and None not in readings.values()
            stats.update(fleet_device_joules=readings,
                         fleet_measured_joules=total_mj / 1000 if complete else None)
    finally:
        # Close separately so a driver shutdown error cannot mask a render error.
        try:
            stack.close()
        except RuntimeError:
            stats['fleet_measured_joules'] = None
