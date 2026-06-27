from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from shift_planner.db import session_scope
from shift_planner.domain import Floor, ShiftCategory
from shift_planner.models import ShiftType
from shift_planner.services.request_day_shifts import (
    FULL_TIME_REQUEST_DAY_CODE,
    PART_TIME_REQUEST_DAY_CODE,
)
from shift_planner.services.shift_helpers import EXTRA_EARLY_SHIFT_CODE

DEFAULT_SHIFT_TYPES = [
    {
        "code": "REST",
        "name": "公休",
        "symbol": "休",
        "category": ShiftCategory.REST,
        "counts_as_work_day": False,
        "counts_toward_staffing": False,
        "holiday_units": 2,
        "color_class": "shift-rest",
    },
    {
        "code": "PAID",
        "name": "有休",
        "symbol": "有",
        "category": ShiftCategory.PAID_LEAVE,
        "counts_as_work_day": False,
        "counts_toward_staffing": False,
        "paid_leave_units": 2,
        "color_class": "shift-leave",
    },
    {
        "code": "ABSENCE",
        "name": "欠勤",
        "symbol": "欠",
        "category": ShiftCategory.ABSENCE,
        "counts_as_work_day": False,
        "counts_toward_staffing": False,
        "color_class": "shift-warning",
    },
    {
        "code": "POST_NIGHT",
        "name": "夜勤明け",
        "symbol": "明",
        "category": ShiftCategory.POST_NIGHT,
        "counts_as_work_day": True,
        "counts_toward_staffing": False,
        "color_class": "shift-post-night",
    },
    {
        "code": "LEADER_POST_NIGHT",
        "name": "リーダー明け",
        "symbol": "ア",
        "category": ShiftCategory.POST_NIGHT,
        "counts_as_work_day": True,
        "counts_toward_staffing": False,
        "color_class": "shift-post-night",
    },
    {
        "code": "3_EARLY",
        "name": "3階早出",
        "symbol": "3早",
        "floor": Floor.FLOOR_3,
        "category": ShiftCategory.EARLY,
        "color_class": "shift-early",
    },
    {
        "code": "3_DAY",
        "name": "3階日勤",
        "symbol": "3△",
        "floor": Floor.FLOOR_3,
        "category": ShiftCategory.DAY,
        "color_class": "shift-day",
    },
    {
        "code": "3_LATE",
        "name": "3階遅出",
        "symbol": "⑱",
        "floor": Floor.FLOOR_3,
        "category": ShiftCategory.LATE,
        "color_class": "shift-late",
    },
    {
        "code": "3_NIGHT",
        "name": "3階夜勤",
        "symbol": "3夜",
        "floor": Floor.FLOOR_3,
        "category": ShiftCategory.NIGHT,
        "successor_day1_code": "POST_NIGHT",
        "successor_day2_code": "REST",
        "color_class": "shift-night",
    },
    {
        "code": "4_EARLY",
        "name": "4階早出",
        "symbol": "4早",
        "floor": Floor.FLOOR_4,
        "category": ShiftCategory.EARLY,
        "color_class": "shift-early",
    },
    {
        "code": "4_DAY",
        "name": "4階日勤",
        "symbol": "4△",
        "floor": Floor.FLOOR_4,
        "category": ShiftCategory.DAY,
        "color_class": "shift-day",
    },
    {
        "code": "4_LATE",
        "name": "4階遅出",
        "symbol": "4遅",
        "floor": Floor.FLOOR_4,
        "category": ShiftCategory.LATE,
        "color_class": "shift-late",
    },
    {
        "code": "4_NIGHT",
        "name": "4階夜勤",
        "symbol": "4夜",
        "floor": Floor.FLOOR_4,
        "category": ShiftCategory.NIGHT,
        "successor_day1_code": "POST_NIGHT",
        "successor_day2_code": "REST",
        "color_class": "shift-night",
    },
    {
        "code": "NIGHT_LEADER",
        "name": "夜勤リーダー",
        "symbol": "ヤ",
        "floor": Floor.COMMON,
        "category": ShiftCategory.NIGHT,
        "is_night_leader": True,
        "successor_day1_code": "LEADER_POST_NIGHT",
        "successor_day2_code": "REST",
        "color_class": "shift-night",
    },
    {
        "code": "FREE_EARLY",
        "name": "早出",
        "symbol": "早",
        "floor": Floor.COMMON,
        "category": ShiftCategory.EARLY,
        "allow_without_staffing_rule": True,
        "color_class": "shift-early",
    },
    {
        "code": EXTRA_EARLY_SHIFT_CODE,
        "name": "バイト早出",
        "symbol": "バ早",
        "floor": Floor.COMMON,
        "category": ShiftCategory.EARLY,
        "holiday_units": 2,
        "staffing_credit_code": "FREE_EARLY",
        "color_class": "shift-early",
    },
    {
        "code": "FREE_DAY",
        "name": "日勤",
        "symbol": "△",
        "floor": Floor.COMMON,
        "category": ShiftCategory.DAY,
        "color_class": "shift-day",
    },
    {
        "code": FULL_TIME_REQUEST_DAY_CODE,
        "name": "正社員希望日勤",
        "symbol": "○",
        "floor": Floor.COMMON,
        "category": ShiftCategory.DAY,
        "counts_toward_staffing": False,
        "request_only": True,
        "color_class": "shift-day",
    },
    {
        "code": PART_TIME_REQUEST_DAY_CODE,
        "name": "パート希望日勤",
        "symbol": "☆",
        "floor": Floor.COMMON,
        "category": ShiftCategory.DAY,
        "counts_toward_staffing": False,
        "request_only": True,
        "part_time_only": True,
        "color_class": "shift-part",
    },
    {
        "code": "FREE_LATE",
        "name": "遅出",
        "symbol": "遅",
        "floor": Floor.COMMON,
        "category": ShiftCategory.LATE,
        "color_class": "shift-late",
    },
    {
        "code": "EARLY_PAID",
        "name": "早出／有休",
        "symbol": "早/有",
        "floor": Floor.COMMON,
        "category": ShiftCategory.EARLY,
        "paid_leave_units": 1,
        "staffing_credit_code": "FREE_EARLY",
        "color_class": "shift-half",
    },
    {
        "code": "EARLY_REST",
        "name": "早出／公休",
        "symbol": "早/休",
        "floor": Floor.COMMON,
        "category": ShiftCategory.EARLY,
        "holiday_units": 1,
        "staffing_credit_code": "FREE_EARLY",
        "color_class": "shift-half",
    },
    {
        "code": "REST_EARLY",
        "name": "公休／早出",
        "symbol": "休/早",
        "floor": Floor.COMMON,
        "category": ShiftCategory.EARLY,
        "holiday_units": 1,
        "staffing_credit_code": "FREE_EARLY",
        "color_class": "shift-half",
    },
    {
        "code": "PAID_EARLY",
        "name": "有休／早出",
        "symbol": "有/早",
        "floor": Floor.COMMON,
        "category": ShiftCategory.EARLY,
        "paid_leave_units": 1,
        "staffing_credit_code": "FREE_EARLY",
        "color_class": "shift-half",
    },
    {
        "code": "3_PART",
        "name": "3階パート固定",
        "symbol": "③",
        "floor": Floor.FLOOR_3,
        "category": ShiftCategory.DAY,
        "counts_toward_staffing": False,
        "request_only": True,
        "part_time_only": True,
        "color_class": "shift-part",
    },
    {
        "code": "4_PART",
        "name": "4階パート固定",
        "symbol": "④",
        "floor": Floor.FLOOR_4,
        "category": ShiftCategory.DAY,
        "counts_toward_staffing": False,
        "request_only": True,
        "part_time_only": True,
        "color_class": "shift-part",
    },
    {
        "code": "3_RELIEF_LATE",
        "name": "3階遅フリー",
        "symbol": "遅",
        "floor": Floor.FLOOR_3,
        "category": ShiftCategory.LATE,
        "color_class": "shift-relief",
    },
    {
        "code": "4_RELIEF_LATE",
        "name": "4階遅フリー",
        "symbol": "遅",
        "floor": Floor.FLOOR_4,
        "category": ShiftCategory.LATE,
        "color_class": "shift-relief",
    },
    {
        "code": "TRAINING",
        "name": "研修",
        "symbol": "研修",
        "category": ShiftCategory.TRAINING,
        "counts_toward_staffing": False,
        "request_only": True,
        "color_class": "shift-other",
    },
    {
        "code": "TRAVEL",
        "name": "出張",
        "symbol": "出張",
        "category": ShiftCategory.TRAVEL,
        "counts_toward_staffing": False,
        "request_only": True,
        "color_class": "shift-other",
    },
]


