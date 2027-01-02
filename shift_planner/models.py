from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from shift_planner.db import Base
from shift_planner.domain import (
    AssignmentSource,
    EmploymentType,
    Floor,
    PeriodStatus,
    RequestType,
    RuleScope,
    ShiftCategory,
    SolverStatus,
    VersionStatus,
)


def new_id() -> str:
    return str(uuid.uuid4())


def utc_now() -> datetime:
    """Return naive UTC for SQLite while avoiding deprecated utcnow()."""
    return datetime.now(UTC).replace(tzinfo=None)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now, onupdate=utc_now
    )


class Employee(Base, TimestampMixin):
    __tablename__ = "employees"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    employment_type: Mapped[EmploymentType] = mapped_column(Enum(EmploymentType))
    primary_floor: Mapped[Floor] = mapped_column(Enum(Floor))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    display_order: Mapped[int] = mapped_column(Integer, default=0)
    hidden_from_list: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    hired_on: Mapped[date | None] = mapped_column(Date)
    retired_on: Mapped[date | None] = mapped_column(Date)
    leave_started_on: Mapped[date | None] = mapped_column(Date)
    leave_ended_on: Mapped[date | None] = mapped_column(Date)
    max_consecutive_days: Mapped[int | None] = mapped_column(Integer)
    night_min: Mapped[int] = mapped_column(Integer, default=0)
    night_target: Mapped[int] = mapped_column(Integer, default=0)
    night_max: Mapped[int] = mapped_column(Integer, default=0)
    can_work_night: Mapped[bool] = mapped_column(Boolean, default=False)
    can_be_night_leader: Mapped[bool] = mapped_column(Boolean, default=False)
    can_after_night_work: Mapped[bool] = mapped_column(Boolean, default=False)
    can_extra_early: Mapped[bool] = mapped_column(Boolean, default=False)
    extra_early_max: Mapped[int] = mapped_column(Integer, default=1)
    can_auto_half_day: Mapped[bool] = mapped_column(Boolean, default=True)
    can_cross_floor_support: Mapped[bool] = mapped_column(Boolean, default=False)
    remembered_settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, server_default="{}")
    excluded_from_staffing_count: Mapped[bool] = mapped_column(Boolean, default=False)
    ignore_holiday_target: Mapped[bool] = mapped_column(Boolean, default=False)
    default_holiday_target_units: Mapped[int] = mapped_column(Integer, default=0)
    default_paid_leave_target_units: Mapped[int] = mapped_column(Integer, default=0)

    shift_bans: Mapped[list[EmployeeShiftBan]] = relationship(
        back_populates="employee", cascade="all, delete-orphan"
    )
    shift_category_bans: Mapped[list[EmployeeShiftCategoryBan]] = relationship(
        back_populates="employee", cascade="all, delete-orphan"
    )
    shift_allow_list: Mapped[list[EmployeeShiftAllowList]] = relationship(
        back_populates="employee", cascade="all, delete-orphan"
    )
    sequence_bans: Mapped[list[EmployeeShiftSequenceBan]] = relationship(
        back_populates="employee", cascade="all, delete-orphan"
    )
    category_sequence_bans: Mapped[list[EmployeeShiftCategorySequenceBan]] = relationship(
        back_populates="employee", cascade="all, delete-orphan"
    )
    weekday_bans: Mapped[list[EmployeeWeekdayShiftBan]] = relationship(
        back_populates="employee", cascade="all, delete-orphan"
    )
    weekday_category_bans: Mapped[list[EmployeeWeekdayShiftCategoryBan]] = relationship(
        back_populates="employee", cascade="all, delete-orphan"
    )
    part_weekly_defaults: Mapped[list[EmployeePartWeeklyDefault]] = relationship(
        back_populates="employee", cascade="all, delete-orphan"
    )
    part_nth_weekday_defaults: Mapped[list[EmployeePartNthWeekdayDefault]] = relationship(
        back_populates="employee", cascade="all, delete-orphan"
    )

    def is_available(self, target_date: date) -> bool:
        if not self.active:
            return False
        if self.hired_on and target_date < self.hired_on:
            return False
        if self.retired_on and target_date > self.retired_on:
            return False
        return not (
            self.leave_started_on
            and self.leave_ended_on
            and self.leave_started_on <= target_date <= self.leave_ended_on
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "employment_type": self.employment_type.value,
            "primary_floor": self.primary_floor.value,
            "active": self.active,
            "display_order": self.display_order,
            "hidden_from_list": self.hidden_from_list,
            "hired_on": self.hired_on.isoformat() if self.hired_on else None,
            "retired_on": self.retired_on.isoformat() if self.retired_on else None,
            "max_consecutive_days": self.max_consecutive_days,
            "night_min": self.night_min,
            "night_target": self.night_target,
            "night_max": self.night_max,
            "can_work_night": self.can_work_night,
            "can_be_night_leader": self.can_be_night_leader,
            "can_after_night_work": self.can_after_night_work,
            "can_extra_early": self.can_extra_early,
            "extra_early_max": self.extra_early_max,
            "can_auto_half_day": self.can_auto_half_day,
            "can_cross_floor_support": self.can_cross_floor_support,
            "remembered_settings": self.remembered_settings or {},
            "excluded_from_staffing_count": self.excluded_from_staffing_count,
            "ignore_holiday_target": self.ignore_holiday_target,
            "default_holiday_target_units": self.default_holiday_target_units,
            "default_paid_leave_target_units": self.default_paid_leave_target_units,
        }


