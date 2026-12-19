# petnetizen-feeder

Python BLE library for controlling **Pet Netizen / CloudPets / Du** smart feeders and pet toys
without any cloud account or app pairing. Used by the
[netizen_ble](https://github.com/lorek123/netizen_ble) Home Assistant integration.

## Supported devices

| BLE name prefix | Kind | Status |
|---|---|---|
| `Du-W10B`, `Du-W11B`, `Du-W12B`, `Du-W15B`, `Du-F03B`, `Du-F06`, `Du-F08B`, `Du-F09B`, `Du-F16B` | Feeder | Supported (tested on a Du-W11B) |
| `DU-PD01` | Treat dispenser | Feeding and schedule as a feeder; the treat-training commands are not implemented |
| `Du-TC02` | Laser cat teaser (toy) | Toy settings (untested on hardware) |
| `DU-F14B`, `DU-CP01B` | Feeder, ball toy | **Not supported**: they use another frame format and command table; `connect()` raises `FeederUnsupportedError` |
| `JK*`, `ALI*` | Feeder | Different service UUIDs (untested) |

## Installation

```bash
pip install petnetizen-feeder
# or
uv add petnetizen-feeder
```

## Quick start

```python
import asyncio
from petnetizen_feeder import FeederDevice, FeedSchedule, Weekday

async def main():
    feeder = FeederDevice("E6:C0:07:09:A3:D3")
    await feeder.connect()

    await feeder.feed(portions=2)

    await feeder.set_schedule([
        FeedSchedule(weekdays=Weekday.ALL_DAYS, time="08:00", portions=1, enabled=True),
        FeedSchedule(weekdays=Weekday.WEEKDAYS, time="18:00", portions=2, enabled=True),
    ])

    await feeder.disconnect()

asyncio.run(main())
```

## Discovery

```python
from petnetizen_feeder import discover_feeders, FeederDevice

async def main():
    # Returns [(address, name, device_type), ...]
    devices = await discover_feeders(timeout=10.0)
    if not devices:
        print("No devices found")
        return

    address, name, device_type = devices[0]
    print(f"{name} @ {address} ({device_type})")

    feeder = FeederDevice(address, device_type=device_type)
    await feeder.connect()
    info = await feeder.get_device_info()
    print(info)  # {"device_name": "...", "device_version": "..."}, or None if no answer
    await feeder.disconnect()
```

`device_type` values: `"standard"`, `"jk"`, `"ali"`, `"tc02"` (`"f14b"` and `"cp01b"` are refused).
Use `detect_device_type(advertised_name)` when you only have the name.

## API reference

**Conventions.** Getters return `None` for anything the feeder did not report, never a guessed
default (an unanswered schedule query is `None`, not `[]`). Setters raise `FeederError` (a
`RuntimeError`) when the command could not be sent: `FeederNotConnectedError` without a link,
`FeederWriteError` when the write failed. They return `False` only when the feeder answered
that it refused the change, and validate their arguments (`ValueError`) before sending.
Logging is at DEBUG level apart from real problems; `last_error` says why a connection failed.

### `discover_feeders(timeout=10.0)`

BLE scan returning `[(address, name, device_type)]`. Recognises devices by name prefix
(`Du-`/`DU-`, `JK`, `ALI`).

### `FeederDevice(address, verification_code="00000000", device_type=None, connection_factory=None, clock=None)`

Main device controller.

- `device_type`: see above; defaults to `"standard"`.
- `connection_factory`: async callable returning a connected `BleakClient` (Home Assistant
  passes one built on `establish_connection`); reconnects use it instead of a raw client.
- `clock`: callable returning local time for the feeder clock (default `datetime.now`).

#### Connection

| Member | Returns | Notes |
|---|---|---|
| `connect(ble_client=None)` | `bool` | Up to 3 attempts; returns only once the link has stayed up for ~1 s |
| `reconnect(ble_client=None)` | `bool` | One attempt, e.g. with a fresh client |
| `disconnect()` | — | |
| `ensure_connected()` | `bool` | Reconnects if dropped (up to 3 attempts) |
| `is_connected`, `connected_at`, `device_type` | | Properties |
| `last_error` | `str \| None` | Why the last connection attempt failed |
| `verification_rejected` | `bool` | The feeder refused the verification code |
| `disconnected_callback` | — | Pass to `establish_connection(..., disconnected_callback=...)` so link drops are logged with their exact time |

**Connection behaviour (Du-W11B, fw 110):** session setup enables notifications, then
sends the verification code (same order as the Android app, so the `EB 06 01 01` verdict
is visible). The feeder drops links that never send the code within ~4–5 s; an
authenticated link stays up for minutes even when idle. Setup waits until ~1 s after
link-up before reporting success and retries if the link died. A failed attempt closes
its link, so it never holds the feeder's single connection (or a proxy slot). Concurrent
`connect()` calls share one link.

**Polling:** queries return as soon as the feeder replies. State the feeder pushes after
verification (feeding status, fault, child lock, prompt sound, power, LED, auto-lock) is
served for 30 s without a query. A query the firmware leaves unanswered twice in a row is
not re-sent for 10 minutes, even across reconnects.

**Writes:** on/off settings count as refused (`False`) when the feeder echoes a different
value; a setting the firmware does not echo counts as sent. If the link drops while a
request waits for its reply, the request raises `FeederNotConnectedError`.

**Frames:** notifications are reassembled into frames and every frame is checked (header,
length byte, footer, value ranges) before it is decoded; invalid frames are dropped, and
reassembly resynchronizes on the next frame header after junk. A feed record with an
impossible date is skipped; the rest of its frame is kept.

Tested through an ESPHome Bluetooth proxy running ESPHome 2026.10.0.

#### Reading everything at once

| Method | Returns | Notes |
|---|---|---|
| `refresh(features=None)` | `FeederState` | Connects once (raises `FeederNotConnectedError` if it cannot), then reads what the model supports; pass `model_features(name)` |

`FeederState` fields (all `None` when unknown): `device_name`, `firmware`, `schedule`
(`list[ScheduleSlot]`), `child_lock`, `prompt_sound`, `led`, `auto_lock`, `atmosphere_light`,
`long_ring`, `fault` (`FaultFlags`), `feeding_status` (`FeedingStatus`), `power_source`
(`PowerSource`), `do_not_disturb` (`DndSettings`), `last_feed` (`FeedRecord`), `toy` (TC02 values).

#### Feeding

| Method | Returns | Notes |
|---|---|---|
| `feed(portions=1)` | `FeedResult` | 1–15 portions. Waits for the acknowledgement and the feeder's feed report. Truthy unless refused, unanswered or failed; `.outcome` is `dispensed`, `failed`, `acknowledged` (no report in time), `rejected` or `no_response`; `.record` has dispensed/requested portions and fault bits. A done/failed status counts only after this feed's acknowledgement; low battery alone does not fail a feed |
| `set_schedule(schedules)` | `bool` | Up to 10 `FeedSchedule`s; replaces the whole plan |
| `query_schedule()` | `list[dict] \| None` | `None` if the feeder did not answer (not the same as no feedings) |
| `get_feed_records()` | `list[FeedRecord]` | Manual and scheduled feeds the feeder reported (it sends its recent history on connect), newest first |
| `get_last_feed_result()` | `dict \| None` | Newest record as a dict |
| `sync_time(dt=None)` | `datetime` | Sets the feeder clock (default: `clock()`); `last_time_sync` keeps it. The feeder's own time requests are answered automatically |
| `get_device_info()` | `dict \| None` | `device_name`, `device_version` as reported |
| `factory_reset()` | `bool` | |

#### State queries

| Method | Returns | Notes |
|---|---|---|
| `get_child_lock_status()` | `bool \| None` | |
| `get_prompt_sound_status()` | `bool \| None` | |
| `get_led_status()`, `get_auto_lock_status()`, `get_atmosphere_light_status()`, `get_long_ring_status()` | `bool \| None` | |
| `get_fault()` / `get_fault_status()` | `FaultFlags \| None` / `int \| None` | Stuck food, blocked outlet, out of food, low battery |
| `get_feeding()` / `get_feeding_status()` | `FeedingStatus \| None` / `str \| None` | `idle`, `feeding`, `done`, `failed` |
| `get_power_source()` / `get_power_mode()` | `PowerSource \| None` / `str \| None` | Battery, mains, or mains with backup batteries |
| `get_dnd()` / `get_do_not_disturb()` | `DndSettings \| None` / `dict \| None` | Reads the status (17) and, if it has no times, the setting (18) |
| `get_battery_level()` | `None` | No supported model reports a percentage |

#### Settings

| Method | Notes |
|---|---|
| `set_child_lock(locked)` | |
| `set_sound(enabled)` | Prompt sound / reminder tone |
| `set_led(enabled)` | |
| `set_auto_lock(enabled)` | |
| `set_atmosphere_light(enabled)` | |
| `set_long_ring(enabled)` | |
| `set_do_not_disturb(enabled, start_time, end_time)` | `"HH:MM"`; both times are required |

#### Listeners

Each returns an unsubscribe function; callbacks run in the event loop and must not block.

| Method | Called with |
|---|---|
| `add_state_listener(cb)` | Decoded fields of every state frame, pushed or replied (`child_lock`, `fault_code`, `power_source`, `feed_records`, ...) |
| `add_feed_record_listener(cb)` | `list[FeedRecord]` not seen before, oldest first (includes the history sent after the first connection; filter by time) |
| `add_connection_listener(cb)` | `True` when a session is up, `False` when the link drops or is closed |

#### TC02 (laser cat teaser)

| Method | Notes |
|---|---|
| `get_tc02_state()` | Dict of the TC02 values the toy reported |
| `set_tc02_operation_mode(value)`, `set_tc02_rotation_mode(value)`, `set_tc02_mood_light_mode(value)`, `set_tc02_sound_effect(value)`, `set_tc02_playback_frequency(value)`, `set_tc02_led_color(value)` | 0–255 |
| `set_tc02_color_rgb(r, g, b)` | 0–255 each channel |
| `set_tc02_volume(value)` | 0–100 |
| `set_tc02_auto_mode_countdown(value)` | 0–60 minutes |

### `FeedSchedule(weekdays, time, portions, enabled=True)`

| Param | Type | Notes |
|---|---|---|
| `weekdays` | `list[str]` | `["mon", "wed"]` or `Weekday.ALL_DAYS`; unknown names raise `ValueError` |
| `time` | `str` | `"HH:MM"` |
| `portions` | `int` | 1–15 |
| `enabled` | `bool` | |

### `Weekday`

Constants: `SUNDAY`, `MONDAY`, …, `SATURDAY`, `ALL_DAYS`, `WEEKDAYS`, `WEEKEND`.

## Model features

```python
from petnetizen_feeder import model_features, decode_fault_flags

f = model_features("Du-W11B_E6C00709A3D3")   # advertised BLE name
f.child_lock, f.do_not_disturb               # True, False
f.kind, f.supported, f.dispenses_food        # "feeder", True, True
f.backup_battery, f.desiccant                # True, True
decode_fault_flags(0x05)                     # stuck_grain + out_of_food
```

`model_features()` mirrors the Pet Netizen app's per-model feature list and returns
`None` for models it doesn't know. `MAX_PORTIONS` (15) and `MAX_SCHEDULE_SLOTS` (10) are the
app's limits for every model.

## Protocol

Tuya BLE, EA/AE framing:

```
TX: EA [cmd] [len] [data…] 00 AE
RX: EB [cmd] [len] [data…] [crc8] AE
```

Service UUID `0000ae30` (standard, CP01B, TC02), `0000fff0` (JK), `0000ffff` (ALI).
Default verification code `00000000` — no cloud pairing required. The feeder answers
`SET_FAMILY_ID` with `EB 06 01 01` (accepted) or `EB 06 01 00` (rejected); the reply is
only visible if notifications are enabled first. Right after verification the feeder
pushes its state unprompted (`05` time-sync request, `0E`, `09`, `0A`, `0D`, `0F`, `10`,
`12`, then the `0C`/`0B` feed records).

Reverse engineered from the Pet Netizen Android app (JADX).

## Requirements

- Python 3.12+
- `bleak` for BLE
- Linux: user in `bluetooth` group (`sudo usermod -aG bluetooth $USER`)

## Development

```bash
uv sync --all-extras
uv run pytest tests/ -v
```

## Releasing

Bump `version` in `pyproject.toml`, commit, then:

```bash
git tag v0.x.y && git push origin v0.x.y
```

CI publishes to PyPI automatically on tag push.

## License

MIT — based on reverse engineering of the Petnetizen Android app for educational and personal use.
