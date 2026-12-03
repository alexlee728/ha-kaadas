"""Tests for setup, the state hub and the entities it feeds."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import timedelta
import json
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.diagnostics import REDACTED
from homeassistant.components.event import EventDeviceClass
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    restore_state,
)
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.helpers.json import ExtendedJSONEncoder
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)
from pytest_homeassistant_custom_component.typing import WebSocketGenerator

from custom_components.kaadas import async_remove_config_entry_device
from custom_components.kaadas.const import DOMAIN, REPLAY_WINDOW
from custom_components.kaadas.diagnostics import async_get_config_entry_diagnostics
from custom_components.kaadas.exceptions import KaadasAuthError, KaadasConnectionError
from custom_components.kaadas.protocol import LockEvent

from .conftest import (
    LOCK_BODY_ID,
    LOCK_MAC,
    LOCK_NAME,
    TOKEN,
    UID,
    WIFI_BSSID,
    WIFI_ID,
    WIFI_SSID,
    FakeClientFactory,
    FakeMqttClient,
    alarm,
    kiot_event,
    lock_event,
    lock_info,
    record,
)

# Status reports carry no nickname, so a lock found through one is named after
# its Wi-Fi module ID and its entity IDs keep that name after a rename.
DEFAULT_NAME = f"Kaadas {WIFI_ID}"
LOCK = "binary_sensor.kaadas_wf0000000001_lock"
PROBLEM = "binary_sensor.kaadas_wf0000000001_device_problem"
UNLOCK = "event.kaadas_wf0000000001_unlock"
DOORBELL = "event.kaadas_wf0000000001_doorbell"
LOITERING = "event.kaadas_wf0000000001_loitering"
LOW_BACKUP_BATTERY = "event.kaadas_wf0000000001_low_backup_battery"
ALARM = "event.kaadas_wf0000000001_alarm"
RSSI = "sensor.kaadas_wf0000000001_wi_fi_signal"


async def test_setup_connects_with_entry_credentials(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """The client uses the regional broker and the stored token."""
    assert config_entry.state is ConfigEntryState.LOADED
    assert setup_integration.host == "appmq.kaadas.com"
    assert setup_integration.uid == UID
    assert setup_integration.token == TOKEN


async def test_first_message_creates_device_and_entities(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """A lock is discovered from its first push message."""
    setup_integration.push(lock_info())
    await hass.async_block_till_done()

    device = _lock_device(device_registry, config_entry)
    assert device is not None
    assert device.name == DEFAULT_NAME
    assert device.model == "K3AWE"
    assert device.serial_number == WIFI_ID
    assert device.manufacturer == "Kaadas"

    assert hass.states.get(LOCK).state == STATE_UNKNOWN
    assert (
        hass.states.get(LOCK).attributes["device_class"] == BinarySensorDeviceClass.LOCK
    )
    assert hass.states.get(PROBLEM).state == STATE_OFF
    for entity_id in (UNLOCK, DOORBELL, LOITERING, LOW_BACKUP_BATTERY, ALARM):
        assert hass.states.get(entity_id).state == STATE_UNKNOWN

    battery_event = entity_registry.async_get(LOW_BACKUP_BATTERY)
    assert battery_event.unique_id == f"{WIFI_ID}_low_backup_battery"

    rssi = entity_registry.async_get(RSSI)
    assert rssi.unique_id == f"{WIFI_ID}_rssi"
    assert rssi.disabled_by is er.RegistryEntryDisabler.INTEGRATION


@pytest.mark.parametrize(
    ("entity_id", "event_type"), [(UNLOCK, "mechanical_opening"), (DOORBELL, "ring")]
)
async def test_first_live_event_reaches_new_device(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup_integration: FakeMqttClient,
    entity_id: str,
    event_type: str,
) -> None:
    """The event that discovers the device reaches the new event entities."""
    freezer.tick(REPLAY_WINDOW + timedelta(seconds=1))
    if entity_id == UNLOCK:
        payload = record(2, 9)
    else:
        now = int(dt_util.utcnow().timestamp())
        payload = kiot_event("e_doorbell", [{"value": now}], time=now)
        del payload["body"]["service"]

    add_entities = EntityPlatform.async_add_entities

    async def wait_before_adding(
        platform: EntityPlatform, entities: Iterable[Entity], **kwargs: object
    ) -> None:
        if platform.domain == "event":
            await asyncio.sleep(0)
        await add_entities(platform, entities, **kwargs)

    with patch.object(EntityPlatform, "async_add_entities", wait_before_adding):
        setup_integration.push(payload)
        await hass.async_block_till_done()

    assert hass.states.get(entity_id).attributes["event_type"] == event_type


async def test_nickname_renames_device(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """A record with the lock nickname renames the device; IDs stay stable."""
    setup_integration.push(lock_info())
    setup_integration.push(record(2, 4, lockNickname=LOCK_NAME))
    await hass.async_block_till_done()

    device = _lock_device(device_registry, config_entry)
    assert device.name == LOCK_NAME
    # Records carry a different lockId than status reports; the serial number
    # comes from the status report only.
    assert device.serial_number == WIFI_ID
    assert hass.states.get(LOCK).state == STATE_ON


async def test_unlock_and_lock(
    hass: HomeAssistant, setup_integration: FakeMqttClient
) -> None:
    """Unlocking fires the unlock event and locking updates the lock sensor."""
    setup_integration.push(lock_info())
    await hass.async_block_till_done()

    setup_integration.push(record(2, 4, userNickName="Alex", pwdNickName="Right thumb"))
    await hass.async_block_till_done()

    assert hass.states.get(LOCK).state == STATE_ON
    unlock = hass.states.get(UNLOCK)
    assert unlock.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
    assert unlock.attributes["event_type"] == "fingerprint"
    assert unlock.attributes["user"] == "Alex"
    assert unlock.attributes["credential"] == "Right thumb"
    assert unlock.attributes["method_code"] == 4

    setup_integration.push(record(1, 0))
    await hass.async_block_till_done()

    assert hass.states.get(LOCK).state == STATE_OFF


async def test_kiot_events(
    hass: HomeAssistant, setup_integration: FakeMqttClient
) -> None:
    """The kiot events drive the same Home Assistant entities."""
    now = int(dt_util.utcnow().timestamp())
    payload = {"cmd": "event", "did": WIFI_ID, "time": now}
    setup_integration.push(
        {
            **payload,
            "body": {
                "service": "lock_service",
                "event": "e_lock",
                "args": [{"value": now}, {"value": 255}],
            },
        }
    )
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == STATE_OFF

    setup_integration.push(
        {
            **payload,
            "body": {
                "service": "doorbell_service",
                "event": "e_doorbell",
                "args": [{"value": now}],
            },
        }
    )
    setup_integration.push(
        {
            **payload,
            "body": {
                "service": "lock_service",
                "event": "e_unlock",
                "args": [{"value": now}, {"value": 10}, {"value": 102}],
            },
        }
    )
    await hass.async_block_till_done()

    assert hass.states.get(DOORBELL).attributes["event_type"] == "ring"
    assert hass.states.get(ALARM).state == STATE_UNKNOWN
    assert hass.states.get(LOCK).state == STATE_ON
    unlock = hass.states.get(UNLOCK)
    assert unlock.attributes["event_type"] == "open_button"
    assert unlock.attributes["method_code"] == 10
    assert unlock.attributes["user_id"] == 102
    assert unlock.attributes["user"] is None
    assert unlock.attributes["credential"] is None

    setup_integration.push(
        {
            **payload,
            "cmd": "report",
            "msg_id": 17,
            "body": {
                "properties": [
                    {
                        "service": "battery_service",
                        "value": [[{"value": 1}, {"value": 42}]],
                    }
                ]
            },
        }
    )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.kaadas_wf0000000001_battery").state == "42"


async def test_routes_wfevent_alarms(
    hass: HomeAssistant, setup_integration: FakeMqttClient
) -> None:
    """Doorbell, loitering and low backup battery have dedicated entities."""
    setup_integration.push(lock_info())
    await hass.async_block_till_done()

    setup_integration.push(alarm(96))
    await hass.async_block_till_done()
    assert hass.states.get(DOORBELL).attributes["event_type"] == "ring"
    assert (
        hass.states.get(DOORBELL).attributes["device_class"]
        == EventDeviceClass.DOORBELL
    )
    assert hass.states.get(LOITERING).state == STATE_UNKNOWN
    assert hass.states.get(ALARM).state == STATE_UNKNOWN

    setup_integration.push(alarm(112))
    await hass.async_block_till_done()
    assert hass.states.get(LOITERING).attributes["event_type"] == "loitering"
    assert "device_class" not in hass.states.get(LOITERING).attributes
    assert hass.states.get(ALARM).state == STATE_UNKNOWN

    setup_integration.push(alarm(16))
    await hass.async_block_till_done()
    battery_event = hass.states.get(LOW_BACKUP_BATTERY)
    assert battery_event.attributes["event_type"] == "low_backup_battery"
    assert hass.states.get(ALARM).state == STATE_UNKNOWN

    setup_integration.push(alarm(3))
    await hass.async_block_till_done()
    assert hass.states.get(ALARM).attributes["alarm_code"] == 3


async def test_replayed_messages_update_state_without_firing_events(
    hass: HomeAssistant, setup_integration: FakeMqttClient
) -> None:
    """Messages queued while offline must not trigger doorbell automations."""
    setup_integration.push(lock_info())
    await hass.async_block_till_done()

    an_hour_ago = dt_util.utcnow() - timedelta(hours=1)
    setup_integration.push(alarm(96, timestamp=an_hour_ago))
    setup_integration.push(record(2, 4, timestamp=an_hour_ago))
    setup_integration.push(
        {
            "cmd": "event",
            "did": WIFI_ID,
            "time": int(an_hour_ago.timestamp()),
            "body": {"event": "e_doorbell", "args": [{"value": None}]},
        }
    )
    await hass.async_block_till_done()

    assert hass.states.get(DOORBELL).state == STATE_UNKNOWN
    assert hass.states.get(UNLOCK).state == STATE_UNKNOWN
    assert hass.states.get(LOCK).state == STATE_ON


async def test_metadata_only_record_extends_replay_window(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    freezer: FrozenDateTimeFactory,
    setup_integration: FakeMqttClient,
) -> None:
    """A queued unrecognized record updates metadata without creating an event."""
    now = dt_util.utcnow()
    old = now - timedelta(hours=1)
    payload = record(1, 3, timestamp=old, lockId=LOCK_BODY_ID, lockNickname=LOCK_NAME)
    setup_integration.push(payload)
    await hass.async_block_till_done()
    assert _lock_device(device_registry, config_entry) is None

    setup_integration.push(record(1, 0, timestamp=now))
    await hass.async_block_till_done()
    hub = config_entry.runtime_data
    prior_bolt_state = hub.devices[WIFI_ID].lock_changed_at
    notifications: list[LockEvent] = []

    @callback
    def collect_notification(message: LockEvent) -> None:
        notifications.append(message)

    disconnect = async_dispatcher_connect(
        hass, hub.signal_device_event(WIFI_ID), collect_notification
    )
    try:
        freezer.tick(REPLAY_WINDOW - timedelta(seconds=1))
        setup_integration.push(payload)
        await hass.async_block_till_done()
        assert _lock_device(device_registry, config_entry).name == LOCK_NAME
        assert hub.devices[WIFI_ID].lock_changed_at == prior_bolt_state
        assert hass.states.get(LOCK).state == STATE_OFF

        # This lands beyond the original replay window.
        freezer.tick(timedelta(seconds=2))
        late_doorbell = alarm(96, timestamp=old)
        del late_doorbell["wfId"]
        late_doorbell["lockId"] = LOCK_BODY_ID
        setup_integration.push(late_doorbell)
        await hass.async_block_till_done()
        assert hass.states.get(DOORBELL).state == STATE_UNKNOWN
        assert notifications == []

        # A fresh event with the same alias reaches the existing device.
        late_doorbell["timestamp"] = int(dt_util.utcnow().timestamp())
        setup_integration.push(late_doorbell)
        await hass.async_block_till_done()
        assert hass.states.get(DOORBELL).attributes["event_type"] == "ring"

        setup_integration.push(record(1, 3))
        setup_integration.push(record(1, 0))
        setup_integration.push(lock_event("lockInf", {"RSSI": "-61"}))
        await hass.async_block_till_done()
        assert len(notifications) == 1
    finally:
        disconnect()


async def test_invalid_record_source_does_not_update_metadata(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    freezer: FrozenDateTimeFactory,
    setup_integration: FakeMqttClient,
) -> None:
    """A malformed record cannot rename a lock, teach an alias or extend replay."""
    old = dt_util.utcnow() - timedelta(hours=1)
    payload = lock_event(
        "record",
        {"eventCode": 1, "eventSource": False},
        timestamp=old,
        lockId=LOCK_BODY_ID,
        lockNickname=LOCK_NAME,
    )
    setup_integration.push(payload)
    await hass.async_block_till_done()
    assert _lock_device(device_registry, config_entry) is None

    setup_integration.push(record(1, 0))
    await hass.async_block_till_done()

    freezer.tick(REPLAY_WINDOW - timedelta(seconds=1))
    setup_integration.push(payload)
    alias_doorbell = alarm(96)
    del alias_doorbell["wfId"]
    alias_doorbell["lockId"] = LOCK_BODY_ID
    setup_integration.push(alias_doorbell)
    await hass.async_block_till_done()
    assert _lock_device(device_registry, config_entry).name == DEFAULT_NAME
    assert hass.states.get(DOORBELL).state == STATE_UNKNOWN

    freezer.tick(timedelta(seconds=2))
    setup_integration.push(alarm(96, timestamp=old))
    await hass.async_block_till_done()
    assert hass.states.get(DOORBELL).attributes["event_type"] == "ring"


@pytest.mark.parametrize(
    ("body", "expected_event_type"),
    [
        pytest.param(
            {"action": "a_get_records_data", "service": "lock_service"},
            None,
            id="unmapped-action",
        ),
        pytest.param([], "ring", id="malformed-body"),
    ],
)
async def test_kiot_metadata_replay_window(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    setup_integration: FakeMqttClient,
    body: object,
    expected_event_type: str | None,
) -> None:
    """Only legal kiot envelopes can extend replay for a known device."""
    old = int((dt_util.utcnow() - timedelta(hours=1)).timestamp())
    payload = {"cmd": "action", "did": WIFI_ID, "time": old, "body": body}
    setup_integration.push(payload)
    await hass.async_block_till_done()
    assert not config_entry.runtime_data.devices

    setup_integration.push(lock_info())
    await hass.async_block_till_done()

    freezer.tick(REPLAY_WINDOW - timedelta(seconds=1))
    setup_integration.push(payload)
    await hass.async_block_till_done()
    assert hass.states.get(DOORBELL).state == STATE_UNKNOWN
    assert hass.states.get(UNLOCK).state == STATE_UNKNOWN
    assert hass.states.get(LOCK).state == STATE_UNKNOWN

    freezer.tick(timedelta(seconds=2))
    setup_integration.push(kiot_event("e_doorbell", [{"value": old}], time=old))
    await hass.async_block_till_done()
    assert hass.states.get(DOORBELL).attributes.get("event_type") == expected_event_type


async def test_out_of_order_record_is_ignored(
    hass: HomeAssistant, setup_integration: FakeMqttClient
) -> None:
    """A record older than the applied state does not overwrite it."""
    now = dt_util.utcnow()
    setup_integration.push(record(1, 0, timestamp=now))
    setup_integration.push(record(2, 4, timestamp=now - timedelta(minutes=5)))
    await hass.async_block_till_done()

    assert hass.states.get(LOCK).state == STATE_OFF


async def test_message_with_lock_id_only_uses_learned_device(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """A lock ID seen with a device ID resolves later messages to that device."""
    setup_integration.push(lock_info())
    payload = record(2, 4, lockId=LOCK_BODY_ID)
    del payload["wfId"]
    setup_integration.push(payload)
    await hass.async_block_till_done()

    assert (
        len(dr.async_entries_for_config_entry(device_registry, config_entry.entry_id))
        == 1
    )
    assert hass.states.get(LOCK).state == STATE_ON


async def test_malformed_messages_are_ignored(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """Malformed payloads neither discover a lock nor emit an alarm or status."""
    malformed = (
        b"\xff not json",
        [1, 2, 3],
        lock_event("record", "not a dict"),
        lock_event("lockInf", []),
        lock_event("lockInf", {"RSSI": 2.5}),
        lock_event("alarm", "not a dict"),
        lock_event("alarm", {}),
        lock_event("alarm", {"alarmCode": True}),
        lock_event("alarm", {"alarmCode": 96.0}),
        {"cmd": "event", "did": WIFI_ID, "body": []},
    )
    for payload in malformed:
        setup_integration.push(payload)
    await hass.async_block_till_done()
    assert not config_entry.runtime_data.devices
    assert hass.states.get(LOCK) is None

    setup_integration.push(lock_info())
    await hass.async_block_till_done()
    for payload in malformed:
        setup_integration.push(payload)
    await hass.async_block_till_done()
    assert hass.states.get(ALARM).state == STATE_UNKNOWN
    assert hass.states.get(DOORBELL).state == STATE_UNKNOWN
    assert config_entry.runtime_data.devices[WIFI_ID].rssi == -60


async def test_connection_loss_makes_entities_unavailable(
    hass: HomeAssistant, setup_integration: FakeMqttClient
) -> None:
    """Entities follow the cloud connection."""
    setup_integration.push(lock_info())
    await hass.async_block_till_done()

    setup_integration.set_connected(False)
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == STATE_UNAVAILABLE

    setup_integration.set_connected(True)
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == STATE_UNKNOWN


async def test_known_devices_and_state_survive_reload(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    config_entry: MockConfigEntry,
    mqtt_client: FakeClientFactory,
    setup_integration: FakeMqttClient,
) -> None:
    """After a reload entities exist before any message and keep their state."""
    setup_integration.push(lock_info())
    setup_integration.push(record(2, 4))
    await hass.async_block_till_done()

    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert mqtt_client.client is not setup_integration
    assert hass.states.get(LOCK).state == STATE_ON
    assert hass.states.get(UNLOCK).attributes["event_type"] == "fingerprint"
    assert config_entry.runtime_data.devices[WIFI_ID].serial_number == WIFI_ID


async def test_lock_state_restored_after_restart(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    config_entry: MockConfigEntry,
    mqtt_client: FakeClientFactory,
) -> None:
    """The saved lock state survives even if the entity was unavailable."""
    config_entry.add_to_hass(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, WIFI_ID)},
        name=DEFAULT_NAME,
    )
    for entity_id, key in ((LOCK, "lock"), (UNLOCK, "unlock")):
        domain, object_id = entity_id.split(".")
        registered = entity_registry.async_get_or_create(
            domain,
            DOMAIN,
            f"{WIFI_ID}_{key}",
            config_entry=config_entry,
            device_id=device.id,
            suggested_object_id=object_id,
        )
        assert registered.entity_id == entity_id
    saved_at = dt_util.utcnow().replace(microsecond=0) - timedelta(minutes=5)
    mock_restore_cache_with_extra_data(
        hass,
        (
            (
                State(LOCK, STATE_UNAVAILABLE),
                {"is_locked": False, "changed_at": saved_at.isoformat()},
            ),
        ),
    )
    # The broker replays a record older than the saved state.
    mqtt_client.replay_on_connect = (
        record(1, 0, timestamp=saved_at - timedelta(minutes=1)),
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(LOCK).state == STATE_ON
    assert hass.states.get(UNLOCK).state == STATE_UNKNOWN
    assert entity_registry.async_get(LOCK).device_id == device.id
    assert entity_registry.async_get(UNLOCK).device_id == device.id


async def test_rejected_token_at_setup_starts_reauth(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mqtt_client: FakeClientFactory,
) -> None:
    """A rejected token asks the user to sign in again and setup is retried."""
    mqtt_client.connect_error = KaadasAuthError("Not authorized")
    config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert _reauth_flows(hass)


async def test_unreachable_cloud_retries_setup(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mqtt_client: FakeClientFactory,
) -> None:
    """An unreachable broker makes Home Assistant retry setup."""
    mqtt_client.connect_error = KaadasConnectionError("timeout")
    config_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_rejected_token_at_runtime_starts_reauth(
    hass: HomeAssistant, setup_integration: FakeMqttClient
) -> None:
    """A token rejected while running asks the user to sign in again."""
    setup_integration.set_connected(False)
    setup_integration.on_auth_failure()
    await hass.async_block_till_done()
    assert _reauth_flows(hass)

    # The broker accepts the token again; the request is withdrawn.
    setup_integration.set_connected(True)
    await hass.async_block_till_done()
    assert not _reauth_flows(hass)


async def test_diagnostics_redact_personal_data(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """Diagnostics redact identifiers and signed snapshot URLs."""
    setup_integration.push(lock_info())
    setup_integration.push(
        record(2, 4, lockNickname=LOCK_NAME, userNickName="Alex", pwdNickName="Thumb")
    )
    did = "sample-kiot-device"
    action = "a_distribute_cloud_storage_url"
    signature = "synthetic-query-signature"
    snapshot_url = f"https://snapshot.example.com/snapshot.jpg?sig={signature}"
    setup_integration.push(
        {
            "cmd": "action",
            "msg_id": 101,
            "did": did,
            "body": {
                "service": "cloud_storage_service",
                "action": action,
                "args": [{"value": snapshot_url}],
                "status": 200,
            },
        }
    )
    setup_integration.push(
        {"cmd": "action", "msg_id": 102, "did": did, "body": {action: snapshot_url}}
    )
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    dumped = json.dumps(diagnostics, cls=ExtendedJSONEncoder)
    for secret in (
        UID,
        TOKEN,
        WIFI_ID,
        LOCK_BODY_ID,
        LOCK_NAME,
        WIFI_SSID,
        WIFI_BSSID,
        LOCK_MAC,
        "Alex",
        "Thumb",
        did,
        snapshot_url,
        signature,
        "snapshot.example.com",
    ):
        assert secret not in dumped
    assert diagnostics["devices"][0]["model"] == "K3AWE"
    assert diagnostics["devices"][0]["name"] == REDACTED
    info, unlock, snapshot, keyed_snapshot = diagnostics["recent_messages"]
    assert info["payload"]["eventparams"]["RSSI"] == "-60"
    assert unlock["payload"]["eventparams"]["eventCode"] == 2
    assert unlock["payload"]["eventparams"]["eventSource"] == 4
    assert snapshot["payload"] == {
        "cmd": "action",
        "msg_id": 101,
        "did": REDACTED,
        "body": {
            "service": "cloud_storage_service",
            "action": action,
            "args": [{"value": REDACTED}],
            "status": 200,
        },
    }
    assert keyed_snapshot["payload"]["cmd"] == "action"
    assert keyed_snapshot["payload"]["msg_id"] == 102
    assert keyed_snapshot["payload"]["did"] == REDACTED
    assert keyed_snapshot["payload"]["body"][action] == REDACTED


async def test_diagnostics_keep_labels_and_redact_sensitive_values(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """The recent-message scope preserves kiot argument and property labels."""
    payload = kiot_event(
        "e_unlock",
        [{"name": "timestamp", "value": 1795098018}, {"name": "method", "value": 10}],
    )
    payload["name"] = LOCK_NAME
    setup_integration.push(payload)
    setup_integration.push(
        {
            "cmd": "report",
            "did": WIFI_ID,
            "body": {
                "properties": [
                    {
                        "name": "battery",
                        "value": [[{"name": "electricity", "value": 42}]],
                    },
                    {"name": "wifiSSID", "value": WIFI_SSID},
                    {"name": "BISSID", "value": WIFI_BSSID},
                    {"name": "did", "value": WIFI_ID},
                    {"name": "mac", "value": LOCK_MAC},
                ]
            },
        }
    )
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)
    unlock, report = diagnostics["recent_messages"]
    assert unlock["payload"]["did"] == REDACTED
    assert unlock["payload"]["name"] == REDACTED
    assert unlock["payload"]["body"]["args"] == payload["body"]["args"]
    assert report["payload"]["body"]["properties"] == [
        {"name": "battery", "value": [[{"name": "electricity", "value": 42}]]},
        {"name": "wifiSSID", "value": REDACTED},
        {"name": "BISSID", "value": REDACTED},
        {"name": "did", "value": REDACTED},
        {"name": "mac", "value": REDACTED},
    ]


async def test_diagnostics_redact_nested_snapshots(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """Redact only snapshot-bearing parts of nested and JSON-encoded bodies."""
    action = "a_distribute_cloud_storage_url"
    signature = "nested-query-signature"
    hostname = "snapshot.example.com"
    snapshot_url = f"https://{hostname}/snapshot.jpg?X-Amz-Signature={signature}"
    snapshot_action = {"action": action, "args": [{"value": snapshot_url}]}
    ordinary_action = {
        "action": "a_get_records_data",
        "status": 200,
        "description": f"For snapshot actions, see {action}.",
        "help": "https://help.example.com/records?sign=plus",
    }
    ordinary_body = json.dumps(ordinary_action)
    for body in (
        json.dumps(snapshot_action),
        json.dumps({"result": [snapshot_url], "status": 200}).replace("/", r"\/"),
        {
            "actions": [snapshot_action, ordinary_action],
            "args": [{"name": action, "value": snapshot_url, "status": 202}],
            "result": [snapshot_url, {"status": 200}],
        },
        ordinary_body,
    ):
        setup_integration.push({"cmd": "action", "body": body})
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    dumped = json.dumps(diagnostics, cls=ExtendedJSONEncoder)
    for secret in (snapshot_url, signature, hostname):
        assert secret not in dumped
    json_action, json_url, nested, ordinary = [
        message["payload"] for message in diagnostics["recent_messages"]
    ]
    redacted_action = {"action": action, "args": [{"value": REDACTED}]}
    assert json_action["cmd"] == "action"
    assert json.loads(json_action["body"]) == redacted_action
    assert json.loads(json_url["body"]) == {"result": [REDACTED], "status": 200}
    assert nested["body"] == {
        "actions": [redacted_action, ordinary_action],
        "args": [{"name": action, "value": REDACTED, "status": 202}],
        "result": [REDACTED, {"status": 200}],
    }
    assert ordinary == {"cmd": "action", "body": ordinary_body}


async def test_diagnostics_redact_encoded_fields_and_url_keys(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """Redact identifiers and signed URL keys inside JSON-encoded text."""
    did = "synthetic-nested-device"
    signature = "synthetic-nested-key-signature"
    snapshot_url = f"https://snapshot.example.com/image.jpg?X-Amz-Signature={signature}"
    signed_link = "https://snapshot.example.com/other.jpg?sign=abc0123456789def"
    body = {"did": did, "result": {snapshot_url: 200}, "url": signed_link}
    setup_integration.push({"cmd": "action", "body": json.dumps(body)})
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    payload = diagnostics["recent_messages"][0]["payload"]
    assert json.loads(payload["body"]) == {
        "did": REDACTED,
        "result": {REDACTED: 200},
        "url": REDACTED,
    }
    dumped = json.dumps(diagnostics, cls=ExtendedJSONEncoder)
    for secret in (did, snapshot_url, signature, signed_link):
        assert secret not in dumped


@pytest.mark.parametrize("as_key", [False, True], ids=["url-value", "url-key"])
@pytest.mark.parametrize("embedded", [False, True], ids=["bare", "embedded"])
async def test_diagnostics_redact_signed_url_with_apostrophe(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
    as_key: bool,
    embedded: bool,
) -> None:
    """Redact a signed URL with an apostrophe and preserve surrounding text."""
    signature = "apostrophe-query-signature"
    url = f"https://snapshot.example.com/door's-image.jpg?sig={signature}"
    text = f"Snapshot {url} received" if embedded else url
    expected = f"Snapshot {REDACTED} received" if embedded else REDACTED
    result = {text: 200} if as_key else text
    setup_integration.push({"body": json.dumps({"result": result})})
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    body = json.loads(diagnostics["recent_messages"][0]["payload"]["body"])
    assert body["result"] == ({expected: 200} if as_key else expected)
    dumped = json.dumps(diagnostics, cls=ExtendedJSONEncoder)
    assert url not in dumped
    assert signature not in dumped


async def test_diagnostics_preserve_root_snapshot_action_fields(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """Retain root action metadata while redacting a snapshot argument."""
    signature = "short"
    url = f"https://snapshot.example.com/image.jpg?sign={signature}"
    path_url = "https://snapshot.example.com/private/path-token/image.jpg"
    token_url = "https://snapshot.example.com/image.jpg?token=cloud-token"
    help_link = "https://help.example.com/rounding?sign=positive-numbers-only"
    description = "See 'https://help.example.com/fonts?signature=typography'"
    signed_link = "https://snapshot.example.com/other.jpg?sig=description-secret"
    metadata = {
        "cmd": "action",
        "msg_id": 103,
        "action": "a_distribute_cloud_storage_url",
        "service": "cloud_storage_service",
        "status": 200,
        "help": help_link,
    }
    setup_integration.push(
        {
            **metadata,
            "description": f"{description},'{signed_link}'.",
            "args": [
                {"value": url, "status": 201, "help": help_link},
                {"value": path_url},
                token_url,
            ],
        }
    )
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    assert diagnostics["recent_messages"][0]["payload"] == {
        **metadata,
        "description": f"{description},'{REDACTED}'.",
        "args": [
            {"value": REDACTED, "status": 201, "help": help_link},
            {"value": REDACTED},
            REDACTED,
        ],
    }
    dumped = json.dumps(diagnostics, cls=ExtendedJSONEncoder)
    for secret in (url, signature, signed_link, "description-secret"):
        assert secret not in dumped


@pytest.mark.parametrize("named_argument", [False, True], ids=["keyed", "named"])
@pytest.mark.parametrize("query", ["signature=brief", "token=argument-token"])
async def test_diagnostics_preserve_snapshot_argument_object_fields(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
    named_argument: bool,
    query: str,
) -> None:
    """Keep metadata alongside the URL and signing parameter of an argument."""
    action = "a_distribute_cloud_storage_url"
    url = f"https://snapshot.example.com/image.jpg?{query}"
    metadata = {
        "service": "cloud_storage_service",
        "status": 200,
        "help": "See https://help.example.com/fonts?signature=font-typography.",
    }
    argument = {**metadata, "url": url, "sig": "argument-secret"}
    body = {"name": action, "value": argument} if named_argument else {action: argument}
    setup_integration.push({"cmd": "action", "body": body})
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    redacted = {**metadata, "url": REDACTED, "sig": REDACTED}
    expected = (
        {"name": action, "value": redacted} if named_argument else {action: redacted}
    )
    assert diagnostics["recent_messages"][0]["payload"] == {
        "cmd": "action",
        "body": expected,
    }
    dumped = json.dumps(diagnostics, cls=ExtendedJSONEncoder)
    for secret in (url, query.partition("=")[2], "argument-secret"):
        assert secret not in dumped


@pytest.mark.parametrize("named_argument", [False, True], ids=["keyed", "named"])
@pytest.mark.parametrize(
    "value",
    [
        "https://snapshot.example.com/private/path-token/image.jpg",
        "opaque-cloud-storage-credential",
        json.dumps("opaque-cloud-storage-credential"),
    ],
    ids=["url", "credential", "json-credential"],
)
async def test_diagnostics_redact_snapshot_argument_string(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
    named_argument: bool,
    value: str,
) -> None:
    """Redact string credentials in either form of snapshot argument."""
    action = "a_distribute_cloud_storage_url"
    body = {"name": action, "value": value} if named_argument else {action: value}
    setup_integration.push({"cmd": "action", "body": body})
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    expected = (
        {"name": action, "value": REDACTED} if named_argument else {action: REDACTED}
    )
    assert diagnostics["recent_messages"][0]["payload"] == {
        "cmd": "action",
        "body": expected,
    }


async def test_diagnostics_preserve_each_redacted_url_key_value(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """Keep both snapshot statuses and the existing placeholder keys."""
    first_url = "https://snapshot.example.com/first.jpg?sig=first-signature"
    second_url = "https://snapshot.example.com/second.jpg?sig=second-signature"
    existing_keys = {REDACTED: "existing", f"{REDACTED}_1": "also existing"}
    setup_integration.push(
        {"result": {first_url: 200, second_url: 404, **existing_keys}}
    )
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    result = diagnostics["recent_messages"][0]["payload"]["result"]
    assert {key: result[key] for key in existing_keys} == existing_keys
    assert [value for key, value in result.items() if key not in existing_keys] == [
        200,
        404,
    ]
    dumped = json.dumps(diagnostics, cls=ExtendedJSONEncoder)
    for secret in (first_url, second_url, "first-signature", "second-signature"):
        assert secret not in dumped


async def test_diagnostics_keep_help_links_and_redact_signatures(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """Preserve descriptive query values and keep known signatures private."""
    help_links = [
        "https://help.example.com/rounding?sign=positive-numbers-only",
        "https://help.example.com/fonts?signature=typography",
        "https://help.example.com/records?sign=plus",
        "https://help.example.com/fonts?signature=font-typography",
        "https://help.example.com/fonts?signature=font-compatibility",
        "https://help.example.com/rounding?sign=round-positive-numbers-only",
        "https://help.example.com/rounding?sign=round-positive-decimal-numbers-only",
    ]
    signatures = {
        "sign": "abcdefghijklmnopqrstuvwxyz",
        "signature": "deadbeef",
        "sig": "abc",
        "X-Amz-Signature": "abc",
        "X-Goog-Signature": "abc",
        "x-oss-signature": "abc",
        "q-signature": "abc",
    }
    urls = [
        f"https://snapshot.example.com/image.jpg?{key}={value}"
        for key, value in signatures.items()
    ]
    urls.append(
        "https://snapshot.example.com/image.jpg?signature=deadbeefcafebabe-deadbeef"
    )
    setup_integration.push({"help": help_links, "result": urls})
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    assert diagnostics["recent_messages"][0]["payload"] == {
        "help": help_links,
        "result": [REDACTED] * len(urls),
    }
    dumped = json.dumps(diagnostics, cls=ExtendedJSONEncoder)
    for url in urls:
        assert url not in dumped


async def test_events_replayed_during_setup_are_delivered(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mqtt_client: FakeClientFactory,
) -> None:
    """Fresh events replayed before the entities exist are not lost."""
    mqtt_client.replay_on_connect = (lock_info(), alarm(96))
    config_entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(DOORBELL).attributes["event_type"] == "ring"


async def test_live_messages_ignore_the_lock_clock(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup_integration: FakeMqttClient,
) -> None:
    """After the replay window, a lock clock running behind changes nothing."""
    freezer.tick(REPLAY_WINDOW + timedelta(seconds=1))
    now = dt_util.utcnow()

    setup_integration.push(record(2, 4, timestamp=now - timedelta(hours=1)))
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == STATE_ON
    assert hass.states.get(UNLOCK).attributes["event_type"] == "fingerprint"

    setup_integration.push(record(1, 0, timestamp=now - timedelta(hours=2)))
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == STATE_OFF


async def test_lock_clock_ahead_does_not_freeze_state(
    hass: HomeAssistant, setup_integration: FakeMqttClient
) -> None:
    """A record stamped in the future does not block later records."""
    now = dt_util.utcnow()
    setup_integration.push(record(1, 0, timestamp=now + timedelta(hours=8)))
    setup_integration.push(record(2, 4, timestamp=now))
    await hass.async_block_till_done()

    assert hass.states.get(LOCK).state == STATE_ON


async def test_setup_failure_after_connecting_disconnects(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mqtt_client: FakeClientFactory,
) -> None:
    """A failing platform setup does not leave the MQTT client running."""
    config_entry.add_to_hass(hass)
    with patch.object(
        hass.config_entries,
        "async_forward_entry_setups",
        side_effect=RuntimeError("boom"),
    ):
        assert not await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert mqtt_client.client.disconnect_calls == 1


async def test_unload_disconnects(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """Unloading the entry closes the MQTT connection."""
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.NOT_LOADED
    assert setup_integration.disconnect_calls == 1
    assert not setup_integration.connected


async def test_removed_device_is_forgotten(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    config_entry: MockConfigEntry,
    setup_integration: FakeMqttClient,
) -> None:
    """Deleting a lock removes its entities cleanly; it returns if it reports."""
    setup_integration.push(lock_info())
    setup_integration.push(record(2, 4))
    await hass.async_block_till_done()
    device = _lock_device(device_registry, config_entry)

    # Delete the device the way the UI does.
    assert await async_setup_component(hass, "config", {})
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {"type": "config/device_registry/remove", "device_id": device.id}
    )
    response = await client.receive_json()
    if not response["success"]:
        # Releases before 2026 only offer the per-config-entry command.
        assert response["error"]["code"] == "unknown_command"
        await client.send_json_auto_id(
            {
                "type": "config/device_registry/remove_config_entry",
                "config_entry_id": config_entry.entry_id,
                "device_id": device.id,
            }
        )
        response = await client.receive_json()
    assert response["success"]
    await hass.async_block_till_done()

    assert hass.states.get(LOCK) is None
    assert entity_registry.async_get(LOCK) is None
    assert WIFI_ID not in config_entry.runtime_data.devices
    # Saving restore state for the whole instance still works.
    restore_state.async_get(hass).async_get_stored_states()

    setup_integration.push(lock_info())
    await hass.async_block_till_done()
    assert hass.states.get(LOCK) is not None


async def test_remove_device_while_not_loaded(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    config_entry: MockConfigEntry,
    mqtt_client: FakeClientFactory,
) -> None:
    """A lock can be deleted while setup is being retried."""
    mqtt_client.connect_error = KaadasConnectionError("timeout")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={(DOMAIN, WIFI_ID)}
    )

    assert await async_remove_config_entry_device(hass, config_entry, device)


async def test_slowly_drained_queue_is_still_a_replay(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup_integration: FakeMqttClient,
) -> None:
    """Each replayed message extends the replay window."""
    setup_integration.push(lock_info())
    old = dt_util.utcnow() - timedelta(hours=1)
    for _ in range(3):
        freezer.tick(REPLAY_WINDOW - timedelta(seconds=1))
        setup_integration.push(record(2, 4, timestamp=old))
        await hass.async_block_till_done()

    freezer.tick(REPLAY_WINDOW - timedelta(seconds=1))
    setup_integration.push(alarm(96, timestamp=old))
    await hass.async_block_till_done()

    assert hass.states.get(UNLOCK).state == STATE_UNKNOWN
    assert hass.states.get(DOORBELL).state == STATE_UNKNOWN


def _lock_device(
    device_registry: dr.DeviceRegistry, config_entry: MockConfigEntry
) -> dr.DeviceEntry | None:
    """Return the test lock's device of the config entry.

    Identifiers are only unique per config entry, and the lookup by identifier
    alone is deprecated in recent Home Assistant releases.
    """
    return next(
        (
            device
            for device in dr.async_entries_for_config_entry(
                device_registry, config_entry.entry_id
            )
            if (DOMAIN, WIFI_ID) in device.identifiers
        ),
        None,
    )


def _reauth_flows(hass: HomeAssistant) -> list:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"]["source"] == SOURCE_REAUTH
    ]
