"""六类业务问题的回归测试 + 接口约定测试。"""

from datetime import datetime

import pytest

from fullstack import pipeline


@pytest.fixture(autouse=True)
def _reset_pipeline():
    pipeline.reset()
    yield


# 公共参数：保洁 60 分钟，就绪余量 30 分钟
OPTS = {
    "cleaning_duration_minutes": 60,
    "ready_margin_minutes": 30,
    "default_cleaner_capacity": 2,
}


def booking(booking_id, room="R1", check_in="2026-12-19T14:00",
            check_out="2026-12-20T12:00", platform="A"):
    return {
        "booking_id": booking_id, "room_id": room, "platform": platform,
        "check_in": check_in, "check_out": check_out,
    }


# --------------------------------------------------------------------------
# 问题 1：同一间房两个平台重复预订
# --------------------------------------------------------------------------

class TestDoubleBooking:
    def test_overlapping_booking_on_other_platform_rejected(self):
        first = pipeline.process([booking("b1", platform="Airtrip")], OPTS)[0]
        second = pipeline.process([booking("b1x", platform="BnB")], OPTS)[0]
        assert first["accepted"] is True
        assert second["accepted"] is False
        assert second["conflict"] is True
        assert "double_booked" in second["reasons"]
        assert second["conflict_booking_ids"] == ["b1"]

    def test_same_day_turnover_bookings_are_allowed(self):
        # 退房当天可接新入住（半开区间）：12:00 退房，14:00 入住
        a = pipeline.process([
            booking("a", check_in="2026-12-19T14:00", check_out="2026-12-20T12:00")
        ], OPTS)[0]
        b = pipeline.process([
            booking("b", check_in="2026-12-20T14:00", check_out="2026-12-21T12:00")
        ], OPTS)[0]
        assert a["accepted"] and b["accepted"]
        assert b["conflict"] is False

    def test_different_rooms_do_not_conflict(self):
        pipeline.process([booking("a", room="R1")], OPTS)
        out = pipeline.process([booking("b", room="R2")], OPTS)[0]
        assert out["accepted"] is True


# --------------------------------------------------------------------------
# 问题 2：退订后日历释放，且联动取消保洁
# --------------------------------------------------------------------------

class TestCancellation:
    def test_cancel_releases_calendar_and_cancels_cleaning(self):
        pipeline.process([booking("b1")], OPTS)
        cancel = pipeline.process([
            {"booking_id": "b1", "type": "cancel", "reason": "guest_refund"}
        ], OPTS)[0]
        assert cancel["decision"] == "cancelled"
        assert len(cancel["cancelled_cleaning_tasks"]) == 1
        assert cancel["cancelled_cleaning_tasks"][0]["status"] == "cancelled"

        # 日历已释放：同区间可再次预订
        again = pipeline.process([booking("b2")], OPTS)[0]
        assert again["accepted"] is True
        assert again["conflict"] is False

    def test_cancel_unknown_booking_rejected(self):
        out = pipeline.process([{"booking_id": "ghost", "type": "cancel"}], OPTS)[0]
        assert out["accepted"] is False
        assert "booking_not_found" in out["reasons"]

    def test_cancelled_booking_not_counted_as_conflict(self):
        pipeline.process([booking("b1")], OPTS)
        pipeline.process([{"booking_id": "b1", "type": "cancel"}], OPTS)
        out = pipeline.process([booking("b2")], OPTS)[0]
        assert out["accepted"] is True


# --------------------------------------------------------------------------
# 问题 3：晚退房 + 早入住，翻台时间不足
# --------------------------------------------------------------------------

