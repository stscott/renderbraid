import unittest
from collections import Counter

from renderbraid.scheduler import plan


def worker(name, *recipes, **settings):
    return {"name": name, "device": name, "workloads": {r: {} for r in recipes},
            **settings}


def jobs(*recipes):
    return [{"id": f"job{i}", "workload": r, "seed": i, "ext": "png"}
            for i, r in enumerate(recipes)]


class SchedulerTests(unittest.TestCase):
    def test_proportional_split_in_either_fleet_order(self):
        fleet = [worker("a", "image"), worker("b", "image")]
        times = {"a": {"image": 0.348}, "b": {"image": 0.473}}
        batch = jobs(*(["image"] * 12))
        for order in (fleet, fleet[::-1]):
            rows = plan(order, batch, times)
            self.assertEqual(Counter(r["worker"] for r in rows), {"a": 7, "b": 5})
            self.assertEqual([r["id"] for r in rows], [j["id"] for j in batch])
            self.assertAlmostEqual(max(r["end_s"] for r in rows), 2.436)

    def test_idle_machine_can_be_too_slow_for_short_queue(self):
        fleet = [worker("slow", "p"), worker("fast", "p")]
        times = {"slow": {"p": 20}, "fast": {"p": 2}}
        batch = jobs("p", "p", "p")
        fast = plan(fleet, batch, times)
        baseline = plan(fleet, batch, times, "next-free")
        self.assertEqual([r["end_s"] for r in fast], [2, 4, 6])
        self.assertEqual([r["worker"] for r in baseline], ["slow", "fast", "fast"])

    def test_scarcity_counts_devices_not_endpoints(self):
        fleet = [worker("a", "video", "image", device="gpu"),
                 worker("b", "video", device="gpu"), worker("c", "image")]
        times = {"a": {"image": 4, "video": 3}, "b": {"video": 2}, "c": {"image": 5}}
        rows = plan(fleet, jobs("image", "video", "video"), times)
        self.assertEqual([(r["id"], r["worker"], r["start_s"]) for r in rows],
                         [("job1", "b", 0), ("job2", "b", 2), ("job0", "c", 0)])

    def test_distinct_engines_share_one_device_queue(self):
        fleet = [worker("a", "video", device="gpu"), worker("b", "audio", device="gpu")]
        times = {"a": {"video": 3}, "b": {"audio": 2}}
        rows = plan(fleet, jobs("audio", "video"), times)
        self.assertEqual([(r["device"], r["start_s"], r["end_s"]) for r in rows],
                         [("gpu", 0, 3), ("gpu", 3, 5)])

    def test_costly_fallback_takes_priority(self):
        fleet = [worker("a", "video", "image"), worker("b", "video", "image")]
        times = {"a": {"video": 10, "image": 9}, "b": {"video": 11, "image": 100}}
        rows = plan(fleet, jobs("video", "image"), times)
        self.assertEqual(max(r["end_s"] for r in rows), 11)

    def test_required_memory_must_fit_one_known_device(self):
        fleet = [worker("a", "p"), worker("b", "p", vram_mb=4000),
                 worker("c", "p", vram_mb=8000)]
        times = {"a": {"p": 1}, "b": {"p": 2}, "c": {"p": 3}}
        batch = jobs("p", "p")
        batch[1]["vram_mb"] = 8000
        rows = plan(fleet, batch, times)
        self.assertEqual({r["id"]: r["worker"] for r in rows}, {"job0": "a", "job1": "c"})
        self.assertEqual(plan(fleet, batch[:1], times, "capacity")[0]["worker"], "c")
        batch[1]["vram_mb"] += 1
        with self.assertRaisesRegex(ValueError, "job1"):
            plan(fleet, batch, times)

    def test_energy_uses_joules_not_watts_or_time_alone(self):
        fleet = [worker("a", "p", watts=150), worker("b", "p", watts=60),
                 worker("c", "p", watts=40), worker("d", "p")]
        times = {"a": {"p": 2}, "b": {"p": 4}, "c": {"p": 7}, "d": {"p": 1}}
        rows = plan(fleet, jobs("p", "p"), times, "eco")
        self.assertEqual([r["worker"] for r in rows], ["b", "b"])
        with self.assertRaises(ValueError):
            plan(fleet[-1:], jobs("p"), times, "eco")

    def test_eco_uses_measurements_per_recipe_and_estimates_only_missing_costs(self):
        fleet = [worker("a", "p", "q", watts=10), worker("b", "p", "q")]
        times = {"a": {"p": 1, "q": 2}, "b": {"p": 2, "q": 1}}
        energy = {"a": {"p": 40}, "b": {"p": 30, "q": 25}}
        rows = plan(fleet, jobs("p", "q"), times, "eco", joules=energy)
        self.assertEqual({r["id"]: r["worker"] for r in rows}, {"job0": "b", "job1": "a"})
        fast = plan(fleet, jobs("p"), times, joules=energy)
        self.assertEqual(fast[0]["worker"], "a")

    def test_eco_crossover_between_single_board_and_proportional_split(self):
        fleet = [worker("4090", "image"), worker("3080ti", "image")]
        times = {"4090": {"image": 0.348}, "3080ti": {"image": 0.473}}
        energy = {"4090": {"image": 100}, "3080ti": {"image": 110}}
        batch = jobs(*(["image"] * 12))
        # Splitting adds 50 active joules but eliminates 4.105 idle board-seconds.
        for watts, expected in [(None, {"4090": 12}), (10, {"4090": 12}),
                                (20, {"4090": 7, "3080ti": 5})]:
            idle = None if watts is None else dict.fromkeys(times, watts)
            for order in (fleet, fleet[::-1]):
                rows = plan(order, batch, times, "eco", joules=energy, idle_watts=idle)
                self.assertEqual(Counter(r["worker"] for r in rows), expected)

    def test_eco_marginal_choice_beats_fastest_and_cheapest_for_mixed_batch(self):
        fleet = [worker("a", "p", "q"), worker("b", "q", watts=11),
                 worker("c", "q", watts=1), worker("unknown", "q")]
        times = {"a": {"p": 3, "q": 1}, "b": {"q": 2}, "c": {"q": 1},
                 "unknown": {"q": 0.1}}
        energy = {"a": {"p": 60, "q": 10}, "c": {"q": 35}}
        # q on a: 110 J, b: 92 J, c: 125 J. Fast favors c, active-only favors a.
        rows = plan(fleet, jobs("q", "p"), times, "eco", joules=energy,
                    idle_watts={"a": 5, "b": 10})
        self.assertEqual([(r["id"], r["worker"]) for r in rows],
                         [("job1", "a"), ("job0", "b")])

    def test_eco_fast_candidate_can_save_more_than_greedy(self):
        fleet = [worker("a", "p", "q"), worker("b", "p", "q"), worker("unknown", "p")]
        times = {"a": {"p": 3, "q": 1}, "b": {"p": 1, "q": 2}, "unknown": {"p": 0.1}}
        energy = {"a": {"p": 6, "q": 5}, "b": {"p": 9, "q": 10}}
        # Both greedy policies pick a twice (15 J). Fast overlaps p and q (14 J).
        rows = plan(fleet, jobs("p", "q"), times, "eco", joules=energy,
                    idle_watts={"a": 1, "b": 1})
        self.assertEqual([(r["worker"], r["end_s"]) for r in rows], [("b", 1), ("a", 1)])

    def test_eco_counts_unused_board_once_and_breaks_energy_ties_by_time(self):
        fleet = [worker("cheap", "p", device="x"), worker("quick", "p", device="x"),
                 worker("one", "q", device="y"), worker("two", "r", device="y")]
        times = {"cheap": {"p": 3}, "quick": {"p": 1}}
        energy = {"cheap": {"p": 60}, "quick": {"p": 80}}
        for watts, expected in [(9, "cheap"), (10, "quick")]:
            rows = plan(fleet, jobs("p"), times, "eco", joules=energy,
                        idle_watts={"x": 5, "y": watts})
            self.assertEqual(rows[0]["worker"], expected)

    def test_invalid_energy_does_not_fall_back_to_watts(self):
        fleet = [worker("a", "p", watts=50)]
        for value in (None, True, -1, 0, float("inf"), float("nan"), 10**400):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "joules"):
                plan(fleet, jobs("p"), {"a": {"p": 1}}, "eco", joules={"a": {"p": value}})

    def test_background_and_measurement_are_both_required(self):
        fleet = [worker("a", "p"), worker("b", "p", background=True),
                 worker("c", "other", background=True), worker("d", "p", background=True)]
        times = {"a": {"p": 1}, "c": {"p": 2}, "d": {"p": 3}}
        self.assertEqual(plan(fleet, jobs("p"), times, "background")[0]["worker"], "d")
        with self.assertRaises(ValueError):
            plan(fleet[:-1], jobs("p"), times, "background")

    def test_reject_unknown_policy_and_unusable_times(self):
        with self.assertRaises(ValueError):
            plan([], [], {}, "turbo")
        for duration in (0, -1, True, float("inf"), float("nan")):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                plan([worker("a", "p")], jobs("p"), {"a": {"p": duration}})