class ShiftType(Base, TimestampMixin):
    __tablename__ = "shift_types"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(100))
    symbol: Mapped[str] = mapped_column(String(20))
    floor: Mapped[Floor] = mapped_column(Enum(Floor), default=Floor.NONE)
    category: Mapped[ShiftCategory] = mapped_column(Enum(ShiftCategory))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    display_order: Mapped[int] = mapped_column(Integer, default=0)
    staffing_credit_shift_id: Mapped[str | None] = mapped_column(
        ForeignKey("shift_types.id", ondelete="RESTRICT")
    )
    holiday_units: Mapped[int] = mapped_column(Integer, default=0)
    paid_leave_units: Mapped[int] = mapped_column(Integer, default=0)
    counts_as_work_day: Mapped[bool] = mapped_column(Boolean, default=True)
    counts_toward_staffing: Mapped[bool] = mapped_column(Boolean, default=True)
    requires_one_staffing: Mapped[bool] = mapped_column(Boolean, default=False)
    allow_without_staffing_rule: Mapped[bool] = mapped_column(Boolean, default=False)
    request_only: Mapped[bool] = mapped_column(Boolean, default=False)
    part_time_only: Mapped[bool] = mapped_column(Boolean, default=False)
    is_night_leader: Mapped[bool] = mapped_column(Boolean, default=False)
    successor_day1_id: Mapped[str | None] = mapped_column(
        ForeignKey("shift_types.id", ondelete="RESTRICT")
    )
    successor_day2_id: Mapped[str | None] = mapped_column(
        ForeignKey("shift_types.id", ondelete="RESTRICT")
    )
    color_class: Mapped[str] = mapped_column(String(40), default="shift-default")

    staffing_credit_shift: Mapped[ShiftType | None] = relationship(
        foreign_keys=[staffing_credit_shift_id], remote_side=[id], post_update=True
    )
    successor_day1: Mapped[ShiftType | None] = relationship(
        foreign_keys=[successor_day1_id], remote_side=[id], post_update=True
    )
    successor_day2: Mapped[ShiftType | None] = relationship(
        foreign_keys=[successor_day2_id], remote_side=[id], post_update=True
    )

    __table_args__ = (
        CheckConstraint("holiday_units IN (0, 1, 2)", name="ck_shift_holiday_units"),
        CheckConstraint("paid_leave_units IN (0, 1, 2)", name="ck_shift_paid_leave_units"),
    )

    def credited_shift_id(self) -> str | None:
        if not self.counts_toward_staffing:
            return None
        if self.staffing_credit_shift_id:
            return self.staffing_credit_shift_id
        if self.counts_as_work_day and self.category not in {
            ShiftCategory.POST_NIGHT,
            ShiftCategory.REST,
            ShiftCategory.PAID_LEAVE,
            ShiftCategory.ABSENCE,
        }:
            return self.id
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "symbol": self.symbol,
            "floor": self.floor.value,
            "category": self.category.value,
            "active": self.active,
            "display_order": self.display_order,
            "staffing_credit_shift_id": self.staffing_credit_shift_id,
            "holiday_units": self.holiday_units,
            "paid_leave_units": self.paid_leave_units,
            "counts_as_work_day": self.counts_as_work_day,
            "counts_toward_staffing": self.counts_toward_staffing,
            "requires_one_staffing": self.requires_one_staffing,
            "allow_without_staffing_rule": self.allow_without_staffing_rule,
            "request_only": self.request_only,
            "part_time_only": self.part_time_only,
            "is_night_leader": self.is_night_leader,
            "successor_day1_id": self.successor_day1_id,
            "successor_day2_id": self.successor_day2_id,
            "color_class": self.color_class,
        }