class TestTurnoverGap:
    def test_gap_shorter_than_cleaning_duration_rejected(self):
        # 11:30 退房，12:00 入住，只有 30 分钟，保洁需要 60 分钟
        pipeline.process([
            booking("a", check_in="2026-12-18T14:00", check_out="2026-12-19T11:30")
        ], OPTS)
        out = pipeline.process([
            booking("b", check_in="2026-12-19T12:00", check_out="2026-12-20T12:00")
        ], OPTS)[0]
        assert out["accepted"] is False
        assert "turnover_gap_too_short:previous" in out["reasons"]
        assert out["turnover_feasible"] is False

    def test_gap_equal_to_cleaning_duration_allowed(self):
        pipeline.process([
            booking("a", check_in="2026-12-18T14:00", check_out="2026-12-19T11:00")
        ], OPTS)
        out = pipeline.process([
            booking("b", check_in="2026-12-19T12:00", check_out="2026-12-20T12:00")
        ], OPTS)[0]
        assert out["accepted"] is True
        assert out["turnover_feasible"] is True

    def test_late_checkout_collides_with_next_booking(self):
        # 新单插在两单之间，后面那一单的翻台也不够
        pipeline.process([
            booking("a", check_in="2026-12-18T14:00", check_out="2026-12-19T12:00")
        ], OPTS)
        pipeline.process([
            booking("c", check_in="2026-12-20T13:00", check_out="2026-12-21T12:00")
        ], OPTS)
        out = pipeline.process([
            booking("b", check_in="2026-12-19T14:00", check_out="2026-12-20T12:30")
        ], OPTS)[0]
        assert out["accepted"] is False
        assert "turnover_gap_too_short:next" in out["reasons"]


# --------------------------------------------------------------------------
# 问题 4：保洁结束距入住不足就绪余量
# --------------------------------------------------------------------------

class TestReadyMargin:
    # 固定排面：a 单 09:00 退房，b 单 12:00 入住，中间是翻台保洁窗口
    def _setup_back_to_back(self):
        pipeline.process([
            booking("a", check_in="2026-12-18T14:00", check_out="2026-12-19T09:00")
        ], OPTS)
        pipeline.process([
            booking("b", check_in="2026-12-19T12:00", check_out="2026-12-20T12:00")
        ], OPTS)

    def test_cleaning_ending_too_close_to_checkin_rejected(self):
        self._setup_back_to_back()
        # 11:40 才结束，下一单 12:00 入住，不足 30 分钟余量
        out = pipeline.process([{
            "type": "cleaning", "clean_id": "t1", "room_id": "R1",
            "clean_start": "2026-12-19T10:40", "clean_end": "2026-12-19T11:40",
        }], OPTS)[0]
        assert out["accepted"] is False
        assert "ready_margin_violation" in out["reasons"]

    def test_cleaning_with_full_margin_accepted(self):
        self._setup_back_to_back()
        # 11:00 结束，距 12:00 入住有 60 分钟余量
        out = pipeline.process([{
            "type": "cleaning", "clean_id": "t1", "room_id": "R1",
            "clean_start": "2026-12-19T10:00", "clean_end": "2026-12-19T11:00",
        }], OPTS)[0]
        assert out["accepted"] is True
        assert out["cleaning_tasks"][0]["clean_id"] == "t1"

    def test_cleaning_before_checkout_rejected(self):
        self._setup_back_to_back()
        # 08:30 就要进房，上一单 09:00 才退房
        out = pipeline.process([{
            "type": "cleaning", "clean_id": "t2", "room_id": "R1",
            "clean_start": "2026-12-19T08:30", "clean_end": "2026-12-19T09:30",
        }], OPTS)[0]
        assert out["accepted"] is False
        assert "overlaps_active_booking" in out["reasons"]


# --------------------------------------------------------------------------
# 问题 5：改期后旧日期的保洁任务必须取消并按新日期重排
# --------------------------------------------------------------------------

