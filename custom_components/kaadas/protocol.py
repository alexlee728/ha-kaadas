"""Decode Kaadas MQTT push messages into protocol-independent lock events."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import json
import re
from typing import Any

TOPIC_RPC_REPLY = "/{uid}/rpc/reply"
TOPIC_APP_DOWN = "/kiot/{uid}/app/down"

NO_ERROR_CODE = "00000000"

_KIOT_UNLOCK_METHODS = {
    4: "fingerprint",
    7: "face",
    9: "mechanical_opening",
    10: "open_button",
}
_WFEVENT_UNLOCK_METHODS = {**_KIOT_UNLOCK_METHODS, 8: "visitor"}
_DECIMAL_INTEGER = re.compile(r"[+-]?[0-9]+")


@dataclass(frozen=True, slots=True, kw_only=True)
class DeviceMetadata:
    """Identity and timestamp shared by notifications and status reports."""

    device_id: str | None
    lock_id: str | None
    lock_name: str | None
    timestamp: datetime | None


@dataclass(frozen=True, slots=True, kw_only=True)
class KaadasMessage(DeviceMetadata):
    """Base of messages that report a known operation, status or notification."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Unlock(KaadasMessage):
    """The bolt was retracted."""

    method: str
    method_code: int | None
    user_id: int | None = None
    user_name: str | None = None
    credential_name: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Lock(KaadasMessage):
    """The bolt was thrown."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Doorbell(KaadasMessage):
    """The doorbell was pressed."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Loitering(KaadasMessage):
    """Someone stayed in front of the door for a long time."""


@dataclass(frozen=True, slots=True, kw_only=True)
class LowBackupBattery(KaadasMessage):
    """The lock reported a low backup battery."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Alarm(KaadasMessage):
    """A wfevent alarm without a dedicated notification type."""

    alarm_code: int


@dataclass(frozen=True, slots=True, kw_only=True)
class LockStatus(KaadasMessage):
    """A partial report of the lock's identity and status."""

    serial_number: str | None = None
    model: str | None = None
    error_code: str | None = None
    rssi: int | None = None
    battery: int | None = None


LockEvent = Unlock | Doorbell | Loitering | LowBackupBattery | Alarm

_WFEVENT_NOTIFICATIONS = {
    # Alarm 16 matched the official app's "小电池电量低" (low backup battery)
    # prompt on the front-door lock on 2026-11-21 at 18:16:34 Singapore time.
    16: LowBackupBattery,
    96: Doorbell,
    112: Loitering,
}


def decode_payload(raw: bytes) -> Any | None:
    """Decode a raw MQTT payload as JSON, returning None when it is not."""
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def parse_message(payload: Any) -> KaadasMessage | None:
    """Return a semantic message, omitting records with only device metadata."""
    parsed = parse_push_message(payload)
    return parsed if isinstance(parsed, KaadasMessage) else None


def parse_push_message(payload: Any) -> DeviceMetadata | None:
    """Decode a push payload, keeping metadata from unrecognized records."""
    if not isinstance(payload, dict):
        return None
    if payload.get("msgtype") == "event" and payload.get("func") == "wfevent":
        return _parse_wfevent_message(payload)
    if "cmd" in payload and "did" in payload:
        return _parse_kiot_message(payload)
    return None


