"""End-to-end: drive a simulated thermostat with no broker anywhere in the path.

This is the acceptance test of the task: state acquisition, setpoint, mode,
offline detection and reconnect, all against a real socket that speaks the
firmware's HTTP contract.
"""

from __future__ import annotations

import sys
import threading
import time
import unittest

from thermostat_native.client import ThermostatClient
from thermostat_native.device import EspHttpThermostat
from thermostat_native.polling import StatePoller
from thermostat_native.state import Mode

from .mock_device import MockThermostat


class EndToEndTest(unittest.TestCase):
    def setUp(self):
        self.device = MockThermostat()
        self.device.start()
        self.addCleanup(self.device.stop)
        self.client = ThermostatClient(
            EspHttpThermostat(self.device.url, timeout=0.4, retries=2),
            verify_delay=0.0,
            sleep=lambda _delay: None,
        )
        self.poller = None
        self.addCleanup(self._stop_poller)

    def _stop_poller(self):
        if self.poller is not None and self.poller.running:
            self.poller.stop()

    def start_poller(self):
        self.poller = StatePoller(self.client, interval=0.1, jitter=0.0, offline_after=2)
        self.poller.start()
        return self.poller

    def wait_for_state(self, predicate, timeout=5.0):
        """Wait until the poller has *observed* the expected state."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snapshot = self.poller.snapshot()
            if snapshot.state is not None and predicate(snapshot.state):
                return snapshot
            self.poller.wait_for_update(timeout=0.2)
        self.fail("poller did not observe the expected state within %.1fs" % timeout)

    def test_full_scenario_without_any_broker(self):
        poller = self.start_poller()
        self.assertTrue(poller.wait_for_online(True, timeout=5.0), "poller never came online")
        state = poller.latest
        self.assertEqual(state.target_c, 20.0)
        self.assertAlmostEqual(state.current_c, 20.5)

        # command: absolute setpoint, verified by the read-back
        state = self.client.set_setpoint(22.5)
        self.assertEqual(state.target_c, 22.5)
        self.assertEqual(self.device.target_tenths, 225)

        # command: mode
        self.assertEqual(self.client.set_mode("off").mode, Mode.OFF)
        self.assertEqual(self.device.heat, 0)

        # freshness: the poller must pick the new target up on its own
        self.wait_for_state(lambda seen: seen.target_c == 22.5 and seen.mode is Mode.OFF)

        # device dies -> poller must say offline, not raise
        self.device.stop()
        self.assertTrue(poller.wait_for_online(False, timeout=10.0), "offline was not detected")
        snapshot = poller.snapshot()
        self.assertFalse(snapshot.online)
        self.assertIsNotNone(snapshot.last_error)
        self.assertGreaterEqual(snapshot.failures, 2)
        self.assertEqual(snapshot.state.target_c, 22.5)  # last known state is kept

        # device comes back on the same address -> poller recovers on its own
        self.device.restart()
        self.assertTrue(poller.wait_for_online(True, timeout=10.0), "recovery was not detected")
        recovered = poller.latest
        self.assertTrue(recovered.online)
        self.assertEqual(recovered.target_c, 22.5)
        self.assertEqual(recovered.mode, Mode.OFF)

        # and the client still works after the outage
        self.assertEqual(self.client.set_setpoint(21.0).target_c, 21.0)

    def test_transient_errors_during_polling_are_survived(self):
        poller = self.start_poller()
        self.assertTrue(poller.wait_for_online(True, timeout=5.0))
        self.device.queue_faults("server_error", "server_error", "malformed")
        self.assertTrue(poller.wait_for_online(True, timeout=10.0))
        self.assertEqual(self.device.request_count() > 0, True)

    def test_command_survives_one_transient_503(self):
        self.device.queue_faults("server_error")
        state = self.client.set_setpoint(21.5)
        self.assertEqual(state.target_c, 21.5)

    def test_concurrent_readers_share_one_client(self):
        errors = []

        def read_many():
            try:
                for _ in range(5):
                    self.client.get_state()
            except Exception as exc:  # noqa: BLE001 - collected, asserted below
                errors.append(exc)

        threads = [threading.Thread(target=read_many) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10.0)
        self.assertEqual(errors, [])

    def test_no_mqtt_library_is_used_by_the_native_path(self):
        self.client.get_state()
        self.assertFalse([name for name in sys.modules if name.split(".")[0] in ("paho", "gmqtt", "asyncio_mqtt")])


if __name__ == "__main__":
    unittest.main()
