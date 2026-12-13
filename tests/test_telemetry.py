from contextlib import redirect_stderr
import ctypes as c
from io import StringIO
from threading import Event
import unittest
from unittest.mock import patch

from renderbraid import telemetry


GPU = 'GPU-01234567-89ab-cdef-0123-456789abcdef'
WORKER = {'name': 'first', 'telemetry': {'gpu': GPU}}
IDLE_GPU = 'GPU-11111111-2222-3333-4444-555555555555'
FIRST = dict(WORKER, device='a')
IDLE = {'name': 'idle', 'device': 'b', 'telemetry': {'gpu': IDLE_GPU}}


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        # Exercise the ctypes boundary without loading an actual driver.
        self.enterContext(patch.object(telemetry.sys, 'platform', 'linux'))
        self.enterContext(patch.object(telemetry, '_hot', set()))
        self.stderr = self.enterContext(redirect_stderr(StringIO()))
        self.load = self.enterContext(patch.object(telemetry.c, 'CDLL'))
        self.lib = self.load.return_value
        self.lib.nvmlInit_v2.return_value = self.lib.nvmlShutdown.return_value = 0
        self.lib.nvmlDeviceGetHandleByUUID.side_effect = self.lookup
        self.lib.nvmlDeviceGetTemperature.side_effect = self.temperature
        self.lib.nvmlDeviceGetTotalEnergyConsumption.side_effect = self.counter
        self.lib.nvmlErrorString.return_value = b'sensor unavailable'
        self.temp = 67
        self.mj = 2**55  # Delta must be taken in integers before conversion to joules.
        self.idle_mj = 10000
        self.hot_sample = Event()
        self.failed_sample = Event()

    def lookup(self, uuid, out):
        handles = {GPU.encode(): 12345, IDLE_GPU.encode(): 67890}
        if uuid not in handles:
            return 6
        c.cast(out, c.POINTER(c.c_void_p))[0] = handles[uuid]
        return 0

    def temperature(self, handle, sensor, out):
        if handle.value != 12345 or sensor != 0:
            return 2
        if self.temp is None:
            self.failed_sample.set()
            return 3
        c.cast(out, c.POINTER(c.c_uint))[0] = self.temp
        return 0

    def counter(self, handle, out):
        if 'warning' in self.stderr.getvalue():
            self.hot_sample.set()
        reading = self.idle_mj if handle.value == 67890 else self.mj
        c.cast(out, c.POINTER(c.c_ulonglong))[0] = reading
        return 0

    def test_no_driver_needed_without_telemetry(self):
        self.load.side_effect = OSError('missing driver')
        with telemetry.measure({'watts': 12}) as stats:
            pass
        self.assertEqual(stats, {})
        with patch.object(telemetry, 'time') as clock:
            self.assertEqual(telemetry.idle_watts([{'device': 'cpu', 'watts': 12}]), {})
            clock.sleep.assert_not_called()
        self.load.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, 'missing driver'):
            with telemetry.measure(WORKER):
                self.fail('dispatched without NVML')

    def test_uuid_or_initial_sensor_failure_prevents_dispatch(self):
        for operation in ('nvmlDeviceGetHandleByUUID', 'nvmlDeviceGetTemperature',
                          'nvmlDeviceGetTotalEnergyConsumption'):
            with self.subTest(operation=operation), patch.object(self.lib, operation, return_value=3):
                self.lib.nvmlShutdown.reset_mock()
                with self.assertRaisesRegex(RuntimeError, 'sensor unavailable'):
                    with telemetry.measure(WORKER):
                        self.fail('dispatched despite a failed probe')
                self.lib.nvmlShutdown.assert_called_once()

    def test_boundary_samples_and_millijoule_precision(self):
        with telemetry.measure(WORKER) as stats:
            self.temp = 80
            self.mj += 1235
        self.assertEqual(stats, {'measured_joules': 1.235, 'peak_c': 80, 'cooldown_s': 0.0})

    def test_live_peak_latches_across_shared_workers_and_excludes_cooldown(self):
        with patch.object(telemetry, '_INTERVAL', 0.01), telemetry.measure(WORKER) as stats:
            self.temp = 84
            self.assertTrue(self.hot_sample.wait(2))
            self.assertIn('warning', self.stderr.getvalue())
            self.temp = 79
            self.mj += 2500
        self.assertEqual(stats['peak_c'], 84)
        self.assertEqual(stats['measured_joules'], 2.5)
        now = 0.0

        def cool(delay):
            nonlocal now
            now += delay
            self.temp = 75
            self.mj += 3000

        with patch.object(telemetry, 'time') as clock:
            clock.monotonic.side_effect = lambda: now
            clock.sleep.side_effect = cool
            with telemetry.measure(dict(WORKER, name='second')) as stats:
                self.assertEqual(self.temp, 75)
                self.mj += 500
        self.assertEqual(stats, {'measured_joules': 0.5, 'peak_c': 75, 'cooldown_s': now})
        self.assertEqual(self.stderr.getvalue().count('warning'), 1)

    def test_cooldown_deadline_and_interrupt_prevent_dispatch(self):
        worker = dict(WORKER, telemetry={'gpu': GPU, 'wait_s': 0.25})
        self.temp = 82
        stop = Event()
        stop.set()
        with self.assertRaises(InterruptedError):
            with telemetry.measure(worker, stop=stop):
                self.fail('dispatched after interruption')
        self.temp = 76
        now = 0.0

        def sleep(delay):
            nonlocal now
            now += delay
            if now >= 0.25:
                self.temp = 70

        with patch.object(telemetry, 'time') as clock:
            clock.monotonic.side_effect = lambda: now
            clock.sleep.side_effect = sleep
            with self.assertRaisesRegex(RuntimeError, 'did not cool'):
                with telemetry.measure(worker):
                    self.fail('dispatched past deadline')
        self.assertEqual(now, 0.25)
        self.lib.nvmlDeviceGetTotalEnergyConsumption.assert_not_called()
        self.assertEqual(self.lib.nvmlShutdown.call_count, 2)

    def test_stalled_reset_or_unavailable_counter_never_yields_energy(self):
        for reading in (self.mj, 1, 2**64 - 1):
            with self.subTest(reading=reading):
                self.mj = 2**55
                with self.assertRaisesRegex(RuntimeError, 'energy counter'):
                    with telemetry.measure(WORKER) as stats:
                        self.mj = reading
                self.assertNotIn('measured_joules', stats)

    def test_bad_temperature_is_not_a_successful_render_measurement(self):
        with self.assertRaisesRegex(RuntimeError, 'temperature'):
            with telemetry.measure(WORKER) as stats:
                self.temp = 2**32 - 1
                self.mj += 1700
        self.assertEqual(stats, {})

    def test_sampler_failure_waits_for_render_and_preserves_render_errors(self):
        self.enterContext(patch.object(telemetry, '_INTERVAL', 0.01))
        for renderer_failed in (False, True):
            self.temp = 60
            self.failed_sample.clear()
            completed = False
            error = 'backend failure' if renderer_failed else 'sensor unavailable'
            with self.subTest(renderer_failed=renderer_failed), self.assertRaisesRegex(RuntimeError, error):
                with telemetry.measure(WORKER) as stats:
                    self.temp = None
                    self.assertTrue(self.failed_sample.wait(2))
                    self.temp = 60
                    self.mj += 1000
                    completed = True
                    if renderer_failed:
                        raise RuntimeError('backend failure')
            self.assertTrue(completed)
            self.assertEqual(stats, {})
        self.assertIn('waiting for active render', self.stderr.getvalue())

    def test_idle_power_uses_one_window_and_actual_elapsed_time(self):
        workers = [FIRST, dict(FIRST, name='alias'), IDLE, {'device': 'cpu'}]
        now = 0.0

        def idle(delay):
            nonlocal now
            now += delay + 0.25  # The process wakes up late.
            self.mj += 15625
            self.idle_mj += 2500

        with patch.object(telemetry, 'time') as clock:
            clock.monotonic.side_effect = lambda: now
            clock.sleep.side_effect = idle
            self.assertEqual(telemetry.idle_watts(workers), {'a': 12.5, 'b': 2})
            clock.sleep.assert_called_once_with(1)
        self.assertEqual(self.lib.nvmlShutdown.call_count, 2)

    def test_idle_power_rejects_any_missing_stalled_or_reset_meter(self):
        for reading in (2**64 - 1, 10000, 1):
            self.idle_mj = 10000
            self.lib.nvmlShutdown.reset_mock()

            def idle(delay):
                self.mj += 5000
                self.idle_mj = reading

            with self.subTest(reading=reading), patch.object(telemetry, 'time') as clock:
                clock.monotonic.side_effect = [0, 0, 1, 1]
                clock.sleep.side_effect = idle
                with self.assertRaisesRegex(RuntimeError, 'energy counter'):
                    telemetry.idle_watts([FIRST, IDLE])
                self.assertEqual(self.lib.nvmlShutdown.call_count, 2)

    def test_fleet_counts_shared_board_once_and_includes_unassigned_board(self):
        workers = [FIRST, dict(FIRST, name='alias'), IDLE]
        with telemetry.fleet_energy(workers) as stats:
            counter = self.lib.nvmlDeviceGetTotalEnergyConsumption
            self.assertEqual(counter.call_count, 2)
            self.mj += 1000
            with telemetry.measure(FIRST) as job:
                self.mj += 2300
            self.idle_mj += 1220
            before_exit = counter.call_count
        self.assertEqual(job['measured_joules'], 2.3)
        self.assertEqual(stats, {'fleet_measured_joules': 4.52,
                                 'fleet_device_joules': {'a': 3.3, 'b': 1.22}})
        self.assertEqual(counter.call_count - before_exit, 2)
        self.assertEqual(self.lib.nvmlInit_v2.call_count, 3)
        self.assertEqual(self.lib.nvmlShutdown.call_count, 3)

    def test_fleet_partial_coverage_does_not_substitute_estimates(self):
        with telemetry.fleet_energy([FIRST, {'device': 'cpu', 'watts': 150}]) as stats:
            self.mj += 1500
        self.assertEqual(stats, {'fleet_measured_joules': None,
                                 'fleet_device_joules': {'a': 1.5, 'cpu': None}})

    def test_fleet_meter_error_does_not_prevent_work_or_hide_other_devices(self):
        with telemetry.fleet_energy([FIRST, IDLE]) as stats:
            self.mj += 2000
            self.idle_mj = 2**64 - 1
        self.assertEqual(stats, {'fleet_measured_joules': None,
                                 'fleet_device_joules': {'a': 2.0, 'b': None}})
        self.assertEqual(self.lib.nvmlShutdown.call_count, 2)
        self.load.side_effect = OSError('missing driver')
        ran = False
        with telemetry.fleet_energy([FIRST]) as stats:
            ran = True
        self.assertTrue(ran)
        self.assertEqual(stats, {'fleet_measured_joules': None,
                                 'fleet_device_joules': {'a': None}})

    def test_fleet_reset_or_stalled_counter_invalidates_total(self):
        for reading in (0, 10000):
            self.idle_mj = 10000
            with self.subTest(reading=reading), telemetry.fleet_energy([IDLE]) as stats:
                self.idle_mj = reading
            self.assertEqual(stats['fleet_device_joules'], {'b': None})
            self.assertIsNone(stats['fleet_measured_joules'])

    def test_fleet_shutdown_failure_cannot_mask_batch_failure(self):
        self.lib.nvmlShutdown.return_value = 3
        with self.assertRaisesRegex(RuntimeError, 'batch error'):
            with telemetry.fleet_energy([FIRST, IDLE]) as stats:
                self.mj += 100
                self.idle_mj += 200
                raise RuntimeError('batch error')
        self.assertEqual(self.lib.nvmlShutdown.call_count, 2)
        self.assertIsNone(stats['fleet_measured_joules'])
