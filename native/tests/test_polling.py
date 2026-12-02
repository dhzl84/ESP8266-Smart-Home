"""Poller behaviour: freshness, jitter, backoff, offline/recovery, callbacks."""

from __future__ import annotations

import random
import time
import unittest

from thermostat_native.client import ThermostatClient
from thermostat_native.device import EspHttpThermostat
from thermostat_native.errors import MalformedPayload
from thermostat_native.polling import StatePoller

from .mock_device import MockThermostat


class PollerTestBase(unittest.TestCase):
    def setUp(self):
        self.device = MockThermostat()
        self.device.start()
        self.addCleanup(self.device.stop)
        self.client = ThermostatClient(
            EspHttpThermostat(self.device.url, timeout=0.3, retries=0),
            sleep=lambda _delay: None,
        )
        self.addCleanup(self._stop_poller)
        self.poller = None

    def make_poller(self, **kwargs):
        options: dict = dict(interval=0.1, jitter=0.0, offline_after=2)
        options.update(kwargs)
        self.poller = StatePoller(self.client, **options)
        return self.poller

    def _stop_poller(self):
        if self.poller is not None and self.poller.running:
            self.poller.stop()


class SynchronousPollTest(PollerTestBase):
    def test_success_updates_state_and_online(self):
        poller = self.make_poller()
        state = poller.poll_once()
        self.assertIsNotNone(state)
        self.assertEqual(state.target_c, 20.0)
        self.assertTrue(poller.online)
        self.assertEqual(poller.snapshot().failures, 0)
        self.assertIsNotNone(poller.snapshot().last_success_at)

    def test_failure_returns_none_and_never_raises(self):
        poller = self.make_poller()
        poller.poll_once()
        self.device.fault = "malformed"
        self.assertIsNone(poller.poll_once())
        snapshot = poller.snapshot()
        self.assertEqual(snapshot.failures, 1)
        self.assertIsInstance(snapshot.last_error, MalformedPayload)
        self.assertTrue(snapshot.online)  # one failure is below offline_after

    def test_offline_after_consecutive_failures(self):
        poller = self.make_poller(offline_after=2)
        poller.poll_once()
        self.device.fault = "server_error"
        poller.poll_once()
        self.assertTrue(poller.online)
        poller.poll_once()
        self.assertFalse(poller.online)
        self.assertFalse(poller.snapshot().state.online)

    def test_recovery_clears_failures_and_online_flag(self):
        poller = self.make_poller(offline_after=1)
        poller.poll_once()
        self.device.fault = "server_error"
        poller.poll_once()
        self.assertFalse(poller.online)
        self.device.clear_faults()
        poller.poll_once()
        self.assertTrue(poller.online)
        self.assertEqual(poller.snapshot().failures, 0)
        self.assertIsNone(poller.snapshot().last_error)
        self.assertTrue(poller.snapshot().state.online)

    def test_listeners_see_success_and_failure(self):
        seen = []
        poller = self.make_poller(on_update=seen.append)
        poller.poll_once()
        self.device.fault = "server_error"
        poller.poll_once()
        self.assertEqual(len(seen), 2)
        self.assertTrue(seen[0].online)
        self.assertEqual(seen[1].last_error.kind, "device_busy")

    def test_unsubscribe_stops_callbacks(self):
        seen = []
        poller = self.make_poller()
        unsubscribe = poller.subscribe(seen.append)
        poller.poll_once()
        unsubscribe()
        poller.poll_once()
        self.assertEqual(len(seen), 1)

    def test_a_broken_listener_does_not_stop_the_poller(self):
        seen = []

        def broken(_snapshot):
            raise RuntimeError("listener bug")

        poller = self.make_poller(on_update=broken)
        poller.subscribe(seen.append)
        self.assertIsNotNone(poller.poll_once())
        self.assertEqual(len(seen), 1)


class TimingTest(PollerTestBase):
    def test_jitter_stays_within_bounds(self):
        poller = self.make_poller(interval=10.0, jitter=0.2, rng=random.Random(7))
        for _ in range(50):
            delay = poller._delay()
            self.assertGreaterEqual(delay, 8.0)
            self.assertLessEqual(delay, 12.0)

    def test_zero_jitter_is_exactly_the_interval(self):
        poller = self.make_poller(interval=10.0, jitter=0.0)
        self.assertEqual(poller._delay(), 10.0)

    def test_failures_back_off_exponentially_up_to_the_cap(self):
        poller = self.make_poller(interval=1.0, jitter=0.0, max_backoff=5.0, offline_after=100)
        self.device.fault = "server_error"
        for expected in (2.0, 4.0, 5.0, 5.0):
            poller.poll_once()
            self.assertEqual(poller._delay(), expected)


class ThreadTest(PollerTestBase):
    def test_thread_polls_and_can_be_stopped(self):
        poller = self.make_poller(interval=0.05)
        poller.start()
        self.assertTrue(poller.running)
        snapshot = poller.wait_for_update(timeout=2.0)
        self.assertIsNotNone(snapshot)
        self.assertTrue(poller.online)
        poller.stop()
        self.assertFalse(poller.running)

    def test_start_is_idempotent(self):
        poller = self.make_poller(interval=0.05)
        poller.start()
        first = poller._thread
        poller.start()
        self.assertIs(poller._thread, first)
        poller.stop()

    def test_stop_is_safe_when_never_started(self):
        self.make_poller().stop()

    def test_offline_and_recovery_through_the_thread(self):
        poller = self.make_poller(interval=0.05, offline_after=2)
        poller.start()
        self.assertTrue(poller.wait_for_online(True, timeout=2.0))
        self.device.stop()
        self.assertTrue(poller.wait_for_online(False, timeout=5.0))
        self.device.restart()
        self.assertTrue(poller.wait_for_online(True, timeout=5.0))
        self.assertIsNotNone(poller.latest)

    def test_context_manager(self):
        poller = self.make_poller(interval=0.05)
        with poller as started:
            self.assertTrue(started.running)
        self.assertFalse(poller.running)

    def test_wait_for_update_returns_none_on_timeout(self):
        poller = self.make_poller(interval=30.0)
        started = time.monotonic()
        self.assertIsNone(poller.wait_for_update(timeout=0.05, after=10_000))
        self.assertLess(time.monotonic() - started, 2.0)


if __name__ == "__main__":
    unittest.main()