class EmployeeShiftBan(Base):
    __tablename__ = "employee_shift_bans"

    employee_id: Mapped[str] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), primary_key=True
    )
    shift_type_id: Mapped[str] = mapped_column(
        ForeignKey("shift_types.id", ondelete="CASCADE"), primary_key=True
    )

    employee: Mapped[Employee] = relationship(back_populates="shift_bans")
    shift_type: Mapped[ShiftType] = relationship()


class EmployeeShiftCategoryBan(Base):
    __tablename__ = "employee_shift_category_bans"

    employee_id: Mapped[str] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), primary_key=True
    )
    category: Mapped[ShiftCategory] = mapped_column(Enum(ShiftCategory), primary_key=True)

    employee: Mapped[Employee] = relationship(back_populates="shift_category_bans")


class EmployeeShiftAllowList(Base):
    __tablename__ = "employee_shift_allow_lists"

    employee_id: Mapped[str] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), primary_key=True
    )
    shift_type_id: Mapped[str] = mapped_column(
        ForeignKey("shift_types.id", ondelete="CASCADE"), primary_key=True
    )

    employee: Mapped[Employee] = relationship(back_populates="shift_allow_list")
    shift_type: Mapped[ShiftType] = relationship()


class EmployeeShiftCapability(Base):
    __tablename__ = "employee_shift_capabilities"

    employee_id: Mapped[str] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), primary_key=True
    )
    shift_type_id: Mapped[str] = mapped_column(
        ForeignKey("shift_types.id", ondelete="CASCADE"), primary_key=True
    )
    auto_allowed: Mapped[bool] = mapped_column(Boolean, default=True)
    requested_allowed: Mapped[bool] = mapped_column(Boolean, default=True)
    cross_floor_allowed: Mapped[bool] = mapped_column(Boolean, default=False)

    employee: Mapped[Employee] = relationship()
    shift_type: Mapped[ShiftType] = relationship()


class EmployeeShiftSequenceBan(Base):
    __tablename__ = "employee_shift_sequence_bans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    preceding_shift_type_id: Mapped[str] = mapped_column(
        ForeignKey("shift_types.id", ondelete="CASCADE")
    )
    following_shift_type_id: Mapped[str] = mapped_column(
        ForeignKey("shift_types.id", ondelete="CASCADE")
    )

    employee: Mapped[Employee] = relationship(back_populates="sequence_bans")
    preceding_shift_type: Mapped[ShiftType] = relationship(
        foreign_keys=[preceding_shift_type_id]
    )
    following_shift_type: Mapped[ShiftType] = relationship(
        foreign_keys=[following_shift_type_id]
    )

    __table_args__ = (
        UniqueConstraint(
            "employee_id",
            "preceding_shift_type_id",
            "following_shift_type_id",
            name="uq_employee_sequence_ban",
        ),
    )


class EmployeeShiftCategorySequenceBan(Base):
    __tablename__ = "employee_shift_category_sequence_bans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    preceding_shift_type_id: Mapped[str | None] = mapped_column(
        ForeignKey("shift_types.id", ondelete="CASCADE")
    )
    preceding_category: Mapped[ShiftCategory | None] = mapped_column(Enum(ShiftCategory))
    following_shift_type_id: Mapped[str | None] = mapped_column(
        ForeignKey("shift_types.id", ondelete="CASCADE")
    )
    following_category: Mapped[ShiftCategory | None] = mapped_column(Enum(ShiftCategory))

    employee: Mapped[Employee] = relationship(back_populates="category_sequence_bans")
    preceding_shift_type: Mapped[ShiftType | None] = relationship(
        foreign_keys=[preceding_shift_type_id]
    )
    following_shift_type: Mapped[ShiftType | None] = relationship(
        foreign_keys=[following_shift_type_id]
    )

    __table_args__ = (
        CheckConstraint(
            "("
            "preceding_shift_type_id IS NOT NULL AND preceding_category IS NULL"
            ") OR ("
            "preceding_shift_type_id IS NULL AND preceding_category IS NOT NULL"
            ")",
            name="ck_category_sequence_preceding_one_target",
        ),
        CheckConstraint(
            "("
            "following_shift_type_id IS NOT NULL AND following_category IS NULL"
            ") OR ("
            "following_shift_type_id IS NULL AND following_category IS NOT NULL"
            ")",
            name="ck_category_sequence_following_one_target",
        ),
    )


