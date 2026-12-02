"""Command semantics: absolute setpoints, verified writes, typed rejections."""

from __future__ import annotations

import math
import unittest

from thermostat_native.client import ThermostatClient
from thermostat_native.device import EspHttpThermostat
from thermostat_native.errors import DeviceRejected, SetpointOutOfRange, UnsupportedCommand
from thermostat_native.state import Mode

from .mock_device import MockThermostat


class ClientTestBase(unittest.TestCase):
    def setUp(self):
        self.device = MockThermostat()
        self.device.start()
        self.addCleanup(self.device.stop)
        self.client = ThermostatClient(
            EspHttpThermostat(self.device.url, timeout=0.5, retries=0),
            verify_delay=0.0,
            sleep=lambda _delay: None,
        )

    def posts(self):
        return self.device.posts()


class ReadTest(ClientTestBase):
    def test_get_state_decodes_the_device(self):
        state = self.client.get_state()
        self.assertEqual(state.target_c, 20.0)
        self.assertEqual(state.current_c, 20.5)
        self.assertEqual(state.humidity, 45.2)
        self.assertEqual(state.mode, Mode.HEAT)
        self.assertTrue(state.online)

    def test_sensor_failure_is_visible_without_an_exception(self):
        self.device.sensor = 1
        self.device.current_tenths = None
        self.device.humidity_tenths = None
        state = self.client.get_state()
        self.assertIsNone(state.current_c)
        self.assertTrue(state.sensor_error)
        self.assertFalse(state.temperature_ready)


class SetpointTest(ClientTestBase):
    def test_setpoint_up_sends_a_relative_step_and_reads_back(self):
        state = self.client.set_setpoint(21.5)
        self.assertEqual(self.posts(), [{"TargetStep": "15"}])
        self.assertEqual(state.target_c, 21.5)
        self.assertEqual(self.device.target_tenths, 215)

    def test_setpoint_down_sends_a_negative_step(self):
        state = self.client.set_setpoint(19.0)
        self.assertEqual(self.posts(), [{"TargetStep": "-10"}])
        self.assertEqual(state.target_c, 19.0)

    def test_setpoint_is_rounded_to_the_device_resolution(self):
        state = self.client.set_setpoint(21.44)
        self.assertEqual(state.target_c, 21.4)
        self.assertEqual(self.posts(), [{"TargetStep": "14"}])

    def test_same_setpoint_writes_nothing(self):
        state = self.client.set_setpoint(20.0)
        self.assertEqual(self.posts(), [])
        self.assertEqual(state.target_c, 20.0)

    def test_large_change_is_chunked_to_the_firmware_step_limit(self):
        self.device.target_tenths = 150  # 15.0 C
        state = self.client.set_setpoint(25.0)
        self.assertEqual(self.posts(), [{"TargetStep": "50"}, {"TargetStep": "50"}])
        self.assertEqual(state.target_c, 25.0)

    def test_out_of_range_high_is_refused_before_the_device_is_touched(self):
        with self.assertRaises(SetpointOutOfRange) as ctx:
            self.client.set_setpoint(30.0)
        self.assertEqual(ctx.exception.minimum, 15.0)
        self.assertEqual(ctx.exception.maximum, 25.0)
        self.assertEqual(self.device.request_count(), 0)

    def test_out_of_range_low_is_refused_before_the_device_is_touched(self):
        with self.assertRaises(SetpointOutOfRange):
            self.client.set_setpoint(14.9)
        self.assertEqual(self.device.request_count(), 0)

    def test_bad_types_are_programming_errors(self):
        for value in ("21.5", None, True, [21.5]):
            with self.subTest(value=value):
                with self.assertRaises(TypeError):
                    self.client.set_setpoint(value)

    def test_non_finite_is_refused(self):
        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                with self.assertRaises(TypeError):
                    self.client.set_setpoint(value)

    def test_device_that_does_not_apply_the_step_is_reported(self):
        self.device.ignore_commands = True
        with self.assertRaises(DeviceRejected) as ctx:
            self.client.set_setpoint(21.0)
        self.assertEqual(ctx.exception.details["requested"], 21.0)
        self.assertEqual(ctx.exception.details["achieved"], 20.0)
        # 3 verification attempts, each one read + write
        self.assertEqual(len(self.posts()), 3)

    def test_device_clamp_is_not_mistaken_for_success(self):
        # a device that cannot go below 21.0 C silently clamps; the client's own
        # range allows 19.0, so only the read-back can catch it
        self.device.min_tenths = 210
        self.device.target_tenths = 240
        client = ThermostatClient(
            EspHttpThermostat(self.device.url, timeout=0.5, retries=0),
            min_setpoint=15.0,
            max_setpoint=30.0,
            verify_delay=0.0,
            sleep=lambda _delay: None,
        )
        with self.assertRaises(DeviceRejected) as ctx:
            client.set_setpoint(19.0)
        self.assertEqual(ctx.exception.details["achieved"], 21.0)

    def test_custom_range_is_honoured(self):
        client = ThermostatClient(
            EspHttpThermostat(self.device.url, timeout=0.5, retries=0),
            min_setpoint=18.0,
            max_setpoint=22.0,
            sleep=lambda _delay: None,
        )
        with self.assertRaises(SetpointOutOfRange):
            client.set_setpoint(23.0)
        self.assertEqual(client.set_setpoint(22.0).target_c, 22.0)


