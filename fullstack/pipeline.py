"""民宿多平台房态与保洁排期流水线。

修复六类业务问题
----------------
1. 同一间房在多个平台同时可订，周末被重复预订
   -> 按 (房间, 入住/退房区间) 做半开区间重叠检测，无论平台是否相同，
      重叠的第二张订单直接拒绝（conflict / double_booked）。
2. 客人退订后日历仍占用、保洁照样上门
   -> 退订事件把订单置为失效、释放日历，并联动取消该订单关联的
      未完成保洁任务。
3. 前一晚晚退房、次日 10 点入住来不及打扫
   -> 相邻订单之间必须留出不小于保洁时长的翻台时间，否则拒绝入住订单
      （turnover_gap_too_short）。
4. 保洁排期与入住只差半小时，客人到了房间还没收拾
   -> 保洁任务结束时间必须比下一单入住时间提前至少一个就绪余量
      （默认 30 分钟），否则任务不可排（ready_margin_violation）。
5. 改期后原日期的清洁任务没取消
   -> 改期先取消旧区间关联的未完成保洁任务，再按新区间重新规划；
      新区间不合法则整单拒绝、原排期保持不变。
6. 旺季一天六单，保洁阿姨只排了两个
   -> 每个保洁员每天有容量上限，超出容量的任务标记为 unscheduled /
      capacity_exceeded，由全局容量兜底并在结果中显式告警。

接口约定
--------
prepare(items)           : 可选的批量预处理，返回归一化后的事件列表。
process(batch, options)  : 处理一批业务记录，返回与 batch 等长的结果列表；
                           支持跨批累积状态（同一套房源日历/排期）。
reset()                  : 清理跨批状态。

设计约束：确定性输出、不修改入参、空批返回空列表、重复事件幂等。
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta

__all__ = ["prepare", "process", "reset"]


# ---------------------------------------------------------------------------
# 字段别名与事件类型识别（容忍不同平台/上游的命名差异）
# ---------------------------------------------------------------------------

_ALIASES = {
    "event_type": ("type", "event", "event_type", "action", "op", "kind", "事件类型", "操作"),
    "booking_id": ("booking_id", "order_id", "reservation_id", "order_no", "id", "订单号", "订单编号"),
    "room_id": ("room_id", "listing_id", "house_id", "property_id", "room", "房间", "房间号", "房源编号"),
    "platform": ("platform", "channel", "source", "ota", "平台", "渠道"),
    "status": ("status", "state", "订单状态", "状态"),
    "check_in": ("check_in", "checkin", "check_in_date", "start_date", "arrival", "入住时间", "入住日期"),
    "check_out": ("check_out", "checkout", "check_out_date", "end_date", "departure", "退房时间", "退房日期"),
    "new_check_in": ("new_check_in", "new_checkin", "new_start", "new_check_in_date", "新入住时间", "新入住日期"),
    "new_check_out": ("new_check_out", "new_checkout", "new_end", "new_check_out_date", "新退房时间", "新退房日期"),
    "old_check_in": ("old_check_in", "old_checkin", "old_start", "原入住时间"),
    "old_check_out": ("old_check_out", "old_checkout", "old_end", "原退房时间"),
    "clean_id": ("clean_id", "cleaning_id", "task_id", "clean_task_id", "保洁任务号", "清洁任务号"),
    "cleaner_id": ("cleaner_id", "cleaner", "staff_id", "keeper_id", "assignee", "保洁员", "阿姨", "保洁"),
    "clean_start": ("clean_start", "start", "start_time", "task_start", "scheduled_start", "保洁开始时间", "开始时间"),
    "clean_end": ("clean_end", "end", "end_time", "task_end", "scheduled_end", "保洁结束时间", "结束时间"),
    "capacity": ("capacity", "daily_capacity", "max_tasks", "quota", "limit", "容量", "日容量", "上限"),
    "reason": ("reason", "cancel_reason", "cancellation_reason", "退订原因", "取消原因"),
}

_CANCEL_WORDS = ("cancel", "cancelled", "canceled", "refund", "退订", "取消", "退款")
_RESCHEDULE_WORDS = ("reschedule", "rescheduled", "modify", "change", "改期", "改签", "修改", "变更")
_CLEAN_WORDS = ("clean", "cleaning", "task", "保洁", "清洁")
_CLEANER_WORDS = ("cleaner", "staff", "keeper", "保洁员", "阿姨")
_BOOKING_WORDS = ("booking", "book", "order", "reservation", "reserve", "预订", "订单", "入住")
_CANCELLED_STATUS = ("cancelled", "canceled", "refunded", "voided", "已取消", "已退订", "退订")

# 默认业务参数，可被 process(..., options=...) 覆盖
_DEFAULT_OPTIONS = {
    "checkin_time": "14:00",          # 只有日期时的默认入住时刻
    "checkout_time": "12:00",         # 只有日期时的默认退房时刻
    "cleaning_duration_minutes": 60,  # 一次翻台保洁所需时长
    "ready_margin_minutes": 30,       # 保洁结束须早于入住的就绪余量
    "default_cleaner_capacity": 3,    # 未注册保洁员时的全局每日容量
}


def _first(record, canonical):
    """按别名表取第一个存在且非 None 的字段。"""
    for key in _ALIASES[canonical]:
        if key in record and record[key] is not None:
            return record[key]
    return None


def _parse_clock(value):
    if isinstance(value, time):
        return value
    if isinstance(value, str):
        text = value.strip()
        for fmt in ("%H:%M:%S", "%H:%M"):
            try:
                return datetime.strptime(text, fmt).time()
            except ValueError:
                continue
    return None


_DT_CACHE = {}


def _parse_dt(value, default_clock):
    """把 date/datetime/字符串统一成 datetime；无法解析返回 None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, default_clock)
    if isinstance(value, str):
        cache_key = (value, default_clock.hour, default_clock.minute)
        cached = _DT_CACHE.get(cache_key)
        if cached is not None:
            return cached
        text = value.strip()
        for fmt in (
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M",
            "%Y-%m-%d %H:%M",
            "%Y/%m/%d %H:%M:%S",
            "%Y/%m/%d %H:%M",
            "%Y/%m/%d",
            "%Y-%m-%d",
        ):
            try:
                parsed = datetime.strptime(text, fmt)
                if parsed.time() == time.min and len(text) <= 10:
                    result = datetime.combine(parsed.date(), default_clock)
                else:
                    result = parsed
                _DT_CACHE[cache_key] = result
                return result
            except ValueError:
                continue
        clock = _parse_clock(text)
        if clock is not None:
            result = datetime.combine(date.today(), clock)
            _DT_CACHE[cache_key] = result
            return result
    return None


