# Kaadas Smart for Home Assistant

Unofficial Home Assistant integration for Kaadas smart locks. It receives
real-time push events from the Kaadas cloud. The integration is read-only.

The **Kaadas P30 Pro Max** was tested with wfevent. On kiot, unlock, lock and
doorbell events were confirmed on a **K70 SE**. On **Q20F Pro**, lock state,
unlock events (including `open_button`) and battery reporting were verified.

## Entities

Each lock is added as a device with these entities:

| Entity | Type | Description |
|---|---|---|
| Lock | Binary sensor | On when the lock is unlocked. The last known state is kept across restarts. |
| Unlock | Event | Fires on every unlock. The event type is the unlock method. Attributes include `method_code`, `user`, `user_id` and `credential` when reported. |
| Doorbell | Event | Fires with event type `ring` when the doorbell button on the lock is pressed. |
| Loitering | Event | Fires when the lock reports that someone has stayed in front of the door for a long time. |
| Low backup battery | Event | Fires when the lock reports a low backup battery. The event type is `low_backup_battery`. |
| Alarm | Event | Fires when the lock raises any other alarm; the `alarm_code` attribute holds the raw code. |
| Device problem | Binary sensor | Diagnostic. On when the lock reports an error code. |
| Battery | Sensor | Diagnostic. Reports the battery percentage when the lock sends a battery status report. |
| Wi-Fi signal | Sensor | Diagnostic, disabled by default. Updated from wfevent status reports. |

While Home Assistant is offline the Kaadas cloud queues the lock's messages
and delivers them on the next connection. Queued lock operations can update
the bolt state when their timestamps are newer than the saved state. During
replay, a notification sent more than 60 seconds earlier does not trigger an
event. The integration uses the lock's clock to estimate the message age, so
clock drift can affect which notifications fire during replay. After the replay
window closes, supported notifications trigger events as they arrive.

If the Kaadas cloud repeatedly rejects the session, Home Assistant asks you to
sign in again but keeps retrying in the background. If the rejection was
temporary, the request disappears once the connection is back.

A lock appears after its first supported push message. If that message lacks
a nickname, the device is named `Kaadas <ID>`. When the lock later reports a
nickname, Home Assistant updates the device name and retains the entity IDs.

A lock that is no longer used can be deleted from its device page. It is added
again if it reports later.

### Unlock methods

Both protocols recognize `fingerprint` (4), `face` (7), `mechanical_opening`
(9) and `open_button` (10). wfevent also recognizes `visitor` (8). On kiot,
code 8 falls under `other`. Unrecognized integer codes appear in
`method_code` with event type `other`. If the method is missing or invalid,
`method_code` is empty.

On the K70 SE, code 9 was confirmed as an inside handle opening with
`user_id` 100. The open button reported `user_id` 102. Both numbers are kept
as reported.

### Upgrading from an earlier version

When upgrading from a previous development build that still used the
Unlock attribute `event_source` and the event type `mechanical_key`,
update automations as follows.

- Use `method_code` in automations that read the Unlock event's `event_source`
  attribute.
- Replace `mechanical_key` with `mechanical_opening`. The former “Mechanical
  key” label was narrower than the observed inside handle behavior.
- Match loitering by its `loitering` event type. The entity no longer has the
  `motion` device class.
- If an older version reported kiot method 8 as `visitor`, update the automation
  to match `other` with `method_code` 8.

When upgrading from `196d189` or an earlier version that exposed alarm 16 on
the Alarm entity, also switch those automations to the Low backup battery
event.

### Automation example

An event entity also changes state when it becomes available again, for
example after a restart or a reconnect. Exclude those transitions with
`not_from`:

```yaml
triggers:
  - trigger: state
    entity_id: event.front_door_unlock
    not_from:
      - unavailable
      - unknown
conditions:
  - condition: state
    entity_id: event.front_door_unlock
    attribute: event_type
    state: fingerprint
actions:
  - action: notify.mobile_app_phone
    data:
      message: "{{ state_attr('event.front_door_unlock', 'user') }} is home"
```

## Requirements

- Home Assistant 2025.3 or later.
- A Kaadas Smart account dedicated to Home Assistant. Share the lock with it
  from the Kaadas app. When Home Assistant and the Kaadas app use the same
  account, they may disconnect each other.

## Installation

### HACS

1. Add `https://github.com/alexlee728/ha-kaadas` as a custom **Integration** repository.
2. Install **Kaadas Smart**.
3. Restart Home Assistant.
4. Go to **Settings → Devices & services → Add Integration** and search for **Kaadas Smart**.

### Manual

Copy `custom_components/kaadas` to your Home Assistant `custom_components`
directory, then restart Home Assistant.

## Reporting an unsupported lock

Go to **Settings → Devices & services → Kaadas Smart**, open the menu of the
account entry and select **Download diagnostics**. The file contains recent
push messages, with known account credentials, device identifiers, Wi-Fi
details, MAC addresses, lock names, user and credential names, and signed
snapshot URLs redacted. Unknown kiot properties can still carry sensitive
values. Review the file before attaching it to an issue.

## Development

```bash
pip install -r requirements_test.txt
ruff check . && ruff format --check .
pytest
```

## Disclaimer

This is an unofficial community integration and is not affiliated with or
endorsed by Kaadas.

## License

MIT
