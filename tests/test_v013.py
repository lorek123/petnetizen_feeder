"""0.13: frame validation, truthful writes and feeds, typed values, listeners."""

import asyncio
from datetime import datetime

import pytest

from petnetizen_feeder import (
    FeederDevice,
    FeederNotConnectedError,
    FeederUnsupportedError,
    FeederWriteError,
    FeedingStatus,
    FeedOutcome,
    FeedSchedule,
    PowerSource,
    Weekday,
    model_features,
)
from petnetizen_feeder import feeder as feeder_mod
from petnetizen_feeder.protocol import FeederBLEProtocol

from .test_connection import (  # noqa: F401 (fast_timing is an autouse fixture)
    ADDRESS,
    MANUAL_DUMP,
    PUSHED_STATE,
    FakeClient,
    fast_timing,
    frame,
    make_feeder,
)


@pytest.fixture(autouse=True)
def short_timeouts(monkeypatch):
    monkeypatch.setattr(feeder_mod, "SET_REPLY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(feeder_mod, "FEED_ACK_TIMEOUT_S", 0.1)
    monkeypatch.setattr(feeder_mod, "FEED_RESULT_TIMEOUT_S", 0.2)
    monkeypatch.setattr(feeder_mod, "FEED_REPORT_GRACE_S", 0.1)


class FailingClient(FakeClient):
    """A link that is up but rejects writes of some commands."""

    def __init__(self, fail_cmds, **kwargs):
        super().__init__(**kwargs)
        self.fail_cmds = set(fail_cmds)

    async def write_gatt_char(self, uuid, data, response=False):
        if data[1] in self.fail_cmds:
            raise RuntimeError("GATT write failed")
        await super().write_gatt_char(uuid, data, response)


def decode(data):
    return FeederBLEProtocol(ADDRESS).decode_notification(data)


# --- Frames -----------------------------------------------------------------------


def test_schedule_has_no_count_byte():
    """Slot 1 = Sunday only (0x01) used to be read as a slot count, garbling the plan."""
    decoded = decode(frame(0x11, 0x01, 8, 0, 1, 1, 0x7F, 18, 0, 2, 0))
    assert decoded["feed_plan_slots"] == [
        {"weekdays": ["sun"], "time": "08:00", "portions": 1, "enabled": True},
        {"weekdays": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
         "time": "18:00", "portions": 2, "enabled": False},
    ]


def test_empty_schedule_is_an_empty_list():
    assert decode(frame(0x11))["feed_plan_slots"] == []


@pytest.mark.parametrize(
    "data",
    [
        bytes([0x00, 0x0D, 0x01, 0x01, 0x00, 0xAE]),  # bad header
        bytes([0xEB, 0x0D, 0x02, 0x01, 0x00, 0xAE]),  # length byte too big
        bytes([0xEB, 0x0D, 0x01, 0x01, 0x00, 0x00]),  # bad footer
        frame(0x11, 0x7F, 8, 0, 1),  # truncated schedule slot
        frame(0x11, 0x7F, 25, 0, 1, 1),  # hour out of range
        frame(0x18, 1, 22, 0),  # DND setting too short
    ],
)
def test_invalid_frames_carry_no_state(data):
    decoded = decode(data)
    assert "error" in decoded
    assert not {"child_lock", "feed_plan_slots", "feed_records", "do_not_disturb"} & decoded.keys()


def test_record_with_impossible_date_is_skipped_not_the_frame():
    bad = (0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 1, 1, 0)
    good = (26, 12, 19, 21, 15, 5, 3, 3, 0)
    decoded = decode(frame(0x0C, *bad, *good))
    assert "error" not in decoded
    (record,) = decoded["records"]
    assert (record.time, record.dispensed) == (datetime(2026, 12, 19, 21, 15, 5), 3)


async def test_fragmented_frame_is_reassembled_and_garbage_dropped():
    client = FakeClient()
    feeder, _ = make_feeder([client])
    seen = []
    feeder.add_state_listener(seen.append)
    assert await feeder.connect()
    plan = frame(0x11, 0x7F, 8, 0, 2, 1, 0x01, 18, 30, 1, 1)
    client._notify(plan[:7])
    client._notify(plan[7:])
    client._notify(bytes([0x12, 0x34]))  # not a frame
    client._notify(frame(0x0D, 0x00) + frame(0x0F, 0x01))  # two frames at once
    plans = [fields["feed_plan_slots"] for fields in seen if "feed_plan_slots" in fields]
    assert len(plans) == 1
    assert plans[0][1] == {
        "weekdays": ["sun"], "time": "18:30", "portions": 1, "enabled": True,
    }
    assert {"child_lock": 0, "child_lock_text": "UNLOCKED"} in seen
    assert {"led": True} in seen
    await feeder.disconnect()


def test_real_feed_report_decodes_all_records():
    records = decode(MANUAL_DUMP)["records"]
    assert len(records) == 10
    assert records[0].time == datetime(2026, 12, 11, 13, 21, 10)
    assert not records[0].scheduled and records[0].success


def test_power_source_and_feeding_status_codes():
    assert decode(frame(0x0E, 0x02))["power_source"] is PowerSource.DC_AND_BATTERY
    assert "power_source" not in decode(frame(0x0E, 0x07))  # unknown, not "DC Power"
    assert "feeding_status_text" not in decode(frame(0x09, 0x55))
    assert "battery_level" not in decode(frame(0x09, 0, 0, 0, 0, 0, 80))


# --- Writes -----------------------------------------------------------------------


async def test_failed_write_raises_instead_of_reporting_success():
    client = FailingClient({0x0F, 0x18, 0x07})
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    with pytest.raises(FeederWriteError):
        await feeder.set_led(True)
    with pytest.raises(FeederWriteError):
        await feeder.set_do_not_disturb(True, "22:00", "07:00")
    with pytest.raises(FeederWriteError):
        await feeder.set_schedule([FeedSchedule(["mon"], "08:00", 1)])
    await feeder.disconnect()


async def test_writes_need_a_connection():
    feeder = FeederDevice(ADDRESS, device_type="standard")
    with pytest.raises(FeederNotConnectedError):
        await feeder.set_led(True)


async def test_setter_returns_true_on_echo_and_without_one():
    client = FakeClient(replies={0x0D: frame(0x0D, 0x01)})
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    assert await feeder.set_child_lock(True) is True  # echoed
    assert await feeder.set_led(False) is True  # not echoed
    assert client.writes[-1][1:4] == bytes([0x0F, 0x01, 0x00])
    await feeder.disconnect()


async def test_refused_schedule_returns_false():
    client = FakeClient(replies={0x07: frame(0x07, 0x00)})
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    assert await feeder.set_schedule([FeedSchedule(["mon"], "08:00", 1)]) is False
    client.replies[0x07] = frame(0x07, 0x01)
    assert await feeder.set_schedule([FeedSchedule(Weekday.ALL_DAYS, "08:00", 2)]) is True
    assert client.writes[-1][3:8] == bytes([0x7F, 8, 0, 2, 1])
    await feeder.disconnect()


@pytest.mark.parametrize(
    ("weekdays", "time", "portions"),
    [(["moonday"], "08:00", 1), ("mon", "08:00", 1), (["mon"], "24:00", 1),
     (["mon"], "8", 1), (["mon"], "08:00", 0), (["mon"], "08:00", 16)],
)
def test_schedule_validation(weekdays, time, portions):
    with pytest.raises(ValueError):
        FeedSchedule(weekdays, time, portions)


async def test_input_validation_before_anything_is_sent():
    client = FakeClient()
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    writes = len(client.writes)
    with pytest.raises(ValueError):
        await feeder.feed(0)
    with pytest.raises(ValueError):
        await feeder.feed(16)
    with pytest.raises(ValueError):
        await feeder.set_do_not_disturb(True, "22:00", "8 am")
    with pytest.raises(ValueError):
        await feeder.set_schedule([FeedSchedule(["mon"], f"0{i}:00", 1) for i in range(10)] * 2)
    with pytest.raises(ValueError):
        await feeder.set_tc02_volume(101)
    assert len(client.writes) == writes
    await feeder.disconnect()


async def test_dnd_write_invalidates_cached_status():
    client = FakeClient(replies={0x17: frame(0x17, 0x01, 22, 0, 7, 0)})
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    assert (await feeder.get_dnd()).enabled is True
    client.replies[0x17] = frame(0x17, 0x00, 21, 0, 6, 0)
    await feeder.set_do_not_disturb(False, "21:00", "06:00")
    dnd = await feeder.get_dnd()
    assert (dnd.enabled, dnd.start_time) == (False, "21:00")
    await feeder.disconnect()


async def test_one_byte_dnd_status_reads_times_from_the_setting():
    client = FakeClient(
        replies={0x17: frame(0x17, 0x01), 0x18: frame(0x18, 0x01, 22, 30, 6, 0)}
    )
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    dnd = await feeder.get_dnd()
    assert (dnd.enabled, dnd.start_time, dnd.end_time) == (True, "22:30", "06:00")
    await feeder.disconnect()


# --- Feeding ----------------------------------------------------------------------


class FeedingClient(FakeClient):
    """Answers a feed with an acknowledgement and then a manual feed report."""

    def __init__(self, ack=0x01, record=(26, 12, 19, 18, 0, 0, 2, 2, 0), **kwargs):
        super().__init__(**kwargs)
        self.ack, self.record = ack, record

    async def write_gatt_char(self, uuid, data, response=False):
        await super().write_gatt_char(uuid, data, response)
        if data[1] == 0x08:
            loop = asyncio.get_running_loop()
            if self.ack is not None:
                loop.call_later(0.01, self._notify, frame(0x08, self.ack))
            if self.record is not None:
                loop.call_later(0.03, self._notify, frame(0x0C, *self.record))


async def test_feed_reports_the_dispensed_portions():
    client = FeedingClient(push_after_verify=[MANUAL_DUMP])
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    result = await feeder.feed(2)
    assert result and result.outcome is FeedOutcome.DISPENSED
    assert (result.record.dispensed, result.record.requested) == (2, 2)
    assert client.writes[-1][1:4] == bytes([0x08, 0x01, 0x02])
    await feeder.disconnect()


async def test_feed_failure_comes_from_the_feeders_record():
    client = FeedingClient(record=(26, 12, 19, 18, 0, 0, 0, 2, 0x04))  # out of food
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    result = await feeder.feed(2)
    assert not result and result.outcome is FeedOutcome.FAILED
    assert result.record.fault.out_of_food
    await feeder.disconnect()


async def test_feed_refused_or_unanswered_is_not_success():
    client = FeedingClient(ack=0x00, record=None)
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    assert (await feeder.feed(1)).outcome is FeedOutcome.REJECTED
    client.ack = None
    assert (await feeder.feed(1)).outcome is FeedOutcome.NO_RESPONSE
    client.ack = 0x01
    result = await feeder.feed(1)
    assert result and result.outcome is FeedOutcome.ACKNOWLEDGED  # no report in time
    await feeder.disconnect()


async def test_old_history_does_not_count_as_this_feed():
    """The feeder re-sends its history; only a record new to us completes the feed."""
    client = FeedingClient(record=None)
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    client._notify(MANUAL_DUMP)
    loop = asyncio.get_running_loop()
    loop.call_later(0.02, client._notify, MANUAL_DUMP)
    assert (await feeder.feed(1)).outcome is FeedOutcome.ACKNOWLEDGED
    await feeder.disconnect()


# --- Models, listeners, refresh ---------------------------------------------------


async def test_unsupported_models_are_refused():
    for device_type in ("f14b", "cp01b"):
        feeder = FeederDevice(ADDRESS, device_type=device_type)
        with pytest.raises(FeederUnsupportedError):
            await feeder.connect()
    assert not model_features("DU-F14B_112233445566").supported
    toy = model_features("Du-TC02_112233445566")
    assert toy.kind == "toy" and not toy.dispenses_food
    assert model_features("Du-W11B_E6C00709A3D3").backup_battery


async def test_feed_record_and_connection_listeners():
    client = FakeClient(push_after_verify=[MANUAL_DUMP])
    feeder, _ = make_feeder([client])
    batches, links = [], []
    feeder.add_feed_record_listener(batches.append)
    feeder.add_connection_listener(links.append)
    assert await feeder.connect()
    assert len(batches) == 1 and len(batches[0]) == 10
    assert batches[0][0].time < batches[0][-1].time  # oldest first
    client._notify(MANUAL_DUMP)  # history again: nothing new
    client._notify(frame(0x0B, 26, 12, 19, 8, 0, 0, 1, 1, 0))
    assert len(batches) == 2 and batches[1][0].scheduled
    client.drop()
    assert links == [True, False]


async def test_refresh_reads_what_the_model_supports():
    client = FakeClient(
        push_after_verify=PUSHED_STATE,
        replies={
            0x00: frame(0x00, *b"Du-W11B\0\0\0\0\0", *b"110"),
            0x11: frame(0x11, 0x7F, 8, 0, 2, 1),
        },
    )
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    state = await feeder.refresh(model_features("Du-W11B_E6C00709A3D3"))
    assert (state.device_name, state.firmware) == ("Du-W11B", "110")
    assert state.schedule[0].weekdays == ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    assert state.child_lock is True and state.led is True and state.prompt_sound is False
    assert state.power_source is PowerSource.DC
    assert state.feeding_status is FeedingStatus.IDLE
    assert state.fault.raw == 0
    assert state.do_not_disturb is None and state.auto_lock is None  # not on a W11B
    assert not [w for w in client.writes if w[1] in (0x17, 0x10)]
    await feeder.disconnect()


async def test_refresh_fails_fast_without_a_link():
    feeder = FeederDevice(ADDRESS, device_type="standard")
    with pytest.raises(FeederNotConnectedError):
        await feeder.refresh()


async def test_tc02_state_comes_from_this_reply_not_old_state(monkeypatch):
    client = FakeClient(replies={0x57: frame(0x57, 40)})
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    real_request = feeder._protocol.request

    async def quick_request(send, codes, timeout, match=None):
        return await real_request(send, codes, min(timeout, 0.05), match)

    monkeypatch.setattr(feeder._protocol, "request", quick_request)
    feeder._protocol.last_state["tc02_rotation_mode"] = 3  # stale value from earlier
    state = await feeder.get_tc02_state()
    assert state == {"tc02_volume": 40}
    await feeder.disconnect()


async def test_sync_time_returns_what_was_written():
    fixed = datetime(2026, 12, 19, 20, 15, 0)
    client = FakeClient()
    feeder, _ = make_feeder([client])
    feeder._protocol.clock = lambda: fixed
    assert await feeder.connect()
    assert await feeder.sync_time() == fixed
    assert feeder.last_time_sync == fixed
    await feeder.disconnect()


# --- 0.13.1 fixes -----------------------------------------------------------------


async def test_leftover_done_status_without_ack_is_no_response():
    client = FeedingClient(ack=None, record=None)
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    loop = asyncio.get_running_loop()
    loop.call_later(0.01, client._notify, frame(0x09, 0x02))  # from an earlier feed
    assert (await feeder.feed(1)).outcome is FeedOutcome.NO_RESPONSE
    await feeder.disconnect()


async def test_report_after_done_status_is_still_used():
    client = FeedingClient(record=None)
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    loop = asyncio.get_running_loop()
    loop.call_later(0.03, client._notify, frame(0x09, 0x02))
    loop.call_later(0.06, client._notify, frame(0x0C, 26, 12, 19, 18, 0, 0, 0, 2, 0x04))
    result = await feeder.feed(2)
    assert not result and result.outcome is FeedOutcome.FAILED
    assert result.record is not None and result.record.fault.out_of_food
    await feeder.disconnect()


async def test_low_battery_bit_alone_is_a_successful_feed():
    client = FeedingClient(record=(26, 12, 19, 18, 0, 0, 2, 2, 0x10))
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    result = await feeder.feed(2)
    assert result and result.outcome is FeedOutcome.DISPENSED
    await feeder.disconnect()


async def test_on_off_write_echoing_another_value_is_refused():
    client = FakeClient(replies={0x0D: frame(0x0D, 0x00)})
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    assert await feeder.set_child_lock(True) is False
    assert await feeder.set_child_lock(False) is True
    await feeder.disconnect()


async def test_concurrent_connects_open_one_link():
    clients = [FakeClient(), FakeClient()]
    feeder, handed_out = make_feeder(clients)
    assert await asyncio.gather(feeder.connect(), feeder.connect()) == [True, True]
    assert len(handed_out) == 1
    await feeder.disconnect()


class NoNotifyClient(FakeClient):
    async def start_notify(self, char, handler):
        raise RuntimeError("notify failed")


async def test_failed_session_setup_closes_the_link(monkeypatch):
    from petnetizen_feeder import protocol as protocol_mod

    monkeypatch.setattr(protocol_mod, "NOTIFY_RETRY_DELAY_S", 0.0)
    clients = [NoNotifyClient() for _ in range(3)]
    feeder, handed_out = make_feeder(clients)
    assert not await feeder.connect()
    assert handed_out and not any(c.connected for c in handed_out)


async def test_cache_serves_only_the_asked_commands_own_fields():
    client = FakeClient(replies={0x0D: frame(0x0D, 0x01)})
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    assert await feeder.get_child_lock_status() is True
    client._notify(frame(0x0D))  # empty: decodes nothing
    client.replies[0x0D] = frame(0x0D, 0x00)
    # The empty frame neither refreshes nor replaces the cached answer.
    assert feeder._protocol.last_fields["0D"]["child_lock"] is True
    await feeder.disconnect()


async def test_unanswered_queries_stay_skipped_across_sessions():
    clients = [FakeClient(), FakeClient()]
    feeder, _ = make_feeder(clients)
    assert await feeder.connect()
    assert await feeder.get_long_ring_status() is None
    assert await feeder.get_long_ring_status() is None
    await feeder.disconnect()
    assert await feeder.connect()
    before = len(clients[1].writes)
    assert await feeder.get_long_ring_status() is None
    assert len(clients[1].writes) == before  # not re-sent on the new link
    await feeder.disconnect()


def test_reassembly_resynchronizes_after_junk():
    protocol = FeederBLEProtocol(ADDRESS)
    seen = []
    protocol._state_listeners.append(seen.append)
    protocol.notification_handler(None, bytearray(b"\x01\x02" + frame(0x0D, 0x01)))
    # An EB with a huge length byte that is not a frame must not swallow the next one.
    protocol.notification_handler(None, bytearray(bytes([0xEB, 0x30, 0x40, 0x00]) + frame(0x12, 0x01)))
    assert [f.get("child_lock", f.get("prompt_sound")) for f in seen] == [True]
    assert protocol.last_state["child_lock"] is True


async def test_pending_request_fails_when_the_link_drops():
    client = FakeClient()
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    protocol = feeder._protocol
    loop = asyncio.get_running_loop()
    loop.call_later(0.02, client.drop)
    with pytest.raises(FeederNotConnectedError):
        await protocol.request(protocol.query_feeder_plan, ("11",), 5.0)


async def test_time_sync_answer_is_not_echoed():
    client = FakeClient()
    feeder, _ = make_feeder([client])
    assert await feeder.connect()
    await feeder.sync_time(datetime(2026, 12, 19, 21, 0, 0))
    client._notify(frame(0x05, 26, 12, 19, 21, 0, 0))  # the feeder's answer
    await asyncio.sleep(0.01)
    assert sum(w[1] == 0x05 for w in client.writes) == 1
    await feeder.disconnect()


def test_device_type_from_name_prefix_only():
    from petnetizen_feeder.protocol import detect_device_type

    assert detect_device_type("JK-feeder") == "jk"
    assert detect_device_type("ALI-feeder") == "ali"
    assert detect_device_type("Du-W11B_ALIJK1") == "standard"


def test_decoded_weekdays_are_monday_first_and_settings_are_bools():
    slots = decode(frame(0x11, 0x03, 8, 0, 1, 1))["feed_plan_slots"]
    assert slots[0]["weekdays"] == ["mon", "sun"]
    assert decode(frame(0x0D, 0x01))["child_lock"] is True
    assert decode(frame(0x12, 0x00))["prompt_sound"] is False