def _parse_wfevent_message(payload: dict[str, Any]) -> DeviceMetadata | None:
    """Parse a wfevent push message."""
    params = payload.get("eventparams")
    if not isinstance(params, dict):
        return None

    # Status reports use the lock body ID as lockId. Other messages may use
    # the Wi-Fi module ID instead.
    common = {
        "device_id": _to_str(payload.get("wfId")) or _to_str(params.get("sn")),
        "lock_id": _to_str(payload.get("lockId")),
        "lock_name": _to_str(payload.get("lockNickname")),
        "timestamp": _to_datetime(payload.get("timestamp")),
    }

    match payload.get("eventtype"):
        case "lockInf":
            status = LockStatus(
                **common,
                serial_number=_to_str(params.get("sn")),
                model=_to_str(params.get("lockModel")),
                error_code=_to_str(params.get("devErrCode")),
                rssi=_to_int(params.get("RSSI")),
            )
            if any(
                value is not None
                for value in (
                    status.serial_number,
                    status.model,
                    status.error_code,
                    status.rssi,
                )
            ):
                return status
        case "record":
            event_code = _to_int(params.get("eventCode"))
            event_source = _to_int(params.get("eventSource"))
            if event_code == 2:
                return Unlock(
                    **common,
                    method=_WFEVENT_UNLOCK_METHODS.get(event_source, "other"),
                    method_code=event_source,
                    user_id=_to_int(params.get("userID")),
                    user_name=_to_str(payload.get("userNickName")),
                    credential_name=_to_str(payload.get("pwdNickName")),
                )
            if event_code is not None and event_source is not None:
                message_type = (
                    Lock if event_code == 1 and event_source == 0 else DeviceMetadata
                )
                return message_type(**common)
        case "alarm":
            alarm_code = _to_int(params.get("alarmCode"))
            if alarm_code is not None:
                notification = _WFEVENT_NOTIFICATIONS.get(alarm_code)
                return (
                    notification(**common)
                    if notification is not None
                    else Alarm(**common, alarm_code=alarm_code)
                )
    return None


def _parse_kiot_message(payload: dict[str, Any]) -> DeviceMetadata | None:
    """Parse a kiot push message."""
    cmd = payload.get("cmd")
    device_id = _to_str(payload.get("did"))
    body = payload.get("body")
    if (
        not isinstance(cmd, str)
        or not cmd.strip()
        or device_id is None
        or not isinstance(body, dict)
    ):
        return None

    common = {
        "device_id": device_id,
        "lock_id": None,
        "lock_name": None,
        "timestamp": _to_datetime(payload.get("time")),
    }
    if cmd == "report":
        battery = _battery_level(body.get("properties"))
        if battery is not None:
            return LockStatus(**common, battery=battery)

    event = body.get("event")
    if (
        cmd != "event"
        or event not in ("e_unlock", "e_lock", "e_doorbell")
        or (event != "e_doorbell" and body.get("service") != "lock_service")
    ):
        return DeviceMetadata(**common)

    args = body.get("args", [])
    if not isinstance(args, list):
        return None

    # Unlock arguments are positional: timestamp, method and user ID.
    # Lock and doorbell only use the timestamp.
    common["timestamp"] = _to_datetime(_kiot_arg(args, 0)) or common["timestamp"]
    if event == "e_unlock":
        method_code = _kiot_arg(args, 1)
        return Unlock(
            **common,
            method=_KIOT_UNLOCK_METHODS.get(method_code, "other"),
            method_code=method_code,
            user_id=_kiot_arg(args, 2),
        )
    return (Lock if event == "e_lock" else Doorbell)(**common)


def _kiot_arg(args: list[Any], index: int) -> int | None:
    """Read one positional argument without shifting malformed entries."""
    if index < len(args) and isinstance(arg := args[index], dict):
        return _to_int(arg.get("value"))
    return None


def _battery_level(properties: Any) -> int | None:
    """Read the percentage from the second cell of a battery_service row."""
    if isinstance(properties, list):
        for prop in properties:
            if not isinstance(prop, dict) or prop.get("service") != "battery_service":
                continue
            rows = prop.get("value")
            if not isinstance(rows, list) or not rows:
                continue
            cells = rows[0]
            if isinstance(cells, list) and (battery := _kiot_arg(cells, 1)) is not None:
                return battery
    return None


def _to_str(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    return str(value) if type(value) is int else None


def _to_int(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and _DECIMAL_INTEGER.fullmatch(value):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _to_datetime(value: Any) -> datetime | None:
    seconds = _to_int(value)
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None
