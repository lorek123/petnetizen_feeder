"""
Petnetizen Feeder BLE Library

A Python library for controlling Petnetizen automatic pet feeders via Bluetooth Low Energy.
Based on reverse engineering of the official Android app. Home Assistant–friendly.

Example usage:
    from petnetizen_feeder import FeederDevice, FeedSchedule, Weekday

    async def main():
        feeder = FeederDevice("E6:C0:07:09:A3:D3")
        await feeder.connect()

        # Manual feed with 2 portions
        await feeder.feed(portions=2)

        # Set schedule: 8:00 AM every day, 1 portion
        await feeder.set_schedule([
            FeedSchedule(
                weekdays=Weekday.ALL_DAYS,
                time="08:00",
                portions=1,
                enabled=True,
            )
        ])

        # Toggle child lock
        await feeder.set_child_lock(False)  # Unlock

        # Toggle sound
        await feeder.set_sound(True)  # Enable

        await feeder.disconnect()

    asyncio.run(main())
"""

from .feeder import (
    ConnectionFactory,
    FeederDevice,
    FeedSchedule,
    Weekday,
    discover_feeders,
)
from .models import MODEL_FEATURES, ModelFeatures, model_features
from .protocol import decode_fault_flags, detect_device_type
from .types import (
    MAX_PORTIONS,
    MAX_SCHEDULE_SLOTS,
    WEEKDAY_ORDER,
    DndSettings,
    FaultFlags,
    FeederError,
    FeederNotConnectedError,
    FeederState,
    FeederUnsupportedError,
    FeederVerificationError,
    FeederWriteError,
    FeedingStatus,
    FeedOutcome,
    FeedRecord,
    FeedResult,
    PowerSource,
    ScheduleSlot,
)

__version__ = "0.13.0"
__all__ = [
    "MAX_PORTIONS",
    "MAX_SCHEDULE_SLOTS",
    "WEEKDAY_ORDER",
    "ConnectionFactory",
    "DndSettings",
    "FaultFlags",
    "FeederError",
    "FeederNotConnectedError",
    "FeederState",
    "FeederUnsupportedError",
    "FeederVerificationError",
    "FeederWriteError",
    "FeedingStatus",
    "FeedOutcome",
    "FeedRecord",
    "FeedResult",
    "PowerSource",
    "ScheduleSlot",
    "detect_device_type",
    "FeederDevice",
    "FeedSchedule",
    "MODEL_FEATURES",
    "ModelFeatures",
    "Weekday",
    "decode_fault_flags",
    "discover_feeders",
    "model_features",
]