class EmployeeWeekdayShiftBan(Base):
    __tablename__ = "employee_weekday_shift_bans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    nth: Mapped[int] = mapped_column(Integer, default=0)
    weekday: Mapped[int] = mapped_column(Integer)
    shift_type_id: Mapped[str] = mapped_column(
        ForeignKey("shift_types.id", ondelete="CASCADE")
    )

    employee: Mapped[Employee] = relationship(back_populates="weekday_bans")
    shift_type: Mapped[ShiftType] = relationship()

    __table_args__ = (
        UniqueConstraint(
            "employee_id",
            "nth",
            "weekday",
            "shift_type_id",
            name="uq_employee_weekday_shift_ban",
        ),
        CheckConstraint("nth BETWEEN 0 AND 5", name="ck_weekday_ban_nth_range"),
        CheckConstraint("weekday BETWEEN 0 AND 6", name="ck_weekday_ban_weekday_range"),
    )


class EmployeeWeekdayShiftCategoryBan(Base):
    __tablename__ = "employee_weekday_shift_category_bans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    nth: Mapped[int] = mapped_column(Integer, default=0)
    weekday: Mapped[int] = mapped_column(Integer)
    category: Mapped[ShiftCategory] = mapped_column(Enum(ShiftCategory))

    employee: Mapped[Employee] = relationship(back_populates="weekday_category_bans")

    __table_args__ = (
        UniqueConstraint(
            "employee_id",
            "nth",
            "weekday",
            "category",
            name="uq_employee_weekday_shift_category_ban",
        ),
        CheckConstraint("nth BETWEEN 0 AND 5", name="ck_weekday_category_ban_nth_range"),
        CheckConstraint(
            "weekday BETWEEN 0 AND 6", name="ck_weekday_category_ban_weekday_range"
        ),
    )


class EmployeePartWeeklyDefault(Base):
    __tablename__ = "employee_part_weekly_defaults"

    employee_id: Mapped[str] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), primary_key=True
    )
    weekday: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_type: Mapped[RequestType | None] = mapped_column(Enum(RequestType))
    shift_type_id: Mapped[str | None] = mapped_column(
        ForeignKey("shift_types.id", ondelete="CASCADE")
    )

    employee: Mapped[Employee] = relationship(back_populates="part_weekly_defaults")
    shift_type: Mapped[ShiftType | None] = relationship()

    __table_args__ = (
        CheckConstraint("weekday BETWEEN 0 AND 6", name="ck_part_default_weekday_range"),
    )


class EmployeePartNthWeekdayDefault(Base):
    __tablename__ = "employee_part_nth_weekday_defaults"

    employee_id: Mapped[str] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), primary_key=True
    )
    nth: Mapped[int] = mapped_column(Integer, primary_key=True)
    weekday: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_type: Mapped[RequestType | None] = mapped_column(Enum(RequestType))
    shift_type_id: Mapped[str | None] = mapped_column(
        ForeignKey("shift_types.id", ondelete="CASCADE")
    )

    employee: Mapped[Employee] = relationship(back_populates="part_nth_weekday_defaults")
    shift_type: Mapped[ShiftType | None] = relationship()

    __table_args__ = (
        CheckConstraint("nth BETWEEN 1 AND 5", name="ck_part_nth_default_nth_range"),
        CheckConstraint(
            "weekday BETWEEN 0 AND 6", name="ck_part_nth_default_weekday_range"
        ),
    )


