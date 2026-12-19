# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- Nothing yet.

## [0.13.1] - 2026-12-19

### Fixed

- **`feed()` could report a feed that never happened.** A leftover "done" status (from an
  earlier feed, or a concurrent poll) completed the feed even without an acknowledgement.
  A done/failed status now counts only after this feed's acknowledgement or a "feeding"
  status. When the status comes first, the feed report that follows is still used, so an
  out-of-food result is no longer lost.
- **Low battery alone failed a feed.** `FeedRecord.success` now ignores the low-battery bit;
  stuck food, a blocked outlet or an empty hopper still fail it.
- **One record with an impossible date dropped the whole feed history frame.** It is skipped
  and the rest kept.
- **A failed connection attempt left its link open**, holding the feeder's only connection
  (and a Bluetooth proxy slot). Every failed session setup now closes it.
- **Concurrent `connect()` calls opened two links.** `connect()` is serialized and returns
  at once when already connected.
- **On/off writes the feeder did not take reported success.** The feeder echoes the value it
  holds (measured on a Du-W11B); a different echo now returns `False`.
- **Pending requests waited out their timeout after the link dropped**; they now raise
  `FeederNotConnectedError` at once.
- **The cache could answer with another command's or an older session's values.** A cache
  hit returns only that command's own fields; frames that decode nothing do not refresh it.
- **Unsupported queries were re-sent on every new link**, costing seconds per poll when the
  link is closed between polls. The two-miss rule now spans reconnects.
- **Reassembly dropped a valid frame after junk** in the same notification, or held up later
  frames behind a bogus header. It now resynchronizes on the next header.
- **The protocol layer reconnected without verification** (standalone mode); the feeder drops
  such links. It now raises `FeederNotConnectedError`; `FeederDevice` reconnects properly.
- A raising reply matcher no longer aborts frame handling; a device time-sync frame right after
  our own sync is not answered again (no sync ping-pong); `disconnect()` notifies listeners
  once and keeps its state right if the disconnect raises.
- `detect_device_type` matches `JK`/`ALI` as name prefixes, like discovery.

### Changed

- Decoded schedule weekdays are Monday-first (`WEEKDAY_ORDER`), as `FeedSchedule` and
  `ScheduleSlot` document. Pushed `child_lock` / `prompt_sound` values are bools, as `refresh()`
  returns them.

## [0.13.0] - 2026-12-19

Correctness first: nothing the library reports or writes may be a guess.

### Fixed

- **Schedule decoding could corrupt the plan.** The `11` decoder treated a first byte of 1–15
  as a slot count, so a plan whose first slot ran on Sunday only (or a few other day sets)
  decoded as garbage, which callers then wrote back. The app has no count byte; neither do we.
  An empty plan now decodes as `[]`.
- **Frames are validated.** Notifications are reassembled into whole frames (long frames may
  arrive in pieces) and checked for header `EB`, a length byte that matches, footer `AE` and
  in-range values (times, record dates). Invalid frames are dropped instead of decoded.
- **Writes no longer fail silently.** LED, auto-lock, atmosphere light, long ring,
  do-not-disturb, time sync and TC02 setters swallowed write errors and returned `True`.
  Every write now raises `FeederError` when it cannot be sent, and setters wait for the
  feeder's echo instead of sleeping.
- **`feed()` reports what happened.** Old feed history the feeder re-sends no longer counts
  as completion, a refused command (`08` reply 0) is no longer success, and a concurrent query
  can no longer wipe the reply. Portions are validated (1–15).
- `get_tc02_state()` returned values from earlier sessions when the toy did not answer.
- Power source `2` (mains with backup batteries) is decoded; unknown codes are no longer
  reported as "DC Power". Unknown feeding status codes are `None`, not `"unknown(N)"`.
- Do-not-disturb: a 1-byte `17` status is decoded; times are then read from `18`. Writing `18`
  invalidates the cached `17`. `set_do_not_disturb()` requires both times (no 22:00/08:00
  default).