SYSTEM_ABSENCE_SHIFT = {
    "code": "ABSENCE",
    "name": "欠勤",
    "symbol": "欠",
    "floor": Floor.NONE,
    "category": ShiftCategory.ABSENCE,
    "active": True,
    "holiday_units": 0,
    "paid_leave_units": 0,
    "counts_as_work_day": False,
    "counts_toward_staffing": False,
    "requires_one_staffing": False,
    "allow_without_staffing_rule": False,
    "request_only": False,
    "part_time_only": False,
    "is_night_leader": False,
    "color_class": "shift-warning",
}


def _find_early_credit_shift(session: Session) -> ShiftType | None:
    for code in ("SHIFT_EARLY_COMMON", "FREE_EARLY", "SHIFT_EARLY"):
        shift = session.scalar(select(ShiftType).where(ShiftType.code == code))
        if shift:
            return shift
    return session.scalar(
        select(ShiftType)
        .where(
            ShiftType.category == ShiftCategory.EARLY,
            ShiftType.floor == Floor.COMMON,
            ShiftType.holiday_units == 0,
            ShiftType.paid_leave_units == 0,
        )
        .order_by(ShiftType.display_order, ShiftType.symbol)
    )


def ensure_extra_early_shift_type(session: Session) -> ShiftType | None:
    credit_shift = _find_early_credit_shift(session)
    extra_shift = session.scalar(
        select(ShiftType).where(ShiftType.code == EXTRA_EARLY_SHIFT_CODE)
    )
    if extra_shift is None:
        symbol_shift = session.scalar(select(ShiftType).where(ShiftType.symbol == "バ早"))
        if symbol_shift is not None:
            extra_shift = symbol_shift
            extra_shift.code = EXTRA_EARLY_SHIFT_CODE
    if extra_shift is None:
        base_order = credit_shift.display_order if credit_shift else (
            session.scalar(select(func.max(ShiftType.display_order))) or 0
        )
        extra_shift = ShiftType(
            id=EXTRA_EARLY_SHIFT_CODE,
            code=EXTRA_EARLY_SHIFT_CODE,
            name="バイト早出",
            symbol="バ早",
            floor=Floor.COMMON,
            category=ShiftCategory.EARLY,
            active=True,
            display_order=int(base_order) + 1,
            holiday_units=2,
            paid_leave_units=0,
            counts_as_work_day=True,
            counts_toward_staffing=True,
            requires_one_staffing=False,
            allow_without_staffing_rule=False,
            request_only=False,
            part_time_only=False,
            is_night_leader=False,
            color_class="shift-early",
        )
        session.add(extra_shift)
        session.flush()
    extra_shift.name = "バイト早出"
    extra_shift.symbol = "バ早"
    extra_shift.floor = Floor.COMMON
    extra_shift.category = ShiftCategory.EARLY
    extra_shift.active = True
    extra_shift.holiday_units = 2
    extra_shift.paid_leave_units = 0
    extra_shift.counts_as_work_day = True
    extra_shift.counts_toward_staffing = True
    extra_shift.requires_one_staffing = False
    extra_shift.allow_without_staffing_rule = False
    extra_shift.request_only = False
    extra_shift.part_time_only = False
    extra_shift.is_night_leader = False
    extra_shift.color_class = extra_shift.color_class or "shift-early"
    if credit_shift:
        extra_shift.staffing_credit_shift_id = credit_shift.id
    return extra_shift


