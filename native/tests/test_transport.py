"""Transport behaviour against a socket-level mock: status codes, retries, caps."""

from __future__ import annotations

import unittest

from thermostat_native.errors import (
    AuthRejected,
    DeviceBusy,
    DeviceUnreachable,
    MalformedPayload,
    ProtocolError,
    ThermostatTimeout,
)
from thermostat_native.transport import HttpTransport

from .mock_device import MockThermostat


class TransportTestBase(unittest.TestCase):
    token = None

    def setUp(self):
        self.device = MockThermostat(token=self.token)
        self.device.start()
        self.addCleanup(self.device.stop)
        self.delays: list = []

    def transport(self, **kwargs):
        options: dict = dict(timeout=0.2, retries=0, sleep=self.delays.append, jitter=0.0)
        options.update(kwargs)
        return HttpTransport(self.device.url, **options)


class HappyPathTest(TransportTestBase):
    def test_get_json_decodes_the_state_payload(self):
        payload = self.transport().get_json("/api/state")
        self.assertIsInstance(payload, dict)
        self.assertEqual(payload["target"], 20.0)
        self.assertEqual(payload["heat"], 1)

    def test_base_url_without_scheme_is_accepted(self):
        transport = HttpTransport(self.device.url.replace("http://", ""), timeout=0.5)
        self.assertEqual(transport.get_json("/api/state")["sensor"], 0)

    def test_post_sends_form_encoded_body_and_accepts_303(self):
        response = self.transport().request("POST", "/", form=[("TargetStep", "5")])
        self.assertEqual(response.status, 303)
        self.assertEqual(self.device.posts(), [{"TargetStep": "5"}])

    def test_post_does_not_follow_the_redirect_to_the_status_page(self):
        # following the 303 would render the whole page on a single-client device
        self.transport().request("POST", "/", form=[("ThermostatMode", "0")])
        self.assertEqual(self.device.request_count("GET"), 0)
        self.assertEqual(self.device.request_count(), 1)

    def test_restart_endpoint_is_reachable(self):
        self.assertEqual(self.transport().request("GET", "/restart").status, 200)
        self.assertEqual(self.device.restarts, 1)


class AuthTest(TransportTestBase):
    token = "secret"

    def test_missing_token_is_auth_rejected_and_not_retried(self):
        with self.assertRaises(AuthRejected) as ctx:
            self.transport(retries=3).get_json("/api/state")
        self.assertEqual(ctx.exception.kind, "auth_rejected")
        self.assertEqual(self.device.request_count(), 1)

    def test_matching_token_is_accepted(self):
        payload = self.transport(token="secret").get_json("/api/state")
        self.assertEqual(payload["target"], 20.0)

    def test_wrong_token_is_auth_rejected(self):
        with self.assertRaises(AuthRejected):
            self.transport(token="wrong").get_json("/api/state")


class RetryTest(TransportTestBase):
    def test_transient_5xx_is_retried_then_succeeds(self):
        self.device.queue_faults("server_error")
        payload = self.transport(retries=2).get_json("/api/state")
        self.assertEqual(payload["target"], 20.0)
        self.assertEqual(self.device.request_count(), 2)
        self.assertEqual(len(self.delays), 1)

    def test_5xx_after_all_retries_is_device_busy(self):
        self.device.fault = "server_error"
        with self.assertRaises(DeviceBusy) as ctx:
            self.transport(retries=2).get_json("/api/state")
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.kind, "device_busy")
        self.assertEqual(self.device.request_count(), 3)

    def test_backoff_is_exponential(self):
        self.device.fault = "server_error"
        with self.assertRaises(DeviceBusy):
            self.transport(retries=2, backoff_base=0.1, backoff_max=10.0).get_json("/api/state")
        self.assertEqual(len(self.delays), 2)
        self.assertAlmostEqual(self.delays[0], 0.1, places=6)
        self.assertAlmostEqual(self.delays[1], 0.2, places=6)

    def test_backoff_is_capped(self):
        self.device.fault = "server_error"
        with self.assertRaises(DeviceBusy):
            self.transport(retries=1, backoff_base=5.0, backoff_max=0.5).get_json("/api/state")
        self.assertAlmostEqual(self.delays[0], 0.5, places=6)


class FailureTest(TransportTestBase):
    def test_timeout_is_typed_and_retried(self):
        self.device.fault = "timeout"
        self.device.delay = 0.5
        with self.assertRaises(ThermostatTimeout) as ctx:
            self.transport(timeout=0.15, retries=1).get_json("/api/state")
        self.assertEqual(ctx.exception.kind, "timeout")
        self.assertEqual(self.device.request_count(), 2)

    def test_connection_reset_is_unreachable(self):
        self.device.fault = "reset"
        with self.assertRaises(DeviceUnreachable) as ctx:
            self.transport(retries=0).get_json("/api/state")
        self.assertEqual(ctx.exception.kind, "device_unreachable")

    def test_connection_refused_is_unreachable(self):
        url = self.device.url
        self.device.stop()
        with self.assertRaises(DeviceUnreachable):
            HttpTransport(url, timeout=0.5, retries=0).get_json("/api/state")

    def test_non_json_body_is_malformed(self):
        self.device.fault = "malformed"
        with self.assertRaises(MalformedPayload) as ctx:
            self.transport().get_json("/api/state")
        self.assertIn("not JSON", ctx.exception.message)

    def test_truncated_body_is_malformed(self):
        self.device.fault = "truncated"
        with self.assertRaises(MalformedPayload):
            self.transport().get_json("/api/state")

    def test_empty_body_is_malformed(self):
        self.device.fault = "empty"
        with self.assertRaises(MalformedPayload) as ctx:
            self.transport().get_json("/api/state")
        self.assertIn("empty response body", ctx.exception.message)

    def test_oversized_body_is_rejected(self):
        with self.assertRaises(MalformedPayload) as ctx:
            self.transport(max_body=16).get_json("/api/state")
        self.assertIn("exceeds", ctx.exception.message)

    def test_unknown_path_is_protocol_error(self):
        with self.assertRaises(ProtocolError) as ctx:
            self.transport().request("GET", "/api/nope")
        self.assertEqual(ctx.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
