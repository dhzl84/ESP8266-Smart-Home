"""Offline/online transitions reaching subscribers, on both backends.

These tests pin a defect found while writing the end-to-end suite: a native
adapter can mark a device offline in its cache without telling its subscribers,
so ``thermostat watch`` stays silent through an outage while the same scenario
over MQTT reports it (the broker's last will is published to every subscriber).
A subscription that cannot report an outage is not a subscription, so the
expectation is identical for both transports.

``subscribe`` hands out :class:`thermostat.types.StateChange` objects; the
snapshot is ``change.current`` and ``change.kind`` says ``online``/``offline``.
"""

from __future__ import annotations

import pytest

from tests.e2e.support import wait_until

pytestmark = pytest.mark.e2e


async def test_native_subscriber_sees_the_offline_transition(native_backend, device) -> None:
    """A subscriber must learn that the device went away, not only a direct get_state."""
    seen = []
    with native_backend.subscribe(seen.append):
        assert await wait_until(lambda: bool(seen))
        assert seen[-1].current.available is True
        device.kill()
        assert await wait_until(lambda: any(change.current.available is False for change in seen), timeout=8), (
            "the poll failed but no offline snapshot reached the subscriber"
        )
        assert any(change.kind == "offline" for change in seen), "the transition must be labelled offline"


async def test_mqtt_subscriber_sees_the_offline_transition(mqtt_backend, device) -> None:
    """Same expectation over the broker: the last will reaches subscribers."""
    seen = []
    with mqtt_backend.subscribe(seen.append):
        assert await wait_until(lambda: any(change.current.available for change in seen))
        device.kill()
        assert await wait_until(lambda: any(change.current.available is False for change in seen), timeout=8), (
            "the offline availability never reached the subscriber"
        )


async def test_native_subscriber_sees_the_recovery(native_backend, device) -> None:
    """And the way back: power restored, the subscriber learns it is online again."""
    seen = []
    with native_backend.subscribe(seen.append):
        assert await wait_until(lambda: any(change.current.available for change in seen))
        device.kill()
        assert await wait_until(lambda: any(change.current.available is False for change in seen), timeout=8)
        device.restore()
        assert await wait_until(
            lambda: _online_after_outage(seen), timeout=8
        ), "the recovery never reached the subscriber"


def _online_after_outage(seen) -> bool:
    """True once an offline change is followed by an online one."""
    offline_seen = False
    for change in seen:
        if change.current.available is False:
            offline_seen = True
        elif offline_seen and change.current.available:
            return True
    return False
