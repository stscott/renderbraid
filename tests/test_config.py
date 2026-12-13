import json
from pathlib import Path
import tempfile
import unittest

from renderbraid.config import load_fleet, load_jobs, read_json


EXAMPLES = Path(__file__).resolve().parents[1] / 'examples'
WORKER = {
    'name': 'first', 'device': 'gpu-0', 'kind': 'sdwebui',
    'url': 'http://127.0.0.1:7860', 'workloads': {'sky': {'params': {'steps': 6}}},
}
JOB = {'id': 'sample', 'workload': 'sky', 'seed': 0, 'ext': 'png'}
GPU = 'GPU-abcdef01-2345-6789-abcd-0123456789ab'


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'input.json'

    def save(self, value):
        self.path.write_text(json.dumps(value), encoding='utf-8')
        return self.path

    def test_strict_json(self):
        for text in ('{"params":{"seed":1,"seed":2}}', '[NaN]', '1e309', '-Infinity'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.path.write_text(text, encoding='utf-8')
                read_json(self.path)
        with self.assertRaises(ValueError):
            read_json(self.path.parent)

    def test_shared_device_but_distinct_endpoints(self):
        other = dict(WORKER, name='second', url='http://127.0.0.1:8188',
                     background=True, watts=12.5, vram_mb=4096)
        workers = [WORKER, other]
        self.assertEqual(load_fleet(self.save({'workers': workers})), workers)
        for change in ({'name': 'first'}, {'url': 'http://127.0.0.1:07860/'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                load_fleet(self.save({'workers': [WORKER, other | change]}))

    def test_shared_device_compares_effective_telemetry(self):
        first = dict(WORKER, telemetry={'gpu': GPU.upper()})
        second = dict(WORKER, name='second', url='http://127.0.0.1:8188',
                      telemetry={'gpu': GPU, 'pause_c': 82, 'resume_c': 75, 'wait_s': 120})
        loaded = load_fleet(self.save({'workers': [first, second]}))
        self.assertEqual(loaded[0]['telemetry'], loaded[1]['telemetry'])
        for pair in (
            [WORKER, second], [second, WORKER],
            [first, dict(second, telemetry={'gpu': GPU, 'pause_c': 85})],
            [first, dict(second, telemetry={'gpu': GPU[:-1] + 'c'})],
            [first, dict(second, device='gpu-1')],
        ):
            with self.subTest(pair=pair), self.assertRaisesRegex(ValueError, 'telemetry'):
                load_fleet(self.save({'workers': pair}))

    def test_bad_telemetry_rejected_at_load(self):
        for value in (None, {}, {'gpu': 'GPU-abcdef01'}, {'gpu': 0},
                      {'gpu': GPU, 'paus_c': 78}, {'gpu': GPU, 'resume_c': 82},
                      {'gpu': GPU, 'wait_s': False}, {'gpu': GPU, 'wait_s': 0}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'telemetry'):
                load_fleet(self.save({'workers': [dict(WORKER, telemetry=value)]}))

    def test_invalid_fleets_and_recipes(self):
        for value in ([], {}, {'workers': []}, {'workers': [WORKER], 'extra': True}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                load_fleet(self.save(value))
        for change in (
            {'name': 'x\n'}, {'device': 'é'}, {'kind': 'remote'}, {'url': 'http://example.com'},
            {'watts': 0}, {'watts': True}, {'watts': 10**400}, {'vram_mb': -1},
            {'vram_mb': 1.5}, {'background': 1}, {'wats': 10}, {'workloads': {}},
            {'workloads': {'../sky': {'params': {}}}}, {'workloads': {'sky': {'argv': []}}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                load_fleet(self.save({'workers': [WORKER | change]}))

    def test_queue_is_data_only(self):
        for change in (
            {'id': '../x'}, {'workload': ''}, {'seed': True}, {'seed': -1}, {'seed': 0.0},
            {'vram_mb': False}, {'ext': 'png/../x'}, {'ext': 'json'}, {'ext': ['wav']},
            {'argv': ['other']}, {'params': {'steps': 5}}, {'url': WORKER['url']},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                load_jobs(self.save([JOB | change]))
        for value in (JOB, [], [None], [{'id': 'no_recipe'}]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                load_jobs(self.save(value))

    def test_output_collisions_and_conflicting_calibration_shapes(self):
        for change in (
            {'workload': 'other', 'ext': 'wav'}, {'id': 'SAMPLE', 'workload': 'other'},
            {'id': 'next', 'vram_mb': 2048}, {'id': 'next', 'ext': 'jpg'},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                load_jobs(self.save([JOB, JOB | change]))

    def test_example_recipes_cover_their_queues(self):
        for fleet, queue in [('fleet', 'jobs'), ('comfy', 'sky'), ('sdwebui', 'sky')]:
            with self.subTest(fleet=fleet):
                workers = load_fleet(EXAMPLES / f'{fleet}.json')
                jobs = load_jobs(EXAMPLES / f'{queue}.json')
                available = {key for worker in workers for key in worker['workloads']}
                for job in jobs:
                    self.assertIn(job['workload'], available)
                    self.assertEqual(job['vram_mb'], 0)