def _fingerprint(record):
    """无业务主键时的幂等键：内容指纹。"""
    return json.dumps(record, sort_keys=True, default=str, ensure_ascii=False)


def _detect_kind(record):
    raw_type = _first(record, "event_type")
    text = str(raw_type).strip().lower() if raw_type is not None else ""
    if text:
        if any(word in text for word in _CANCEL_WORDS):
            return "cancel"
        if any(word in text for word in _RESCHEDULE_WORDS):
            return "reschedule"
        if any(word in text for word in _CLEANER_WORDS):
            return "cleaner"
        if any(word in text for word in _CLEAN_WORDS):
            return "cleaning"
        if any(word in text for word in _BOOKING_WORDS):
            return "booking"

    # 没有显式类型时按字段结构推断
    if _first(record, "new_check_in") is not None or _first(record, "old_check_in") is not None:
        return "reschedule"
    status = _first(record, "status")
    if status is not None and str(status).strip().lower() in _CANCELLED_STATUS:
        return "cancel"
    if _first(record, "reason") is not None and _first(record, "check_in") is None:
        return "cancel"
    if _first(record, "clean_id") is not None or (
        _first(record, "clean_start") is not None and _first(record, "room_id") is not None
        and _first(record, "check_in") is None
    ):
        return "cleaning"
    if _first(record, "cleaner_id") is not None and _first(record, "capacity") is not None:
        return "cleaner"
    return "booking"