class SchedulePeriod(Base, TimestampMixin):
    __tablename__ = "schedule_periods"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    start_date: Mapped[date] = mapped_column(Date, unique=True, index=True)
    end_date: Mapped[date] = mapped_column(Date)
    status: Mapped[PeriodStatus] = mapped_column(Enum(PeriodStatus), default=PeriodStatus.DRAFT)
    default_max_consecutive_days: Mapped[int] = mapped_column(Integer, default=5)
    default_holiday_target_units: Mapped[int] = mapped_column(Integer, default=0)

    employee_settings: Mapped[list[PeriodEmployeeSetting]] = relationship(
        back_populates="period", cascade="all, delete-orphan"
    )
    requests: Mapped[list[ShiftRequest]] = relationship(
        back_populates="period", cascade="all, delete-orphan"
    )
    versions: Mapped[list[ScheduleVersion]] = relationship(
        back_populates="period", cascade="all, delete-orphan"
    )

    __table_args__ = (CheckConstraint("end_date >= start_date", name="ck_period_dates"),)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "status": self.status.value,
            "default_max_consecutive_days": self.default_max_consecutive_days,
            "default_holiday_target_units": self.default_holiday_target_units,
        }


class PeriodEmployeeSetting(Base):
    __tablename__ = "period_employee_settings"

    period_id: Mapped[str] = mapped_column(
        ForeignKey("schedule_periods.id", ondelete="CASCADE"), primary_key=True
    )
    employee_id: Mapped[str] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), primary_key=True
    )
    holiday_target_units: Mapped[int] = mapped_column(Integer)
    paid_leave_target_units: Mapped[int] = mapped_column(Integer, default=0)
    max_consecutive_days_override: Mapped[int | None] = mapped_column(Integer)
    holiday_overridden: Mapped[bool] = mapped_column(Boolean, default=False)

    period: Mapped[SchedulePeriod] = relationship(back_populates="employee_settings")
    employee: Mapped[Employee] = relationship()

    __table_args__ = (
        CheckConstraint("holiday_target_units >= 0", name="ck_holiday_target_nonnegative"),
        CheckConstraint("paid_leave_target_units >= 0", name="ck_paid_target_nonnegative"),
    )


class StaffingRule(Base, TimestampMixin):
    __tablename__ = "staffing_rules"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(120))
    shift_type_id: Mapped[str] = mapped_column(ForeignKey("shift_types.id", ondelete="RESTRICT"))
    scope: Mapped[RuleScope] = mapped_column(Enum(RuleScope))
    weekday: Mapped[int | None] = mapped_column(Integer)
    target_date: Mapped[date | None] = mapped_column(Date)
    required_count: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    shift_type: Mapped[ShiftType] = relationship()

    __table_args__ = (
        CheckConstraint("required_count >= 0", name="ck_staffing_nonnegative"),
        CheckConstraint("weekday IS NULL OR weekday BETWEEN 0 AND 6", name="ck_weekday_range"),
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "shift_type_id": self.shift_type_id,
            "scope": self.scope.value,
            "weekday": self.weekday,
            "target_date": self.target_date.isoformat() if self.target_date else None,
            "required_count": self.required_count,
            "active": self.active,
        }


class StaffingException(Base):
    __tablename__ = "staffing_exceptions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    period_id: Mapped[str] = mapped_column(ForeignKey("schedule_periods.id", ondelete="CASCADE"))
    target_date: Mapped[date] = mapped_column(Date)
    shift_type_id: Mapped[str | None] = mapped_column(ForeignKey("shift_types.id", ondelete="RESTRICT"))
    group_rule_id: Mapped[str | None] = mapped_column(
        ForeignKey("staffing_group_rules.id", ondelete="RESTRICT")
    )
    count: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (
        CheckConstraint("(shift_type_id IS NULL) <> (group_rule_id IS NULL)"),
        CheckConstraint(
            "count IS NULL OR (typeof(count) = 'integer' AND "
            "(count BETWEEN 1 AND 9999 OR (group_rule_id IS NOT NULL AND count = 0)))"
        ),
        UniqueConstraint("period_id", "target_date", "shift_type_id"),
        UniqueConstraint("period_id", "target_date", "group_rule_id"),
    )


class StaffingGroupRule(Base, TimestampMixin):
    __tablename__ = "staffing_group_rules"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(120))
    scope: Mapped[RuleScope] = mapped_column(Enum(RuleScope))
    weekday: Mapped[int | None] = mapped_column(Integer)
    target_date: Mapped[date | None] = mapped_column(Date)
    min_count: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    allowed_floors: Mapped[dict[str, list[str]]] = mapped_column(
        JSON, default=dict, server_default="{}"
    )
    members: Mapped[list["StaffingGroupRuleMember"]] = relationship(
        back_populates="rule",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint("min_count >= 0", name="ck_staffing_group_min_nonnegative"),
        CheckConstraint(
            "weekday IS NULL OR weekday BETWEEN 0 AND 6",
            name="ck_staffing_group_weekday_range",
        ),
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "scope": self.scope.value,
            "weekday": self.weekday,
            "target_date": self.target_date.isoformat() if self.target_date else None,
            "min_count": self.min_count,
            "active": self.active,
            "allowed_floors": self.allowed_floors or {},
            "member_shift_type_ids": [item.shift_type_id for item in self.members],
        }


