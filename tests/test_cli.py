"""End-to-end CLI checks using local one-frame WAV renders."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import wave

from renderbraid.cli import main


_RENDER = """
from pathlib import Path
import sys, time, wave
root, seed, output = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
with (root / 'seeds').open('a') as log:
    print(seed, file=log)
if (root / 'fail').exists():
    sys.exit(13)
if (root / 'rendezvous').exists() and seed in (1, 3):
    # Both devices must start before either can finish. Device 1 then fails.
    (root / str(seed)).touch()
    deadline = time.monotonic() + 3
    while not (root / str(4 - seed)).exists():
        if time.monotonic() >= deadline:
            sys.exit(14)
        time.sleep(.01)
    if seed == 1:
        sys.exit(15)
with wave.open(output, 'wb') as audio:
    audio.setparams((1, 1, 8000, 0, 'NONE', 'not compressed'))
    audio.writeframes(bytes([seed % 256]))
"""


def _job(name, recipe, seed):
    return {"id": name, "workload": recipe, "seed": seed, "ext": "wav", "vram_mb": 100}


class CliTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.profile = self.root / "profile.json"
        self.out = self.root / "output"
        self.jobs = [_job("one", "tone", 1)]
        self.workers = [self.worker("synth", "device", "tone")]

    def worker(self, name, device, *recipes):
        argv = [sys.executable, "-c", _RENDER, str(self.root), "{seed}", "{output}"]
        return {"name": name, "device": device, "kind": "command", "watts": 30,
                "vram_mb": 100, "workloads": {r: {"argv": argv} for r in recipes}}

    def args(self, command, *extra):
        fleet, jobs = self.root / "fleet.json", self.root / "jobs.json"
        fleet.write_text(json.dumps({"workers": self.workers}), encoding="utf-8")
        jobs.write_text(json.dumps(self.jobs), encoding="utf-8")
        args = [command, str(fleet), str(jobs), "--profile", str(self.profile)]
        if command == "run":
            args.extend(["--out", str(self.out)])
        return [*args, *extra]

    def invoke(self, command, *extra, status=0):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = main(self.args(command, *extra))
        self.assertEqual(result, status, stderr.getvalue())
        if command != "plan" or status:
            self.assertEqual(stdout.getvalue(), "")
        if status:
            self.assertTrue(stderr.getvalue())
        return stdout.getvalue()

    def test_measure_only_eligible_pairs_and_reuse_a_subset(self):
        self.workers = [self.worker("a", "dev1", "tone", "noise"),
                        self.worker("b", "dev2", "tone") | {"vram_mb": 99}]
        self.jobs += [_job("two", "noise", 2), _job("three", "tone", 3)]
        self.invoke("calibrate", "--samples", "2")
        profile = json.loads(self.profile.read_text())
        seeds = [int(line) for line in (self.root / "seeds").read_text().splitlines()]
        self.assertEqual(len(seeds), 6)  # Two recipes, each one warmup + two samples.
        self.assertEqual(len(set(seeds)), 6)
        self.assertTrue(set(seeds).isdisjoint({1, 2, 3}))
        self.assertFalse(list(self.root.rglob("*.wav")))
        self.assertGreater(profile["seconds"]["a"]["tone"], 0)
        self.assertNotIn("tone", profile["seconds"]["b"])

        self.workers[0] = dict(reversed(self.workers[0].items()))
        self.jobs = [_job("fresh", "tone", 42)]
        result = subprocess.run([sys.executable, "-m", "renderbraid", *self.args("plan")],
                                capture_output=True, text=True, check=True)
        row, = json.loads(result.stdout)
        self.assertEqual((row["id"], row["worker"]), ("fresh", "a"))
        self.assertEqual(row["end_s"], profile["seconds"]["a"]["tone"])
        self.invoke("run", "--mode", "eco")
        with wave.open(str(self.out / "fresh.wav"), "rb") as audio:
            self.assertEqual(audio.readframes(1), b"*")
        report = json.loads((self.out / "report.json").read_text())
        job, = report["jobs"]
        self.assertEqual(job["output"], "fresh.wav")
        self.assertGreaterEqual(report["wall_s"], job["elapsed_s"])
        self.assertEqual(report["estimated_joules"], 30 * job["elapsed_s"])
        self.invoke("run", status=1)
        self.invoke("calibrate", status=1)
        self.assertEqual(json.loads(self.profile.read_text()), profile)
        self.assertEqual(len((self.root / "seeds").read_text().splitlines()), 7)

    def test_stale_shapes_templates_and_invalid_timings_never_launch(self):
        self.invoke("calibrate", "--samples", "1")
        profile = json.loads(self.profile.read_text())
        for patch in ({"ext": "mp3"}, {"vram_mb": 90}):
            with self.subTest(patch=patch):
                self.jobs = [_job("one", "tone", 1) | patch]
                self.invoke("run", status=1)
        self.jobs = [_job("one", "tone", 1)]
        argv = self.workers[0]["workloads"]["tone"]["argv"]
        argv.append("changed")
        self.invoke("run", status=1)
        argv.pop()
        for patch in ({"version": True}, {"samples": 0}, {"workloads": []},
                      {"seconds": {}}, {"seconds": {"synth": {}}},
                      *({"seconds": {"synth": {"tone": t}}}
                        for t in (True, -1, 0, "5", float("nan"), float("inf")))):
            with self.subTest(patch=patch):
                self.profile.write_text(json.dumps(profile | patch), encoding="utf-8")
                self.invoke("run", status=1)
        self.assertFalse(self.out.exists())
        self.assertEqual(len((self.root / "seeds").read_text().splitlines()), 2)

    def test_parallel_devices_quarantine_only_the_failed_device(self):
        self.workers = [self.worker("a", "left", "tone"), self.worker("b", "left", "bass"),
                        self.worker("c", "right", "drums")]
        del self.workers[2]["watts"]
        self.jobs += [_job("two", "bass", 2), _job("three", "drums", 3)]
        self.invoke("calibrate", "--samples", "1")
        (self.root / "rendezvous").touch()
        self.invoke("run", "--mode", "next-free", status=1)
        report = json.loads((self.out / "report.json").read_text())
        self.assertEqual({j["id"]: j["status"] for j in report["jobs"]},
                         {"one": "failed", "two": "skipped", "three": "ok"})
        self.assertIn("15", report["jobs"][0]["error"])
        self.assertIsNone(report["estimated_joules"])
        self.assertEqual({p.name for p in self.out.iterdir()}, {"three.wav", "report.json"})

    def test_calibration_preflight_and_failed_warmup_leave_no_profile(self):
        self.invoke("calibrate", "--samples", "0", status=1)
        self.invoke("calibrate", "--timeout", "nan", status=1)
        self.jobs.append(_job("two", "unknown", 2))
        self.invoke("calibrate", status=1)
        self.assertFalse((self.root / "seeds").exists())
        self.jobs.pop()
        (self.root / "fail").touch()
        self.invoke("calibrate", status=1)
        self.assertFalse(self.profile.exists())
        self.assertEqual(len((self.root / "seeds").read_text().splitlines()), 1)