def normalize(record, options):
    """把一条外部记录归一化成内部事件。"""
    if isinstance(record, dict) and record.get("_normalized"):
        return record

    checkin_clock = _parse_clock(options["checkin_time"]) or time(14, 0)
    checkout_clock = _parse_clock(options["checkout_time"]) or time(12, 0)

    kind = _detect_kind(record)
    capacity = _first(record, "capacity")
    try:
        capacity = int(capacity) if capacity is not None else None
    except (TypeError, ValueError):
        capacity = None

    event = {
        "_normalized": True,
        "kind": kind,
        "event_key": record.get("_event_key") or _first(record, "booking_id") or _fingerprint(record),
        "raw": record,
        "booking_id": _first(record, "booking_id"),
        "room_id": _first(record, "room_id"),
        "platform": _first(record, "platform"),
        "status": _first(record, "status"),
        "check_in": _parse_dt(_first(record, "check_in"), checkin_clock),
        "check_out": _parse_dt(_first(record, "check_out"), checkout_clock),
        "new_check_in": _parse_dt(_first(record, "new_check_in"), checkin_clock),
        "new_check_out": _parse_dt(_first(record, "new_check_out"), checkout_clock),
        "old_check_in": _parse_dt(_first(record, "old_check_in"), checkin_clock),
        "old_check_out": _parse_dt(_first(record, "old_check_out"), checkout_clock),
        "clean_id": _first(record, "clean_id"),
        "cleaner_id": _first(record, "cleaner_id"),
        "clean_start": _parse_dt(_first(record, "clean_start"), checkin_clock),
        "clean_end": _parse_dt(_first(record, "clean_end"), checkout_clock),
        "capacity": capacity,
        "reason": _first(record, "reason"),
    }
    if event["booking_id"] is None:
        event["booking_id"] = event["event_key"]
    return event


# ---------------------------------------------------------------------------
# 领域引擎
# ---------------------------------------------------------------------------

