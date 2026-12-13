"""Discovery against isolated loopback servers; no renderers or GPUs required."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import unittest

from renderbraid.cli import main
from renderbraid.config import load_fleet

if __package__:
    from .test_backends import comfy, renderer
else:
    from test_backends import comfy, renderer


_STATS = {"system": {"argv": ["private"]}, "devices": [{"name": "cpu"}]}
_OPTIONS = {"sd_model_checkpoint": "private.safetensors"}
_NOT_FOUND = (404, b"", {})


def webui(name, url):
    return {"name": name, "kind": "sdwebui", "url": url, "device": "gpu0",
            "background": True, "watts": 25, "workloads": {"sky": {"params": {"steps": 3}}}}


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.fleet = Path(directory.name) / "fleet.json"
        self.out = Path(directory.name) / "available.json"

    def discover(self, *args, expected=0):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["discover", *map(str, args)])
        self.assertEqual(code, expected, stderr.getvalue())
        if expected:
            self.assertTrue(stderr.getvalue())
        self.assertNotIn("private", stdout.getvalue() + stderr.getvalue())
        return json.loads(stdout.getvalue()) if stdout.getvalue() else None

    def filter(self, *workers, expected=0):
        self.fleet.write_text(json.dumps({"workers": workers}), encoding="utf-8")
        return self.discover(self.fleet, "--out", self.out, expected=expected)

    def test_auto_detects_on_nonstandard_ports_using_only_metadata(self):
        with renderer([_STATS]) as (a, first), renderer([_NOT_FOUND, _OPTIONS]) as (b, second):
            report = self.discover("--url", a, "--url", b, "--url", a + "/")
        self.assertEqual([row["kind"] for row in report["workers"]], ["comfy", "sdwebui"])
        self.assertEqual(first, [("GET", "/system_stats", None)])
        self.assertEqual(second, [("GET", "/system_stats", None),
                                  ("GET", "/sdapi/v1/options", None)])

    def test_filtered_fleet_preserves_recipes_and_excludes_wrong_or_offline_workers(self):
        with (renderer([_OPTIONS]) as (a, calls), renderer([_STATS]) as (b, _),
              renderer([_OPTIONS]) as (wrong, _), socket.socket() as offline):
            offline.bind(("127.0.0.1", 0))
            down = f"http://127.0.0.1:{offline.getsockname()[1]}"
            first = webui("images", a)
            second = dict(comfy(b), name="audio", device="gpu1")
            mismatch = dict(comfy(wrong), name="wrong", device="gpu2")
            report = self.filter(first, mismatch, webui("down", down), second)
        self.assertEqual(calls, [("GET", "/sdapi/v1/options", None)])
        self.assertEqual(report["available"], 2)
        self.assertEqual([row["name"] for row in report["workers"] if not row["available"]],
                         ["wrong", "down"])
        self.assertEqual(load_fleet(self.out), [first, second])

    def test_webui_models_fallback_requires_recognizable_records(self):
        models = [{"title": "private", "model_name": "private"}]
        with renderer([_NOT_FOUND, (200, json.dumps(models).encode(), {})]) as (url, calls):
            worker = webui("image", url)
            self.filter(worker)
        self.assertEqual(calls[-1], ("GET", "/sdapi/v1/sd-models", None))
        self.assertEqual(load_fleet(self.out), [worker])

    def test_invalid_api_and_redirect_do_not_publish_empty_fleet(self):
        with (renderer([_OPTIONS]) as (target, calls),
              renderer([(302, b"", {"Location": target}), (200, b"[{}]", {})]) as (a, _),
              renderer([{"system": {}, "devices": [None]}]) as (b, _)):
            report = self.filter(webui("redirect", a), dict(comfy(b), name="bad", device="cpu"),
                                 expected=1)
        self.assertEqual(calls, [])
        self.assertEqual(report["available"], 0)
        self.assertTrue(all(row["error"] for row in report["workers"]))
        self.assertFalse(self.out.exists())

    def test_command_availability_checks_every_executable_without_running_any(self):
        marker = self.out.with_name("private")
        script = "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()"
        recipe = {"argv": [sys.executable, "-c", script, str(marker), "{output}"]}
        valid = {"name": "one", "kind": "command", "device": "cpu", "workloads": {"a": recipe}}
        missing = {"argv": [str(marker), "{output}"]}
        invalid = dict(valid, name="two", workloads={"a": recipe, "b": missing})
        self.filter(valid, invalid)
        self.assertEqual(load_fleet(self.out), [valid])
        self.assertFalse(marker.exists())

    def test_invalid_inputs_are_rejected_before_probing(self):
        with renderer([_OPTIONS]) as (url, calls):
            self.fleet.write_text(json.dumps({"workers": [webui("valid", url)]}), encoding="utf-8")
            self.discover(self.fleet, "--url", url, expected=1)
            self.discover("--url", url, "--out", self.out, expected=1)
            self.discover("--url", url, "--timeout", "nan", expected=1)
            for bad in ("http://192.0.2.1", "http://localhost", "http://private@127.0.0.1"):
                self.discover("--url", url, "--url", bad, expected=1)
        self.assertEqual(calls, [])
        self.assertFalse(self.out.exists())

    def test_output_never_replaces_existing_file_or_dangling_symlink(self):
        with renderer([_OPTIONS]) as (url, _):
            worker = webui("web", url)
            self.out.write_text("keep", encoding="utf-8")
            self.filter(worker, expected=1)
            self.assertEqual(self.out.read_text(encoding="utf-8"), "keep")
            self.out.unlink()
            target = self.out.with_name("missing")
            self.out.symlink_to(target)
            self.filter(worker, expected=1)
            self.assertTrue(self.out.is_symlink())
            self.assertFalse(target.exists())
