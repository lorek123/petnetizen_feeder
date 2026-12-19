"""Typed values returned by the library.

Every field that the feeder did not report is ``None``: callers must never
mistake "unknown" for a real value (e.g. an unanswered schedule query is not
an empty schedule).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional

WEEKDAY_ORDER = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

# Schedule weekday bits.
WEEKDAY_BITS = {"sun": 1, "mon": 2, "tue": 4, "wed": 8, "thu": 16, "fri": 32, "sat": 64}

MAX_PORTIONS = 15  # app params feed_count, same for every model
MAX_SCHEDULE_SLOTS = 10  # app params plan_count, same for every model


class FeederError(RuntimeError):
    """Base class for errors raised by this library."""


class FeederNotConnectedError(FeederError):
    """No usable BLE link to the feeder (never connected, or reconnecting failed)."""


class FeederWriteError(FeederError):
    """A command could not be written to the feeder."""


class FeederVerificationError(FeederError):
    """The feeder rejected the verification code."""


class FeederUnsupportedError(FeederError):
    """The model uses a protocol this library does not implement."""


class FeedingStatus(str, Enum):
    """Feeder state (command 09, app FeederStatus)."""

    IDLE = "idle"
    FEEDING = "feeding"
    DONE = "done"
    FAILED = "failed"

    @classmethod
    def from_code(cls, code: int) -> Optional["FeedingStatus"]:
        return _FEEDING_STATUS_CODES.get(code)


_FEEDING_STATUS_CODES = {
    0: FeedingStatus.IDLE,
    1: FeedingStatus.FEEDING,
    2: FeedingStatus.DONE,
    3: FeedingStatus.FAILED,
}


class PowerSource(str, Enum):
    """Power supply (command 0E, app PowerMode)."""

    BATTERY = "battery"
    DC = "dc"
    DC_AND_BATTERY = "dc_and_battery"  # mains, with backup batteries installed

    @classmethod
    def from_code(cls, code: int) -> Optional["PowerSource"]:
        return _POWER_SOURCE_CODES.get(code)

    @property
    def on_mains(self) -> bool:
        return self is not PowerSource.BATTERY


_POWER_SOURCE_CODES = {
    0: PowerSource.BATTERY,
    1: PowerSource.DC,
    2: PowerSource.DC_AND_BATTERY,
}


@dataclass(frozen=True)
class FaultFlags:
    """Fault bits (command 0A and feed records)."""

    raw: int
    stuck_grain: bool
    food_blocked: bool
    out_of_food: bool
    low_battery: bool  # meaningful only while running on batteries

    @classmethod
    def from_code(cls, code: int) -> "FaultFlags":
        return cls(
            raw=code,
            stuck_grain=bool(code & 0x01),
            food_blocked=bool(code & 0x02),
            out_of_food=bool(code & 0x04),
            low_battery=bool(code & 0x10),
        )

    def problem(self, power_source: Optional[PowerSource] = None) -> bool:
        """True if any fault needs attention.

        The low-battery bit only counts when the feeder is known to run on
        batteries, as in the app.
        """
        low_battery = self.low_battery and power_source is PowerSource.BATTERY
        return self.stuck_grain or self.food_blocked or self.out_of_food or low_battery


@dataclass(frozen=True)
class ScheduleSlot:
    """One scheduled feeding as the feeder reports it."""

    weekdays: tuple[str, ...]  # in WEEKDAY_ORDER; empty = never
    time: str  # "HH:MM"
    portions: int
    enabled: bool

    def as_dict(self) -> dict:
        return {
            "weekdays": list(self.weekdays),
            "time": self.time,
            "portions": self.portions,
            "enabled": self.enabled,
        }


@dataclass(frozen=True)
class DndSettings:
    """Do-not-disturb (commands 17/18). Times are None if the feeder did not report them."""

    enabled: bool
    start_time: Optional[str] = None
    end_time: Optional[str] = None


@dataclass(frozen=True)
class FeedRecord:
    """One feeding the feeder recorded (commands 0B/0C)."""

    time: datetime  # feeder local time, naive
    scheduled: bool  # 0B plan feed, else 0C manual feed
    dispensed: int
    requested: int
    fault: FaultFlags

    @property
    def success(self) -> bool:
        """All portions out and no dispensing fault (low battery is not one)."""
        return self.dispensed >= self.requested and not (
            self.fault.stuck_grain or self.fault.food_blocked or self.fault.out_of_food
        )

    @property
    def key(self) -> tuple:
        """Identity used to de-duplicate records the feeder reports again."""
        return (self.time, self.scheduled, self.dispensed, self.requested, self.fault.raw)

    def as_dict(self) -> dict:
        """Legacy dict shape (``get_last_feed_result``)."""
        return {
            "timestamp": self.time.strftime("%Y-%m-%d %H:%M:%S"),
            "portions": self.dispensed,
            "requested": self.requested,
            "feed_type": "Plan" if self.scheduled else "Manual",
            "status": "Success" if self.success else "Failed",
            "fault_code": self.fault.raw,
        }


class FeedOutcome(str, Enum):
    DISPENSED = "dispensed"  # the feeder reported the feed as done
    FAILED = "failed"  # the feeder reported the feed as failed (see record/fault)
    ACKNOWLEDGED = "acknowledged"  # accepted, but no completion report arrived in time
    REJECTED = "rejected"  # the feeder refused the command (e.g. busy)
    NO_RESPONSE = "no_response"  # written, but the feeder never answered


@dataclass(frozen=True)
class FeedResult:
    """What happened to a manual feed. Truthy unless it was refused, unanswered or failed."""

    outcome: FeedOutcome
    portions: int
    record: Optional[FeedRecord] = None

    def __bool__(self) -> bool:
        return self.outcome in (FeedOutcome.DISPENSED, FeedOutcome.ACKNOWLEDGED)


@dataclass
class FeederState:
    """Everything one ``refresh()`` read. ``None`` = not reported (or not supported)."""

    device_name: Optional[str] = None
    firmware: Optional[str] = None
    schedule: Optional[list[ScheduleSlot]] = None
    child_lock: Optional[bool] = None
    prompt_sound: Optional[bool] = None
    led: Optional[bool] = None
    auto_lock: Optional[bool] = None
    atmosphere_light: Optional[bool] = None
    long_ring: Optional[bool] = None
    fault: Optional[FaultFlags] = None
    feeding_status: Optional[FeedingStatus] = None
    power_source: Optional[PowerSource] = None
    do_not_disturb: Optional[DndSettings] = None
    last_feed: Optional[FeedRecord] = None
    toy: dict = field(default_factory=dict)  # TC02 data points, by state key
