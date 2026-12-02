"""Payload validation: what the firmware can send, and what must be rejected."""

from __future__ import annotations

import unittest

from thermostat_native.errors import MalformedPayload
from thermostat_native.state import Mode, ThermostatState, parse_api_state

# exactly what handleApiState() writes for a healthy device (src/website.cpp:756)
HEALTHY = {
    "target": 20.0,
    "current": 20.5,
    "humidity": 45.2,
    "heat": 1,
    "relay": 0,
    "sensor": 0,
    "angle": 90,
    "log": 1234,
    "rssi": -55,
    "ch": 6,
    "drops": 3,
}


class ParseHealthyPayloadTest(unittest.TestCase):
    def test_all_fields_decoded(self):
        state = parse_api_state(HEALTHY, fetched_at=100.0)
        self.assertIsInstance(state, ThermostatState)
        self.assertAlmostEqual(state.target_c, 20.0)
        self.assertAlmostEqual(state.current_c, 20.5)
        self.assertAlmostEqual(state.humidity, 45.2)
        self.assertIs(state.heat, True)
        self.assertIs(state.relay, False)
        self.assertIs(state.sensor_error, False)
        self.assertEqual(state.angle, 90)
        self.assertEqual(state.log_lines, 1234)
        self.assertEqual(state.rssi, -55)
        self.assertEqual(state.channel, 6)
        self.assertEqual(state.wifi_drops, 3)
        self.assertEqual(state.mode, Mode.HEAT)
        self.assertTrue(state.temperature_ready)
        self.assertTrue(state.online)
        self.assertEqual(state.missing, ())
        self.assertEqual(state.fetched_at, 100.0)

    def test_tenths_are_rounded_to_one_decimal(self):
        state = parse_api_state({"target": 20.0, "current": 20.549999999, "heat": 0, "sensor": 0})
        self.assertEqual(state.current_c, 20.5)

    def test_unknown_extra_fields_are_kept_in_raw(self):
        payload = dict(HEALTHY, firmware="2026.11.10")
        state = parse_api_state(payload)
        self.assertEqual(state.raw["firmware"], "2026.11.10")

    def test_heat_false_is_off_mode(self):
        state = parse_api_state(dict(HEALTHY, heat=0))
        self.assertEqual(state.mode, Mode.OFF)

    def test_booleans_are_accepted_for_flags(self):
        state = parse_api_state({"target": 20.0, "heat": True, "sensor": False, "relay": True})
        self.assertIs(state.heat, True)
        self.assertIs(state.sensor_error, False)
        self.assertTrue(state.heating_active)

    def test_sensor_failure_reports_null_temperature(self):
        state = parse_api_state({"target": 20.0, "current": None, "humidity": None, "heat": 1, "sensor": 1})
        self.assertIsNone(state.current_c)
        self.assertIsNone(state.humidity)
        self.assertTrue(state.sensor_error)
        self.assertFalse(state.temperature_ready)
        self.assertIn("current", state.missing)
        self.assertIn("humidity", state.missing)

    def test_missing_optional_fields_are_reported_not_invented(self):
        state = parse_api_state({"target": 21.0, "heat": 1, "sensor": 0})
        self.assertIsNone(state.relay)
        self.assertIsNone(state.rssi)
        self.assertEqual(
            state.missing,
            ("current", "humidity", "relay", "angle", "log", "rssi", "ch", "drops"),
        )
        self.assertIsNone(state.current_c)
        self.assertFalse(state.heating_active)

    def test_as_dict_round_trips_the_important_facts(self):
        data = parse_api_state(HEALTHY).as_dict()
        self.assertEqual(data["target_c"], 20.0)
        self.assertEqual(data["mode"], "heat")
        self.assertTrue(data["online"])
        self.assertIsInstance(data["missing"], list)

    def test_with_online_copies_without_mutating(self):
        state = parse_api_state(HEALTHY)
        offline = state.with_online(False)
        self.assertTrue(state.online)
        self.assertFalse(offline.online)
        self.assertEqual(offline.target_c, state.target_c)

    def test_age_is_monotonic_and_clamped_at_zero(self):
        state = parse_api_state(HEALTHY, fetched_at=100.0)
        self.assertEqual(state.age(130.0), 30.0)
        self.assertEqual(state.age(90.0), 0.0)


class RejectInvalidPayloadTest(unittest.TestCase):
    def assertMalformed(self, payload):
        with self.assertRaises(MalformedPayload):
            parse_api_state(payload)

    def test_not_an_object(self):
        for payload in (None, [], "{}", 42, b"{}"):
            with self.subTest(payload=payload):
                self.assertMalformed(payload)

    def test_device_error_object(self):
        # handleApiState() sends this when the payload buffer overflowed
        self.assertMalformed({"error": "payload truncated"})

    def test_missing_required_fields(self):
        for field in ("target", "heat", "sensor"):
            payload = dict(HEALTHY)
            del payload[field]
            with self.subTest(field=field):
                self.assertMalformed(payload)

    def test_null_required_fields(self):
        self.assertMalformed(dict(HEALTHY, target=None))
        self.assertMalformed(dict(HEALTHY, heat=None))
        self.assertMalformed(dict(HEALTHY, sensor=None))

    def test_wrong_types(self):
        self.assertMalformed(dict(HEALTHY, target="20.0"))
        self.assertMalformed(dict(HEALTHY, target=True))
        self.assertMalformed(dict(HEALTHY, heat="1"))
        self.assertMalformed(dict(HEALTHY, heat=2))
        self.assertMalformed(dict(HEALTHY, angle="90"))

    def test_non_finite_numbers(self):
        self.assertMalformed(dict(HEALTHY, target=float("nan")))
        self.assertMalformed(dict(HEALTHY, current=float("inf")))

    def test_implausible_values(self):
        self.assertMalformed(dict(HEALTHY, target=200.0))
        self.assertMalformed(dict(HEALTHY, current=-99.0))
        self.assertMalformed(dict(HEALTHY, humidity=150.0))

    def test_truncated_json_text_is_not_reaching_this_parser(self):
        # transport/json decoding rejects it first; state parser sees text only
        # if a caller passes it directly, where a str is already malformed
        self.assertMalformed('{"target": 20.0, "cur')


class ModeTest(unittest.TestCase):
    def test_parse_accepts_every_representation_callers_use(self):
        self.assertEqual(Mode.parse("heat"), Mode.HEAT)
        self.assertEqual(Mode.parse("OFF"), Mode.OFF)
        self.assertEqual(Mode.parse(True), Mode.HEAT)
        self.assertEqual(Mode.parse(0), Mode.OFF)
        self.assertEqual(Mode.parse(Mode.HEAT), Mode.HEAT)

    def test_wire_values_match_the_firmware_form_argument(self):
        self.assertEqual(Mode.HEAT.wire, "1")
        self.assertEqual(Mode.OFF.wire, "0")

    def test_parse_rejects_garbage(self):
        for value in ("cool", 2, None, object()):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    Mode.parse(value)


if __name__ == "__main__":
    unittest.main()
