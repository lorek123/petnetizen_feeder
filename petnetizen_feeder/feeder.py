"""
Petnetizen Feeder BLE Device Controller

Main library class for controlling feeder devices.

Conventions:

* Getters return ``None`` when the feeder did not report a value; never a
  guessed default.
* Setters raise ``FeederError`` (a ``RuntimeError``) when the command could
  not be sent, and return ``False`` only when the feeder answered that it
  refused the change.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, List, Dict, Optional

from .models import ModelFeatures
from .protocol import (
    FeederBLEProtocol,
    discover_feeders,  # noqa: F401 (re-exported via __init__)
    CMD_AUTO_LOCK,
    CMD_ATMOSPHERE_LIGHT,
    CMD_CHILD_LOCK,
    CMD_CONTROL_LED,
    CMD_DO_NOT_DISTURB,
    CMD_DO_NOT_DISTURB_STATUS,
    CMD_FEEDING,
    CMD_FEEDING_STATUS,
    CMD_LONG_RING,
    CMD_MANUAL_FEED_RESULT,
    CMD_REMINDER_TONE,
    CMD_RESTORE_FACTORY,
    CMD_SET_FEEDER_PLAN,
    DEFAULT_VERIFICATION_CODE,
    TC02_OPERATION_MODE,
    TC02_ROTATION_MODE,
    TC02_COLOR_RGB,
    TC02_MOOD_LIGHT_MODE,
    TC02_LED_COLOR,
    TC02_SOUND_EFFECT,
    TC02_PLAYBACK_FREQ,
    TC02_VOLUME,
    TC02_AUTO_COUNTDOWN,
)
from .types import (
    DndSettings,
    FaultFlags,
    FeederError,
    FeederNotConnectedError,
    FeederState,
    FeederUnsupportedError,
    FeedingStatus,
    FeedOutcome,
    FeedRecord,
    FeedResult,
    MAX_PORTIONS,
    MAX_SCHEDULE_SLOTS,
    PowerSource,
    ScheduleSlot,
    WEEKDAY_BITS,
    WEEKDAY_ORDER,
)

_LOGGER = logging.getLogger(__name__)

ConnectionFactory = Callable[[], Awaitable[Any]]

# Session setup waits this long (counted from link-up) and checks the link is
# still there before reporting success, so a link that dies right away is
# retried at once.  One test session (Du-W11B, fw 110, BlueZ) saw about half of
# fresh links dropped 2.2-3.3 s after link-up; later sessions saw none, so this
# is kept short.  Later drops are caught by ensure_connected() on the next call.
LINK_SETTLE_S = 1.0

# State the feeder pushed or answered this recently, in the current session, is
# served without a query.  Right after verification the feeder pushes feeding
# status, fault, child lock, prompt sound, power source, LED and auto-lock.
STATE_MAX_AGE_S = 30.0

# A query the feeder left unanswered this many times in a row (e.g.
# do-not-disturb on firmware without it) is not re-sent for UNANSWERED_RETRY_S
# within the same session; callers get None.  One miss is not enough: the
# feeder may just have been busy dispensing.
UNANSWERED_LIMIT = 2
UNANSWERED_RETRY_S = 600.0

# How long a setter waits for the feeder to echo the command (no fixed sleeps).
SET_REPLY_TIMEOUT_S = 1.0

# Manual feed: wait this long for the acknowledgement, then for the result.
FEED_ACK_TIMEOUT_S = 3.0
FEED_RESULT_TIMEOUT_S = 15.0
# After a done/failed status, how long to wait for the feed report itself.
FEED_REPORT_GRACE_S = 2.0

# Attempts per connect()/ensure_connected() call.
CONNECT_ATTEMPTS = 3

# Pause after dropping a stale client so an ESP32 proxy can free the slot.
STALE_RELEASE_DELAY_S = 2.0

# Models whose app entry uses another frame format and command table.
UNSUPPORTED_DEVICE_TYPES = ("f14b", "cp01b")

_VERIFICATION_REJECTED = "verification code rejected by feeder"

# Weekday bitmask values
WEEKDAY_BITMASK = WEEKDAY_BITS


async def _nothing_to_send() -> None:
    """``request()`` send step for a reply that comes unasked."""


def _parse_hhmm(value: str, what: str) -> tuple:
    try:
        hour, minute = (int(x) for x in value.split(":"))
    except (AttributeError, ValueError):
        raise ValueError(f"{what} must be HH:MM, got {value!r}") from None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"{what} out of range: {value!r}")
    return hour, minute


def _check_byte(value: int, what: str, low: int = 0, high: int = 255) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ValueError(f"{what} must be an integer {low}-{high}, got {value!r}")
    return value


class Weekday:
    """Weekday constants for schedule"""

    SUNDAY = "sun"
    MONDAY = "mon"
    TUESDAY = "tue"
    WEDNESDAY = "wed"
    THURSDAY = "thu"
    FRIDAY = "fri"
    SATURDAY = "sat"

    ALL_DAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]
    WEEKDAYS = ["mon", "tue", "wed", "thu", "fri"]
    WEEKEND = ["sat", "sun"]


class FeedSchedule:
    """A single feed schedule entry, validated on creation."""

    def __init__(
        self, weekdays: List[str], time: str, portions: int, enabled: bool = True
    ):
        """
        Args:
            weekdays: List of weekday names (e.g., ["mon", "wed", "fri"]); may be
                empty (the slot never fires).
            time: Time in HH:MM format (e.g., "08:00")
            portions: Number of portions to feed (1-15)
            enabled: Whether this schedule is enabled

        Raises:
            ValueError: on an unknown weekday, a bad time or portions out of range.
        """
        if isinstance(weekdays, str):
            raise ValueError("weekdays must be a list of day names, not a string")
        days = [str(day).lower() for day in weekdays]
        unknown = [day for day in days if day not in WEEKDAY_BITS]
        if unknown:
            raise ValueError(f"unknown weekday(s) {unknown}; use {list(WEEKDAY_ORDER)}")
        _parse_hhmm(time, "time")
        _check_byte(portions, "portions", 1, MAX_PORTIONS)
        self.weekdays = [day for day in WEEKDAY_ORDER if day in days]
        self.time = time
        self.portions = portions
        self.enabled = enabled

    def to_bytes(self) -> bytes:
        """Convert schedule to protocol format: week, hour, minute, portions, enabled."""
        week_value = 0
        for day in self.weekdays:
            week_value |= WEEKDAY_BITS[day]
        hour, minute = _parse_hhmm(self.time, "time")
        return bytes([week_value, hour, minute, self.portions, 1 if self.enabled else 0])


class FeederDevice:
    """
    Main class for controlling Petnetizen feeder devices via BLE.

    Example:
        async def main():
            feeder = FeederDevice("E6:C0:07:09:A3:D3")
            await feeder.connect()
            await feeder.feed(portions=2)
            await feeder.disconnect()

        asyncio.run(main())
    """

    def __init__(
        self,
        address: str,
        verification_code: str = DEFAULT_VERIFICATION_CODE,
        device_type: Optional[str] = None,
        connection_factory: Optional[ConnectionFactory] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ):
        """
        Initialize feeder device controller.

        Args:
            address: BLE device address (e.g., "E6:C0:07:09:A3:D3")
            verification_code: Verification code (default: "00000000")
            device_type: "standard" (default), "jk", "ali", "tc02", ...; use
                ``detect_device_type(advertised_name)`` to pick it.
            connection_factory: Optional async callable returning a connected BleakClient.
                When provided (e.g. from Home Assistant via ``establish_connection``),
                reconnection uses this factory instead of creating a raw ``BleakClient``.
                Standalone scripts can omit this to use the built-in connection logic.
            clock: Optional callable returning the current local time, used whenever the
                feeder clock is set (``sync_time()`` and the feeder's own time-sync
                requests).  Defaults to ``datetime.now``; Home Assistant should pass
                ``homeassistant.util.dt.now`` so the configured time zone is used even
                when the process runs in UTC.
        """
        self.address = address
        self.verification_code = verification_code
        self._connection_factory = connection_factory
        self._protocol = FeederBLEProtocol(address, device_type=device_type, clock=clock)
        if connection_factory is not None:
            self._protocol._managed_connection = True
        self._connected = False
        self._reconnect_lock = asyncio.Lock()
        self._heartbeat_task: Optional[asyncio.Task] = None  # type: ignore[type-arg]
        # Liveness probe; the feeder does not need it to keep an idle link.
        self._heartbeat_interval: int = 20
        # Query codes -> (consecutive misses, when the last one happened).
        self._unanswered: Dict[tuple, tuple] = {}

    @property
    def device_type(self) -> str:
        """Protocol variant in use ("standard", "jk", "ali", "tc02", ...)."""
        return self._protocol.device_type

    @property
    def connected_at(self) -> Optional[float]:
        """``time.monotonic()`` when the current link came up, or None."""
        return self._protocol.connected_at

    @property
    def last_time_sync(self) -> Optional[datetime]:
        """The time last written to the feeder clock (local, naive), or None."""
        return self._protocol.last_time_sync

    async def connect(self, ble_client: Optional[Any] = None) -> bool:
        """
        Connect to the feeder device.

        Args:
            ble_client: Optional already-connected BleakClient (e.g. from bleak_retry_connector).
                        When provided, the library uses it instead of creating a new connection
                        and makes a single attempt.  Otherwise the connection factory (or a
                        direct BleakClient) is used, with up to ``CONNECT_ATTEMPTS`` attempts.

        Returns:
            True if connection successful, False otherwise (see ``last_error``).

        Raises:
            FeederUnsupportedError: the model uses a protocol this library
                does not implement (DU-F14B, DU-CP01B).
        """
        if self._protocol.device_type in UNSUPPORTED_DEVICE_TYPES:
            raise FeederUnsupportedError(
                f"{self._protocol.device_type} feeders use a different protocol"
            )
        async with self._reconnect_lock:
            if self.is_connected:
                return True
            return await self._connect_locked(ble_client)

    async def _connect_locked(self, ble_client: Optional[Any]) -> bool:
        _LOGGER.debug("Connecting to feeder %s", self.address)
        if ble_client is not None:
            ok = await self._open_session(ble_client)
        else:
            ok = await self._open_session_with_retries()
        if not ok:
            _LOGGER.debug(
                "Failed to connect to feeder %s: %s",
                self.address,
                self._protocol.last_error or "unknown error",
            )
            return False
        self._connected = True
        self._start_heartbeat()
        _LOGGER.debug("Connected to feeder %s", self.address)
        self._protocol._notify_connection(True)
        return True

    async def reconnect(self, ble_client: Optional[Any] = None) -> bool:
        """
        Reconnect with an optional new BleakClient.

        Use this when the integration obtains a fresh BleakClient (e.g. via
        bleak_retry_connector) and needs to hand it to the library.
        """
        ok = await self._reconnect_once(ble_client)
        if not ok:
            _LOGGER.debug(
                "Failed to reconnect to feeder %s: %s",
                self.address,
                self._protocol.last_error or "unknown error",
            )
        return ok

    async def _reconnect_once(self, ble_client: Optional[Any] = None) -> bool:
        """One reconnect attempt; failures are logged at DEBUG only."""
        _LOGGER.debug("Reconnecting to feeder %s", self.address)
        # Set _connected=False while the reconnect is in progress so
        # is_connected returns False during the attempt.  Crucially we
        # restore it to True on failure: ensure_connected() guards on
        # `if not self._connected: return False`, so leaving it False
        # after a failed reconnect would permanently block all future
        # reconnection attempts until HA restarts.
        self._connected = False
        ok = await self._open_session(ble_client, replace=True)
        self._connected = True  # on failure: allow ensure_connected() to retry
        if not ok:
            _LOGGER.debug(
                "Reconnect attempt to feeder %s failed: %s",
                self.address,
                self._protocol.last_error,
            )
            return False
        self._start_heartbeat()
        _LOGGER.debug("Reconnected to feeder %s", self.address)
        self._protocol._notify_connection(True)
        return True

    async def _open_session_with_retries(self) -> bool:
        """Obtain a client (factory or direct) and open a session, retrying."""
        for attempt in range(1, CONNECT_ATTEMPTS + 1):
            ble_client = None
            if self._connection_factory is not None:
                try:
                    ble_client = await self._connection_factory()
                except Exception as exc:
                    self._protocol.last_error = f"BLE connect failed: {exc}"
            if self._connection_factory is None or ble_client is not None:
                if await self._open_session(ble_client, replace=True):
                    return True
                if self._protocol.last_error == _VERIFICATION_REJECTED:
                    return False  # retrying the same code cannot help
            _LOGGER.debug(
                "Connect attempt %d/%d to feeder %s failed: %s",
                attempt,
                CONNECT_ATTEMPTS,
                self.address,
                self._protocol.last_error,
            )
            if attempt < CONNECT_ATTEMPTS:
                await self._release_stale_connection()
        return False

    async def _open_session(
        self, ble_client: Optional[Any], replace: bool = False
    ) -> bool:
        """Open a session; on failure the link is closed, not left half open.

        A half-open link holds a BLE proxy slot and the feeder's only
        connection (blocking the phone app) until the next attempt.
        """
        try:
            ok = await self._open_session_once(ble_client, replace)
        except Exception as exc:
            self._protocol.last_error = f"session setup failed: {exc}"
            ok = False
        if not ok:
            await self._close_quietly()
        return ok

    async def _open_session_once(
        self, ble_client: Optional[Any], replace: bool = False
    ) -> bool:
        """Bring up GATT, notifications and authentication on one link.

        Order matches the Android app (Nordic BleManager): enable
        notifications first, then send the verification code, so the
        feeder's SET_FAMILY_ID verdict (EB 06 01 01) can be seen.
        """
        protocol = self._protocol
        if replace and ble_client is not None:
            ok_gatt = await protocol.replace_client(
                ble_client, enable_notifications=False
            )
        else:
            ok_gatt = await protocol.connect(
                ble_client=ble_client, enable_notifications=False
            )
        if not ok_gatt:
            return False
        if not await protocol.enable_notifications():
            return False
        verified = await protocol.send_verification_code(self.verification_code)
        if verified is False:
            protocol.last_error = _VERIFICATION_REJECTED
            return False
        if verified is None:
            _LOGGER.debug(
                "No verification reply from feeder %s; continuing", self.address
            )
        # Make sure the link outlives the settle window (see LINK_SETTLE_S).
        if protocol.connected_at is not None:
            remaining = LINK_SETTLE_S - (time.monotonic() - protocol.connected_at)
            if remaining > 0:
                await asyncio.sleep(remaining)
        if protocol.client is None or not protocol.client.is_connected:
            after = protocol.dropped_after
            protocol.last_error = "feeder dropped the link during setup" + (
                f" ({after:.1f}s after connecting)" if after is not None else ""
            )
            return False
        protocol.session_ready = True
        return True

    async def _close_quietly(self) -> None:
        try:
            await self._protocol.disconnect()
        except Exception:
            pass

    def disconnected_callback(self, client: Any) -> None:
        """Bleak ``disconnected_callback`` that logs the exact drop time at INFO.

        Pass it to whatever creates the BleakClient, e.g.
        ``establish_connection(BleakClient, dev, name, disconnected_callback=feeder.disconnected_callback)``.
        Clients created by the library itself are wired up automatically.
        """
        self._protocol.handle_disconnect(client)

    async def disconnect(self):
        """Disconnect from the device"""
        _LOGGER.debug("Disconnecting from feeder %s", self.address)
        self._cancel_heartbeat()
        protocol = self._protocol
        # A drop already told listeners (handle_disconnect clears session_ready).
        notify = self._connected and protocol.session_ready
        try:
            await protocol.disconnect()
        finally:
            self._connected = False
            protocol.session_ready = False
            _LOGGER.debug("Disconnected from feeder %s", self.address)
            if notify:
                protocol._notify_connection(False)

    # ------------------------------------------------------------------
    # Heartbeat
    # ------------------------------------------------------------------

    def _start_heartbeat(self) -> None:
        """Start the background heartbeat task, cancelling any existing one."""
        self._cancel_heartbeat()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._heartbeat_task = loop.create_task(self._heartbeat_loop())

    def _cancel_heartbeat(self) -> None:
        """Cancel any running heartbeat task."""
        task = self._heartbeat_task
        if task is not None and not task.done():
            task.cancel()
        self._heartbeat_task = None

    async def _heartbeat_loop(self) -> None:
        """Send CMD_HEARTBEAT every ``_heartbeat_interval`` seconds.

        The loop stops when the connection drops or ``disconnect()`` is called.
        The coordinator's poll (every 60 s) and ``ensure_connected()`` handle
        recovery; the heartbeat only verifies the link is still writable.
        """
        try:
            while True:
                await asyncio.sleep(self._heartbeat_interval)
                if not self.is_connected:
                    _LOGGER.debug(
                        "Heartbeat loop stopped: feeder %s no longer connected",
                        self.address,
                    )
                    break
                ok = await self._protocol.send_heartbeat()
                if not ok:
                    _LOGGER.debug(
                        "Heartbeat failed for %s — connection likely dropped",
                        self.address,
                    )
                    break
        except asyncio.CancelledError:
            pass

    async def ensure_connected(self) -> bool:
        """Ensure the device is connected, attempting reconnection if needed.

        When a ``connection_factory`` was supplied at init time (e.g. from
        Home Assistant's ``establish_connection``), reconnection uses it to
        obtain a fresh, adapter-managed ``BleakClient``.  Otherwise falls
        back to a direct ``BleakClient`` connection (standalone mode).

        Returns ``False`` (without raising) when reconnection fails so the
        caller can decide how to handle it.
        """
        if self.is_connected:
            return True
        if not self._connected:
            return False

        async with self._reconnect_lock:
            if self.is_connected:
                return True
            _LOGGER.debug("Feeder %s disconnected, attempting reconnect", self.address)
            # Cancel the heartbeat before touching the connection so no
            # writes race with the slot-release / new-connect flow.
            self._cancel_heartbeat()
            for attempt in range(1, CONNECT_ATTEMPTS + 1):
                try:
                    if self._connection_factory:
                        # Release the stale connection slot on the proxy BEFORE
                        # opening a new one.  Without this the ESP32 proxy leaks
                        # slots (max ~3) until it's completely stuck.
                        await self._release_stale_connection()
                        ble_client = await self._connection_factory()
                        ok = await self._reconnect_once(ble_client=ble_client)
                    else:
                        ok = await self._reconnect_once()
                except Exception as exc:
                    self._protocol.last_error = f"BLE connect failed: {exc}"
                    ok = False
                if ok:
                    return True
                if self._protocol.last_error == _VERIFICATION_REJECTED:
                    break  # retrying the same code cannot help
                _LOGGER.debug(
                    "Reconnect attempt %d/%d to feeder %s failed: %s",
                    attempt,
                    CONNECT_ATTEMPTS,
                    self.address,
                    self._protocol.last_error,
                )
            _LOGGER.debug(
                "Reconnection to feeder %s failed after %d attempt(s): %s",
                self.address,
                attempt,
                self._protocol.last_error or "unknown error",
            )
            return False

    async def _release_stale_connection(self) -> None:
        """Tell the BLE proxy to release any stale connection to this device.

        Even when the BLE link is dead (``is_connected`` is False), the
        proxy (e.g. ESP32 via ESPHome) may still hold the connection slot.
        Calling ``disconnect()`` on the old client sends an explicit
        disconnect request to the proxy so it can free the slot before we
        open a new one.
        """
        client = self._protocol.client
        if client is None:
            return
        self._protocol._expected_disconnect = True
        try:
            try:
                await client.disconnect()
            except Exception:
                pass
            _LOGGER.debug(
                "Released stale BLE connection for %s",
                self.address,
            )
        finally:
            self._protocol.client = None
        await asyncio.sleep(STALE_RELEASE_DELAY_S)

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    async def _require_link(self) -> None:
        if not self._connected:
            raise FeederNotConnectedError("Not connected to device. Call connect() first.")
        if not await self.ensure_connected():
            raise FeederNotConnectedError(
                f"Connection to {self.address} lost: {self.last_error or 'unknown error'}"
            )

    async def _write_setting(
        self,
        cmd: str,
        data: bytes,
        what: str,
        refused: Optional[Callable[[dict], bool]] = None,
    ) -> bool:
        """Write a setting and wait briefly for the feeder's echo.

        Raises FeederError if it could not be sent.  Returns False only when
        the echo says the feeder refused it (``refused(reply)``); a missing
        echo is not a failure (not every firmware echoes every command).
        """
        await self._require_link()
        protocol = self._protocol
        reply = await protocol.request(
            lambda: protocol.send_command(cmd, data), (cmd,), SET_REPLY_TIMEOUT_S
        )
        if reply is None:
            _LOGGER.debug("%s sent to %s (not echoed)", what, self.address)
            return True
        if refused is not None and refused(reply):
            _LOGGER.debug("%s refused by %s: %s", what, self.address, reply.get("raw"))
            return False
        _LOGGER.debug("%s confirmed by %s", what, self.address)
        return True

    async def _write_bool(self, cmd: str, enabled: bool, what: str) -> bool:
        data = bytes([1 if enabled else 0])
        # The feeder echoes the value it now holds (EB 0F 01 01 after LED on,
        # measured on a Du-W11B); another value means it did not take the write.
        return await self._write_setting(
            cmd,
            data,
            f"{what}={'on' if enabled else 'off'}",
            refused=lambda reply: reply.get("data_bytes", b"")[:1] != data,
        )

    async def feed(self, portions: int = 1, *, fast: bool = True) -> FeedResult:
        """
        Dispense ``portions`` (1-15) now and report what happened.

        Waits for the feeder's acknowledgement and then for its feed report
        (or a feeding status of done/failed).  The result is truthy when the
        feed was accepted and did not fail; see ``FeedResult.outcome`` and
        ``FeedResult.record`` (dispensed vs. requested portions, fault bits).

        Args:
            portions: Number of portions (1-15).
            fast: Kept for compatibility; pre-queries are no longer made.

        Raises:
            ValueError: portions out of range.
            FeederError: the command could not be sent.
        """
        _check_byte(portions, "portions", 1, MAX_PORTIONS)
        await self._require_link()
        protocol = self._protocol
        known = set(protocol._feed_records)
        loop = asyncio.get_running_loop()
        done: asyncio.Future = loop.create_future()
        # A done/failed status counts only once this feed was acknowledged or
        # seen running: a leftover status from an earlier feed is not ours.
        started = False

        def ours(record: FeedRecord) -> bool:
            return (
                record.key not in known
                and not record.scheduled
                and record.requested == portions
            )

        def completion(decoded: dict) -> bool:
            nonlocal started
            command = decoded.get("command")
            if command == CMD_FEEDING:
                started = started or decoded.get("feed_response") == 1
                return False
            if command == CMD_MANUAL_FEED_RESULT:
                return any(ours(r) for r in decoded.get("records", ()))
            status = decoded.get("feeding_status")
            if status == 1:
                started = True
                return False
            return started and status in (2, 3)  # done / failed

        # Register the completion waiter before sending: the report can arrive
        # right after the acknowledgement.
        protocol._waiters.append(
            (
                frozenset((CMD_FEEDING, CMD_MANUAL_FEED_RESULT, CMD_FEEDING_STATUS)),
                done,
                completion,
            )
        )
        try:
            _LOGGER.debug("Feeding %d portion(s)", portions)
            ack = await protocol.request(
                lambda: protocol.send_command(CMD_FEEDING, bytes([portions])),
                (CMD_FEEDING,),
                FEED_ACK_TIMEOUT_S,
            )
            if ack is not None and ack.get("feed_response") == 0:
                return FeedResult(FeedOutcome.REJECTED, portions)
            if ack is None and not done.done():
                return FeedResult(FeedOutcome.NO_RESPONSE, portions)
            try:
                result = await asyncio.wait_for(asyncio.shield(done), FEED_RESULT_TIMEOUT_S)
            except TimeoutError:
                return FeedResult(FeedOutcome.ACKNOWLEDGED, portions)
            if not any(ours(r) for r in result.get("records", ())):
                # Status first: the feed report (dispensed portions, faults)
                # usually follows within a moment, and it says more.
                await protocol.request(
                    _nothing_to_send,
                    (CMD_MANUAL_FEED_RESULT,),
                    FEED_REPORT_GRACE_S,
                    match=lambda d: any(ours(r) for r in d.get("records", ())),
                )
        finally:
            protocol._waiters[:] = [w for w in protocol._waiters if w[1] is not done]
            if not done.done():
                done.cancel()

        records = [r for r in protocol._feed_records.values() if ours(r)]
        if records:
            record = max(records, key=lambda r: r.time)
            outcome = FeedOutcome.DISPENSED if record.success else FeedOutcome.FAILED
            return FeedResult(outcome, portions, record)
        failed = result.get("feeding_status") == 3
        return FeedResult(FeedOutcome.FAILED if failed else FeedOutcome.DISPENSED, portions)

    async def set_schedule(self, schedules: List[FeedSchedule]) -> bool:
        """
        Replace the feed schedule (at most 10 slots).

        Returns False if the feeder refused it.

        Raises:
            ValueError: more than 10 slots.
            FeederError: the command could not be sent.
        """
        if len(schedules) > MAX_SCHEDULE_SLOTS:
            raise ValueError(f"at most {MAX_SCHEDULE_SLOTS} schedule slots, got {len(schedules)}")
        data = b"".join(schedule.to_bytes() for schedule in schedules)
        return await self._write_setting(
            CMD_SET_FEEDER_PLAN,
            data,
            f"schedule ({len(schedules)} slots)",
            refused=lambda reply: reply.get("feed_plan_set") is False,
        )

    async def set_child_lock(self, locked: bool) -> bool:
        """Lock or unlock the buttons."""
        return await self._write_bool(CMD_CHILD_LOCK, locked, "child lock")

    async def set_sound(self, enabled: bool) -> bool:
        """Turn the prompt sound (reminder tone) on or off."""
        return await self._write_bool(CMD_REMINDER_TONE, enabled, "prompt sound")

    async def set_led(self, enabled: bool) -> bool:
        """Set LED indicator on/off."""
        return await self._write_bool(CMD_CONTROL_LED, enabled, "LED")

    async def set_auto_lock(self, enabled: bool) -> bool:
        """Set auto-lock on/off."""
        return await self._write_bool(CMD_AUTO_LOCK, enabled, "auto-lock")

    async def set_atmosphere_light(self, enabled: bool) -> bool:
        """Set atmosphere light on/off."""
        return await self._write_bool(CMD_ATMOSPHERE_LIGHT, enabled, "atmosphere light")

    async def set_long_ring(self, enabled: bool) -> bool:
        """Set long ring / extended alarm tone on/off."""
        return await self._write_bool(CMD_LONG_RING, enabled, "long ring")

    async def set_do_not_disturb(self, enabled: bool, start_time: str, end_time: str) -> bool:
        """Set Do Not Disturb. ``start_time``/``end_time`` in HH:MM (both required)."""
        sh, sm = _parse_hhmm(start_time, "start_time")
        eh, em = _parse_hhmm(end_time, "end_time")
        return await self._write_setting(
            CMD_DO_NOT_DISTURB,
            bytes([1 if enabled else 0, sh, sm, eh, em]),
            f"do-not-disturb={enabled} {start_time}-{end_time}",
        )

    async def factory_reset(self) -> bool:
        """Send factory reset command."""
        _LOGGER.warning("Sending factory reset to feeder %s", self.address)
        return await self._write_setting(CMD_RESTORE_FACTORY, b"\x01", "factory reset")

    async def sync_time(self, dt: Optional[datetime] = None) -> datetime:
        """
        Set the feeder clock (default: the ``clock`` passed at init).

        Returns the time written.  Raises FeederError if it could not be sent.
        """
        await self._require_link()
        return await self._protocol.send_sync_time(dt)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def _query_state(
        self,
        query_func,
        command_code,
        timeout: float = 1.5,
        max_age: float = STATE_MAX_AGE_S,
        skip_unanswered: bool = True,
    ) -> Optional[Dict]:
        """Return state for ``command_code`` (str or tuple of codes), or None.

        Serves the command's own fields seen in this session within
        ``max_age`` seconds from cache; otherwise sends the query and returns
        as soon as the reply arrives (or None after ``timeout``).  With
        ``skip_unanswered``, a query left unanswered ``UNANSWERED_LIMIT`` times
        in a row returns None without being re-sent for ``UNANSWERED_RETRY_S``.
        A query that cannot be written returns None.
        """
        await self._require_link()
        codes = (command_code,) if isinstance(command_code, str) else tuple(command_code)
        protocol = self._protocol
        now = time.monotonic()
        session_start = protocol.connected_at or 0.0
        for code in codes:
            seen = protocol.last_seen.get(code)
            fields = protocol.last_fields.get(code)
            if fields and seen is not None and seen >= session_start and now - seen <= max_age:
                return {**fields, "command": code}
        # Counted across sessions: with a link per poll, a per-session count
        # would re-send every unsupported query on every poll.
        misses, missed_at = self._unanswered.get(codes, (0, 0.0))
        if (
            skip_unanswered
            and misses >= UNANSWERED_LIMIT
            and now - missed_at < UNANSWERED_RETRY_S
        ):
            return None
        try:
            decoded = await protocol.request(query_func, codes, timeout)
        except FeederError as exc:
            _LOGGER.debug("Query %s to %s failed: %s", codes, self.address, exc)
            return None
        if decoded is None:
            self._unanswered[codes] = (misses + 1, time.monotonic())
        else:
            self._unanswered.pop(codes, None)
        return decoded

    async def query_schedule(self) -> Optional[List[Dict]]:
        """
        Query current feed schedule.

        Returns:
            List of schedule dictionaries (empty when the feeder has no
            feedings), or None if the feeder did not answer.  Do not treat
            None as an empty schedule: writing that back would erase it.
        """
        decoded = await self._query_state(
            self._protocol.query_feeder_plan,
            "11",
            timeout=4.0,
            max_age=0,
            skip_unanswered=False,
        )
        if decoded is None or "feed_plan_slots" not in decoded:
            _LOGGER.debug("No schedule from %s", self.address)
            return None
        return [dict(slot) for slot in decoded["feed_plan_slots"]]

    async def get_device_info(self) -> Optional[Dict]:
        """
        Query device name and firmware version.

        Returns:
            Dict with the reported "device_name" and/or "device_version", or
            None if the feeder did not answer.
        """
        decoded = await self._query_state(
            self._protocol.query_name_version,
            "00",
            timeout=2.0,
            max_age=float("inf"),
            skip_unanswered=False,
        )
        if decoded is None:
            return None
        return {k: decoded[k] for k in ("device_name", "device_version") if decoded.get(k)}

    async def get_child_lock_status(self) -> Optional[bool]:
        """True if locked, False if unlocked, None if unknown."""
        decoded = await self._query_state(self._protocol.query_child_lock, "0D")
        if decoded is None or "child_lock" not in decoded:
            return None
        return decoded["child_lock"] == 1

    async def get_prompt_sound_status(self) -> Optional[bool]:
        """True if the prompt sound is on, False if off, None if unknown."""
        decoded = await self._query_state(self._protocol.query_reminder_tone, "12")
        if decoded is None or "prompt_sound" not in decoded:
            return None
        return decoded["prompt_sound"] == 1

    async def get_fault_status(self) -> Optional[int]:
        """Raw fault code (0 = no fault), or None. See ``get_fault()``."""
        decoded = await self._query_state(self._protocol.query_fault, "0A")
        if decoded is None or "fault_code" not in decoded:
            return None
        return decoded["fault_code"]

    async def get_fault(self) -> Optional[FaultFlags]:
        """Fault bits, or None if unknown."""
        code = await self.get_fault_status()
        return None if code is None else FaultFlags.from_code(code)

    async def get_power_source(self) -> Optional[PowerSource]:
        """Battery, mains, or mains with backup batteries; None if unknown."""
        decoded = await self._query_state(self._protocol.query_power_mode, "0E")
        if decoded is None:
            return None
        return decoded.get("power_source")

    async def get_power_mode(self) -> Optional[str]:
        """"Battery", "DC Power" or "DC Power + Battery", or None. See ``get_power_source()``."""
        decoded = await self._query_state(self._protocol.query_power_mode, "0E")
        if decoded is None:
            return None
        return decoded.get("power_mode")

    async def get_feeding(self) -> Optional[FeedingStatus]:
        """Current feeding status, or None if unknown."""
        decoded = await self._query_state(self._protocol.query_feeding_status, "09")
        if decoded is None or "feeding_status" not in decoded:
            return None
        return FeedingStatus.from_code(decoded["feeding_status"])

    async def get_feeding_status(self) -> Optional[str]:
        """'idle', 'feeding', 'done', 'failed', or None. See ``get_feeding()``."""
        status = await self.get_feeding()
        return None if status is None else status.value

    async def _get_switch_state(self, cmd_hex: str, key: str) -> Optional[bool]:
        """Read an on/off setting (pushed after connecting, else queried)."""
        decoded = await self._query_state(
            lambda: self._protocol.query_command(cmd_hex), cmd_hex
        )
        if decoded is None or key not in decoded:
            return None
        return bool(decoded[key])

    async def get_led_status(self) -> Optional[bool]:
        """LED indicator on/off, or None if unknown."""
        return await self._get_switch_state("0F", "led")

    async def get_auto_lock_status(self) -> Optional[bool]:
        """Auto-lock on/off, or None if unknown."""
        return await self._get_switch_state("10", "auto_lock")

    async def get_atmosphere_light_status(self) -> Optional[bool]:
        """Atmosphere light on/off, or None if unknown."""
        return await self._get_switch_state("13", "atmosphere_light")

    async def get_long_ring_status(self) -> Optional[bool]:
        """Long ring on/off, or None if unknown."""
        return await self._get_switch_state("19", "long_ring")

    async def get_dnd(self) -> Optional[DndSettings]:
        """Do-not-disturb settings, or None if unknown.

        Asks for the status (17); if that carries no times, asks for the
        setting (18).  Times stay None if the feeder does not report them.
        """
        decoded = await self._query_state(
            self._protocol.query_do_not_disturb,
            (CMD_DO_NOT_DISTURB_STATUS, CMD_DO_NOT_DISTURB),
        )
        if decoded is None or "do_not_disturb" not in decoded:
            return None
        if "dnd_start" not in decoded:
            setting = await self._query_state(
                self._protocol.query_do_not_disturb_setting, CMD_DO_NOT_DISTURB
            )
            if setting is not None and "dnd_start" in setting:
                decoded = setting
        return DndSettings(
            enabled=decoded["do_not_disturb"],
            start_time=decoded.get("dnd_start"),
            end_time=decoded.get("dnd_end"),
        )

    async def get_do_not_disturb(self) -> Optional[Dict]:
        """
        Do Not Disturb as {enabled, start_time, end_time}, or None if unknown or
        if the feeder did not report the times. See ``get_dnd()``.
        """
        dnd = await self.get_dnd()
        if dnd is None or dnd.start_time is None or dnd.end_time is None:
            return None
        return {"enabled": dnd.enabled, "start_time": dnd.start_time, "end_time": dnd.end_time}

    def get_last_feed_result(self) -> Optional[Dict]:
        """Newest feed record (legacy dict shape), or None. See ``get_feed_records()``."""
        return self._protocol.last_feed_result

    def get_feed_records(self) -> List[FeedRecord]:
        """Every feed record the feeder reported since this object was created, newest first.

        The feeder sends its recent history (manual and scheduled) after each
        connection and a new record after each feed.
        """
        return self._protocol.feed_records

    async def get_battery_level(self) -> Optional[int]:
        """Always None: no supported model reports a battery percentage."""
        return None

    async def refresh(self, features: Optional[ModelFeatures] = None) -> FeederState:
        """
        Read everything the model supports in one go.

        Connects (or reconnects) once up front and raises
        FeederNotConnectedError if that fails, instead of retrying for every
        value.  Values the feeder pushed recently are not queried again.
        With ``features`` (from ``model_features(name)``) only what the model
        supports is queried; without it everything is tried.
        """
        await self._require_link()

        def has(flag: str) -> bool:
            return features is None or getattr(features, flag)

        state = FeederState()
        is_toy = features is not None and not features.dispenses_food
        info = await self.get_device_info()
        if info:
            state.device_name = info.get("device_name")
            state.firmware = info.get("device_version")
        if not is_toy and self.device_type != "tc02":
            schedule = await self.query_schedule()
            if schedule is not None:
                state.schedule = [
                    ScheduleSlot(tuple(s["weekdays"]), s["time"], s["portions"], s["enabled"])
                    for s in schedule
                ]
            state.feeding_status = await self.get_feeding()
            state.fault = await self.get_fault()
        if has("child_lock"):
            state.child_lock = await self.get_child_lock_status()
        if has("prompt_sound"):
            state.prompt_sound = await self.get_prompt_sound_status()
        if has("indicator_light"):
            state.led = await self.get_led_status()
        if has("auto_lock"):
            state.auto_lock = await self.get_auto_lock_status()
        if has("atmosphere_light"):
            state.atmosphere_light = await self.get_atmosphere_light_status()
        if has("power_source"):
            state.power_source = await self.get_power_source()
        if has("do_not_disturb"):
            state.do_not_disturb = await self.get_dnd()
        if features is None:
            state.long_ring = await self.get_long_ring_status()
        if self.device_type == "tc02":
            state.toy = await self.get_tc02_state()
        state.last_feed = self._protocol.last_feed_record
        return state

    # ------------------------------------------------------------------
    # TC02 (Du-TC02 laser cat teaser)
    # commands 50-59
    # ------------------------------------------------------------------

    async def get_tc02_state(self) -> Dict:
        """TC02 data points the toy reported, as {state_key: value}."""
        result: Dict = {}
        keys = {
            TC02_OPERATION_MODE: ("tc02_operation_mode",),
            TC02_ROTATION_MODE: ("tc02_rotation_mode",),
            TC02_COLOR_RGB: ("tc02_color_r", "tc02_color_g", "tc02_color_b"),
            TC02_MOOD_LIGHT_MODE: ("tc02_mood_light_mode",),
            TC02_LED_COLOR: ("tc02_led_color",),
            TC02_SOUND_EFFECT: ("tc02_sound_effect",),
            TC02_PLAYBACK_FREQ: ("tc02_playback_frequency",),
            TC02_VOLUME: ("tc02_volume",),
            TC02_AUTO_COUNTDOWN: ("tc02_auto_countdown_total", "tc02_auto_countdown_remaining"),
        }
        for cmd, names in keys.items():
            decoded = await self._query_state(
                lambda c=cmd: self._protocol.query_command(c), cmd
            )
            if decoded is not None:
                result.update({k: decoded[k] for k in names if k in decoded})
        return result

    async def _set_tc02(self, cmd: str, value: int, what: str, high: int = 255) -> bool:
        _check_byte(value, what, 0, high)
        return await self._write_setting(cmd, bytes([value]), f"TC02 {what}={value}")

    async def set_tc02_operation_mode(self, value: int) -> bool:
        """Set TC02 operation mode."""
        return await self._set_tc02(TC02_OPERATION_MODE, value, "operation_mode")

    async def set_tc02_rotation_mode(self, value: int) -> bool:
        """Set TC02 rotation mode."""
        return await self._set_tc02(TC02_ROTATION_MODE, value, "rotation_mode")

    async def set_tc02_color_rgb(self, r: int, g: int, b: int) -> bool:
        """Set TC02 RGB color (each channel 0–255)."""
        for value, what in ((r, "red"), (g, "green"), (b, "blue")):
            _check_byte(value, what)
        return await self._write_setting(TC02_COLOR_RGB, bytes([r, g, b]), f"TC02 color=({r},{g},{b})")

    async def set_tc02_mood_light_mode(self, value: int) -> bool:
        """Set TC02 mood light mode."""
        return await self._set_tc02(TC02_MOOD_LIGHT_MODE, value, "mood_light_mode")

    async def set_tc02_led_color(self, value: int) -> bool:
        """Set TC02 LED color preset index."""
        return await self._set_tc02(TC02_LED_COLOR, value, "led_color")

    async def set_tc02_sound_effect(self, value: int) -> bool:
        """Set TC02 sound effect index."""
        return await self._set_tc02(TC02_SOUND_EFFECT, value, "sound_effect")

    async def set_tc02_playback_frequency(self, value: int) -> bool:
        """Set TC02 playback frequency."""
        return await self._set_tc02(TC02_PLAYBACK_FREQ, value, "playback_frequency")

    async def set_tc02_volume(self, value: int) -> bool:
        """Set TC02 volume (0–100)."""
        return await self._set_tc02(TC02_VOLUME, value, "volume", high=100)

    async def set_tc02_auto_mode_countdown(self, value: int) -> bool:
        """Set TC02 auto mode countdown in minutes (total duration, 0–60)."""
        return await self._set_tc02(TC02_AUTO_COUNTDOWN, value, "auto_mode_countdown", high=60)

    # ------------------------------------------------------------------
    # Listeners and status
    # ------------------------------------------------------------------

    def add_state_listener(
        self, listener: Callable[[Dict[str, Any]], None]
    ) -> Callable[[], None]:
        """Call ``listener`` with the decoded fields of every state notification.

        Covers both replies to queries and values the feeder pushes on its own,
        e.g. the child lock re-locking itself, feeding status changes, faults,
        or feed records after a feed.  Keys are the same as in
        ``FeederBLEProtocol.decode_notification`` (``child_lock``,
        ``feeding_status_text``, ``fault_code``, ``feed_records``, ...).
        Runs in the event loop; must not block.  Returns an unsubscribe function.
        """
        return self._add_listener(self._protocol._state_listeners, listener)

    def add_feed_record_listener(
        self, listener: Callable[[List[FeedRecord]], None]
    ) -> Callable[[], None]:
        """Call ``listener`` with feed records not seen before (oldest first).

        Records are de-duplicated for the lifetime of this object, but the
        history the feeder sends after the first connection is new to it:
        filter by ``FeedRecord.time`` if you only want feeds from now on.
        Returns an unsubscribe function.
        """
        return self._add_listener(self._protocol._record_listeners, listener)

    def add_connection_listener(
        self, listener: Callable[[bool], None]
    ) -> Callable[[], None]:
        """Call ``listener(True)`` when a session is up and ``listener(False)``
        when the link drops or is closed. Returns an unsubscribe function."""
        return self._add_listener(self._protocol._connection_listeners, listener)

    @staticmethod
    def _add_listener(listeners: list, listener: Callable) -> Callable[[], None]:
        listeners.append(listener)

        def remove() -> None:
            if listener in listeners:
                listeners.remove(listener)

        return remove

    @property
    def last_error(self) -> Optional[str]:
        """Why the most recent connection attempt failed, or None."""
        return self._protocol.last_error

    @property
    def verification_rejected(self) -> bool:
        """True if the feeder rejected the verification code on the last attempt."""
        return self._protocol.last_error == _VERIFICATION_REJECTED

    @property
    def is_connected(self) -> bool:
        """Check if device is connected"""
        return self._connected and (
            self._protocol.client is not None and self._protocol.client.is_connected
        )
