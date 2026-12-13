"""End-to-end CLI checks using local one-frame WAV renders."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch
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
        self.stderr = stderr.getvalue()
        if command != "plan" or status:
            self.assertEqual(stdout.getvalue(), "")
        if status:
            self.assertTrue(self.stderr)
        return stdout.getvalue()

    def meter(self, *readings, idle_watts=4):
        self.workers[0]["telemetry"] = {"gpu": "GPU-12345678-1234-1234-1234-123456789abc"}
        energies = iter(readings)
        self.clock = 0
        counter = 0
        active = self.workers[0]["telemetry"]["gpu"]

        class Device:
            @contextmanager
            def open(self, gpu):
                self.active = gpu == active
                yield self

            def energy_mj(self):
                return counter if self.active else counter // 2

        @contextmanager
        def measure(worker, stop=None):
            nonlocal counter
            if "telemetry" not in worker:
                yield {}
                return
            self.clock += 10
            counter += 10_000  # Device energy during cooldown.
            energy = next(energies)
            if energy == "hot":
                raise RuntimeError("temperature limit")
            stats = {}
            yield stats
            if energy == "lost":
                raise RuntimeError("sensor unavailable")
            counter += energy * 1000
            stats.update(measured_joules=energy, peak_c=78, cooldown_s=10)

        def tick():
            self.clock += 1
            return self.clock

        def idle(delay):
            nonlocal counter
            self.clock += delay
            counter += int(idle_watts * 1000 * delay)

        clock = self.enterContext(patch("renderbraid.cli.telemetry.time"))
        clock.monotonic.side_effect = lambda: self.clock
        clock.sleep.side_effect = idle
        self.enterContext(patch("renderbraid.cli.telemetry._Device", Device))
        self.enterContext(patch("renderbraid.cli.telemetry.measure", measure))
        self.enterContext(patch("renderbraid.cli.perf_counter", tick))

    def test_metered_calibration_and_run_exclude_cooldown_and_warmup(self):
        del self.workers[0]["watts"]
        self.jobs.append(_job("two", "tone", 2))
        self.meter(100, 9, 3, 5, 6, 7)
        self.invoke("calibrate")
        profile = json.loads(self.profile.read_text())
        self.assertEqual(profile["seconds"], {"synth": {"tone": 1}})
        self.assertEqual(profile["joules"], {"synth": {"tone": 5}})
        self.assertEqual(profile["idle_watts"], {"device": 4})
        self.assertIn("device: idle 4.000W", self.stderr)
        self.invoke("run", "--mode", "eco")
        report = json.loads((self.out / "report.json").read_text())
        self.assertGreaterEqual(report["wall_s"], 22)
        self.assertEqual(report["measured_joules"], 13)
        self.assertEqual(report["fleet_measured_joules"], 33)
        self.assertEqual(report["fleet_device_joules"], {"device": 33})
        self.assertIsNone(report["estimated_joules"])
        self.assertEqual([(j["measured_joules"], j["peak_c"], j["cooldown_s"], j["elapsed_s"])
                          for j in report["jobs"]], [(6, 78, 10, 1), (7, 78, 10, 1)])

    def test_fleet_includes_idle_devices_even_when_all_jobs_are_metered(self):
        idle = self.worker("spare", "unused", "noise")
        idle["telemetry"] = {"gpu": "GPU-12345678-1234-1234-1234-123456789abd"}
        self.workers.append(idle)
        self.meter(5, 6, 8)
        self.invoke("calibrate", "--samples", "1")
        self.assertEqual(json.loads(self.profile.read_text())["idle_watts"],
                         {"device": 4, "unused": 2})
        self.invoke("run")
        report = json.loads((self.out / "report.json").read_text())
        self.assertEqual(report["measured_joules"], 8)
        self.assertEqual(report["fleet_device_joules"], {"device": 18, "unused": 9})
        self.assertEqual(report["fleet_measured_joules"], 27)

    def test_partial_measurements_never_become_a_batch_total(self):
        self.workers.append(self.worker("cpu", "other", "noise"))
        self.jobs.append(_job("two", "noise", 2))
        self.meter(5, 6, 8)
        self.invoke("calibrate", "--samples", "1")
        self.assertEqual(json.loads(self.profile.read_text())["idle_watts"], {"device": 4})
        self.invoke("run", "--mode", "next-free")
        report = json.loads((self.out / "report.json").read_text())
        self.assertEqual([job["measured_joules"] for job in report["jobs"]], [8, None])
        self.assertIsNone(report["measured_joules"])
        self.assertEqual(report["fleet_device_joules"], {"device": 18, "other": None})
        self.assertIsNone(report["fleet_measured_joules"])
        self.assertIsNotNone(report["estimated_joules"])

    def test_eco_uses_idle_power_but_legacy_profiles_use_only_active_energy(self):
        other = self.worker("second", "other", "tone")
        other["telemetry"] = {"gpu": "GPU-12345678-1234-1234-1234-123456789abd"}
        self.workers.append(other)
        self.meter(7, 11, 7, 10)
        self.invoke("calibrate", "--samples", "1")
        # The first worker costs 11 J + 2 J idle; the second costs 10 J + 4 J idle.
        row, = json.loads(self.invoke("plan", "--mode", "eco"))
        self.assertEqual(row, {"id": "one", "worker": "synth", "device": "device",
                               "start_s": 0, "end_s": 1})
        profile = json.loads(self.profile.read_text())
        del profile["idle_watts"]
        self.profile.write_text(json.dumps(profile), encoding="utf-8")
        row, = json.loads(self.invoke("plan", "--mode", "eco"))
        self.assertEqual(row["worker"], "second")

    def test_invalid_idle_profile_prevents_dispatch(self):
        self.workers.append(self.worker("cpu", "other", "noise"))
        self.meter(5, 6)
        self.invoke("calibrate", "--samples", "1")
        profile = json.loads(self.profile.read_text())
        for idle in (None, [], {}, {"synth": 4}, {"device": 4, "other": 2},
                     *({"device": v} for v in (True, 0, -1, "4", None, float("nan"), float("inf")))):
            with self.subTest(idle=idle):
                profile["idle_watts"] = idle
                self.profile.write_text(json.dumps(profile), encoding="utf-8")
                self.invoke("run", status=1)
        self.assertFalse(self.out.exists())

    def test_stalled_idle_counter_after_timed_render_leaves_no_profile(self):
        self.meter(5, 6, idle_watts=0)
        self.invoke("calibrate", "--samples", "1", status=1)
        self.assertIn("idle", self.stderr)
        self.assertEqual(len((self.root / "seeds").read_text().splitlines()), 2)
        self.assertFalse(self.profile.exists())

    def test_metered_profile_must_cover_all_calibrated_pairs(self):
        self.workers[0] = self.worker("synth", "device", "tone", "noise")
        self.jobs.append(_job("two", "noise", 2))
        self.meter(1, 2, 3, 4)
        self.invoke("calibrate", "--samples", "1")
        profile = json.loads(self.profile.read_text())
        self.jobs.pop()
        self.assertEqual(profile.pop("joules"), {"synth": {"tone": 2, "noise": 4}})
        for change in ({}, {"joules": []}, {"joules": {}}, {"joules": {"synth": {"tone": 2}}},
                       *({"joules": {"synth": {"tone": 2, "noise": value}}}
                         for value in (False, 0, -1, "3", None))):
            with self.subTest(change=change):
                self.profile.write_text(json.dumps(profile | change), encoding="utf-8")
                self.invoke("run", status=1)
        self.assertFalse(self.out.exists())

    def test_hot_device_never_launches_or_calibrates(self):
        self.jobs.append(_job("two", "tone", 2))
        self.meter("hot", 5, 6, "hot")
        self.invoke("calibrate", status=1)
        self.assertFalse(self.profile.exists())
        self.assertFalse((self.root / "seeds").exists())
        self.invoke("calibrate", "--samples", "1")
        self.invoke("run", status=1)
        report = json.loads((self.out / "report.json").read_text())
        self.assertEqual([j["status"] for j in report["jobs"]], ["failed", "skipped"])
        self.assertEqual(report["estimated_joules"], 0)
        self.assertIsNone(report["measured_joules"])
        self.assertEqual(len((self.root / "seeds").read_text().splitlines()), 2)

    def test_sensor_loss_preserves_finished_artifact_but_stops_device(self):
        self.jobs.append(_job("two", "tone", 2))
        self.meter(5, 6, "lost")
        self.invoke("calibrate", "--samples", "1")
        self.invoke("run", status=1)
        report = json.loads((self.out / "report.json").read_text())
        first, second = report["jobs"]
        self.assertEqual((first["status"], second["status"]), ("failed", "skipped"))
        self.assertIn("sensor unavailable", first["error"])
        self.assertTrue((self.out / first["output"]).is_file())
        self.assertFalse((self.out / "two.wav").exists())
        self.assertEqual(report["estimated_joules"], 30)
        self.assertIsNone(report["measured_joules"])

    def test_interrupt_during_cooldown_skips_without_dispatch(self):
        self.meter(5, 6)
        self.invoke("calibrate", "--samples", "1")
        cooling = Event()

        def interrupt():
            self.assertTrue(cooling.wait(3))
            raise KeyboardInterrupt

        @contextmanager
        def interrupted(worker, stop):
            cooling.set()
            self.assertTrue(stop.wait(3))
            yield {}

        # Ctrl+C reaches the main thread waiting on the render queue, not the worker.
        with (patch("renderbraid.cli.telemetry.measure", interrupted),
              patch("concurrent.futures.Future.result", side_effect=interrupt)):
            self.invoke("run", status=130)
        report = json.loads((self.out / "report.json").read_text())
        self.assertEqual(report["jobs"][0]["status"], "skipped")
        self.assertEqual(report["jobs"][0]["error"], "Interrupted")
        self.assertEqual(len((self.root / "seeds").read_text().splitlines()), 2)

    def test_measure_only_eligible_pairs_and_reuse_a_subset(self):
        self.workers = [self.worker("a", "dev1", "tone", "noise"),
                        self.worker("b", "dev2", "tone") | {"vram_mb": 99}]
        self.jobs += [_job("two", "noise", 2), _job("three", "tone", 3)]
        self.invoke("calibrate", "--samples", "2")
        profile = json.loads(self.profile.read_text())
        self.assertNotIn("idle_watts", profile)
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