def _ensure_request_day_shift_type(
    session: Session,
    *,
    code: str,
    name: str,
    symbol: str,
    part_time_only: bool,
) -> ShiftType:
    shift = session.scalar(select(ShiftType).where(ShiftType.code == code))
    if shift is None:
        symbol_shift = session.scalar(select(ShiftType).where(ShiftType.symbol == symbol))
        if symbol_shift is not None:
            shift = symbol_shift
            shift.code = code
    if shift is None:
        base_order = session.scalar(
            select(ShiftType.display_order).where(ShiftType.code == "FREE_DAY")
        )
        if base_order is None:
            base_order = session.scalar(select(func.max(ShiftType.display_order))) or 0
        shift = ShiftType(
            id=code,
            code=code,
            name=name,
            symbol=symbol,
            floor=Floor.COMMON,
            category=ShiftCategory.DAY,
            active=True,
            display_order=int(base_order) + (1 if code == FULL_TIME_REQUEST_DAY_CODE else 2),
            holiday_units=0,
            paid_leave_units=0,
            counts_as_work_day=True,
            counts_toward_staffing=False,
            requires_one_staffing=False,
            allow_without_staffing_rule=False,
            request_only=True,
            part_time_only=part_time_only,
            is_night_leader=False,
            color_class="shift-part" if part_time_only else "shift-day",
        )
        session.add(shift)
        session.flush()
    shift.name = name
    shift.symbol = symbol
    shift.floor = Floor.COMMON
    shift.category = ShiftCategory.DAY
    shift.active = True
    shift.holiday_units = 0
    shift.paid_leave_units = 0
    shift.counts_as_work_day = True
    shift.counts_toward_staffing = False
    shift.requires_one_staffing = False
    shift.allow_without_staffing_rule = False
    shift.request_only = True
    shift.part_time_only = part_time_only
    shift.is_night_leader = False
    shift.staffing_credit_shift_id = None
    shift.successor_day1_id = None
    shift.successor_day2_id = None
    shift.color_class = "shift-part" if part_time_only else "shift-day"
    return shift