class StaffingGroupRuleMember(Base):
    __tablename__ = "staffing_group_rule_members"

    group_rule_id: Mapped[str] = mapped_column(
        ForeignKey("staffing_group_rules.id", ondelete="CASCADE"),
        primary_key=True,
    )
    shift_type_id: Mapped[str] = mapped_column(
        ForeignKey("shift_types.id", ondelete="RESTRICT"),
        primary_key=True,
    )

    rule: Mapped[StaffingGroupRule] = relationship(back_populates="members")
    shift_type: Mapped[ShiftType] = relationship()


class ShiftRequest(Base, TimestampMixin):
    __tablename__ = "shift_requests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    period_id: Mapped[str] = mapped_column(ForeignKey("schedule_periods.id", ondelete="CASCADE"))
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    target_date: Mapped[date] = mapped_column(Date)
    request_type: Mapped[RequestType] = mapped_column(Enum(RequestType))
    shift_type_id: Mapped[str | None] = mapped_column(
        ForeignKey("shift_types.id", ondelete="RESTRICT")
    )
    source: Mapped[str] = mapped_column(String(20), default="UI")
    note: Mapped[str | None] = mapped_column(Text)

    period: Mapped[SchedulePeriod] = relationship(back_populates="requests")
    employee: Mapped[Employee] = relationship()
    shift_type: Mapped[ShiftType | None] = relationship()

    __table_args__ = (
        UniqueConstraint("period_id", "employee_id", "target_date", name="uq_request_cell"),
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "period_id": self.period_id,
            "employee_id": self.employee_id,
            "target_date": self.target_date.isoformat(),
            "request_type": self.request_type.value,
            "shift_type_id": self.shift_type_id,
            "source": self.source,
            "note": self.note,
        }


class PartTimePattern(Base, TimestampMixin):
    __tablename__ = "part_time_patterns"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    weekday: Mapped[int] = mapped_column(Integer)
    shift_type_id: Mapped[str] = mapped_column(ForeignKey("shift_types.id", ondelete="RESTRICT"))
    replacement_shift_type_id: Mapped[str] = mapped_column(
        ForeignKey("shift_types.id", ondelete="RESTRICT")
    )
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    employee: Mapped[Employee] = relationship()
    shift_type: Mapped[ShiftType] = relationship(foreign_keys=[shift_type_id])
    replacement_shift_type: Mapped[ShiftType] = relationship(
        foreign_keys=[replacement_shift_type_id]
    )

    __table_args__ = (
        UniqueConstraint("employee_id", "weekday", name="uq_part_pattern_weekday"),
        CheckConstraint("weekday BETWEEN 0 AND 6", name="ck_part_weekday_range"),
    )


class ExternalNightLeader(Base, TimestampMixin):
    __tablename__ = "external_night_leaders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    period_id: Mapped[str] = mapped_column(ForeignKey("schedule_periods.id", ondelete="CASCADE"))
    target_date: Mapped[date] = mapped_column(Date)
    name: Mapped[str | None] = mapped_column(String(120))
    note: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("period_id", "target_date", name="uq_external_leader_date"),
    )


class ScheduleVersion(Base, TimestampMixin):
    __tablename__ = "schedule_versions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    period_id: Mapped[str] = mapped_column(ForeignKey("schedule_periods.id", ondelete="CASCADE"))
    version_number: Mapped[int] = mapped_column(Integer)
    status: Mapped[VersionStatus] = mapped_column(Enum(VersionStatus), default=VersionStatus.DRAFT)
    parent_version_id: Mapped[str | None] = mapped_column(
        ForeignKey("schedule_versions.id", ondelete="SET NULL")
    )
    reason: Mapped[str] = mapped_column(String(200), default="生成")
    solver_status: Mapped[SolverStatus] = mapped_column(Enum(SolverStatus))
    solver_seconds: Mapped[float] = mapped_column(Float, default=0)
    relaxations: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    input_fingerprint: Mapped[str] = mapped_column(String(64))
    condition_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))

    period: Mapped[SchedulePeriod] = relationship(back_populates="versions")
    assignments: Mapped[list[Assignment]] = relationship(
        back_populates="version", cascade="all, delete-orphan"
    )
    warnings: Mapped[list[ScheduleWarning]] = relationship(
        back_populates="version", cascade="all, delete-orphan"
    )

    __table_args__ = (
        UniqueConstraint("period_id", "version_number", name="uq_period_version"),
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "period_id": self.period_id,
            "version_number": self.version_number,
            "status": self.status.value,
            "parent_version_id": self.parent_version_id,
            "reason": self.reason,
            "solver_status": self.solver_status.value,
            "solver_seconds": self.solver_seconds,
            "relaxations": self.relaxations,
            "created_at": self.created_at.isoformat(),
        }


