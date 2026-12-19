"""
Low-level BLE protocol implementation for Petnetizen feeders.

Frames sent to the feeder:   EA <cmd> <len> <data...> 00 AE
Frames from the feeder:      EB <cmd> <len> <data...> <chk> AE  (chk is not checked)

Incoming notifications are reassembled into frames (a long frame can arrive in
several notifications when the MTU is small) and every frame is validated
(header, length byte, footer) before anything is decoded from it.  A frame
that fails validation is dropped: decoding garbage would put wrong values into
the state, and the schedule decoded here is written back by callers.
"""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from typing import Any, Optional, List, Tuple

from bleak import BleakClient, BleakScanner
from bleak.backends.characteristic import BleakGATTCharacteristic

from .types import (
    FaultFlags,
    FeederNotConnectedError,
    FeederWriteError,
    FeedingStatus,
    FeedRecord,
    PowerSource,
    WEEKDAY_BITS,
    WEEKDAY_ORDER,
)

_LOGGER = logging.getLogger(__name__)

# BLE UUIDs for different device types
FEEDER_SERVICE_UUID = "0000ae30-0000-1000-8000-00805f9b34fb"
FEEDER_WRITE_UUID = "0000ae01-0000-1000-8000-00805f9b34fb"
FEEDER_NOTIFY_UUID = "0000ae02-0000-1000-8000-00805f9b34fb"

JK_FEEDER_SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
JK_FEEDER_WRITE_UUID = "0000fff2-0000-1000-8000-00805f9b34fb"
JK_FEEDER_NOTIFY_UUID = "0000fff1-0000-1000-8000-00805f9b34fb"

ALI_FEEDER_SERVICE_UUID = "0000ffff-0000-1000-8000-00805f9b34fb"
ALI_FEEDER_WRITE_UUID = "0000ff01-0000-1000-8000-00805f9b34fb"
ALI_FEEDER_NOTIFY_UUID = "0000ff02-0000-1000-8000-00805f9b34fb"

DEFAULT_VERIFICATION_CODE = "00000000"

# A device-initiated CMD_HEARTBEAT arriving this soon after we sent one is the
# feeder's reply to ours, not a ping that needs an echo.
HEARTBEAT_ACK_WINDOW_S = 5.0
# A time-sync frame from the feeder this soon after ours is taken as its
# answer, not a new request (guards against a sync ping-pong).
TIME_SYNC_ECHO_WINDOW_S = 2.0

# How long send_verification_code() waits for the SET_FAMILY_ID reply.
VERIFICATION_REPLY_TIMEOUT_S = 2.0

# Fragments of one frame must arrive within this window; older partial data is dropped.
FRAGMENT_TIMEOUT_S = 1.0

# Pause between attempts to enable notifications.
NOTIFY_RETRY_DELAY_S = 2.0

# Feed records kept for de-duplication and get_feed_records().
MAX_FEED_RECORDS = 100

FRAME_HEADER_RX = 0xEB
FRAME_HEADER_TX = 0xEA
FRAME_FOOTER = 0xAE

# decode_notification() keys that describe the frame rather than device state.
_FRAME_KEYS = frozenset(
    {
        "raw", "raw_bytes", "header", "command", "command_name", "footer",
        "length", "crc", "data_hex", "data_bytes", "error", "records",
    }
)

# Command IDs
CMD_QUERY_NAME_VERSION = "00"
CMD_SET_NAME = "01"
CMD_RESTORE_FACTORY = "02"
CMD_HEARTBEAT = "03"
CMD_QUERY_MAC = "04"
CMD_SYNC_TIME = "05"
CMD_SET_FAMILY_ID = "06"
CMD_SET_FEEDER_PLAN = "07"
CMD_FEEDING = "08"
CMD_FEEDING_STATUS = "09"
CMD_FAULT = "0A"
CMD_PLAN_FEED_RESULT = "0B"
CMD_MANUAL_FEED_RESULT = "0C"
CMD_CHILD_LOCK = "0D"
CMD_POWER_SUPPLY_METHOD = "0E"
CMD_CONTROL_LED = "0F"
CMD_AUTO_LOCK = "10"
CMD_QUERY_FEEDER_PLAN = "11"
CMD_REMINDER_TONE = "12"
CMD_ATMOSPHERE_LIGHT = "13"
CMD_DO_NOT_DISTURB_STATUS = "17"
CMD_DO_NOT_DISTURB = "18"
CMD_LONG_RING = "19"

# Writing one of these makes the cached state of the others stale as well.
_RELATED_COMMANDS = {
    CMD_DO_NOT_DISTURB: (CMD_DO_NOT_DISTURB_STATUS,),
    CMD_DO_NOT_DISTURB_STATUS: (CMD_DO_NOT_DISTURB,),
}

# CP01B (DU-CP01B interactive cat toy) real_tag command bytes from DpCp01b enum.
# Kept for reference: the CP01B uses a different frame format, see models.py.
CP01B_ROTATION_MODE  = "2F"
CP01B_PLAYBACK_FREQ  = "31"
CP01B_SOUND_EFFECT   = "32"
CP01B_OPERATION_MODE = "33"
CP01B_VOLUME         = "34"
CP01B_AUTO_COUNTDOWN = "35"
CP01B_PROMPT_SOUND   = "36"
CP01B_FUN_MODE       = "3E"