class ModeTest(ClientTestBase):
    def test_mode_off_posts_zero_and_reads_back(self):
        state = self.client.set_mode("off")
        self.assertEqual(self.posts(), [{"ThermostatMode": "0"}])
        self.assertEqual(state.mode, Mode.OFF)
        self.assertFalse(state.heat)

    def test_mode_heat_posts_one(self):
        self.device.heat = 0
        state = self.client.set_mode("heat")
        self.assertEqual(self.posts(), [{"ThermostatMode": "1"}])
        self.assertEqual(state.mode, Mode.HEAT)

    def test_mode_accepts_enum_and_bool(self):
        self.assertEqual(self.client.set_mode(Mode.OFF).mode, Mode.OFF)
        self.assertEqual(self.client.set_mode(True).mode, Mode.HEAT)

    def test_same_mode_writes_nothing(self):
        self.client.set_mode("heat")
        self.assertEqual(self.posts(), [])

    def test_set_heat_wrapper(self):
        self.assertEqual(self.client.set_heat(False).mode, Mode.OFF)
        self.assertEqual(self.client.set_heat(True).mode, Mode.HEAT)

    def test_unapplied_mode_change_is_rejected(self):
        self.device.ignore_commands = True
        with self.assertRaises(DeviceRejected) as ctx:
            self.client.set_mode("off")
        self.assertEqual(ctx.exception.details["requested"], "off")
        self.assertEqual(ctx.exception.details["achieved"], "heat")

    def test_fan_is_explicitly_unsupported(self):
        with self.assertRaises(UnsupportedCommand) as ctx:
            self.client.set_fan("high")
        self.assertEqual(ctx.exception.kind, "unsupported_command")
        self.assertEqual(self.device.request_count(), 0)

    def test_restart_hits_the_restart_endpoint(self):
        self.client.restart()
        self.assertEqual(self.device.restarts, 1)


class DeviceWiringTest(unittest.TestCase):
    def test_host_without_scheme_and_explicit_port(self):
        device = EspHttpThermostat("thermostat-buero.local")
        self.assertEqual(device.base_url, "http://thermostat-buero.local")

    def test_url_with_scheme_is_kept(self):
        device = EspHttpThermostat("http://10.0.0.28:8080")
        self.assertEqual(device.base_url, "http://10.0.0.28:8080")

    def test_explicit_port_is_appended(self):
        device = EspHttpThermostat("10.0.0.28", port=8080)
        self.assertEqual(device.base_url, "http://10.0.0.28:8080")

    def test_step_target_validates_the_wire_limit(self):
        device = EspHttpThermostat("127.0.0.1", port=1)
        for bad in (0, 51, -51, True, 1.5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    device.step_target(bad)


if __name__ == "__main__":
    unittest.main()