class Assignment(Base, TimestampMixin):
    __tablename__ = "assignments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    version_id: Mapped[str] = mapped_column(ForeignKey("schedule_versions.id", ondelete="CASCADE"))
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id", ondelete="RESTRICT"))
    target_date: Mapped[date] = mapped_column(Date)
    shift_type_id: Mapped[str] = mapped_column(ForeignKey("shift_types.id", ondelete="RESTRICT"))
    symbol_snapshot: Mapped[str] = mapped_column(String(20))
    source: Mapped[AssignmentSource] = mapped_column(Enum(AssignmentSource))
    is_manual_fixed: Mapped[bool] = mapped_column(Boolean, default=False)
    is_extra_early: Mapped[bool] = mapped_column(Boolean, default=False)
    is_cross_floor: Mapped[bool] = mapped_column(Boolean, default=False)
    is_part_replacement: Mapped[bool] = mapped_column(Boolean, default=False)
    is_after_night_work: Mapped[bool] = mapped_column(Boolean, default=False)
    original_shift_type_id: Mapped[str | None] = mapped_column(
        ForeignKey("shift_types.id", ondelete="RESTRICT")
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    version: Mapped[ScheduleVersion] = relationship(back_populates="assignments")
    employee: Mapped[Employee] = relationship()
    shift_type: Mapped[ShiftType] = relationship(foreign_keys=[shift_type_id])
    original_shift_type: Mapped[ShiftType | None] = relationship(
        foreign_keys=[original_shift_type_id]
    )

    __table_args__ = (
        UniqueConstraint("version_id", "employee_id", "target_date", name="uq_assignment_cell"),
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version_id": self.version_id,
            "employee_id": self.employee_id,
            "target_date": self.target_date.isoformat(),
            "shift_type_id": self.shift_type_id,
            "symbol": self.symbol_snapshot,
            "source": self.source.value,
            "is_manual_fixed": self.is_manual_fixed,
            "is_extra_early": self.is_extra_early,
            "is_cross_floor": self.is_cross_floor,
            "is_part_replacement": self.is_part_replacement,
            "is_after_night_work": self.is_after_night_work,
            "original_shift_type_id": self.original_shift_type_id,
            "metadata": self.metadata_json,
        }


class ScheduleWarning(Base, TimestampMixin):
    __tablename__ = "schedule_warnings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    version_id: Mapped[str] = mapped_column(ForeignKey("schedule_versions.id", ondelete="CASCADE"))
    code: Mapped[str] = mapped_column(String(60))
    severity: Mapped[str] = mapped_column(String(20), default="WARNING")
    message: Mapped[str] = mapped_column(Text)
    employee_id: Mapped[str | None] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL")
    )
    target_date: Mapped[date | None] = mapped_column(Date)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)

    version: Mapped[ScheduleVersion] = relationship(back_populates="warnings")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "employee_id": self.employee_id,
            "target_date": self.target_date.isoformat() if self.target_date else None,
            "details": self.details,
            "resolved": self.resolved,
        }


class OperationLog(Base):
    __tablename__ = "operation_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, index=True)
    action: Mapped[str] = mapped_column(String(80))
    target_type: Mapped[str | None] = mapped_column(String(50))
    target_id: Mapped[str | None] = mapped_column(String(36))
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class SyncState(Base):
    __tablename__ = "sync_states"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    base_snapshot_id: Mapped[str | None] = mapped_column(String(64))
    local_snapshot_id: Mapped[str | None] = mapped_column(String(64))
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    offline_dirty: Mapped[bool] = mapped_column(Boolean, default=False)
    last_conflict_at: Mapped[datetime | None] = mapped_column(DateTime)
