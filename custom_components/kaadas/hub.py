"""Device state hub for a Kaadas account."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .client import KaadasMqttClient
from .const import (
    CONF_REGION,
    CONF_TOKEN,
    CONF_UID,
    DOMAIN,
    ENDPOINTS,
    MANUFACTURER,
    MAX_EVENT_AGE,
    RECENT_MESSAGE_LIMIT,
    REPLAY_WINDOW,
    Region,
)
from .protocol import (
    DeviceMetadata,
    KaadasMessage,
    Lock,
    LockEvent,
    LockStatus,
    Unlock,
    decode_payload,
    parse_push_message,
)

type KaadasConfigEntry = ConfigEntry[KaadasHub]


@dataclass(slots=True)
class DeviceState:
    """Latest known state of one lock."""

    device_id: str
    serial_number: str | None = None
    name: str | None = None
    model: str | None = None
    is_locked: bool | None = None
    lock_changed_at: datetime | None = None
    error_code: str | None = None
    rssi: int | None = None
    battery: int | None = None


@dataclass(frozen=True, slots=True)
class ReceivedMessage:
    """Raw message kept for the diagnostics download."""

    received_at: datetime
    topic: str
    payload: Any


class KaadasHub:
    """Track the locks of one Kaadas account and notify entities of changes.

    Entities subscribe through dispatcher signals:
    - signal_new_device: a lock was seen for the first time
    - signal_connection: the cloud connection went up or down
    - signal_device_update(device_id): the lock's state changed
    - signal_device_event(device_id): the lock reported an event for an entity

    The broker keeps a persistent session and replays queued messages right
    after each connect. Messages arriving within REPLAY_WINDOW of a connect
    may be replays: they are applied only if newer than the known state, and
    fire events only if younger than MAX_EVENT_AGE. Each replayed message
    extends the window, so a slowly drained queue is still recognised. Later
    messages are live and apply in arrival order regardless of the lock clock.
    """

    def __init__(self, hass: HomeAssistant, entry: KaadasConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.devices: dict[str, DeviceState] = {}
        # Cleared while unloading so no entities are added to closing platforms.
        self.discovery_enabled = True
        self.recent_messages: deque[ReceivedMessage] = deque(
            maxlen=RECENT_MESSAGE_LIMIT
        )
        self._device_id_by_lock_id: dict[str, str] = {}
        self._replay_until: datetime | None = None
        self._pending_events: list[tuple[str, LockEvent]] | None = []
        self._discovering_events: dict[str, list[LockEvent]] = {}
        self._client = KaadasMqttClient(
            hass,
            host=ENDPOINTS[Region(entry.data[CONF_REGION])].mqtt_host,
            uid=entry.data[CONF_UID],
            token=entry.data[CONF_TOKEN],
            on_message=self._handle_message,
            on_connection_change=self._handle_connection_change,
            on_auth_failure=self._handle_auth_failure,
        )

    @property
    def connected(self) -> bool:
        """Return whether the cloud connection is up."""
        return self._client.connected

    @property
    def signal_new_device(self) -> str:
        """Return the signal sent when a lock is seen for the first time."""
        return f"{DOMAIN}_{self.entry.entry_id}_new_device"

    @property
    def signal_connection(self) -> str:
        """Return the signal sent when the cloud connection changes."""
        return f"{DOMAIN}_{self.entry.entry_id}_connection"

    def signal_device_update(self, device_id: str) -> str:
        """Return the signal sent when a lock's state changes."""
        return f"{DOMAIN}_{self.entry.entry_id}_update_{device_id}"

    def signal_device_event(self, device_id: str) -> str:
        """Return the signal sent when a lock reports an event for an entity."""
        return f"{DOMAIN}_{self.entry.entry_id}_event_{device_id}"

    async def async_start(self) -> None:
        """Load known locks and connect to the cloud."""
        self._load_known_devices()
        await self._client.async_connect()

    async def async_stop(self) -> None:
        """Disconnect from the cloud."""
        await self._client.async_disconnect()

    @callback
    def async_start_event_delivery(self) -> None:
        """Deliver events held back until the event entities subscribed."""
        pending, self._pending_events = self._pending_events, None
        for device_id, message in pending or ():
            self._deliver_event(device_id, message)

    @callback
    def async_finish_device_discovery(self, device_id: str) -> None:
        """Deliver events held until a newly discovered lock's entities are added."""
        for message in self._discovering_events.pop(device_id, ()):
            self._deliver_event(device_id, message)

    @callback
    def async_restore_lock_state(
        self, device_id: str, is_locked: bool, changed_at: datetime | None
    ) -> None:
        """Merge the lock state saved before a restart.

        Messages replayed while connecting may already have set a state; the
        saved state wins only if it is newer.
        """
        state = self.devices.get(device_id)
        if state is None:
            return
        if state.is_locked is not None and (
            changed_at is None
            or state.lock_changed_at is None
            or changed_at <= state.lock_changed_at
        ):
            return
        state.is_locked = is_locked
        state.lock_changed_at = changed_at

    @callback
    def async_remove_device(self, device_id: str) -> None:
        """Forget a lock removed by the user."""
        self.devices.pop(device_id, None)
        self._discovering_events.pop(device_id, None)
        for lock_id, known_id in list(self._device_id_by_lock_id.items()):
            if known_id == device_id:
                del self._device_id_by_lock_id[lock_id]

    @callback
    def _load_known_devices(self) -> None:
        """Recreate locks seen before a restart so their entities exist at once."""
        registry = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(registry, self.entry.entry_id):
            for domain, device_id in device.identifiers:
                if domain != DOMAIN:
                    continue
                self.devices[device_id] = DeviceState(
                    device_id=device_id,
                    serial_number=device.serial_number,
                    name=device.name,
                    model=device.model,
                )

    @callback
    def _handle_message(self, topic: str, raw: bytes) -> None:
        received_at = dt_util.utcnow()
        payload = decode_payload(raw)
        self.recent_messages.append(
            ReceivedMessage(
                received_at=received_at,
                topic=topic,
                payload=raw.decode("utf-8", "replace") if payload is None else payload,
            )
        )

        metadata = parse_push_message(payload)
        if metadata is None or (device_id := self._resolve_device_id(metadata)) is None:
            return

        message = metadata if isinstance(metadata, KaadasMessage) else None
        state = self.devices.get(device_id)
        is_new = state is None
        if state is None:
            if message is None or not self.discovery_enabled:
                return
            state = self.devices[device_id] = DeviceState(device_id=device_id)

        if metadata.lock_id is not None:
            self._device_id_by_lock_id[metadata.lock_id] = device_id

        may_be_replay = (
            self._replay_until is not None and received_at <= self._replay_until
        )
        is_replay = may_be_replay and _age(metadata, received_at) > MAX_EVENT_AGE
        if is_replay:
            self._replay_until = received_at + REPLAY_WINDOW
        registry_fields = (state.serial_number, state.name, state.model)
        if metadata.lock_name is not None:
            state.name = metadata.lock_name
        if message is not None:
            _apply_message(state, message, received_at, may_be_replay)
        if is_new or registry_fields != (state.serial_number, state.name, state.model):
            self._update_device_registry(state)

        if is_new:
            self._discovering_events[device_id] = []
            async_dispatcher_send(self.hass, self.signal_new_device, device_id)
        elif isinstance(message, Lock | Unlock | LockStatus):
            async_dispatcher_send(self.hass, self.signal_device_update(device_id))

        if isinstance(message, LockEvent) and not is_replay:
            self._deliver_event(device_id, message)

    @callback
    def _deliver_event(self, device_id: str, message: LockEvent) -> None:
        if self._pending_events is not None:
            self._pending_events.append((device_id, message))
        elif (pending := self._discovering_events.get(device_id)) is not None:
            pending.append(message)
        else:
            async_dispatcher_send(
                self.hass, self.signal_device_event(device_id), message
            )

    @callback
    def _resolve_device_id(self, metadata: DeviceMetadata) -> str | None:
        """Return the device ID, falling back to one learned from a lock ID."""
        if metadata.device_id is not None:
            return metadata.device_id
        if metadata.lock_id is not None:
            return self._device_id_by_lock_id.get(metadata.lock_id)
        return None

    @callback
    def _update_device_registry(self, state: DeviceState) -> None:
        # Status reports carry no nickname; later unlock or lock events usually
        # do and rename the device. A name set by the user is kept separately by HA.
        fields: dict[str, Any] = {"name": state.name or f"Kaadas {state.device_id}"}
        if state.model is not None:
            fields["model"] = state.model
        if state.serial_number is not None:
            fields["serial_number"] = state.serial_number
        dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={(DOMAIN, state.device_id)},
            manufacturer=MANUFACTURER,
            **fields,
        )

    @callback
    def _handle_connection_change(self, connected: bool) -> None:
        if connected:
            self._replay_until = dt_util.utcnow() + REPLAY_WINDOW
            self._abort_reauth()
        async_dispatcher_send(self.hass, self.signal_connection)

    @callback
    def _handle_auth_failure(self) -> None:
        # The client keeps retrying, in case the refusals were temporary.
        self.entry.async_start_reauth(self.hass)

    @callback
    def _abort_reauth(self) -> None:
        """Withdraw a sign-in request once the broker accepts the token again."""
        for flow in self.entry.async_get_active_flows(self.hass, {SOURCE_REAUTH}):
            self.hass.config_entries.flow.async_abort(flow["flow_id"])


def _apply_message(
    state: DeviceState,
    message: KaadasMessage,
    received_at: datetime,
    may_be_replay: bool,
) -> None:
    """Fold one message into the lock's state."""
    match message:
        case LockStatus():
            if message.serial_number is not None:
                state.serial_number = message.serial_number
            if message.model is not None:
                state.model = message.model
            if message.error_code is not None:
                state.error_code = message.error_code
            if message.rssi is not None:
                state.rssi = message.rssi
            if message.battery is not None:
                state.battery = message.battery
        case Lock() | Unlock():
            # Timestamps have whole-second precision. Clamping to the receipt
            # time keeps a lock clock running ahead from making later operations
            # look old.
            received_second = received_at.replace(microsecond=0)
            changed_at = min(message.timestamp or received_second, received_second)
            if (
                may_be_replay
                and state.lock_changed_at is not None
                and changed_at < state.lock_changed_at
            ):
                return
            state.is_locked = isinstance(message, Lock)
            state.lock_changed_at = changed_at


def _age(message: DeviceMetadata, received_at: datetime) -> timedelta:
    """Return how long ago the lock sent the message; zero if unknown."""
    if message.timestamp is None:
        return timedelta(0)
    return received_at - message.timestamp
