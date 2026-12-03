"""Diagnostics for Kaadas Smart.

The download includes recent raw push messages so that event codes of lock
models not yet supported can be identified. Users attach it to public issues,
so account, device and person identifiers and signed snapshots are removed.
"""

from __future__ import annotations

from dataclasses import asdict
import json
import re
from typing import Any
from urllib.parse import parse_qsl

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_ACCOUNT, CONF_TOKEN, CONF_UID
from .hub import KaadasConfigEntry

SNAPSHOT_ACTION = "a_distribute_cloud_storage_url"
SNAPSHOT_URL_FIELDS = {"args", "url", "value"}
LABEL_LIST_FIELDS = {"args", "properties"}
# Apostrophes can occur inside a URL or delimit consecutive quoted links.
HTTP_URL = re.compile(r"""https?://(?:[^\s"'<>\\]|'(?![,;]?'?https?://))+""", re.I)
SIGNATURE_QUERY_KEYS = {
    "sig",
    "q-signature",
    "x-amz-signature",
    "x-goog-signature",
    "x-oss-signature",
}
GENERIC_SIGNATURE_QUERY_KEYS = {"sign", "signature"}
DESCRIPTIVE_QUERY_VALUE = re.compile(r"[a-z]{1,12}|[a-z]+(?:-[a-z]{2,})+")
HEX_SIGNATURE = re.compile(r"[a-f0-9]{8,}(?:-[a-f0-9]{8,})*", re.IGNORECASE)

TO_REDACT = {
    # Config entry
    CONF_ACCOUNT,
    CONF_TOKEN,
    CONF_UID,
    # Device state
    "device_id",
    "serial_number",
    "name",
    # Push messages
    "wfId",
    "did",
    "lockId",
    "sn",
    "lockNickname",
    "userNickName",
    "pwdNickName",
    "wifiSSID",
    "BISSID",
    "mac",
}

# The account UID also appears in topics and possibly other fields. Shorter
# secrets would match unrelated text such as timestamps.
MIN_SECRET_LENGTH = 6


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: KaadasConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    hub = entry.runtime_data
    data = {
        "entry": async_redact_data(entry.data, TO_REDACT),
        "connected": hub.connected,
        "devices": async_redact_data(
            [asdict(state) for state in hub.devices.values()], TO_REDACT
        ),
        "recent_messages": [
            {
                "received_at": message.received_at.isoformat(),
                "topic": message.topic,
                "payload": _redact_snapshot_action(message.payload),
            }
            for message in hub.recent_messages
        ],
    }
    return _replace_secret(data, entry.data[CONF_UID], REDACTED)


def _redact_snapshot_action(
    payload: Any,
    *,
    snapshot: bool = False,
    credential: bool = False,
    labeled_entry: bool = False,
) -> Any:
    """Redact push message secrets while preserving argument and property labels."""
    snapshot = snapshot or credential
    if isinstance(payload, dict):
        label = payload.get("name")
        named_snapshot = label == SNAPSHOT_ACTION
        keep_label = labeled_entry or named_snapshot
        sensitive_value = keep_label and isinstance(label, str) and label in TO_REDACT
        snapshot = (
            snapshot or named_snapshot or payload.get("action") == SNAPSHOT_ACTION
        )
        redacted = {}
        suffix = 1
        for key, value in payload.items():
            redacted_key = _redact_snapshot_urls(key)
            if redacted_key != key:
                placeholder = redacted_key
                while redacted_key in payload or redacted_key in redacted:
                    redacted_key = f"{placeholder}_{suffix}"
                    suffix += 1
            if (
                (key in TO_REDACT and (key != "name" or not keep_label))
                or (sensitive_value and key == "value")
                or (
                    snapshot
                    and key.lower()
                    in (SIGNATURE_QUERY_KEYS | GENERIC_SIGNATURE_QUERY_KEYS)
                )
            ):
                redacted[redacted_key] = REDACTED
                continue
            redacted[redacted_key] = _redact_snapshot_action(
                value,
                snapshot=snapshot and key in SNAPSHOT_URL_FIELDS,
                credential=key == SNAPSHOT_ACTION
                or (named_snapshot and key == "value"),
                labeled_entry=key in LABEL_LIST_FIELDS
                or (labeled_entry and key == "value" and isinstance(value, list)),
            )
        return redacted
    if isinstance(payload, list):
        return [
            _redact_snapshot_action(
                value, snapshot=snapshot, labeled_entry=labeled_entry
            )
            for value in payload
        ]
    if isinstance(payload, str):
        return _redact_snapshot_text(
            payload,
            snapshot=snapshot,
            credential=credential,
            labeled_entry=labeled_entry,
        )
    return payload


def _redact_snapshot_text(
    payload: str, *, snapshot: bool, credential: bool, labeled_entry: bool
) -> str:
    """Redact signed URLs in text and walk JSON containers encoded as text."""
    if payload.lstrip().startswith(("{", "[", '"')):
        try:
            decoded = json.loads(payload)
            redacted = _redact_snapshot_action(
                decoded,
                snapshot=snapshot,
                credential=credential,
                labeled_entry=labeled_entry,
            )
        except (ValueError, RecursionError):
            pass
        else:
            if redacted == REDACTED:
                return REDACTED
            return payload if redacted == decoded else json.dumps(redacted)
    if credential:
        return REDACTED
    return _redact_snapshot_urls(payload, snapshot=snapshot)


def _redact_snapshot_urls(text: str, *, snapshot: bool = False) -> str:
    """Replace signed URLs while preserving surrounding text and punctuation."""

    def replace_url(match: re.Match[str]) -> str:
        candidate = match[0]
        url = candidate.rstrip("'.,;:!?)]}")
        if snapshot or _has_signature(url):
            return REDACTED + candidate[len(url) :]
        return candidate

    return HTTP_URL.sub(replace_url, text)


def _has_signature(url: str) -> bool:
    """Identify signing parameters on URLs outside known snapshot arguments."""
    query = url.partition("#")[0].partition("?")[2]
    for key, value in parse_qsl(query, keep_blank_values=True):
        query_key = key.lower()
        if query_key in SIGNATURE_QUERY_KEYS:
            return True
        if query_key not in GENERIC_SIGNATURE_QUERY_KEYS:
            continue
        if HEX_SIGNATURE.fullmatch(value):
            return True
        # Help links use these keys with short words or hyphenated phrases.
        if DESCRIPTIVE_QUERY_VALUE.fullmatch(value):
            continue
        if query_key == "signature" or len(value) >= 16:
            return True
    return False


def _replace_secret(data: Any, secret: str, replacement: str) -> Any:
    """Replace a secret wherever it appears, including inside strings."""
    if isinstance(data, str | int) and not isinstance(data, bool):
        if str(data) == secret:
            return replacement
        if isinstance(data, str) and len(secret) >= MIN_SECRET_LENGTH:
            return data.replace(secret, replacement)
        return data
    if isinstance(data, dict):
        return {
            key: _replace_secret(value, secret, replacement)
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [_replace_secret(value, secret, replacement) for value in data]
    return data