class TestReschedule:
    def test_reschedule_cancels_old_cleaning_and_plans_new(self):
        pipeline.process([
            booking("b1", check_in="2026-12-19T14:00", check_out="2026-12-20T12:00")
        ], OPTS)
        out = pipeline.process([{
            "booking_id": "b1", "type": "reschedule",
            "new_check_in": "2026-12-22T14:00",
            "new_check_out": "2026-12-23T12:00",
        }], OPTS)[0]
        assert out["accepted"] is True
        assert len(out["cancelled_cleaning_tasks"]) == 1
        assert out["cancelled_cleaning_tasks"][0]["status"] == "cancelled"
        assert len(out["cleaning_tasks"]) == 1
        new_task = out["cleaning_tasks"][0]
        assert new_task["day"] == "2026-12-22"

        # 原日期日历已释放
        reuse = pipeline.process([
            booking("b2", check_in="2026-12-19T14:00", check_out="2026-12-20T12:00")
        ], OPTS)[0]
        assert reuse["accepted"] is True
        assert reuse["conflict"] is False

    def test_reschedule_into_occupied_date_rejected_and_keeps_old_plan(self):
        pipeline.process([
            booking("b1", check_in="2026-12-19T14:00", check_out="2026-12-20T12:00")
        ], OPTS)
        pipeline.process([
            booking("b2", check_in="2026-12-22T14:00", check_out="2026-12-23T12:00")
        ], OPTS)
        out = pipeline.process([{
            "booking_id": "b1", "type": "reschedule",
            "new_check_in": "2026-12-22T15:00",
            "new_check_out": "2026-12-23T12:00",
        }], OPTS)[0]
        assert out["accepted"] is False
        assert out["conflict"] is True

        # 原订单仍占原日期
        again = pipeline.process([
            booking("b3", check_in="2026-12-19T14:00", check_out="2026-12-20T12:00")
        ], OPTS)[0]
        assert again["accepted"] is False
        assert again["conflict"] is True

    def test_reschedule_with_short_turnover_rejected(self):
        # a 单 12-22 11:30 退房；b1 原排在 12-19，改期到 12-22 12:00 入住，
        # 与 a 单只差 30 分钟，不足 60 分钟保洁时长
        pipeline.process([
            booking("a", check_in="2026-12-21T14:00", check_out="2026-12-22T11:30")
        ], OPTS)
        pipeline.process([
            booking("b1", check_in="2026-12-19T14:00", check_out="2026-12-20T12:00")
        ], OPTS)
        out = pipeline.process([{
            "booking_id": "b1", "type": "reschedule",
            "new_check_in": "2026-12-22T12:00",
            "new_check_out": "2026-12-23T12:00",
        }], OPTS)[0]
        assert out["accepted"] is False
        assert "turnover_gap_too_short:previous" in out["reasons"]


# --------------------------------------------------------------------------
# 问题 6：旺季单量超过保洁员日容量
# --------------------------------------------------------------------------

class TestCapacity:
    def test_tasks_beyond_capacity_marked_unscheduled(self):
        # 默认容量 2，同一下午连续 3 个房间入住
        outs = pipeline.process([
            booking("b1", room="R1", check_in="2026-12-19T14:00", check_out="2026-12-20T12:00"),
            booking("b2", room="R2", check_in="2026-12-19T14:00", check_out="2026-12-20T12:00"),
            booking("b3", room="R3", check_in="2026-12-19T14:00", check_out="2026-12-20T12:00"),
        ], OPTS)
        assert all(o["accepted"] for o in outs)
        flags = [o["capacity_exceeded"] for o in outs]
        assert flags == [False, False, True]
        assert outs[2]["unscheduled"] is True
        assert "capacity_exceeded" in outs[2]["warnings"]

    def test_register_cleaner_backfills_pending_tasks(self):
        pipeline.process([
            booking("b1", room="R1", check_in="2026-12-19T14:00", check_out="2026-12-20T12:00"),
            booking("b2", room="R2", check_in="2026-12-19T14:00", check_out="2026-12-20T12:00"),
            booking("b3", room="R3", check_in="2026-12-19T14:00", check_out="2026-12-20T12:00"),
        ], OPTS)
        reg = pipeline.process([{
            "type": "cleaner", "cleaner_id": "ayi-7", "capacity": 5,
        }], OPTS)[0]
        assert reg["accepted"] is True
        # 补排后不再有挂起任务
        assert not any(
            t.get("unscheduled") for t in _all_tasks()
        )

    def test_named_cleaner_capacity_enforced(self):
        pipeline.process([{"type": "cleaner", "cleaner_id": "ayi-1", "capacity": 1}], OPTS)
        outs = pipeline.process([
            {"type": "cleaning", "clean_id": "t1", "room_id": "R1",
             "clean_start": "2026-12-19T10:00", "clean_end": "2026-12-19T11:00",
             "cleaner_id": "ayi-1"},
            {"type": "cleaning", "clean_id": "t2", "room_id": "R2",
             "clean_start": "2026-12-19T10:00", "clean_end": "2026-12-19T11:00",
             "cleaner_id": "ayi-1"},
        ], OPTS)
        assert outs[0]["accepted"] is True and outs[0]["capacity_exceeded"] is False
        assert outs[1]["capacity_exceeded"] is True