- One missed reply no longer mutes a query for 10 minutes; it takes two in a row.
- The feeder's own time-sync and heartbeat requests are answered from referenced tasks.
- The test fixture for the manual feed report had lost a record; replaced with a fresh
  capture from a Du-W11B (all frames' length bytes match their size).

### Changed (breaking)

- `feed()` returns a `FeedResult` (truthy as before when the feed was accepted and did not fail).
- `get_device_info()` returns `None` when the feeder does not answer (was empty strings).
- `sync_time()` returns the `datetime` written and raises on failure.
- `get_battery_level()` always returns `None`: no supported model reports a percentage over
  this protocol (the old byte-5 decode never matched a real frame).
- **DU-F14B and DU-CP01B are refused** (`FeederUnsupportedError`): the app uses another frame
  format and command table for them, which this library does not implement. The CP01B methods
  are removed.
- Discovery matches `Du-`/`DU-`, `JK` and `ALI` name prefixes only (no more `PET`, `FEED` or
  bare `Du`, which matched unrelated devices).
- Routine connection messages are logged at DEBUG; `last_error` keeps the reason.

### Added

- `WEEKDAY_ORDER` (mon … sun, the order schedules report days in).
- Typed values in `petnetizen_feeder.types`: `FeederState`, `ScheduleSlot`, `FeedRecord`,
  `FeedResult`/`FeedOutcome`, `FaultFlags`, `DndSettings`, `FeedingStatus`, `PowerSource`, and
  the `FeederError` hierarchy (`FeederNotConnectedError`, `FeederWriteError`,
  `FeederVerificationError`, `FeederUnsupportedError`).
- `refresh(features)`: one call that connects once and reads everything the model supports.
- `get_feed_records()` and `add_feed_record_listener()`: the full manual and scheduled feed
  history, de-duplicated.
- `add_connection_listener()`, `device_type`, `connected_at`, `last_time_sync`.
- `get_fault()`, `get_feeding()`, `get_power_source()`, `get_dnd()` typed getters.
- `ModelFeatures`: `kind` (feeder / snack / toy), `supported`, `backup_battery`, `desiccant`,
  `blocked_detect`, `dispenses_food`; `MAX_PORTIONS`, `MAX_SCHEDULE_SLOTS`.
- Input validation (`ValueError`) for schedules, portions, DND times and toy values.
- `py.typed` marker.
- Project URLs point at the real repository.

## [0.12.0] - 2026-12-19

### Changed

- **`query_schedule()` returns `None` when the feeder does not answer** (it returned `[]`, which
  looked like an empty schedule; writing that back would erase the feeder's real plan). An empty
  list now always means the feeder reported no feedings.

### Fixed

- `get_do_not_disturb()` no longer fills in 22:00 / 08:00 when a reply lacks the times; it returns
  `None` instead of guessing.

## [0.11.0] - 2026-11-10

### Added

- `FeederDevice.add_state_listener(callback)`: called with the decoded fields of every state
  notification, including values the feeder pushes on its own (e.g. a Du-W11B re-locking its
  buttons a few seconds after being unlocked, feeding status going from feeding to done, faults,
  feed records). Returns an unsubscribe function.

### Changed

- The newest feed result is tracked before state listeners run, so they see it.

## [0.10.0] - 2026-11-09

### Added

- `FeederDevice(clock=...)` / `FeederBLEProtocol(clock=...)`: callable returning the current local
  time, used whenever the feeder clock is set (`sync_time()` and the feeder's own time-sync
  requests). Defaults to `datetime.now`. Home Assistant passes `homeassistant.util.dt.now`, so
  the feeder follows HA's configured time zone even when the process runs in UTC.
- `FeederDevice.last_error` (why the last connection attempt failed) and
  `FeederDevice.verification_rejected` (the feeder rejected the verification code), so callers
  such as a setup flow can tell a wrong code from an unreachable feeder.

## [0.9.0] - 2026-11-09

### Fixed

- **Last feed result was the oldest record.** Feed reports list records newest first, but the
  last list entry was taken, so e.g. a March feed showed in November. `get_last_feed_result()`
  now returns the newest record across manual (0C) and scheduled (0B) reports; previously
  scheduled feeds were ignored.
- **Feed records were mis-decoded.** Per the app's `FeederResultBean` the 9 bytes are date/time,
  portions dispensed, portions requested and fault bits. Records now carry `portions` (dispensed),
  `requested`, `fault_code`, `feed_type` ("Manual" for 0C, "Plan" for 0B) and `status`
  ("Success" when nothing failed and all requested portions were dispensed, else "Failed").
- **Feeding status 2 means "done", not "error".** Codes now follow the app's `FeederStatus`:
  0 idle, 1 feeding, 2 done, 3 failed.

### Added

- `get_led_status()`, `get_auto_lock_status()`, `get_atmosphere_light_status()`,
  `get_long_ring_status()` (served from pushed state when fresh) and
  `FeederBLEProtocol.query_command()`.

## [0.8.0] - 2026-11-09

### Added

- `model_features(ble_name)` and `MODEL_FEATURES`: which optional features each model has (child
  lock, prompt sound, LED, auto-lock, do-not-disturb, atmosphere light, power source, battery %),
  generated from the Pet Netizen app's `ble-device-type.json` (app 2.3.6). A feature counts only
  when the app enables it for the model and the model's DP mapping uses the command code this
  library sends. Returns None for unknown models.
- `decode_fault_flags(code)`: splits the FAULT (0A) code into stuck grain (bit 0), food blocked
  (bit 1), out of food (bit 2) and low battery (bit 4), as the app does.
- `FeederDevice.get_power_mode()` and `FeederBLEProtocol.query_power_mode()` (CMD 0E). Served from
  the value the feeder pushes after connecting when fresh.

## [0.7.0] - 2026-11-09

Much faster connect and polling. Measured on a Du-W11B (fw 110) over BlueZ: connect plus one full
status poll went from 28–33 s to 4–6 s, and later polls from ~22 s to 0.3–0.4 s.

### Changed

- **Queries return on reply.** State queries, `get_device_info()` and `query_schedule()` now wait
  for the matching notification and return immediately, instead of sleeping for a fixed time
  (previously 2.5–5.5 s each, counting the sleeps inside the protocol helpers). The old waits are
  kept as timeouts.
- **Pushed state is used.** Right after verification the feeder pushes feeding status, fault,
  child lock, prompt sound, power source, LED and auto-lock. Every notification is now decoded into
  `FeederBLEProtocol.last_state`, and a value seen in the current session within 30 s
  (`STATE_MAX_AGE_S`) is returned without a query. Sending any command for a value (query or set)
  invalidates its cached copy.
- **Unanswered queries are skipped.** A query the feeder leaves unanswered (e.g. do-not-disturb on
  firmware without it) returns `None` without being re-sent for 10 minutes in the same session
  (`UNANSWERED_RETRY_S`). Schedule and device info are always queried.
- Settle wait after link-up lowered from 4 s to 1 s (`LINK_SETTLE_S`).
- The `query_*` helpers in `FeederBLEProtocol` no longer sleep after writing; use the new
  `FeederBLEProtocol.request(send, codes, timeout)` to wait for the reply.

### Added

- `FeederBLEProtocol.query_feeder_plan()`, `request()`, `last_state` and `last_seen`.

### Fixed

- `get_tc02_state()` read `FeederBLEProtocol.last_state`, which did not exist; the error was
  swallowed, so TC02 state never populated.

## [0.6.1] - 2026-11-09

### Changed

- **Docs only, no behaviour change.** The 0.6.0 notes said the feeder drops about half of all
  fresh links 2–3 s after link-up. That was measured in one session (2026-10-25); a re-test on
  2026-11-09 saw no such drops in 20 attempts, and the cause is unknown. The settle-and-retry
  logic stays as a safeguard; code comments and README are reworded accordingly.
- README: ESPHome Bluetooth proxies work with ESPHome 2026.10.0 (tested with all of 0.4.1,
  0.5.7 and 0.6.0); the same proxy failed at notification setup before that update.

## [0.6.0] - 2026-10-25

Connection stability fixes, based on measurements against a Du-W11B (fw 110) over BlueZ:
about half of all fresh links are dropped by the feeder 2.2–3.3 s after link-up regardless
of traffic, while a link that survives that window stays up for over two minutes with no
traffic at all. The earlier 60 s "idle timeout" theory was wrong, and the early drop explains
why the notify/verify order kept flipping between releases (0.3.5, 0.3.6, 0.5.3).

### Changed

- **Handshake order**: notifications are enabled *before* the verification code is sent,
  matching the Android app (Nordic `BleManager.initialize` → `onDeviceReady` → send code).
  `send_verification_code()` now waits for the feeder's `SET_FAMILY_ID` reply and returns
  `True` (accepted), `False` (rejected) or `None` (no reply). A rejected code fails the
  connection and is not retried.
- **Early-drop detection**: `connect()` and `ensure_connected()` wait until 4 s after link-up
  (`LINK_SETTLE_S`) and check the link is still up before reporting success, and retry up to
  3 times (`CONNECT_ATTEMPTS`). Previously a dropped link was reported as "Connected" and only
  noticed at the next heartbeat or poll.
- `connect()` without a `ble_client` now uses the `connection_factory` when one was given
  (previously it always created a raw `BleakClient`).
- Heartbeat interval lowered from 60 s to 20 s. It now serves as a liveness probe; the feeder
  does not need it to keep an idle link.
- **Logging**: connection-setup details (service discovery, `start_notify` retries,
  verification) are logged at DEBUG and summarised in a single WARNING per failed
  `connect()`/`ensure_connected()` call, which includes the reason.

### Added

- `FeederDevice.disconnected_callback` / `FeederBLEProtocol.handle_disconnect`: bleak
  `disconnected_callback` that logs, at INFO, the exact time an established link was dropped,
  how long after connect, and when the last notification arrived. Clients created by the
  library are wired up automatically; integrations pass it to `establish_connection`.
- `FeederBLEProtocol.last_error`: reason for the most recent connection failure.

### Fixed

- **Heartbeat ping-pong**: the feeder answers every heartbeat with `EB 03 00 00 AE`, which the
  0.5.6 echo logic treated as a device-initiated ping and echoed back, so each heartbeat started
  an endless exchange. A `03` arriving within 5 s of our own heartbeat is now treated as the
  reply and not echoed.

## [0.5.6] - 2026-05-12

### Added

- **Auto time-sync on device request**: the notification handler now responds automatically when the feeder firmware pushes `CMD_SYNC_TIME` ("05") as a device-initiated time-sync request. The Android app does this via `BleSyncTimeCodec.handlerController` → `BleDeviceController.syncTime`. Without this, the feeder clock stays wrong after a power cycle until a manual button press.
- **Heartbeat echo ACK**: when the *device* sends `CMD_HEARTBEAT` ("03"), the handler now echoes an ACK back (same command, length 0). The Android product-test controller does this; some firmware builds expect a bidirectional ping/pong rather than only central-initiated pulses.

## [0.5.5] - 2026-05-12

### Added

- **Heartbeat keep-alive** (`FeederBLEProtocol.send_heartbeat()`): sends `CMD_HEARTBEAT` (0x03, no payload) to the feeder, matching the Android app's behaviour. The feeder firmware treats the link as idle without periodic writes and may drop it.
- `FeederDevice._heartbeat_loop()`: background `asyncio.Task` that calls `send_heartbeat()` every 60 seconds (the same interval used by the official app). The loop is started automatically after a successful `connect()` or `reconnect()`, and cancelled on `disconnect()` or before a factory-managed reconnection attempt.

## [0.4.0] - 2026-02-19

### Added

- `FeederDevice(connection_factory=...)`: optional async callable returning a connected `BleakClient`. When provided (e.g. from Home Assistant's `establish_connection`), all reconnection goes through the factory instead of creating a raw `BleakClient`. Standalone scripts that omit this parameter keep the existing direct-connection behaviour.
- `FeederDevice.ensure_connected()`: public method that checks connectivity and reconnects via the factory (or directly) with proper verification. All library command methods now use this instead of the protocol-level `_ensure_connected`.
- `FeederBLEProtocol._managed_connection` flag: when set by the factory path, the protocol never creates raw `BleakClient` instances on its own — it returns `False` and lets the higher-level code handle reconnection.

### Changed

- Bump minimum `bleak` requirement from `>=2.0.0` to `>=2.1.0` (aligns with Home Assistant 2026.1+ which requires bleak 2.1.0 for the `start_notify` BlueZ regression fix).

## [0.3.2] - 2025-02-19

### Changed

- Replace blind 1-second sleep with explicit `get_services()` GATT round-trip as connection-readiness proof — faster when the device is ready, and fails fast when the link is broken instead of sleeping into a dead connection.
- Check `is_connected` between `start_notify` retries — bail immediately if the peripheral terminated the connection instead of retrying on a dead link.

## [0.3.1] - 2025-02-19

### Fixed

- Add 1-second GATT settling delay after BLE connect (both self-created and provided BleakClient paths) — prevents BlueZ from dropping the connection when `start_notify` fires too quickly.
- Retry `start_notify` up to 3 times with 2-second backoff on failure, instead of aborting the entire setup on first failure.

## [0.3.0] - 2025-02-19

### Fixed

- `_ensure_connected()`: removed notification stop/start cycle that ran on every command, which could destabilize the BLE link on Linux/BlueZ.

### Added

- `FeederDevice.reconnect(ble_client)`: accept a fresh BleakClient (e.g. from `bleak_retry_connector`) and re-establish the session (service discovery, verification code) without tearing down the whole device object. Enables proper HA-level reconnection.
- `FeederBLEProtocol.replace_client(ble_client)`: cleanly swap the underlying BleakClient.
- `FeederBLEProtocol.clear_notifications()`: clear accumulated notification data.
- All command methods now clear stale notifications before sending, preventing unbounded `received_data` growth over long-running sessions.

## [0.2.9] - 2025-02-19

### Added

- Comprehensive logging throughout `protocol.py` and `feeder.py` to diagnose unavailability issues.
- Protocol layer (`FeederBLEProtocol`): logs for BLE connect/disconnect, service discovery failures, characteristic lookup, notification received, verification code, all command writes, and `_ensure_connected` reconnection attempts.
- Device layer (`FeederDevice`): logs for connect/disconnect, feed command lifecycle (sent, acknowledged, completed, timed out), schedule/child-lock/sound set/query, device info query, and missing responses.
- Log levels: `DEBUG` for normal operations, `INFO` for connection state changes and successful actions, `WARNING` for failures and missing responses.

## [0.2.8] - 2025-02-01

### Changed

- `feed(portions=..., fast=True)`: default `fast=True` skips pre-queries (fault, child lock, feeding status) so feed responds in ~0.5–2 s instead of ~2–4 s. Use `fast=False` to check device state before feeding.
- Feed response polling: check every 0.25 s instead of 0.5 s so the call returns as soon as the device acknowledges.

## [0.2.7] - 2025-02-01

### Added

- `FeederDevice.get_child_lock_status()` – query child lock state from device (True/False/None).
- `FeederDevice.get_prompt_sound_status()` – query prompt sound/reminder tone state from device (True/False/None).
- Protocol: decode command 0x12 (REMINDER_TONE) response; `query_reminder_tone()`.

## [0.2.6] - 2025-02-01

### Fixed

- `query_schedule()`: wait 4s for QUERY_FEEDER_PLAN response (matches POC; improves reliability in Home Assistant). POC script docstring: note about single BLE connection.

## [0.2.5] - 2025-02-01

### Fixed

- `query_schedule()`: support length-prefixed QUERY_FEEDER_PLAN response (some firmwares send `[num_slots]` + slots). Longer wait (2.5s) for device response. Debug logging when parsing fails or notifications are received.

## [0.2.4] - 2025-02-01

### Fixed

- `query_schedule()` now parses QUERY_FEEDER_PLAN (0x11) response; returns list of slots (weekdays, time, portions, enabled) so Feed plan sensor and attributes show the actual schedule.

## [0.2.2] - 2025-02-01

### Fixed

- Relax `bleak` requirement to `>=2.0.0` for Home Assistant compatibility (HA pins bleak 2.0.0).

## [0.2.0] - 2025-02-01

### Added

- `discover_feeders(timeout)` – BLE scan for feeders by name prefix (Du, JK, ALI, PET, FEED); returns list of `(address, name, device_type)`.
- `FeederDevice.get_device_info()` – returns `device_name` and `device_version`.
- `FeederDevice.sync_time(dt)` – sync device clock with host (default: now).
- Optional `device_type` on `FeederDevice` for standard/jk/ali.
- Example script: `examples/read_settings_and_sync_time.py`.

## [0.1.0] - 2025-02-01

### Added

- Initial release.
- BLE control for Petnetizen/Tuya-style pet feeders via `bleak`.
- `FeederDevice`: connect, manual feed, set schedule, child lock, sound, query schedule.
- `FeedSchedule` and `Weekday` helpers for schedules.
- Support for standard, JK, and ALI device UUIDs.
- PyPI-ready packaging with `pyproject.toml` and uv.

[Unreleased]: https://github.com/lorek123/petnetizen_feeder/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/lorek123/petnetizen_feeder/compare/v0.3.2...v0.4.0
[0.3.2]: https://github.com/lorek123/petnetizen_feeder/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/lorek123/petnetizen_feeder/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/lorek123/petnetizen_feeder/compare/v0.2.9...v0.3.0
[0.2.9]: https://github.com/lorek123/petnetizen_feeder/compare/v0.2.8...v0.2.9
[0.2.8]: https://github.com/lorek123/petnetizen_feeder/compare/v0.2.7...v0.2.8
[0.2.7]: https://github.com/lorek123/petnetizen_feeder/compare/v0.2.6...v0.2.7
[0.2.6]: https://github.com/lorek123/petnetizen_feeder/compare/v0.2.5...v0.2.6
[0.2.5]: https://github.com/lorek123/petnetizen_feeder/compare/v0.2.4...v0.2.5
[0.2.4]: https://github.com/lorek123/petnetizen_feeder/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/lorek123/petnetizen_feeder/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/lorek123/petnetizen_feeder/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/lorek123/petnetizen_feeder/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/lorek123/petnetizen_feeder/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/lorek123/petnetizen_feeder/releases/tag/v0.1.0
