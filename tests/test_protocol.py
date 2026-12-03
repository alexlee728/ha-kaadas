"""Tests for Kaadas push message parsing."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from custom_components.kaadas.protocol import (
    Alarm,
    DeviceMetadata,
    Doorbell,
    KaadasMessage,
    Lock,
    LockStatus,
    Loitering,
    LowBackupBattery,
    Unlock,
    _to_int,
    decode_payload,
    parse_message,
    parse_push_message,
)

from .conftest import (
    LOCK_BODY_ID,
    WIFI_ID,
    alarm,
    kiot_event,
    lock_event,
    lock_info,
    record,
)


def test_parse_wfevent_status() -> None:
    """A status report carries identity, model, error code and signal strength."""
    payload = lock_info()
    message = parse_message(payload)

    assert isinstance(message, LockStatus)
    assert message.device_id == WIFI_ID
    assert message.lock_id == LOCK_BODY_ID
    assert message.serial_number == WIFI_ID
    assert message.lock_name is None
    assert message.model == "K3AWE"
    assert message.error_code == "00000000"
    assert message.rssi == -60
    assert message.timestamp == datetime.fromtimestamp(
        int(payload["timestamp"]), tz=UTC
    )


def test_parse_partial_status() -> None:
    """A single valid field is enough to report status."""
    message = parse_message(lock_event("lockInf", {"RSSI": -60, "lockModel": []}))

    assert isinstance(message, LockStatus)
    assert message.rssi == -60
    assert message.model is None


def test_parse_wfevent_unlock() -> None:
    """An unlock record carries identity and credential information."""
    moment = datetime(2026, 9, 25, 8, 0, tzinfo=UTC)
    message = parse_message(
        record(
            2,
            4,
            userNickName="Alex",
            pwdNickName="Right thumb",
            user_id=3,
            timestamp=moment,
        )
    )

    assert isinstance(message, Unlock)
    assert message.method == "fingerprint"
    assert message.method_code == 4
    assert message.user_name == "Alex"
    assert message.credential_name == "Right thumb"
    assert message.user_id == 3
    assert message.timestamp == moment


def test_parse_wfevent_lock() -> None:
    """Only the lock opcode with source 0 reports a thrown bolt."""
    assert isinstance(parse_message(record(1, 0, user_id=255)), Lock)
    assert isinstance(
        parse_message(lock_event("record", {"eventCode": "1", "eventSource": "0"})),
        Lock,
    )
    assert parse_message(record(1, 3)) is None


def test_unrecognized_record_metadata() -> None:
    """An unrecognized record only exposes its device metadata."""
    moment = datetime(2026, 9, 25, 8, 0, tzinfo=UTC)
    payload = record(1, 3, timestamp=moment, lockId=LOCK_BODY_ID, lockNickname="Entry")

    assert parse_message(payload) is None
    assert parse_push_message(payload) == DeviceMetadata(
        device_id=WIFI_ID, lock_id=LOCK_BODY_ID, lock_name="Entry", timestamp=moment
    )


@pytest.mark.parametrize(
    ("event_code", "event_source"),
    [
        (True, False),
        (1.0, 0),
        (2.5, 4),
        (1, False),
        (1, 0.0),
        (1, "bad"),
        (1, None),
        (3, False),
    ],
)
def test_wfevent_invalid_operation_codes(
    event_code: object, event_source: object
) -> None:
    """Malformed non-unlock records provide no device metadata."""
    params = {"eventCode": event_code}
    if event_source is not None:
        params["eventSource"] = event_source
    payload = lock_event("record", params)

    assert parse_message(payload) is None
    assert parse_push_message(payload) is None


@pytest.mark.parametrize(
    ("method_code", "method"),
    [
        (4, "fingerprint"),
        (7, "face"),
        (8, "visitor"),
        (9, "mechanical_opening"),
        (10, "open_button"),
        (99, "other"),
    ],
)
def test_wfevent_unlock_methods(method_code: int, method: str) -> None:
    """Preserve the integer method code, including unrecognized codes."""
    message = parse_message(record(2, method_code))
    assert isinstance(message, Unlock)
    assert (message.method, message.method_code) == (method, method_code)


@pytest.mark.parametrize("method", [None, True, 4.5, "unknown"])
def test_wfevent_unlock_without_valid_method(method: object) -> None:
    """A missing or illegal method does not discard a valid unlock."""
    params = {"eventCode": "2", "userID": "100"}
    if method is not None:
        params["eventSource"] = method
    message = parse_message(
        lock_event(
            "record",
            params,
            userNickName="Alex",
            pwdNickName="Credential",
            timestamp=datetime(2026, 9, 25, 8, 0, tzinfo=UTC),
        )
    )

    assert isinstance(message, Unlock)
    assert (message.method, message.method_code) == ("other", None)
    assert message.user_id == 100
    assert message.user_name == "Alex"
    assert message.credential_name == "Credential"
    assert message.timestamp == datetime(2026, 9, 25, 8, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("alarm_code", "message_type"),
    [(16, LowBackupBattery), (96, Doorbell), (112, Loitering), (1, Alarm)],
)
def test_wfevent_alarm_notifications(
    alarm_code: int, message_type: type[KaadasMessage]
) -> None:
    """Recognized alarm codes produce dedicated notifications."""
    message = parse_message(alarm(alarm_code))

    assert isinstance(message, message_type)
    if isinstance(message, Alarm):
        assert message.alarm_code == alarm_code
    else:
        assert not hasattr(message, "alarm_code")


def test_device_id_falls_back_to_serial_number() -> None:
    """Messages without wfId use the serial number in the parameters."""
    payload = lock_event("alarm", {"alarmCode": "96", "sn": "SN1"})
    del payload["wfId"]

    message = parse_message(payload)
    assert isinstance(message, Doorbell)
    assert message.device_id == "SN1"


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "text",
        {"msgtype": "reply", "func": "wfevent"},
        {"msgtype": "event", "func": "other"},
        {"msgtype": "event", "func": "wfevent", "eventtype": "unknown"},
    ],
)
def test_ignores_unrelated_payloads(payload: object) -> None:
    """Unrelated payloads provide no event or device metadata."""
    assert parse_push_message(payload) is None


@pytest.mark.parametrize(
    ("event_type", "params"),
    [
        ("record", "not a dict"),
        ("alarm", []),
        ("lockInf", None),
        ("lockInf", {}),
        ("lockInf", {"RSSI": 2.5, "lockModel": [], "devErrCode": False}),
        ("alarm", {}),
        ("alarm", {"alarmCode": True}),
        ("alarm", {"alarmCode": 96.5}),
        ("alarm", {"alarmCode": "1.0"}),
    ],
)
def test_malformed_wfevent_payload(event_type: str, params: object) -> None:
    """Malformed reports cannot produce metadata or semantic messages."""
    assert parse_push_message(lock_event(event_type, params)) is None


def test_decode_payload() -> None:
    """Invalid JSON or encoding decodes to None."""
    assert decode_payload(b'{"a": 1}') == {"a": 1}
    assert decode_payload(b"not json") is None
    assert decode_payload(b"\xff\xfe") is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, None),
        (False, None),
        (0, 0),
        (42, 42),
        ("-60", -60),
        ("1795098018", 1795098018),
        (2.5, None),
        (2.0, None),
        ("2.0", None),
        (" 2", None),
        ("1_000", None),
        ("٢", None),
    ],
)
def test_to_int(value: object, expected: int | None) -> None:
    """Only integers and strict decimal integer strings are accepted."""
    assert _to_int(value) == expected


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], 1795098018),
        ([{"value": None}], 1795098018),
        ([{"value": True}], 1795098018),
        ([{"value": "bad"}], 1795098018),
        ([{"value": float("inf")}], 1795098018),
        ([{"value": 10**30}], 1795098018),
        ([{"value": 0}], 0),
        ([{"value": "1795098023"}], 1795098023),
    ],
)
def test_kiot_event_timestamp(args: list[Any], expected: int) -> None:
    """Use the envelope time if the first argument has no valid time."""
    message = parse_message(kiot_event("e_unlock", args))

    assert isinstance(message, Unlock)
    assert message.timestamp == datetime.fromtimestamp(expected, tz=UTC)


def test_kiot_unlock_preserves_argument_positions() -> None:
    """An invalid timestamp argument does not shift later arguments."""
    payload = kiot_event("e_unlock", ["bad", {"value": 10}, {"value": 102}])

    message = parse_message(payload)

    assert isinstance(message, Unlock)
    assert message.timestamp == datetime.fromtimestamp(payload["time"], tz=UTC)
    assert message.method == "open_button"
    assert message.user_id == 102


@pytest.mark.parametrize(
    ("method_code", "method", "user_id"),
    [
        (4, "fingerprint", 0),
        (7, "face", 0),
        (8, "other", 0),
        (9, "mechanical_opening", 100),
        (10, "open_button", 102),
        (99, "other", 0),
    ],
)
def test_kiot_unlock_methods(method_code: int, method: str, user_id: int) -> None:
    """Use the observed kiot method mappings and keep the reported user ID."""
    message = parse_message(
        kiot_event(
            "e_unlock",
            [
                {"name": "timestamp", "value": 1795098018, "service": "lock_service"},
                {"name": "method", "value": method_code, "service": "lock_service"},
                {"name": "user_id", "value": user_id, "service": "lock_service"},
            ],
        )
    )

    assert isinstance(message, Unlock)
    assert (message.method, message.method_code) == (method, method_code)
    assert message.user_id == user_id
    assert message.device_id == WIFI_ID


@pytest.mark.parametrize("method_arg", [{}, {"value": True}, {"value": 4.0}, "bad"])
def test_kiot_unlock_without_valid_method(method_arg: object) -> None:
    """An invalid method leaves a usable unlock with metadata from other slots."""
    message = parse_message(
        kiot_event("e_unlock", [{"value": 1795098023}, method_arg, {"value": 102}])
    )

    assert isinstance(message, Unlock)
    assert (message.method, message.method_code) == ("other", None)
    assert message.user_id == 102
    assert message.timestamp == datetime.fromtimestamp(1795098023, tz=UTC)


def test_parse_kiot_lock() -> None:
    """The second lock argument does not become part of the operation."""
    message = parse_message(
        kiot_event("e_lock", [{"value": 1795098023}, {"value": 255}])
    )

    assert message == Lock(
        device_id=WIFI_ID,
        lock_id=None,
        lock_name=None,
        timestamp=datetime.fromtimestamp(1795098023, tz=UTC),
    )


@pytest.mark.parametrize("service", ["lock_service", "doorbell_service", None])
def test_parse_kiot_doorbell(service: str | None) -> None:
    """Identify a doorbell press by event name regardless of service."""
    payload = kiot_event("e_doorbell", [{"value": 1795098023}])
    if service is None:
        del payload["body"]["service"]
    else:
        payload["body"]["service"] = service

    message = parse_message(payload)

    assert isinstance(message, Doorbell)
    assert not hasattr(message, "alarm_code")
    assert message.timestamp == datetime.fromtimestamp(1795098023, tz=UTC)


def test_parse_kiot_battery() -> None:
    """Read only the captured battery service data."""
    payload = {
        "cmd": "report",
        "time": "1795098021",
        "msg_id": 17,
        "body": {
            "properties": [
                {
                    "name": "battery",
                    "service": "battery_service",
                    "value": [
                        [{"value": 1}, {"value": 42}, {"value": 0}, {"value": 0}]
                    ],
                },
            ]
        },
        "did": WIFI_ID,
    }

    message = parse_message(payload)

    assert isinstance(message, LockStatus)
    assert message.battery == 42
    assert message.rssi is None
    assert message.device_id == WIFI_ID
    assert message.timestamp == datetime.fromtimestamp(1795098021, tz=UTC)


@pytest.mark.parametrize(
    "payload",
    [
        {"cmd": "event", "body": {}},
        {"cmd": "event", "did": False, "body": {}},
        {"cmd": "event", "did": " ", "body": {}},
        {"cmd": "event", "did": WIFI_ID, "body": None},
        {"cmd": "event", "did": WIFI_ID, "body": []},
        {"cmd": None, "did": WIFI_ID, "body": {}},
        {"cmd": "", "did": WIFI_ID, "body": {}},
        {"cmd": " \t", "did": WIFI_ID, "body": {}},
        {"cmd": True, "did": WIFI_ID, "body": {}},
        {"cmd": 1, "did": WIFI_ID, "body": {}},
        {"cmd": [], "did": WIFI_ID, "body": {}},
        {"cmd": {}, "did": WIFI_ID, "body": {}},
    ],
)
def test_malformed_kiot_envelope(payload: object) -> None:
    """Metadata requires a non-blank command, device ID, and dictionary body."""
    assert parse_message(payload) is None
    assert parse_push_message(payload) is None


@pytest.mark.parametrize(
    "body",
    [
        {"event": "e_unlock", "service": "lock_service", "args": {}},
        {"event": "e_lock", "service": "lock_service", "args": None},
        {"event": "e_doorbell", "args": "bad"},
    ],
)
def test_malformed_kiot_event_args(body: dict[str, Any]) -> None:
    """Mapped events require list arguments when args is present."""
    payload = {"cmd": "event", "did": WIFI_ID, "body": body, "time": 1795098018}

    assert parse_message(payload) is None
    assert parse_push_message(payload) is None


@pytest.mark.parametrize(
    ("cmd", "body"),
    [
        ("event", {"event": "e_unlock", "args": []}),
        (
            "event",
            {
                "event": "e_loitering",
                "service": "lock_service",
                "args": [{"value": 1795098023}],
            },
        ),
        ("report", {"properties": [{"service": "battery_service", "value": []}]}),
        (
            "report",
            {
                "properties": [
                    {"name": "RSSI", "value": -60},
                    {"name": "firmware", "value": "1.2"},
                ]
            },
        ),
        ("action", {"action": "a_get_records_data", "service": "lock_service"}),
        ("action", {"action": "a_distribute_cloud_storage_url"}),
    ],
)
def test_unmapped_kiot_message_metadata(cmd: str, body: object) -> None:
    """An unmapped kiot message keeps the device ID and envelope time."""
    payload = {"cmd": cmd, "did": f" {WIFI_ID} ", "body": body, "time": 1795098018}

    assert parse_message(payload) is None
    assert parse_push_message(payload) == DeviceMetadata(
        device_id=WIFI_ID,
        lock_id=None,
        lock_name=None,
        timestamp=datetime.fromtimestamp(1795098018, tz=UTC),
    )