def _all_tasks():
    return [
        pipeline._ENGINE.cleaning_tasks[cid]
        for cid in pipeline._ENGINE.cleaning_tasks
    ]


# --------------------------------------------------------------------------
# 接口约定
# --------------------------------------------------------------------------

class TestContract:
    def test_output_count_matches_batch(self):
        batch = [booking(f"b{i}", room=f"R{i}") for i in range(7)]
        outs = pipeline.process(batch, OPTS)
        assert len(outs) == len(batch)

    def test_empty_batch(self):
        assert pipeline.process([]) == []
        assert pipeline.prepare([]) == []

    def test_inputs_not_mutated(self):
        batch = [dict(booking("b1")), {"booking_id": "b1", "type": "cancel"}]
        snapshot = [dict(x) for x in batch]
        pipeline.process(batch, OPTS)
        assert batch == snapshot

    def test_determinism_across_runs(self):
        batch = [booking("b1"), booking("b2", room="R2"),
                 {"booking_id": "b1", "type": "cancel"}]
        a = pipeline.process(batch, OPTS)
        b = pipeline.process(batch, OPTS)
        assert a == b

    def test_reset_isolation(self):
        pipeline.reset()
        batch = [booking("b1")]
        a = pipeline.process(batch, OPTS)
        pipeline.reset()
        b = pipeline.process(batch, OPTS)
        assert a == b

    def test_cross_batch_state_accumulates(self):
        pipeline.process([booking("b1")], OPTS)
        out = pipeline.process([booking("b2")], OPTS)[0]
        assert out["conflict"] is True  # 跨批仍能识别重复预订

    def test_prepare_then_process_reuses_normalization(self):
        batch = [booking("b1")]
        prepared = pipeline.prepare(batch)
        outs = pipeline.process(prepared, OPTS)
        assert len(outs) == 1 and outs[0]["accepted"] is True

    def test_duplicate_event_is_idempotent(self):
        event = {"booking_id": "b1", "type": "cancel"}
        pipeline.process([booking("b1")], OPTS)
        first = pipeline.process([event], OPTS)[0]
        second = pipeline.process([dict(event)], OPTS)[0]
        assert first == second

    def test_date_only_strings_get_default_clocks(self):
        out = pipeline.process([
            booking("b1", check_in="2026-12-19", check_out="2026-12-20")
        ], OPTS)[0]
        assert out["accepted"] is True
        task = out["cleaning_tasks"][0]
        assert task["start"] == datetime(2026, 12, 19, 13, 0).isoformat()
        assert task["end"] == datetime(2026, 12, 19, 14, 0).isoformat()

    def test_chinese_field_names_supported(self):
        out = pipeline.process([{
            "订单号": "cn-1", "房间号": "R9", "平台": "携程",
            "入住时间": "2026-12-19T14:00", "退房时间": "2026-12-20T12:00",
        }], OPTS)[0]
        assert out["accepted"] is True
        assert out["booking_id"] == "cn-1"
        assert out["room_id"] == "R9"

    def test_invalid_interval_rejected(self):
        out = pipeline.process([
            booking("bad", check_in="2026-12-20T12:00", check_out="2026-12-19T12:00")
        ], OPTS)[0]
        assert out["accepted"] is False
        assert "invalid_booking_interval" in out["reasons"]

    def test_large_batch_performance(self):
        batch = [
            booking(f"b{i}", room=f"R{i % 50}",
                    check_in=f"2026-12-{19 + (i % 7):02d}T14:00",
                    check_out=f"2026-12-{20 + (i % 7):02d}T12:00")
            for i in range(5000)
        ]
        import time

        t0 = time.perf_counter()
        outs = pipeline.process(batch, OPTS)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert len(outs) == 5000
        assert elapsed_ms < 5000  # 线性吞吐，5k 条 5 秒内
