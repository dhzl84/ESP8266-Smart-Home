"""Offline/online transitions reaching subscribers, on both backends.

These two tests pin a defect found while writing the end-to-end suite: the
native adapter marked a device offline in its cache but never told the
subscribers, so ``thermostat watch`` stayed silent through an outage while the
same scenario over MQTT reported it (the broker's last will is published to
every subscriber). A subscription that cannot report an outage is not a
subscription, so the expectation is identical for both transports.
"""

from __future__ import annotations

import pytest

from tests.e2e.support import wait_until

pytestmark = pytest.mark.e2e


def test_native_subscriber_sees_the_offline_transition(native_backend, device) -> None:
    """A subscriber must learn that the device went away, not only a direct get_state."""
    seen = []
    with native_backend.subscribe(seen.append):
        assert wait_until(lambda: bool(seen))
        assert seen[-1].available is True
        device.kill()
        assert wait_until(lambda: any(s.available is False for s in seen), timeout=8), (
            "the poll failed but no offline snapshot reached the subscriber"
        )


def test_mqtt_subscriber_sees_the_offline_transition(mqtt_backend, device) -> None:
    """Same expectation over the broker: the last will reaches subscribers."""
    seen = []
    with mqtt_backend.subscribe(seen.append):
        assert wait_until(lambda: any(s.available for s in seen))
        device.kill()
        assert wait_until(lambda: any(s.available is False for s in seen), timeout=8), (
            "the offline availability never reached the subscriber"
        )
