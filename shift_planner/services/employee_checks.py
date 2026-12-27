"""職員設定と選択期間の読み取り専用チェック。候補数は同時配置を保証しない。"""

from collections import defaultdict
from datetime import date, timedelta
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from shift_planner.domain import RequestType, ShiftCategory
from shift_planner.models import Employee, ShiftType
from shift_planner.services.precheck import precheck_context
from shift_planner.services.restrictions import SYSTEM_CATEGORIES
from shift_planner.services.scheduling_context import (
    SchedulingInputError,
    employee_can_cover_part_replacement,
    load_context,
    part_replacement_requirements,
)
from shift_planner.services.shift_helpers import is_extra_early_shift
from shift_planner.services.solver import _eligible_shift, staffing_count_bounds


def _item(code, field, message, employee_id=None, day=None, subject="", shortage=1):
    return dict(
        severity="warning" if shortage else "notice",
        code=code,
        employee_id=employee_id,
        field="employee-" + field,
        message=message,
        target_date=day,
        subject=subject,
        shortage=shortage,
    )


def _individual_checks(session):
    employees = session.scalars(
        select(Employee)
        .options(
            selectinload(Employee.shift_allow_list),
            selectinload(Employee.shift_bans),
            selectinload(Employee.shift_category_bans),
            selectinload(Employee.weekday_bans),
            selectinload(Employee.weekday_category_bans),
        )
        .order_by(Employee.id)
    )
    shifts = [
        s
        for s in session.scalars(select(ShiftType).where(ShiftType.active))
        if s.counts_as_work_day and s.category not in SYSTEM_CATEGORIES
    ]
    # 1月の第5曜日にない日～水曜を3月と7月で補う。
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(31)]
    days.extend(date(2026, 3, 29) + timedelta(days=i) for i in range(3))
    days.append(date(2026, 7, 29))
    for e in employees:
        if not e.name.strip() or len(e.name) > 120:
            yield _item(
                "NAME_INVALID",
                "basic-name",
                "氏名を空白以外の120文字以内で入力してください。",
                e.id,
            )
        if e.hired_on and e.retired_on and e.retired_on < e.hired_on:
            yield _item(
                "RETIREMENT_RANGE",
                "retirement-management",
                "退職日を入職日以降にしてください。",
                e.id,
            )
        if e.max_consecutive_days is not None and not 1 <= e.max_consecutive_days <= 14:
            yield _item(
                "CONSECUTIVE_RANGE",
                "max-consecutive",
                "最大連勤を空欄か1～14日にしてください。",
                e.id,
            )
        for field, units in (
            ("default-holiday", e.default_holiday_target_units),
            ("default-paid", e.default_paid_leave_target_units),
        ):
            if not 0 <= units <= 62 or units != int(units):
                yield _item(
                    "LEAVE_RANGE",
                    field,
                    "既定日数を0～31日の半日単位にしてください。",
                    e.id,
                    subject=field,
                )
        if e.can_work_night and not 0 <= e.night_min <= e.night_target <= e.night_max <= 31:
            yield _item(
                "NIGHT_RANGE",
                "night-max",
                "夜勤回数を0～31回で最低目安≦目標≦最大にしてください。",
                e.id,
            )
        elif e.can_work_night and not e.night_max:
            yield _item(
                "NIGHT_MAX_ZERO", "night-max", "夜勤可のため最大を1回以上にしてください。", e.id
            )
        if e.can_extra_early and not 1 <= e.extra_early_max <= 31:
            yield _item(
                "EXTRA_EARLY_RANGE",
                "extra-early-max",
                "バイト早出可のため上限を1～31回にしてください。",
                e.id,
            )
        if not e.active or not shifts:
            continue
        allowed = {x.shift_type_id for x in e.shift_allow_list}
        ctx = SimpleNamespace(
            shift_allow_lists_by_employee={e.id: allowed},
            shift_bans={(e.id, x.shift_type_id) for x in e.shift_bans},
            category_bans={(e.id, x.category) for x in e.shift_category_bans},
            weekday_bans={(e.id, x.nth, x.weekday, x.shift_type_id) for x in e.weekday_bans},
            weekday_category_bans={
                (e.id, x.nth, x.weekday, x.category) for x in e.weekday_category_bans
            },
            requests={},
            fixed_assignments={},
            part_patterns={},
            part_default_suppressions=set(),
        )
        if not any(
            _eligible_shift(ctx, e, d, s, 5, {})
            for s in shifts
            if not s.holiday_units and not s.paid_leave_units
            for d in (days if e.weekday_bans or e.weekday_category_bans else days[:1])
        ):
            yield _item(
                "NO_WORK_CANDIDATE",
                "allowed-shift-list",
                "通常の出勤候補がありません。勤務種既定・禁止・資格を確認してください。"
                "明示希望などで配置できる場合があります。",
                e.id,
            )