# Du-TC02 (laser cat teaser) command bytes
TC02_OPERATION_MODE  = "50"
TC02_ROTATION_MODE   = "51"
TC02_COLOR_RGB       = "52"  # 3-byte payload: R G B (each 0-255)
TC02_MOOD_LIGHT_MODE = "53"
TC02_LED_COLOR       = "54"
TC02_SOUND_EFFECT    = "55"
TC02_PLAYBACK_FREQ   = "56"
TC02_VOLUME          = "57"
TC02_AUTO_COUNTDOWN  = "59"  # 2-byte payload: total_minutes remaining_minutes

_COMMAND_NAMES = {
    "00": "NAME_AND_VERSION",
    "01": "SET_NAME",
    "02": "RESTORE_FACTORY",
    "03": "HEARTBEAT",
    "04": "QUERY_MAC",
    "05": "SYNC_TIME",
    "06": "SET_FAMILY_ID",
    "07": "SET_FEEDER_PLAN",
    "08": "FEEDING",
    "09": "FEEDING_STATUS",
    "0A": "FAULT",
    "0B": "PLAN_FEED_RESULT",
    "0C": "MANUAL_FEED_RESULT",
    "0D": "CHILD_LOCK",
    "0E": "POWER_SUPPLY_METHOD",
    "0F": "CONTROL_LED",
    "10": "AUTO_LOCK",
    "11": "QUERY_FEEDER_PLAN",
    "12": "REMINDER_TONE",
    "13": "ATMOSPHERE_LIGHT",
    "17": "DO_NOT_DISTURB_STATUS",
    "18": "DO_NOT_DISTURB",
    "19": "LONG_RING",
}

# 1-byte boolean data points: command -> state key.
_BOOL_COMMANDS = {
    "0F": "led",
    "10": "auto_lock",
    "13": "atmosphere_light",
    "19": "long_ring",
}

# 1-byte TC02 data points: command -> state key.
_TC02_INT_COMMANDS = {
    TC02_OPERATION_MODE: "tc02_operation_mode",
    TC02_ROTATION_MODE: "tc02_rotation_mode",
    TC02_MOOD_LIGHT_MODE: "tc02_mood_light_mode",
    TC02_LED_COLOR: "tc02_led_color",
    TC02_SOUND_EFFECT: "tc02_sound_effect",
    TC02_PLAYBACK_FREQ: "tc02_playback_frequency",
    TC02_VOLUME: "tc02_volume",
}

_POWER_MODE_TEXT = {
    PowerSource.BATTERY: "Battery",
    PowerSource.DC: "DC Power",
    PowerSource.DC_AND_BATTERY: "DC Power + Battery",
}


# Service UUIDs for connection (per device type)
FEEDER_SERVICE_UUIDS = [
    FEEDER_SERVICE_UUID,
    JK_FEEDER_SERVICE_UUID,
    ALI_FEEDER_SERVICE_UUID,
]

# Advertised name prefixes of feeders (the app's bleName values all start with "Du-"/"DU-").
FEEDER_NAME_PREFIXES = ("DU-", "JK", "ALI")


def detect_device_type(device_name: Optional[str] = None) -> str:
    """Detect device type from name"""
    if not device_name:
        return "standard"

    name_upper = device_name.upper()
    if name_upper.startswith("JK"):
        return "jk"
    elif name_upper.startswith("ALI"):
        return "ali"
    elif "CP01B" in name_upper:
        return "cp01b"
    elif "F14B" in name_upper:
        return "f14b"
    elif "TC02" in name_upper:
        return "tc02"
    return "standard"


def _is_feeder_by_name(name: str) -> bool:
    """True if the advertised name starts with a known feeder name prefix."""
    if not name or not name.strip():
        return False
    name_upper = name.strip().upper()
    return any(name_upper.startswith(p.upper()) for p in FEEDER_NAME_PREFIXES)


async def discover_feeders(timeout: float = 10.0) -> List[Tuple[str, str, str]]:
    """
    Scan for Petnetizen feeder devices via BLE.

    Uses an unfiltered BLE scan, then recognizes feeders by advertised name
    prefix (``Du-``/``DU-`` like the app's model names, plus ``JK``/``ALI``).

    Returns:
        List of (address, name, device_type) for each feeder found.
        address is normalized (e.g. "E6:C0:07:09:A3:D3"), name is the advertised name,
        device_type is as returned by ``detect_device_type``.
    """
    devices = await BleakScanner.discover(timeout=timeout)
    result: List[Tuple[str, str, str]] = []
    seen: set = set()
    for d in devices:
        name = (d.name or "").strip()
        if not _is_feeder_by_name(name):
            continue
        addr = d.address if isinstance(d.address, str) else str(d.address)
        if len(addr) == 12 and ":" not in addr:
            addr = ":".join(addr[i : i + 2] for i in range(0, 12, 2))
        if addr in seen:
            continue
        seen.add(addr)
        dev_type = detect_device_type(name)
        result.append((addr, name, dev_type))
    return result


def decode_fault_flags(fault_code: int) -> dict:
    """Split a FAULT (0A) code into the problems the app shows.

    The app treats ``low_battery`` as meaningful only while running on batteries.
    See also ``FaultFlags.from_code``.
    """
    flags = FaultFlags.from_code(fault_code)
    return {
        "stuck_grain": flags.stuck_grain,
        "food_blocked": flags.food_blocked,
        "out_of_food": flags.out_of_food,
        "low_battery": flags.low_battery,
    }