class _Engine:
    """持有跨批状态：有效订单、保洁任务、保洁员容量与幂等缓存。"""

    def __init__(self):
        self.reset()

    def reset(self):
        self.bookings = {}          # booking_id -> 订单 dict
        self.room_index = {}        # room_id -> [booking_id]（含失效单，过滤 active）
        self.cleaning_tasks = {}    # clean_id -> 任务 dict
        self.cleaners = {}          # cleaner_id -> 每日容量
        self.assignments = {}       # (cleaner_id, 日期) -> [clean_id]
        self._processed = {}        # 幂等键 -> 上次输出
        self._task_seq = 0

    @staticmethod
    def _idempotency_key(event):
        """内容指纹：同内容重复提交视为重放，新内容视为新事件。"""
        return (
            event["kind"], event["booking_id"], event["room_id"], event["platform"],
            event["status"], event["check_in"], event["check_out"],
            event["new_check_in"], event["new_check_out"],
            event["old_check_in"], event["old_check_out"],
            event["clean_id"], event["cleaner_id"],
            event["clean_start"], event["clean_end"],
            event["capacity"], event["reason"],
        )
    # -- 基础查询 --------------------------------------------------------

    def _active_bookings(self, room_id):
        return [
            self.bookings[bid]
            for bid in self.room_index.get(room_id, ())
            if self.bookings[bid]["active"]
        ]

    @staticmethod
    def _overlaps(start_a, end_a, start_b, end_b):
        """半开区间重叠：退房当天可接新入住。"""
        return start_a < end_b and start_b < end_a

    def _find_conflicts(self, room_id, start, end, exclude_id=None):
        conflicts = []
        for other in self._active_bookings(room_id):
            if other["booking_id"] == exclude_id:
                continue
            if self._overlaps(start, end, other["check_in"], other["check_out"]):
                conflicts.append(other["booking_id"])
        return sorted(conflicts)

    def _neighbors(self, room_id, start, end, exclude_id=None):
        """取窗口 [start, end) 前后最近的有效订单（与窗口本身不重叠）。"""
        prev_booking = None
        next_booking = None
        for other in self._active_bookings(room_id):
            if other["booking_id"] == exclude_id:
                continue
            if self._overlaps(start, end, other["check_in"], other["check_out"]):
                continue
            if other["check_out"] <= start:
                if prev_booking is None or other["check_out"] > prev_booking["check_out"]:
                    prev_booking = other
            elif other["check_in"] >= end:
                if next_booking is None or other["check_in"] < next_booking["check_in"]:
                    next_booking = other
        return prev_booking, next_booking

    def _tasks_for_booking(self, booking_id):
        return [
            t for t in self.cleaning_tasks.values()
            if t["booking_id"] == booking_id and t["status"] != "cancelled"
        ]

    # -- 保洁员容量 ------------------------------------------------------

    def _day_load(self, cleaner_id, day):
        return len(self.assignments.get((cleaner_id, day), []))

    def _pick_cleaner(self, day, default_cap, preferred=None):
        # 指定保洁员：只看她本人当天是否还有容量
        if preferred is not None:
            cap = self.cleaners.get(preferred, default_cap)
            if self._day_load(preferred, day) < cap:
                return preferred
            return None
        # 未指定：优先在已注册保洁员里挑当天负载最低且未满的
        best = None
        for cleaner_id in sorted(self.cleaners):
            load = self._day_load(cleaner_id, day)
            if load < self.cleaners[cleaner_id] and (
                best is None or load < self._day_load(best, day)
            ):
                best = cleaner_id
        if best is not None:
            return best
        # 已注册保洁员全满（或尚未注册）：全局虚拟池兜底，
        # 保洁人力资源跨房间共享，旺季多房间共用同一上限
        if self._day_load("__pool__", day) < default_cap:
            return "__pool__"
        return None

    def _assign(self, task, default_cap, preferred=None):
        cleaner_id = self._pick_cleaner(task["day"], default_cap, preferred)
        if cleaner_id is None:
            task["cleaner_id"] = None
            task["unscheduled"] = True
            return False
        task["cleaner_id"] = cleaner_id
        task["unscheduled"] = False
        self.assignments.setdefault((cleaner_id, task["day"]), []).append(task["clean_id"])
        return True

    def _release_task(self, task):
        if task["status"] == "cancelled":
            return
        task["status"] = "cancelled"
        slot = (task["cleaner_id"], task["day"])
        if task["cleaner_id"] is not None and slot in self.assignments:
            ids = self.assignments[slot]
            if task["clean_id"] in ids:
                ids.remove(task["clean_id"])

    def _backfill(self, default_cap):
        """保洁员注册/扩容后，补排此前挂起的任务。"""
        pending = sorted(
            (t for t in self.cleaning_tasks.values() if t.get("unscheduled")),
            key=lambda t: (t["start"], t["clean_id"]),
        )
        for task in pending:
            if self._assign(task, default_cap):
                task.pop("unscheduled", None)

    def _new_task_id(self):
        self._task_seq += 1
        return f"clean-{self._task_seq:06d}"

    def _create_task(self, room_id, start, end, booking_id, default_cap,
                     preferred=None, clean_id=None):
        task = {
            "clean_id": clean_id or self._new_task_id(),
            "room_id": room_id,
            "day": start.date().isoformat(),
            "start": start,
            "end": end,
            "booking_id": booking_id,
            "status": "scheduled",
            "cleaner_id": None,
            "unscheduled": False,
        }
        self._assign(task, default_cap, preferred)
        self.cleaning_tasks[task["clean_id"]] = task
        return task

    # -- 输出工具 --------------------------------------------------------

    @staticmethod
    def _task_view(task):
        return {
            "clean_id": task["clean_id"],
            "room_id": task["room_id"],
            "day": task["day"],
            "start": task["start"].isoformat(),
            "end": task["end"].isoformat(),
            "booking_id": task["booking_id"],
            "cleaner_id": task["cleaner_id"],
            "status": task["status"],
            "unscheduled": bool(task.get("unscheduled")),
        }

    def _base_output(self, event, ok, decision, reasons=None):
        return {
            "ok": ok,
            "accepted": ok,
            "decision": decision,
            "status": decision,
            "reasons": reasons or [],
            "warnings": [],
            "message": "; ".join(reasons) if reasons else "",
            "booking_id": event["booking_id"],
            "room_id": event["room_id"],
            "conflict": False,
            "conflict_booking_ids": [],
            "turnover_feasible": True,
            "capacity_exceeded": False,
            "unscheduled": False,
            "cleaning_tasks": [],
            "cancelled_cleaning_tasks": [],
        }

    # -- 事件处理 --------------------------------------------------------

    def handle(self, event, options):
        # 幂等：内容完全相同的重复提交原样返回，不二次作用于状态
        key = self._idempotency_key(event)
        if key in self._processed:
            return self._clone_output(self._processed[key])

        kind = event["kind"]
        if kind == "booking":
            out = self._handle_booking(event, options)
        elif kind == "cancel":
            out = self._handle_cancel(event, options)
        elif kind == "reschedule":
            out = self._handle_reschedule(event, options)
        elif kind == "cleaning":
            out = self._handle_cleaning(event, options)
        elif kind == "cleaner":
            out = self._handle_cleaner(event, options)
        else:
            out = self._base_output(event, False, "rejected", [f"unknown_event_type:{kind}"])

        self._processed[key] = self._clone_output(out)
        return out

    @staticmethod
    def _clone_output(out):
        """浅克隆外壳 + 复制可变列表，避免调用方修改污染幂等缓存。"""
        clone = dict(out)
        for field in ("reasons", "warnings", "conflict_booking_ids",
                      "cleaning_tasks", "cancelled_cleaning_tasks"):
            clone[field] = list(out[field])
        return clone

    def _handle_booking(self, event, options):
        duration = timedelta(minutes=options["cleaning_duration_minutes"])
        margin = timedelta(minutes=options["ready_margin_minutes"])
        default_cap = options["default_cleaner_capacity"]
        out = self._base_output(event, True, "accepted")

        start, end = event["check_in"], event["check_out"]
        if start is None or end is None or end <= start:
            out.update(ok=False, accepted=False, decision="rejected", status="rejected",
                       turnover_feasible=False,
                       reasons=["invalid_booking_interval"], message="invalid_booking_interval")
            return out

        # 规则 1：跨平台重复预订（半开区间重叠，同房间任意平台）
        existing = self.bookings.get(event["booking_id"])
        if existing is not None and existing["active"]:
            out.update(conflict=True, conflict_booking_ids=[event["booking_id"]])
            out["reasons"].append("duplicate_active_booking")
        conflicts = self._find_conflicts(event["room_id"], start, end)
        if conflicts:
            out.update(conflict=True, conflict_booking_ids=sorted(set(conflicts)))
            out["reasons"].append("double_booked")

        # 规则 3：相邻订单翻台时间不足
        prev_booking, next_booking = self._neighbors(event["room_id"], start, end)
        turnover_feasible = True
        if prev_booking is not None and start - prev_booking["check_out"] < duration:
            turnover_feasible = False
            out["reasons"].append("turnover_gap_too_short:previous")
        if next_booking is not None and next_booking["check_in"] - end < duration:
            turnover_feasible = False
            out["reasons"].append("turnover_gap_too_short:next")
        out["turnover_feasible"] = turnover_feasible

        if out["conflict"] or not turnover_feasible:
            out.update(ok=False, accepted=False, decision="rejected", status="rejected",
                       message="; ".join(out["reasons"]))
            return out

        booking = {
            "booking_id": event["booking_id"],
            "room_id": event["room_id"],
            "platform": event["platform"],
            "check_in": start,
            "check_out": end,
            "active": True,
        }
        self.bookings[event["booking_id"]] = booking
        self.room_index.setdefault(event["room_id"], []).append(event["booking_id"])

        # 为新订单规划翻台保洁：从上一单退房开始，到本单入住前必须结束
        clean_start = prev_booking["check_out"] if prev_booking is not None else start - duration
        clean_end = start
        task = self._create_task(
            event["room_id"], clean_start, clean_end, event["booking_id"], default_cap
        )
        # 规则 4（软告警）：存在前一单时，翻台窗口要容得下
        # “保洁时长 + 就绪余量”，否则保洁无法提前 margin 收工
        if prev_booking is not None and start - prev_booking["check_out"] < duration + margin:
            out["warnings"].append("ready_margin_violation")
        # 规则 6：容量（软告警，订单仍接受，任务挂起待补排）
        if task.get("unscheduled"):
            out.update(capacity_exceeded=True, unscheduled=True)
            out["warnings"].append("capacity_exceeded")
        out["cleaning_tasks"] = [self._task_view(task)]
        out["message"] = "; ".join(out["reasons"] + out["warnings"])
        return out

    def _handle_cancel(self, event, options):
        out = self._base_output(event, True, "cancelled")
        booking = self.bookings.get(event["booking_id"])
        if booking is None:
            out.update(ok=False, accepted=False, decision="rejected", status="rejected",
                       reasons=["booking_not_found"], message="booking_not_found")
            return out

        # 规则 2：释放日历 + 联动取消未完成保洁
        booking["active"] = False
        out["room_id"] = event["room_id"] or booking["room_id"]
        cancelled = []
        for task in self._tasks_for_booking(event["booking_id"]):
            self._release_task(task)
            cancelled.append(self._task_view(task))
        out["cancelled_cleaning_tasks"] = cancelled
        if cancelled:
            out["reasons"].append("cleaning_tasks_cancelled")
        out["message"] = "; ".join(out["reasons"])
        return out

    def _handle_reschedule(self, event, options):
        duration = timedelta(minutes=options["cleaning_duration_minutes"])
        margin = timedelta(minutes=options["ready_margin_minutes"])
        default_cap = options["default_cleaner_capacity"]
        out = self._base_output(event, True, "rescheduled")

        booking = self.bookings.get(event["booking_id"])
        if booking is None or not booking["active"]:
            out.update(ok=False, accepted=False, decision="rejected", status="rejected",
                       reasons=["booking_not_found"], message="booking_not_found")
            return out

        # 改期/退订事件可能只带订单号，房间等属性从已存订单继承
        room_id = event["room_id"] or booking["room_id"]
        out["room_id"] = room_id

        new_start = event["new_check_in"] or event["check_in"]
        new_end = event["new_check_out"] or event["check_out"]
        if new_start is None or new_end is None or new_end <= new_start:
            out.update(ok=False, accepted=False, decision="rejected", status="rejected",
                       reasons=["invalid_booking_interval"], message="invalid_booking_interval")
            return out

        # 新区间校验：重复预订 + 翻台时间（排除自身）
        conflicts = self._find_conflicts(
            room_id, new_start, new_end, exclude_id=event["booking_id"]
        )
        if conflicts:
            out.update(conflict=True, conflict_booking_ids=conflicts)
            out["reasons"].append("double_booked")

        prev_booking, next_booking = self._neighbors(
            room_id, new_start, new_end, exclude_id=event["booking_id"]
        )
        turnover_feasible = True
        if prev_booking is not None and new_start - prev_booking["check_out"] < duration:
            turnover_feasible = False
            out["reasons"].append("turnover_gap_too_short:previous")
        if next_booking is not None and next_booking["check_in"] - new_end < duration:
            turnover_feasible = False
            out["reasons"].append("turnover_gap_too_short:next")
        out["turnover_feasible"] = turnover_feasible

        if out["conflict"] or not turnover_feasible:
            # 整单拒绝：原订单与原排期保持不变
            out.update(ok=False, accepted=False, decision="rejected", status="rejected",
                       message="; ".join(out["reasons"]))
            return out

        # 规则 5：先取消旧日期的未完成保洁任务，再按新区间重排
        cancelled = []
        for task in self._tasks_for_booking(event["booking_id"]):
            self._release_task(task)
            cancelled.append(self._task_view(task))

        booking["check_in"] = new_start
        booking["check_out"] = new_end

        clean_start = prev_booking["check_out"] if prev_booking is not None else new_start - duration
        task = self._create_task(
            room_id, clean_start, new_start, event["booking_id"], default_cap
        )
        if prev_booking is not None and new_start - prev_booking["check_out"] < duration + margin:
            out["warnings"].append("ready_margin_violation")
        if task.get("unscheduled"):
            out.update(capacity_exceeded=True, unscheduled=True)
            out["warnings"].append("capacity_exceeded")
        out["cancelled_cleaning_tasks"] = cancelled
        out["cleaning_tasks"] = [self._task_view(task)]
        out["message"] = "; ".join(out["reasons"] + out["warnings"])
        return out

    def _handle_cleaning(self, event, options):
        duration = timedelta(minutes=options["cleaning_duration_minutes"])
        margin = timedelta(minutes=options["ready_margin_minutes"])
        default_cap = options["default_cleaner_capacity"]
        out = self._base_output(event, True, "scheduled")

        start, end = event["clean_start"], event["clean_end"]
        if start is None and end is not None:
            start = end - duration
        if end is None and start is not None:
            end = start + duration
        if start is None or end is None or end <= start:
            out.update(ok=False, accepted=False, decision="rejected", status="rejected",
                       reasons=["invalid_cleaning_interval"], message="invalid_cleaning_interval")
            return out

        reasons = []
        # 任务时长必须容得下一次保洁
        if end - start < duration:
            reasons.append("cleaning_window_too_short")
        # 不能与在住订单重叠：开始打扫时上一单必须已退房
        occupied = self._find_conflicts(event["room_id"], start, end)
        if occupied:
            reasons.append("overlaps_active_booking")
        # 规则 4：结束时间须比下一单入住提前至少就绪余量
        _, next_booking = self._neighbors(event["room_id"], start, end)
        if next_booking is not None and end + margin > next_booking["check_in"]:
            reasons.append("ready_margin_violation")

        if reasons:
            out.update(ok=False, accepted=False, decision="rejected", status="rejected",
                       reasons=reasons, message="; ".join(reasons),
                       turnover_feasible="ready_margin_violation" not in reasons)
            return out

        task = self._create_task(
            event["room_id"], start, end, event["booking_id"], default_cap,
            preferred=event["cleaner_id"], clean_id=event["clean_id"],
        )
        if task.get("unscheduled"):
            out.update(capacity_exceeded=True, unscheduled=True)
            out["warnings"].append("capacity_exceeded")
        out["cleaning_tasks"] = [self._task_view(task)]
        out["message"] = "; ".join(out["reasons"] + out["warnings"])
        return out

    def _handle_cleaner(self, event, options):
        default_cap = options["default_cleaner_capacity"]
        out = self._base_output(event, True, "registered")
        cleaner_id = event["cleaner_id"]
        if cleaner_id is None:
            out.update(ok=False, accepted=False, decision="rejected", status="rejected",
                       reasons=["missing_cleaner_id"], message="missing_cleaner_id")
            return out
        capacity = event["capacity"] if event["capacity"] is not None else default_cap
        self.cleaners[cleaner_id] = capacity
        self._backfill(default_cap)
        out["warnings"].append("cleaner_registered")
        out["message"] = "; ".join(out["reasons"] + out["warnings"])
        return out


_ENGINE = _Engine()


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------

def prepare(items):
    """可选的批量预处理：归一化事件；返回结果可直接传给 process。"""
    if not items:
        return []
    options = dict(_DEFAULT_OPTIONS)
    return [normalize(item, options) for item in items]


def process(batch, options=None):
    """处理一批业务记录，返回与 batch 等长的结果列表。"""
    if not batch:
        return []
    merged = dict(_DEFAULT_OPTIONS)
    if options:
        merged.update({k: v for k, v in options.items() if v is not None})

    results = []
    for item in batch:
        event = item if isinstance(item, dict) and item.get("_normalized") else normalize(item, merged)
        results.append(_ENGINE.handle(event, merged))
    return results


def reset():
    """清理跨批状态。"""
    _ENGINE.reset()
