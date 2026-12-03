"""Event entities for Kaadas locks."""

from __future__ import annotations

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
    async_get_current_platform,
)

from .entity import KaadasEntity
from .hub import KaadasConfigEntry, KaadasHub
from .protocol import Alarm, Doorbell, LockEvent, Loitering, LowBackupBattery, Unlock

LOW_BACKUP_BATTERY = "low_backup_battery"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KaadasConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Kaadas event entities."""
    hub = entry.runtime_data
    platform = async_get_current_platform()

    def entities_for_device(device_id: str) -> list[EventEntity]:
        return [
            KaadasUnlockEvent(hub, device_id),
            KaadasDoorbellEvent(hub, device_id),
            KaadasLoiteringEvent(hub, device_id),
            KaadasLowBackupBatteryEvent(hub, device_id),
            KaadasAlarmEvent(hub, device_id),
        ]

    async def add_new_device(device_id: str) -> None:
        await platform.async_add_entities(entities_for_device(device_id))
        hub.async_finish_device_discovery(device_id)

    @callback
    def schedule_new_device(device_id: str) -> None:
        entry.async_create_task(
            hass, add_new_device(device_id), "Add Kaadas event entities"
        )

    entry.async_on_unload(
        async_dispatcher_connect(hass, hub.signal_new_device, schedule_new_device)
    )
    for device_id in hub.devices:
        async_add_entities(entities_for_device(device_id))
        # Entry setup holds all events until the scheduled additions finish.
        hub.async_finish_device_discovery(device_id)


class KaadasEventEntity(KaadasEntity, EventEntity):
    """An entity that reacts to events from the lock."""

    async def async_added_to_hass(self) -> None:
        """Subscribe to lock events."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                self._hub.signal_device_event(self._device_id),
                self._handle_lock_event,
            )
        )

    @callback
    def _handle_lock_event(self, message: LockEvent) -> None:
        raise NotImplementedError


class KaadasUnlockEvent(KaadasEventEntity):
    """Fires when the lock is unlocked; the event type is the unlock method."""

    _attr_event_types = [
        "fingerprint",
        "face",
        "mechanical_opening",
        "open_button",
        "visitor",
        "other",
    ]

    def __init__(self, hub: KaadasHub, device_id: str) -> None:
        super().__init__(hub, device_id, "unlock")

    @callback
    def _handle_lock_event(self, message: LockEvent) -> None:
        if not isinstance(message, Unlock):
            return
        self._trigger_event(
            message.method,
            {
                "user": message.user_name,
                "user_id": message.user_id,
                "credential": message.credential_name,
                "method_code": message.method_code,
            },
        )
        self.async_write_ha_state()


class KaadasDoorbellEvent(KaadasEventEntity):
    """Fires when the doorbell button on the lock is pressed."""

    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = ["ring"]

    def __init__(self, hub: KaadasHub, device_id: str) -> None:
        super().__init__(hub, device_id, "doorbell")

    @callback
    def _handle_lock_event(self, message: LockEvent) -> None:
        if not isinstance(message, Doorbell):
            return
        self._trigger_event("ring")
        self.async_write_ha_state()


class KaadasLoiteringEvent(KaadasEventEntity):
    """Fires when the lock reports someone loitering in front of the door."""

    _attr_event_types = ["loitering"]

    def __init__(self, hub: KaadasHub, device_id: str) -> None:
        super().__init__(hub, device_id, "loitering")

    @callback
    def _handle_lock_event(self, message: LockEvent) -> None:
        if not isinstance(message, Loitering):
            return
        self._trigger_event("loitering")
        self.async_write_ha_state()


class KaadasLowBackupBatteryEvent(KaadasEventEntity):
    """Fires when the lock reports a low backup battery."""

    _attr_event_types = [LOW_BACKUP_BATTERY]

    def __init__(self, hub: KaadasHub, device_id: str) -> None:
        super().__init__(hub, device_id, LOW_BACKUP_BATTERY)

    @callback
    def _handle_lock_event(self, message: LockEvent) -> None:
        if not isinstance(message, LowBackupBattery):
            return
        self._trigger_event(LOW_BACKUP_BATTERY)
        self.async_write_ha_state()


class KaadasAlarmEvent(KaadasEventEntity):
    """Fires for alarms without a dedicated event entity."""

    _attr_event_types = ["alarm"]

    def __init__(self, hub: KaadasHub, device_id: str) -> None:
        super().__init__(hub, device_id, "alarm")

    @callback
    def _handle_lock_event(self, message: LockEvent) -> None:
        if not isinstance(message, Alarm):
            return
        self._trigger_event("alarm", {"alarm_code": message.alarm_code})
        self.async_write_ha_state()