_FIELDS = {
    "夜勤権限": "can-night",
    "夜勤リーダー権限": "can-lead-night",
    "勤務種既定": "allowed-shift-list",
    "所属": "basic-floor",
    "雇用区分": "basic-employment",
    "バイト早出": "can-extra-early",
    "前後勤務禁止": "sequence-ban-list",
    "明け翌日の休み": "can-after-night",
    "明け翌日出勤後の休み": "can-after-night",
    "FIXED_HOLIDAY_EXCEEDS_TARGET": "default-holiday",
    "MAX_CONSECUTIVE_REQUEST_EXCEEDS_LIMIT": "max-consecutive",
}


def _requests(ctx):
    result = precheck_context(ctx)
    for bucket in ("issues", "warnings"):
        for row in result[bucket]:
            # 人数は算入除外・希望・夜勤上限の例外を反映して別途集計する。
            if not row.get("employee_id"):
                continue
            code = row["code"]
            kind = row.get("restriction_type", code)
            field = _FIELDS.get(kind, "shift-ban-list")
            if kind.startswith("曜日"):
                field = "weekday-ban-list"
            elif code.startswith("HALF_HOLIDAY"):
                field = "can-auto-half-day"
            elif "NIGHT" in code and kind not in _FIELDS:
                field = "can-night"
            delta = max(
                1,
                row.get("required_units", 0) - row.get("current_units", 0),
                row.get("current_count", 0) - row.get("max_count", 0),
                row.get("consecutive_days", 0) - row.get("max_consecutive_days", 0),
            )
            yield _item(
                code,
                field,
                row["message"] + (row.get("suggestion") or "希望内容を確認してください。"),
                row["employee_id"],
                row.get("target_date", row.get("end_date")),
                row.get("shift_type_id") or "",
                delta if bucket == "issues" else 0,
            )


def _capacity(code, field, label, required, available, day=None, subject=""):
    if required and available <= required:
        gap = required - available
        status = f"不足{gap}" if gap else "余裕なし"
        yield _item(
            code,
            field,
            f"{label}：必要{required}／候補{available}（{status}）。"
            "資格・希望・人数算入設定を確認してください。",
            day=day,
            subject=subject,
            shortage=gap,
        )


