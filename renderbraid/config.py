"""Load operator-owned fleets and data-only job queues."""

import json
import math
from pathlib import Path
import re
import stat
import sys

from . import backends, telemetry


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate JSON key {key!r}')
        result[key] = value
    return result


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError('JSON numbers must be finite')
    return value


def read_json(path: Path) -> object:
    """Read a regular UTF-8 file, rejecting ambiguous keys and nonfinite numbers."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f'{path}: expected a regular file')
    try:
        return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_keys,
                          parse_float=_finite_float, parse_constant=_finite_float)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f'{path}: {exc}') from exc


def _fields(value, label, required, optional=()):
    if not isinstance(value, dict):
        raise ValueError(f'{label}: expected an object')
    for key in required:
        if key not in value:
            raise ValueError(f'{label}: missing {key}')
    for key in value:
        if key not in required and key not in optional:
            raise ValueError(f'{label}: unknown field {key!r}')


def _identifier(value, label):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise ValueError(f'{label}: expected an identifier matching [A-Za-z0-9_-]+')


def _nonnegative(value, label):
    if type(value) is not int or value < 0:
        raise ValueError(f'{label}: expected a nonnegative integer')


def load_fleet(path: Path) -> list[dict]:
    fleet = read_json(path)
    _fields(fleet, 'fleet', ('workers',))
    workers = fleet['workers']
    if not isinstance(workers, list) or not workers:
        raise ValueError('workers: expected a nonempty array')
    names = set()
    endpoints = set()
    device_settings = {}
    gpu_devices = {}
    for index, worker in enumerate(workers):
        label = f'workers[{index}]'
        _fields(worker, label, ('name', 'device', 'kind', 'workloads'),
                ('url', 'watts', 'vram_mb', 'background', 'telemetry'))
        name = worker['name']
        _identifier(name, f'{label}.name')
        if name in names:
            raise ValueError(f'duplicate worker name {name!r}')
        names.add(name)
        device = worker['device']
        _identifier(device, f'{name}.device')
        settings = worker.get('telemetry')
        if 'telemetry' in worker:
            try:
                telemetry.validate(settings)
            except ValueError as exc:
                raise ValueError(f'{name}.{exc}') from exc
            for key, default in telemetry.DEFAULTS.items():
                settings.setdefault(key, default)
            gpu = 'GPU-' + settings['gpu'][4:].lower()
            settings['gpu'] = gpu
            if gpu_devices.setdefault(gpu, device) != device:
                raise ValueError(f'{name}: one telemetry GPU cannot span multiple devices')
        if device_settings.setdefault(device, settings) != settings:
            raise ValueError(f'{name}: workers sharing device {device!r} must agree on telemetry')
        if 'watts' in worker:
            watts = worker['watts']
            if type(watts) not in (int, float) or not 0 < watts <= sys.float_info.max:
                raise ValueError(f'{name}.watts: expected a finite positive number')
        if 'background' in worker and type(worker['background']) is not bool:
            raise ValueError(f'{name}.background: expected a boolean')
        if 'vram_mb' in worker:
            _nonnegative(worker['vram_mb'], f'{name}.vram_mb')
        try:
            backends.validate_worker(worker)
        except ValueError as exc:
            raise ValueError(f'{name}: {exc}') from exc
        for workload in worker['workloads']:
            _identifier(workload, f'{name} workload')
        if 'url' in worker:
            endpoint = backends.endpoint(worker['url'])
            if endpoint in endpoints:
                raise ValueError(f'{name}: duplicate worker endpoint')
            endpoints.add(endpoint)
    return workers


def load_jobs(path: Path) -> list[dict]:
    jobs = read_json(path)
    if not isinstance(jobs, list) or not jobs:
        raise ValueError('jobs: expected a nonempty array')
    ids = set()
    outputs = set()
    shapes = {}
    for index, job in enumerate(jobs):
        label = f'jobs[{index}]'
        _fields(job, label, ('id', 'workload', 'seed', 'ext'), ('vram_mb',))
        job_id = job['id']
        _identifier(job_id, f'{label}.id')
        if job_id in ids:
            raise ValueError(f'duplicate job id {job_id!r}')
        ids.add(job_id)
        workload = job['workload']
        _identifier(workload, f'{job_id}.workload')
        _nonnegative(job['seed'], f'{job_id}.seed')
        vram = job.setdefault('vram_mb', 0)
        _nonnegative(vram, f'{job_id}.vram_mb')
        ext = job['ext']
        if not isinstance(ext, str) or not ext.isascii() or ext.lower() not in backends.MEDIA_EXTENSIONS:
            raise ValueError(f'{job_id}.ext: expected a supported media extension')
        output = f'{job_id}.{ext}'.lower()
        if output in outputs:
            raise ValueError(f'duplicate output filename {output!r}')
        outputs.add(output)
        shape = (ext, vram)
        if shapes.setdefault(workload, shape) != shape:
            raise ValueError(f'{workload}: jobs must agree on ext and vram_mb')
    return jobs
