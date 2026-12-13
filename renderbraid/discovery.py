"""Check local render APIs and configured executables without rendering."""

import json
import os
from pathlib import Path
import shutil
import sys
from threading import TIMEOUT_MAX
from time import monotonic

from . import backends
from .config import load_fleet


_DEFAULTS = ("http://127.0.0.1:8188", "http://127.0.0.1:7860")
_ROUTES = (
    ("comfy", "/system_stats", dict),
    ("sdwebui", "/sdapi/v1/options", dict),
    ("sdwebui", "/sdapi/v1/sd-models", list),
)


def add_parser(commands) -> None:
    sub = commands.add_parser("discover", help="find local render APIs or check a fleet",
                              description="Print a JSON availability report without rendering.")
    sub.add_argument("fleet", type=Path, nargs="?", metavar="FLEET",
                     help="check only configured endpoints and command executables")
    sub.add_argument("--url", action="append", metavar="ORIGIN",
                     help="numeric loopback HTTP origin (repeatable, without FLEET); "
                          "replaces defaults 127.0.0.1:8188 and 127.0.0.1:7860")
    sub.add_argument("--out", type=Path, metavar="NEW",
                     help="save available workers in a new fleet file (requires FLEET)")
    sub.add_argument("--timeout", type=float, default=2,
                     help="seconds per API probe (default: 2)")


def _matches(kind, data):
    if kind == "comfy":
        devices = data.get("devices")
        return (isinstance(data.get("system"), dict) and isinstance(devices, list)
                and any(isinstance(device, dict) and isinstance(device.get("name"), str)
                        and device["name"].strip() for device in devices))
    if isinstance(data, list):
        return any(isinstance(model, dict) and isinstance(model.get("title"), str)
                   and isinstance(model.get("model_name"), str) for model in data)
    return isinstance(data.get("sd_model_checkpoint"), str)


def _probe(worker, timeout):
    kind = worker.get("kind")
    if kind == "command":
        for name, recipe in worker["workloads"].items():
            if not shutil.which(recipe["argv"][0]):
                return {"available": False, "error": f"{name}: executable not found"}
        return {"available": True}

    origin = backends.endpoint(worker["url"])
    errors = []
    for candidate, path, json_type in _ROUTES:
        if kind and kind != candidate:
            continue
        try:
            data = backends._request(origin, path, monotonic() + timeout, limit=1 << 20,
                                     json_type=json_type)
        except TimeoutError:
            errors.append(f"{path}: timed out")
        except ConnectionRefusedError:
            return {"available": False, "error": "connection refused"}
        except (OSError, RuntimeError) as exc:
            errors.append(f"{path}: {exc}")
        else:
            if _matches(candidate, data):
                return {"available": True, "kind": candidate}
            errors.append(f"{path}: unexpected {candidate} response")
    return {"available": False, "error": "; ".join(errors)}


def run(args) -> int:
    if not 0 < args.timeout <= TIMEOUT_MAX:
        raise ValueError(f"--timeout must be positive and no greater than {TIMEOUT_MAX}s")
    if args.fleet:
        if args.url:
            raise ValueError("--url cannot be combined with FLEET")
        workers = load_fleet(args.fleet)
    else:
        if args.out:
            raise ValueError("--out requires FLEET with configured recipes and devices")
        # Validate the entire list before opening a connection; don't probe aliases twice.
        origins = {backends.endpoint(url): url for url in args.url or _DEFAULTS}
        workers = [{"url": url} for url in origins.values()]
    if args.out and os.path.lexists(args.out):
        raise FileExistsError(f"Output already exists: {args.out}")
    if args.out and not args.out.parent.is_dir():
        raise NotADirectoryError(f"Expected an existing output directory: {args.out.parent}")

    rows = []
    available = []
    for worker in workers:
        row = {key: worker[key] for key in ("name", "url") if key in worker}
        row["kind"] = worker.get("kind")
        row.update(_probe(worker, args.timeout))
        rows.append(row)
        if row["available"]:
            available.append(worker)
    if args.out and available:
        from .cli import _save
        _save(args.out, {"workers": available})
    print(json.dumps({"available": len(available), "workers": rows}, indent=2))
    if not available:
        print("renderbraid: no available workers", file=sys.stderr)
        return 1
    return 0