def _staffing(ctx):
    bounds = staffing_count_bounds(ctx)
    shifts = ctx.shifts_by_id
    candidates = defaultdict(set)
    credited = defaultdict(set)
    fixed = defaultdict(set)
    night_capacity = 0
    for e in ctx.employees:
        requested_nights = 0
        requested_early = 0
        night_days = 0
        for d in ctx.dates:
            if not e.is_available(d):
                continue
            req = ctx.requests.get((e.id, d))
            generic = req and req.request_type == RequestType.GENERIC_NIGHT
            if req and not generic and req.request_type != RequestType.SHIFT:
                continue
            if req and not generic and not req.shift_type_id:
                raise SchedulingInputError([f"{d}の勤務希望に勤務区分がありません。"])
            options = [shifts[req.shift_type_id]] if req and not generic else ctx.shifts
            night = False
            for s in options:
                if generic and s.category != ShiftCategory.NIGHT:
                    continue
                if not _eligible_shift(ctx, e, d, s, 5, {}):
                    continue
                if s.category == ShiftCategory.NIGHT:
                    night = True
                if req and is_extra_early_shift(s):
                    requested_early += 1
                if e.excluded_from_staffing_count:
                    continue
                candidates[d, s.id].add(e.id)
                if credit := s.credited_shift_id():
                    credited[d, credit].add(e.id)
                    if req and not generic:
                        fixed[d, credit].add(e.id)
            if generic and not night:
                yield _item(
                    "GENERIC_NIGHT_UNAVAILABLE",
                    "can-night",
                    "夜勤希望の候補がありません。資格・禁止・所属を確認してください。",
                    e.id,
                    d.isoformat(),
                    "night",
                )
            if night:
                night_days += 1
                if req:
                    requested_nights += 1
        if e.can_extra_early and requested_early > e.extra_early_max:
            yield _item(
                "EXTRA_EARLY_REQUEST_EXCESS",
                "extra-early-max",
                f"バイト早出希望{requested_early}回が上限を超えます。希望と上限を確認してください。",
                e.id,
                shortage=requested_early - e.extra_early_max,
            )
        if not e.excluded_from_staffing_count:
            night_capacity += min(night_days, max(e.night_max, requested_nights))

    required_nights = 0
    for (d, sid), (required, exact) in bounds.items():
        s = shifts[sid]
        field = "excluded-from-staffing-count"
        if s.category == ShiftCategory.NIGHT:
            required_nights += required
            field = "can-lead-night" if s.is_night_leader else "can-night"
        yield from _capacity(
            "STAFFING_CANDIDATE_SHORTAGE",
            field,
            s.symbol,
            required,
            len(credited[d, sid]),
            d.isoformat(),
            sid,
        )
        excess = len(fixed[d, sid]) - required
        if exact and excess > 0:
            yield _item(
                "STAFFING_REQUEST_EXCESS",
                field,
                f"{s.symbol}の希望が必要人数{required}名を{excess}名超えます。希望と算入設定を確認してください。",
                day=d.isoformat(),
                subject=sid,
                shortage=excess,
            )
    yield from _capacity(
        "NIGHT_MAX_TOTAL_SHORTAGE",
        "night-max",
        "夜勤合計",
        required_nights,
        night_capacity,
        subject="night",
    )
    for group in ctx.staffing_groups:
        ids = set().union(
            *(candidates[group.target_date, sid] for sid in group.member_shift_type_ids)
        )
        yield from _capacity(
            "STAFFING_GROUP_CANDIDATE_SHORTAGE",
            "excluded-from-staffing-count",
            group.name,
            group.min_count,
            len(ids),
            group.target_date.isoformat(),
            group.rule_id,
        )
    for r in part_replacement_requirements(ctx):
        count = sum(
            e.id in candidates[r.target_date, r.shift_type_id]
            and employee_can_cover_part_replacement(e, r.marker)
            for e in ctx.employees
        )
        yield from _capacity(
            "PART_REPLACEMENT_CANDIDATE_SHORTAGE",
            "excluded-from-staffing-count",
            "遅F補充",
            r.required_count,
            count,
            r.target_date.isoformat(),
            f"{r.shift_type_id}:{r.marker}",
        )


def employee_checks(session: Session, period_id: str | None) -> list[dict]:
    # load_context uses populate_existing. Isolate its identity map without
    # flushing, committing or rolling back the caller's transaction.
    with Session(
        bind=session.connection(), autoflush=False, join_transaction_mode="rollback_only"
    ) as reader:
        checks = list(_individual_checks(reader))
        reason = "期間が未選択です。"
        if period_id:
            try:
                ctx = load_context(reader, period_id)
                return [*checks, *_requests(ctx), *_staffing(ctx)]
            except SchedulingInputError as exc:
                reason = str(exc)
        checks.append(
            _item(
                "unchecked",
                "basic-active",
                f"希望・必要人数は未確認です。{reason} 対象期間と生成条件を確認してください。",
                shortage=0,
            )
        )
        return checks