def _decode_weekdays(value: int) -> list:
    return [day for day in WEEKDAY_ORDER if value & WEEKDAY_BITS[day]]


def _decode_schedule(data: bytes) -> list:
    """QUERY_FEEDER_PLAN reply: 5 bytes per slot, from offset 0, no count byte."""
    if len(data) % 5:
        raise ValueError(f"schedule data is {len(data)} bytes, not a multiple of 5")
    slots = []
    for offset in range(0, len(data), 5):
        week, hour, minute, portions, enabled = data[offset : offset + 5]
        if hour > 23 or minute > 59:
            raise ValueError(f"schedule slot time {hour}:{minute} out of range")
        slots.append(
            {
                "weekdays": _decode_weekdays(week),
                "time": f"{hour:02d}:{minute:02d}",
                "portions": portions,
                "enabled": enabled == 1,
            }
        )
    return slots


def _decode_feed_records(data: bytes, scheduled: bool) -> list:
    """Feed reports (0B scheduled, 0C manual): 9 bytes per record, newest first.

    YY MM DD hh mm ss, portions dispensed, portions requested, fault bits
    in that order.
    """
    if len(data) % 9:
        raise ValueError(f"feed report data is {len(data)} bytes, not a multiple of 9")
    records = []
    for offset in range(0, len(data), 9):
        r = data[offset : offset + 9]
        try:
            when = datetime(2000 + r[0], r[1], r[2], r[3], r[4], r[5])
        except ValueError:
            # e.g. a feed made while the feeder's clock was lost; keep the rest.
            _LOGGER.debug("Skipping feed record with an invalid time: %s", r.hex().upper())
            continue
        records.append(
            FeedRecord(
                time=when,
                scheduled=scheduled,
                dispensed=r[6],
                requested=r[7],
                fault=FaultFlags.from_code(r[8]),
            )
        )
    return records