def ensure_request_day_shift_types(session: Session) -> None:
    _ensure_request_day_shift_type(
        session,
        code=FULL_TIME_REQUEST_DAY_CODE,
        name="正社員希望日勤",
        symbol="○",
        part_time_only=False,
    )
    _ensure_request_day_shift_type(
        session,
        code=PART_TIME_REQUEST_DAY_CODE,
        name="パート希望日勤",
        symbol="☆",
        part_time_only=True,
    )


def ensure_system_shift_types(session: Session | None = None) -> ShiftType:
    owns_session = session is None
    if owns_session:
        with session_scope() as scoped_session:
            return ensure_system_shift_types(scoped_session)
    assert session is not None
    absence_shift = session.scalar(select(ShiftType).where(ShiftType.code == "ABSENCE"))
    if absence_shift:
        if absence_shift.category != ShiftCategory.ABSENCE:
            absence_shift.category = ShiftCategory.ABSENCE
        absence_shift.active = True
        absence_shift.counts_as_work_day = False
        absence_shift.counts_toward_staffing = False
        absence_shift.holiday_units = 0
        absence_shift.paid_leave_units = 0
        ensure_extra_early_shift_type(session)
        ensure_request_day_shift_types(session)
        return absence_shift
    category_shift = session.scalar(
        select(ShiftType).where(ShiftType.category == ShiftCategory.ABSENCE)
    )
    if category_shift:
        category_shift.active = True
        category_shift.counts_as_work_day = False
        category_shift.counts_toward_staffing = False
        category_shift.holiday_units = 0
        category_shift.paid_leave_units = 0
        ensure_extra_early_shift_type(session)
        ensure_request_day_shift_types(session)
        return category_shift
    max_order = session.scalar(select(func.max(ShiftType.display_order))) or 0
    absence_shift = ShiftType(
        **SYSTEM_ABSENCE_SHIFT,
        display_order=max_order + 10,
    )
    session.add(absence_shift)
    session.flush()
    ensure_extra_early_shift_type(session)
    ensure_request_day_shift_types(session)
    return absence_shift


def ensure_default_shift_types() -> None:
    with session_scope() as session:
        if session.scalar(select(ShiftType.id).limit(1)):
            ensure_system_shift_types(session)
            return
        by_code: dict[str, ShiftType] = {}
        for order, definition in enumerate(DEFAULT_SHIFT_TYPES):
            data = {
                key: value
                for key, value in definition.items()
                if key not in {"successor_day1_code", "successor_day2_code", "staffing_credit_code"}
            }
            shift = ShiftType(display_order=order, **data)
            session.add(shift)
            by_code[shift.code] = shift
        session.flush()
        for definition in DEFAULT_SHIFT_TYPES:
            shift = by_code[str(definition["code"])]
            successor_day1_code = definition.get("successor_day1_code")
            successor_day2_code = definition.get("successor_day2_code")
            staffing_credit_code = definition.get("staffing_credit_code")
            if successor_day1_code:
                shift.successor_day1_id = by_code[str(successor_day1_code)].id
            if successor_day2_code:
                shift.successor_day2_id = by_code[str(successor_day2_code)].id
            if staffing_credit_code:
                shift.staffing_credit_shift_id = by_code[str(staffing_credit_code)].id
        ensure_system_shift_types(session)