class FeederBLEProtocol:
    """Low-level BLE protocol handler for feeder devices"""

    def __init__(
        self,
        device_address: str,
        device_type: Optional[str] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ):
        self.device_address = device_address
        self.device_type = device_type or detect_device_type()
        self._managed_connection = False
        # Wall-clock time for the feeder (it keeps local time, no time zone).
        self.clock: Callable[[], datetime] = clock or datetime.now

        # Select UUIDs based on device type
        if self.device_type == "jk":
            self.service_uuid = JK_FEEDER_SERVICE_UUID
            self.write_uuid = JK_FEEDER_WRITE_UUID
            self.notify_uuid = JK_FEEDER_NOTIFY_UUID
        elif self.device_type == "ali":
            self.service_uuid = ALI_FEEDER_SERVICE_UUID
            self.write_uuid = ALI_FEEDER_WRITE_UUID
            self.notify_uuid = ALI_FEEDER_NOTIFY_UUID
        else:  # standard
            self.service_uuid = FEEDER_SERVICE_UUID
            self.write_uuid = FEEDER_WRITE_UUID
            self.notify_uuid = FEEDER_NOTIFY_UUID

        self.client: Optional[BleakClient] = None
        # Last frames received (for diagnostics).
        self.received_data: deque = deque(maxlen=50)
        self.write_characteristic = None
        self.notify_characteristic = None
        self.supports_write_response = False
        self.supports_write_no_response = True

        # Link bookkeeping, used to log exactly when and how a link died.
        self.connected_at: Optional[float] = None  # time.monotonic()
        self.last_notification_at: Optional[float] = None
        self.last_error: Optional[str] = None
        # Set by FeederDevice once the session is fully up; drops before that
        # are part of connection setup and only logged at DEBUG.
        self.session_ready = False
        self.dropped_after: Optional[float] = None  # seconds after link-up
        self._expected_disconnect = False
        self._last_heartbeat_sent_at: Optional[float] = None
        self._last_time_sync_sent_at: Optional[float] = None
        self._verification_result: Optional[bool] = None
        self._verification_event = asyncio.Event()
        self.last_time_sync: Optional[datetime] = None

        # Incoming bytes not yet forming a whole frame, and when they started.
        self._rx_buffer = bytearray()
        self._rx_started = 0.0

        # Device state decoded from every notification (pushed or requested),
        # and when each command was last seen (time.monotonic()).
        self.last_state: dict = {}
        self.last_seen: dict = {}  # command -> time.monotonic() of its last decoded fields
        self.last_fields: dict = {}  # command -> the fields its last frame decoded
        self._waiters: list = []  # (frozenset of command codes, Future, match or None)
        self._state_listeners: list = []  # callables taking the decoded state fields
        self._record_listeners: list = []  # callables taking a list of new FeedRecords
        self._connection_listeners: list = []  # callables taking True (up) / False (down)
        self._feed_records: dict = {}  # FeedRecord.key -> FeedRecord
        self._tasks: set = set()  # background tasks (kept referenced until done)

    def hex_string_to_bytes(self, hex_string: str) -> bytes:
        """Convert hex string to bytes"""
        return bytes.fromhex(hex_string.replace(" ", "").replace("-", ""))

    def bytes_to_hex_string(self, data: bytes) -> str:
        """Convert bytes to hex string"""
        return data.hex().upper()

    def encode_command(
        self, command: str, length: Optional[int] = None, action_hex: str = ""
    ) -> bytes:
        """
        Encode a command according to Tuya BLE protocol.

        Format: EA + Command + Length + Data + CRC(00) + AE
        """
        # Whatever we send (query or set) makes the cached value for that
        # command (and its siblings) stale until the feeder answers.
        self.last_seen.pop(command, None)
        for related in _RELATED_COMMANDS.get(command, ()):
            self.last_seen.pop(related, None)
        data_bytes = self.hex_string_to_bytes(action_hex) if action_hex else b""
        if length is None:
            length = len(data_bytes)
        if length != len(data_bytes) or length > 255:
            raise ValueError(f"bad payload length {length} for {len(data_bytes)} data bytes")
        return bytes(
            [FRAME_HEADER_TX, int(command, 16), length, *data_bytes, 0x00, FRAME_FOOTER]
        )

    # ------------------------------------------------------------------
    # Incoming frames
    # ------------------------------------------------------------------

    def decode_notification(self, data: bytes) -> dict:
        """Decode one complete feeder frame.

        Returns a dict of frame fields plus decoded state; on an invalid frame
        it contains ``error`` and no state.
        """
        data = bytes(data)
        result: dict = {"raw": self.bytes_to_hex_string(data), "raw_bytes": data}
        if len(data) < 5:
            result["error"] = "frame too short"
            return result
        command_hex = f"{data[1]:02X}"
        length = data[2]
        result.update(
            header=f"{data[0]:02X}",
            command=command_hex,
            command_name=_COMMAND_NAMES.get(command_hex, "UNKNOWN"),
            length=length,
            footer=f"{data[-1]:02X}",
            crc=f"{data[-2]:02X}",
        )
        if data[0] != FRAME_HEADER_RX:
            result["error"] = f"bad header {data[0]:02X}"
            return result
        if len(data) != length + 5:
            result["error"] = f"length byte {length} does not match {len(data)}-byte frame"
            return result
        if data[-1] != FRAME_FOOTER:
            result["error"] = f"bad footer {data[-1]:02X}"
            return result
        section = data[3 : 3 + length]
        result["data_hex"] = self.bytes_to_hex_string(section)
        result["data_bytes"] = section
        try:
            self._decode_data(command_hex, section, result)
        except (ValueError, IndexError) as exc:
            result["error"] = str(exc)
            for key in [k for k in result if k not in _FRAME_KEYS]:
                del result[key]
        return result

    def _decode_data(self, cmd: str, d: bytes, result: dict) -> None:
        """Add the decoded state of one data section to ``result``."""
        if cmd == "00" and len(d) >= 12:
            name = d[:12].decode("utf-8", errors="ignore").strip("\x00").strip()
            if name:
                result["device_name"] = name
            version = d[12:].decode("utf-8", errors="ignore").strip("\x00").strip()
            if version:
                result["device_version"] = version
        elif cmd == "06" and len(d) >= 1:
            result["verification_response"] = d[0]
            result["verification_success"] = d[0] == 1
        elif cmd == "07" and len(d) >= 1:
            result["feed_plan_set"] = d[0] == 1
        elif cmd == "08" and len(d) >= 1:
            result["feed_response"] = d[0]
            result["feed_accepted"] = d[0] == 1
            result["feed_response_text"] = "Triggered" if d[0] == 1 else f"Status({d[0]})"
        elif cmd == "09" and len(d) >= 1:
            result["feeding_status"] = d[0]
            status = FeedingStatus.from_code(d[0])
            if status is not None:
                result["feeding_status_text"] = status.value.capitalize()
        elif cmd == "0A" and len(d) >= 1:
            result["fault_code"] = d[0]
        elif cmd in ("0B", "0C"):
            records = _decode_feed_records(d, scheduled=cmd == "0B")
            if records:
                result["records"] = records
                result["feed_records"] = [r.as_dict() for r in records]
        elif cmd == "0D" and len(d) >= 1:
            result["child_lock"] = d[0] == 1
            result["child_lock_text"] = "LOCKED" if d[0] == 1 else "UNLOCKED"
        elif cmd == "0E" and len(d) >= 1:
            source = PowerSource.from_code(d[0])
            if source is not None:
                result["power_source"] = source
                result["power_mode"] = _POWER_MODE_TEXT[source]
        elif cmd == "11":
            result["feed_plan_slots"] = _decode_schedule(d)
        elif cmd == "12" and len(d) >= 1:
            result["prompt_sound"] = d[0] == 1
            result["prompt_sound_text"] = "ON" if d[0] == 1 else "OFF"
        elif cmd in _BOOL_COMMANDS and len(d) >= 1:
            result[_BOOL_COMMANDS[cmd]] = bool(d[0])
        elif cmd in ("17", "18") and len(d) >= 1:
            # 17 is the on/off status (1 byte); 18 is the setting: on/off, start, end.
            if cmd == "18" and len(d) < 5:
                raise ValueError("do-not-disturb setting shorter than 5 bytes")
            result["do_not_disturb"] = d[0] == 1
            if len(d) >= 5:
                if d[1] > 23 or d[2] > 59 or d[3] > 23 or d[4] > 59:
                    raise ValueError("do-not-disturb time out of range")
                result["dnd_start"] = f"{d[1]:02d}:{d[2]:02d}"
                result["dnd_end"] = f"{d[3]:02d}:{d[4]:02d}"
        elif cmd in _TC02_INT_COMMANDS and len(d) >= 1:
            result[_TC02_INT_COMMANDS[cmd]] = d[0]
        elif cmd == TC02_COLOR_RGB and len(d) >= 3:
            result["tc02_color_r"], result["tc02_color_g"], result["tc02_color_b"] = d[:3]
        elif cmd == TC02_AUTO_COUNTDOWN and len(d) >= 2:
            result["tc02_auto_countdown_total"] = d[0]
            result["tc02_auto_countdown_remaining"] = d[1]

    def clear_notifications(self) -> None:
        """Clear the recent-frames log."""
        self.received_data.clear()

    def notification_handler(self, sender: BleakGATTCharacteristic, data: bytearray):
        """Handle notifications from the device: reassemble and process whole frames."""
        _LOGGER.debug(
            "[%s] Notification received: %s (%d bytes)",
            self.device_address,
            data.hex().upper(),
            len(data),
        )
        now = self.last_notification_at = time.monotonic()
        if self._rx_buffer and now - self._rx_started > FRAGMENT_TIMEOUT_S:
            _LOGGER.debug(
                "[%s] Dropping incomplete frame %s",
                self.device_address,
                self._rx_buffer.hex().upper(),
            )
            self._rx_buffer.clear()
        if not self._rx_buffer:
            self._rx_started = now
        self._rx_buffer += data
        while self._rx_buffer:
            buf = self._rx_buffer
            if buf[0] != FRAME_HEADER_RX:
                start = buf.find(bytes([FRAME_HEADER_RX]), 1)
                junk = len(buf) if start < 0 else start
                _LOGGER.debug(
                    "[%s] Dropping data that is not a frame: %s",
                    self.device_address,
                    buf[:junk].hex().upper(),
                )
                del buf[:junk]
                continue
            if len(buf) < 3 or len(buf) < buf[2] + 5:
                break  # wait for the rest of the frame
            size = buf[2] + 5
            if buf[size - 1] != FRAME_FOOTER:
                # Not a frame after all (e.g. EB inside junk): look for the next one.
                del buf[:1]
                continue
            frame = bytes(buf[:size])
            del buf[:size]
            self._rx_started = now
            self._handle_frame(frame, now)

    def _handle_frame(self, frame: bytes, now: float) -> None:
        self.received_data.append(frame)
        decoded = self.decode_notification(frame)
        code = decoded.get("command")
        if "error" in decoded:
            _LOGGER.debug(
                "[%s] Ignoring invalid frame %s: %s",
                self.device_address,
                decoded["raw"],
                decoded["error"],
            )
            return
        fields = {k: v for k, v in decoded.items() if k not in _FRAME_KEYS}
        if fields:
            self.last_seen[code] = now
            self.last_fields[code] = fields
        self.last_state.update(fields)
        if decoded.get("records"):
            self._add_feed_records(decoded["records"])
        for codes, fut, match in list(self._waiters):
            if code not in codes or fut.done():
                continue
            try:
                matched = match is None or match(decoded)
            except Exception:
                _LOGGER.exception("[%s] Reply matcher failed", self.device_address)
                continue
            if matched:
                fut.set_result(decoded)
        if fields:
            for listener in list(self._state_listeners):
                try:
                    listener(fields)
                except Exception:
                    _LOGGER.exception("[%s] State listener failed", self.device_address)

        if code == "06" and "verification_success" in decoded:
            # Reply to SET_FAMILY_ID: only visible when notifications are enabled
            # before the code is sent.
            self._verification_result = decoded["verification_success"]
            self._verification_event.set()
        elif code == "05":
            # The feeder asks for the time (e.g. after a power outage); the app
            # answers at once.
            sent_at = self._last_time_sync_sent_at
            if sent_at is not None and now - sent_at < TIME_SYNC_ECHO_WINDOW_S:
                _LOGGER.debug("[%s] Time sync acknowledged", self.device_address)
            else:
                _LOGGER.debug("[%s] Device requested time sync", self.device_address)
                self._spawn(self.send_sync_time())
        elif code == "03":
            # The feeder answers each of *our* heartbeats with EB 03 00 00 AE;
            # echoing that would ping-pong forever, so only echo its own pings.
            sent_at = self._last_heartbeat_sent_at
            if sent_at is not None and now - sent_at < HEARTBEAT_ACK_WINDOW_S:
                _LOGGER.debug("[%s] Heartbeat acknowledged", self.device_address)
            else:
                _LOGGER.debug("[%s] Device heartbeat ping, echoing", self.device_address)
                self._spawn(self.send_heartbeat())

    def _spawn(self, coro: Awaitable[Any]) -> None:
        """Run ``coro`` in the background, keeping a reference until it is done."""
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()  # no running loop
            return
        self._tasks.add(task)

        def done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                _LOGGER.debug(
                    "[%s] Background reply failed: %s", self.device_address, t.exception()
                )

        task.add_done_callback(done)

    # ------------------------------------------------------------------
    # Feed records
    # ------------------------------------------------------------------

    def _add_feed_records(self, records: list) -> None:
        new = [r for r in records if r.key not in self._feed_records]
        for record in new:
            self._feed_records[record.key] = record
        if len(self._feed_records) > MAX_FEED_RECORDS:
            keep = sorted(self._feed_records.values(), key=lambda r: r.time)[-MAX_FEED_RECORDS:]
            self._feed_records = {r.key: r for r in keep}
        if new:
            new.sort(key=lambda r: r.time)
            for listener in list(self._record_listeners):
                try:
                    listener(list(new))
                except Exception:
                    _LOGGER.exception("[%s] Feed record listener failed", self.device_address)

    @property
    def feed_records(self) -> list:
        """Every feed record seen, newest first."""
        return sorted(self._feed_records.values(), key=lambda r: r.time, reverse=True)

    @property
    def last_feed_record(self) -> Optional[FeedRecord]:
        records = self._feed_records.values()
        return max(records, key=lambda r: r.time) if records else None

    @property
    def last_feed_result(self) -> Optional[dict]:
        """Newest feed record in the legacy dict shape, or None."""
        record = self.last_feed_record
        return record.as_dict() if record else None

    def _notify_connection(self, connected: bool) -> None:
        for listener in list(self._connection_listeners):
            try:
                listener(connected)
            except Exception:
                _LOGGER.exception("[%s] Connection listener failed", self.device_address)

    async def _request_mtu(self, desired_mtu: int = 512) -> int:
        """Request an MTU exchange, mirroring the Android app's requestMtu(512).

        Tries the backend-specific ``request_mtu`` when available (e.g. the
        ESPHome BLE proxy exposes it).  Falls back to reading the current
        ``mtu_size`` property, which is always safe.
        """
        try:
            backend = getattr(self.client, "_backend", None)
            if backend and hasattr(backend, "request_mtu"):
                mtu = await backend.request_mtu(desired_mtu)
                return (
                    mtu
                    if isinstance(mtu, int)
                    else getattr(self.client, "mtu_size", 23)
                )

            if hasattr(self.client, "request_mtu"):
                mtu = await self.client.request_mtu(desired_mtu)
                return (
                    mtu
                    if isinstance(mtu, int)
                    else getattr(self.client, "mtu_size", 23)
                )

            return getattr(self.client, "mtu_size", 23)
        except Exception as exc:
            _LOGGER.debug(
                "[%s] MTU exchange failed (non-fatal): %s",
                self.device_address,
                exc,
            )
            return getattr(self.client, "mtu_size", 23)

    async def _do_start_notify(self) -> bool:
        """Write CCCD 0x0001 to enable notifications, with retry on transient failure."""
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            if not self.client.is_connected:
                self.last_error = "link dropped before notifications were enabled"
                _LOGGER.debug(
                    "[%s] Device disconnected before start_notify (attempt %d)",
                    self.device_address,
                    attempt,
                )
                return False
            try:
                if attempt > 1:
                    await asyncio.sleep(NOTIFY_RETRY_DELAY_S)
                await self.client.start_notify(
                    self.notify_characteristic, self.notification_handler
                )
                _LOGGER.debug(
                    "[%s] Notifications enabled (attempt %d/%d)",
                    self.device_address,
                    attempt,
                    max_attempts,
                )
                return True
            except Exception as exc:
                self.last_error = f"enabling notifications failed: {exc}"
                _LOGGER.debug(
                    "[%s] start_notify failed (attempt %d/%d): %s",
                    self.device_address,
                    attempt,
                    max_attempts,
                    exc,
                )
                if attempt == max_attempts:
                    return False
        return False

    async def enable_notifications(self) -> bool:
        """Enable BLE notifications.  Call after connect(enable_notifications=False)."""
        return await self._do_start_notify()

    async def connect(
        self,
        timeout: float = 10.0,
        ble_client: Optional[BleakClient] = None,
        enable_notifications: bool = True,
    ) -> bool:
        """Connect to the device. If ble_client is provided (e.g. from bleak_retry_connector), use it.

        Failure details are logged at DEBUG and kept in ``last_error``; the
        caller decides whether a failure is worth a warning.
        """
        self.last_error = None
        self.session_ready = False
        self.connected_at = None
        self.dropped_after = None
        self._expected_disconnect = False
        self._verification_result = None
        self._verification_event.clear()
        self._rx_buffer.clear()
        if ble_client is not None:
            _LOGGER.debug("[%s] Using provided BleakClient", self.device_address)
            self.client = ble_client
        else:
            _LOGGER.debug(
                "[%s] Creating BleakClient (timeout=%ss)",
                self.device_address,
                timeout,
            )
            self.client = BleakClient(
                self.device_address,
                disconnected_callback=self.handle_disconnect,
                timeout=timeout,
            )
            try:
                await self.client.connect()
            except Exception as exc:
                self.last_error = f"BLE connect failed: {exc}"
                _LOGGER.debug(
                    "[%s] BLE connect failed: %s",
                    self.device_address,
                    exc,
                )
                return False
        self.connected_at = time.monotonic()
        self.last_notification_at = None

        # Access GATT services discovered during connect().  Modern bleak (0.20+)
        # and HaBleakClientWrapper (bleak-retry-connector) expose services via
        # the client.services property; get_services() no longer exists.
        try:
            services = self.client.services
            if services is None:
                raise RuntimeError(
                    "Service discovery not complete – no services available"
                )
        except Exception as exc:
            self.last_error = f"service discovery failed: {exc}"
            _LOGGER.debug(
                "[%s] Service discovery failed: %s",
                self.device_address,
                exc,
            )
            return False

        try:
            service = services.get_service(self.service_uuid)
            if not service:
                self.last_error = f"service {self.service_uuid} not found on device"
                _LOGGER.debug(
                    "[%s] Service %s not found on device",
                    self.device_address,
                    self.service_uuid,
                )
                return False

            write_char = service.get_characteristic(self.write_uuid)
            notify_char = service.get_characteristic(self.notify_uuid)

            if not write_char or not notify_char:
                self.last_error = "required characteristics not found"
                _LOGGER.debug(
                    "[%s] Required characteristics not found (write=%s, notify=%s)",
                    self.device_address,
                    write_char is not None,
                    notify_char is not None,
                )
                return False

            self.write_characteristic = write_char
            self.notify_characteristic = notify_char

            if hasattr(write_char, "properties"):
                props = write_char.properties
                if isinstance(props, list):
                    self.supports_write_response = (
                        "write" in props or "write-with-response" in props
                    )
                    self.supports_write_no_response = "write-without-response" in props

            # The official Android app (Nordic BLE Manager) requests MTU 512
            # before enabling notifications.  The MTU exchange is a GATT
            # round-trip that confirms the link is ready; without it the
            # subsequent CCCD write for start_notify can hit the feeder
            # before its BLE stack is prepared, causing Error 19 —
            # especially through an ESP32 BLE proxy.
            mtu = await self._request_mtu(512)
            _LOGGER.debug("[%s] MTU: %d", self.device_address, mtu)

            if not enable_notifications:
                # Caller will enable notifications and then authenticate
                # (send the verification code) before using the connection.
                return True

            return await self._do_start_notify()

        except Exception as exc:
            self.last_error = f"post-connect setup failed: {exc}"
            _LOGGER.debug(
                "[%s] Post-connect setup failed: %s",
                self.device_address,
                exc,
            )
            return False

    async def disconnect(self):
        """Disconnect from the device"""
        self._expected_disconnect = True
        if self.client and self.client.is_connected:
            _LOGGER.debug("[%s] Disconnecting", self.device_address)
            try:
                await self.client.stop_notify(self.notify_uuid)
            except Exception as exc:
                _LOGGER.debug(
                    "[%s] Error stopping notifications during disconnect: %s",
                    self.device_address,
                    exc,
                )
            await self.client.disconnect()
            _LOGGER.debug("[%s] Disconnected", self.device_address)
        else:
            _LOGGER.debug(
                "[%s] Disconnect called but not connected", self.device_address
            )

    async def replace_client(
        self, ble_client: BleakClient, enable_notifications: bool = True
    ) -> bool:
        """Replace BleakClient with a freshly connected one (for integration-level reconnection)."""
        self._expected_disconnect = True
        if self.client:
            try:
                if self.client.is_connected:
                    try:
                        await self.client.stop_notify(self.notify_uuid)
                    except Exception:
                        pass
                    await self.client.disconnect()
            except Exception:
                pass
        return await self.connect(
            ble_client=ble_client, enable_notifications=enable_notifications
        )

    async def send_verification_code(
        self, code: str = DEFAULT_VERIFICATION_CODE
    ) -> Optional[bool]:
        """Send the verification code and wait for the feeder's verdict.

        Notifications must already be enabled, otherwise the SET_FAMILY_ID
        reply is lost.  Returns True if the code was accepted, False if it was
        rejected, or None if the write failed or no reply arrived in time.
        """
        command = self.encode_command(CMD_SET_FAMILY_ID, length=4, action_hex=code)
        self._verification_result = None
        self._verification_event.clear()
        try:
            await self.client.write_gatt_char(self.write_uuid, command, response=False)
            _LOGGER.debug("[%s] Verification code sent", self.device_address)
        except Exception as exc:
            self.last_error = f"sending verification code failed: {exc}"
            _LOGGER.debug(
                "[%s] Failed to send verification code: %s",
                self.device_address,
                exc,
            )
            return None
        try:
            await asyncio.wait_for(
                self._verification_event.wait(), VERIFICATION_REPLY_TIMEOUT_S
            )
        except TimeoutError:
            _LOGGER.debug(
                "[%s] No verification reply within %.1fs",
                self.device_address,
                VERIFICATION_REPLY_TIMEOUT_S,
            )
            return None
        _LOGGER.debug(
            "[%s] Verification code %s",
            self.device_address,
            "accepted" if self._verification_result else "rejected",
        )
        return self._verification_result

    async def request(
        self,
        send: Callable[[], Awaitable[Any]],
        codes: Iterable[str],
        timeout: float,
        match: Optional[Callable[[dict], bool]] = None,
    ) -> Optional[dict]:
        """Run ``send()`` and return the first decoded reply whose command is in ``codes``
        (and for which ``match`` returns True, if given).

        Returns as soon as the reply arrives, or None after ``timeout`` seconds.
        Errors raised by ``send()`` propagate.
        """
        fut = asyncio.get_running_loop().create_future()
        entry = (frozenset(codes), fut, match)
        self._waiters.append(entry)
        try:
            await send()
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError:
            return None
        finally:
            self._waiters.remove(entry)

    def handle_disconnect(self, client: BleakClient) -> None:
        """Bleak ``disconnected_callback``: log when and how the link died.

        Pass this (or ``FeederDevice.disconnected_callback``) to whatever
        creates the BleakClient, e.g. ``establish_connection``.
        """
        if client is not self.client:
            return  # a client we already replaced
        now = time.monotonic()
        self._fail_waiters(f"connection to {self.device_address} closed")
        if self._expected_disconnect:
            _LOGGER.debug("[%s] BLE link closed", self.device_address)
            return
        if self.session_ready:
            self._notify_connection(False)
        if self.connected_at is not None:
            self.dropped_after = now - self.connected_at
        since_connect = (
            f"{self.dropped_after:.1f}s after connect"
            if self.dropped_after is not None
            else "while connecting"
        )
        since_rx = (
            f"{now - self.last_notification_at:.1f}s ago"
            if self.last_notification_at
            else "never"
        )
        _LOGGER.log(
            logging.INFO if self.session_ready else logging.DEBUG,
            "[%s] BLE link dropped by feeder at %s, %s (last notification: %s)",
            self.device_address,
            datetime.now().isoformat(timespec="milliseconds"),
            since_connect,
            since_rx,
        )
        self.session_ready = False  # listeners were told; disconnect() must not repeat it

    # ------------------------------------------------------------------
    # Outgoing commands
    # ------------------------------------------------------------------

    def _fail_waiters(self, reason: str) -> None:
        """Release every pending request: its reply can no longer arrive."""
        for _, fut, _ in list(self._waiters):
            if not fut.done():
                fut.set_exception(FeederNotConnectedError(reason))
                fut.exception()  # awaiting it still raises; no "never retrieved" warning

    async def write(self, command: bytes) -> None:
        """Write one encoded frame.

        Raises FeederNotConnectedError when there is no link (reconnecting,
        with verification, is ``FeederDevice``'s job) and FeederWriteError
        when the GATT write fails.
        """
        if not await self._ensure_connected():
            raise FeederNotConnectedError(f"not connected to {self.device_address}")
        try:
            await self.client.write_gatt_char(self.write_uuid, command, response=False)
        except Exception as exc:
            raise FeederWriteError(
                f"writing {command.hex().upper()} to {self.device_address} failed: {exc}"
            ) from exc

    async def send_command(self, cmd_hex: str, data: bytes = b"") -> None:
        """Encode and write ``cmd_hex`` with ``data`` (empty = query)."""
        await self.write(self.encode_command(cmd_hex, len(data), data.hex()))

    async def query_command(self, cmd_hex: str) -> None:
        """Send a length-0 query for ``cmd_hex``; the reply arrives as a notification."""
        await self.send_command(cmd_hex)

    async def query_feeder_plan(self) -> None:
        await self.query_command(CMD_QUERY_FEEDER_PLAN)

    async def query_name_version(self) -> None:
        await self.query_command(CMD_QUERY_NAME_VERSION)

    async def query_fault(self) -> None:
        await self.query_command(CMD_FAULT)

    async def query_power_mode(self) -> None:
        await self.query_command(CMD_POWER_SUPPLY_METHOD)

    async def query_child_lock(self) -> None:
        await self.query_command(CMD_CHILD_LOCK)

    async def query_reminder_tone(self) -> None:
        await self.query_command(CMD_REMINDER_TONE)

    async def query_feeding_status(self) -> None:
        await self.query_command(CMD_FEEDING_STATUS)

    async def query_do_not_disturb(self) -> None:
        await self.query_command(CMD_DO_NOT_DISTURB_STATUS)

    async def query_do_not_disturb_setting(self) -> None:
        await self.query_command(CMD_DO_NOT_DISTURB)

    async def send_sync_time(self, dt: Optional[datetime] = None) -> datetime:
        """Set the feeder clock: EA 05 06 [YY MM DD HH mm ss] 00 AE.

        Returns the time that was sent; raises FeederError on failure.
        """
        if dt is None:
            dt = self.clock()
        data = bytes([dt.year % 100, dt.month, dt.day, dt.hour, dt.minute, dt.second])
        _LOGGER.debug("[%s] Sync time to %s", self.device_address, dt)
        self._last_time_sync_sent_at = time.monotonic()
        await self.send_command(CMD_SYNC_TIME, data)
        self.last_time_sync = dt
        return dt

    async def send_heartbeat(self) -> bool:
        """Send a heartbeat packet (CMD_HEARTBEAT, no payload).

        The feeder answers with EB 03 00 00 AE.  Measured on a Du-W11B
        (fw 110), an established link survives well over two minutes with no
        traffic at all, so this is a liveness probe more than a keep-alive.

        Returns True if the write succeeded, False otherwise (connection lost).
        """
        if not self.client or not self.client.is_connected:
            return False
        command = self.encode_command(CMD_HEARTBEAT, length=0)
        try:
            self._last_heartbeat_sent_at = time.monotonic()
            await self.client.write_gatt_char(self.write_uuid, command, response=False)
            _LOGGER.debug("[%s] Heartbeat sent", self.device_address)
            return True
        except Exception as exc:
            _LOGGER.debug("[%s] Heartbeat write failed: %s", self.device_address, exc)
            return False

    async def _ensure_connected(self) -> bool:
        """True while the link is up.

        Never reconnects: a raw reconnect would skip the verification code,
        and the feeder drops unverified links.  ``FeederDevice`` reconnects
        with a full session (or through the integration's connection factory).
        """
        if self.client and self.client.is_connected:
            return True
        _LOGGER.debug("[%s] Connection lost", self.device_address)
        return False
