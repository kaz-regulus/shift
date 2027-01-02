from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictInt,
    model_serializer,
    model_validator,
)

from shift_planner.domain import (
    EmploymentType,
    Floor,
    RequestType,
    RuleScope,
    ShiftCategory,
)


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmployeePayload(ApiModel):
    hidden_from_list: StrictBool = False
    remembered_settings: dict[str, StrictInt | StrictBool] = Field(default_factory=dict)

    @model_serializer(mode="wrap")
    def serialize_employee(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        # Older clients omit these fields on both single and batch updates.
        for field in ("remembered_settings", "hidden_from_list"):
            if field not in self.model_fields_set:
                data.pop(field, None)
        return data

    code: str | None = Field(default=None, min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=120)
    employment_type: EmploymentType
    primary_floor: Floor
    active: bool = True
    display_order: int | None = Field(default=None, ge=0)
    hired_on: date | None = None
    retired_on: date | None = None
    max_consecutive_days: int | None = Field(default=None, ge=1, le=14)
    night_min: int = Field(default=0, ge=0, le=31)
    night_target: int = Field(default=0, ge=0, le=31)
    night_max: int = Field(default=0, ge=0, le=31)
    can_work_night: bool = False
    can_be_night_leader: bool = False
    can_after_night_work: bool = False
    can_extra_early: bool = False
    extra_early_max: int = Field(default=1, ge=0, le=31)
    can_auto_half_day: bool = True
    can_cross_floor_support: bool = False
    excluded_from_staffing_count: bool = False
    ignore_holiday_target: bool = False
    default_holiday_target_units: int = Field(default=0, ge=0, le=62)
    default_paid_leave_target_units: int = Field(default=0, ge=0, le=62)

    @model_validator(mode="after")
    def validate_ranges(self) -> EmployeePayload:
        memory = self.remembered_settings
        night_keys = ("night_min", "night_target", "night_max")
        for key, value in memory.items():
            if key in (*night_keys, "extra_early_max"):
                if type(value) is not int or not 0 <= value <= 31:
                    raise ValueError(f"記憶設定 {key} は0～31の整数で指定してください")
            elif key in ("can_be_night_leader", "can_cross_floor_support"):
                if type(value) is not bool:
                    raise ValueError(f"記憶設定 {key} は真偽値で指定してください")
            else:
                raise ValueError("不明な記憶設定です")
        counts = [memory[key] for key in night_keys if key in memory]
        if counts != sorted(counts):
            raise ValueError("記憶した夜勤回数の大小関係が不正です")
        if self.retired_on and self.hired_on and self.retired_on < self.hired_on:
            raise ValueError("退職日は入職日以降にしてください")
        if not self.night_min <= self.night_target <= self.night_max:
            raise ValueError("夜勤回数は最低目安 <= 目標 <= 最大にしてください")
        if self.can_be_night_leader and not self.can_work_night:
            raise ValueError("夜勤リーダー可には夜勤可が必要です")
        if not self.can_work_night and any(
            value > 0 for value in (self.night_min, self.night_target, self.night_max)
        ):
            raise ValueError("夜勤不可の職員は夜勤回数を0にしてください")
        if self.can_work_night and self.night_max == 0:
            raise ValueError("夜勤可の職員は夜勤最大を1回以上にしてください")
        return self


class ShiftTypePayload(ApiModel):
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=100)
    symbol: str = Field(min_length=1, max_length=20)
    floor: Floor = Floor.NONE
    category: ShiftCategory
    active: bool = True
    display_order: int = 0
    staffing_credit_shift_id: str | None = None
    holiday_units: int = Field(default=0, ge=0, le=2)
    paid_leave_units: int = Field(default=0, ge=0, le=2)
    counts_as_work_day: bool = True
    counts_toward_staffing: bool = True
    requires_one_staffing: bool = False
    allow_without_staffing_rule: bool = False
    request_only: bool = False
    part_time_only: bool = False
    is_night_leader: bool = False
    successor_day1_id: str | None = None
    successor_day2_id: str | None = None
    color_class: str = Field(default="shift-default", max_length=40)


class PeriodPayload(ApiModel):
    year: int | None = Field(default=None, ge=2000, le=2100)
    month: int | None = Field(default=None, ge=1, le=12)
    start_date: date | None = None
    default_max_consecutive_days: int = Field(default=5, ge=1, le=14)
    default_holiday_target_units: int = Field(default=0, ge=0, le=62)

    @model_validator(mode="after")
    def validate_period_month(self) -> PeriodPayload:
        if self.start_date:
            if self.start_date.day != 16:
                raise ValueError("対象期間の開始日は16日にしてください")
            self.year = self.start_date.year
            self.month = self.start_date.month
        if self.year is None or self.month is None:
            raise ValueError("対象年と対象月を入力してください")
        return self


class PeriodEmployeeSettingPayload(ApiModel):
    employee_id: str
    holiday_target_units: int = Field(ge=0, le=62)
    paid_leave_target_units: int = Field(default=0, ge=0, le=62)
    max_consecutive_days_override: int | None = Field(default=None, ge=1, le=14)
    holiday_overridden: bool = True


class PeriodDefaultsPayload(ApiModel):
    default_holiday_target_units: int = Field(ge=0, le=62)


class EmployeeOrderPayload(ApiModel):
    employee_ids: list[str] = Field(min_length=1)


class ShiftTypeBatchItem(ShiftTypePayload):
    id: str | None = None
    client_id: str | None = Field(default=None, max_length=80)


class ShiftTypeBatchPayload(ApiModel):
    items: list[ShiftTypeBatchItem] = Field(default_factory=list)


class StaffingRulePayload(ApiModel):
    name: str = Field(min_length=1, max_length=120)
    shift_type_id: str
    scope: RuleScope
    weekday: int | None = Field(default=None, ge=0, le=6)
    target_date: date | None = None
    required_count: int = Field(ge=0, le=99)
    active: bool = True

    @model_validator(mode="after")
    def validate_scope(self) -> StaffingRulePayload:
        if self.scope == RuleScope.WEEKDAY and self.weekday is None:
            raise ValueError("曜日ルールにはweekdayが必要です")
        if self.scope == RuleScope.DATE and self.target_date is None:
            raise ValueError("特定日ルールにはtarget_dateが必要です")
        return self


class StaffingRuleBatchItem(StaffingRulePayload):
    id: str | None = None
    client_id: str | None = Field(default=None, max_length=80)


class StaffingRuleBatchPayload(ApiModel):
    items: list[StaffingRuleBatchItem] = Field(default_factory=list)


class StaffingGroupRulePayload(ApiModel):
    name: str = Field(min_length=1, max_length=120)
    member_shift_type_ids: list[str] = Field(min_length=1)
    allowed_floors: dict[str, list[str]] = Field(default_factory=dict)
    scope: RuleScope
    weekday: int | None = Field(default=None, ge=0, le=6)
    target_date: date | None = None
    min_count: int = Field(ge=0, le=99)
    active: bool = True

    @model_validator(mode="after")
    def validate_scope(self) -> StaffingGroupRulePayload:
        if self.scope == RuleScope.WEEKDAY:
            if self.weekday is None:
                raise ValueError("曜日ルールでは曜日が必要です")
            self.target_date = None
        elif self.scope == RuleScope.DATE:
            if self.target_date is None:
                raise ValueError("特定日ルールでは日付が必要です")
            self.weekday = None
        else:
            self.weekday = None
            self.target_date = None
        if len(self.member_shift_type_ids) != len(set(self.member_shift_type_ids)):
            raise ValueError("対象勤務が重複しています")
        for shift_id, floors in self.allowed_floors.items():
            if shift_id not in self.member_shift_type_ids:
                raise ValueError("所属の指定はグループの対象勤務に限ります")
            if not floors or len(set(floors)) != len(floors) or set(floors) - {"3F", "4F", "COMMON"}:
                raise ValueError("自動配置の所属を正しく選択してください")
        return self


class StaffingGroupRuleBatchItem(StaffingGroupRulePayload):
    id: str | None = None
    client_id: str | None = Field(default=None, max_length=80)
    deleted: bool = False


class StaffingGroupRuleBatchPayload(ApiModel):
    items: list[StaffingGroupRuleBatchItem] = Field(default_factory=list)
    delete_ids: list[str] = Field(default_factory=list)


class EmployeeRestrictionPayload(ApiModel):
    shift_bans: list[str] = Field(default_factory=list)
    category_bans: list[ShiftCategory] = Field(default_factory=list)
    allowed_shift_types: list[str] = Field(default_factory=list)
    sequence_bans: list[dict[str, str | None]] = Field(default_factory=list)
    weekday_bans: list[dict[str, int | str]] = Field(default_factory=list)


class PartWeeklyDefaultItem(ApiModel):
    weekday: int = Field(ge=0, le=6)
    request_type: RequestType | None = None
    shift_type_id: str | None = None

    @model_validator(mode="after")
    def validate_request(self) -> PartWeeklyDefaultItem:
        if self.request_type == RequestType.SHIFT and not self.shift_type_id:
            raise ValueError("通常曜日既定の勤務希望には勤務区分が必要です")
        if self.request_type in {RequestType.OFF, RequestType.PAID_LEAVE, None}:
            self.shift_type_id = None
        return self


class PartNthWeekdayDefaultItem(ApiModel):
    nth: int = Field(ge=1, le=5)
    weekday: int = Field(ge=0, le=6)
    request_type: RequestType | None = None
    shift_type_id: str | None = None

    @model_validator(mode="after")
    def validate_request(self) -> PartNthWeekdayDefaultItem:
        if self.request_type == RequestType.SHIFT and not self.shift_type_id:
            raise ValueError("第n曜日既定の勤務希望には勤務区分が必要です")
        if self.request_type in {RequestType.OFF, RequestType.PAID_LEAVE, None}:
            self.shift_type_id = None
        return self


class PartWeeklyDefaultsPayload(ApiModel):
    items: list[PartWeeklyDefaultItem] = Field(default_factory=list)
    nth_items: list[PartNthWeekdayDefaultItem] = Field(default_factory=list)


class EmployeeBatchItem(EmployeePayload):
    restrictions: EmployeeRestrictionPayload | None = None
    defaults: PartWeeklyDefaultsPayload | None = None
    id: str | None = None
    client_id: str | None = Field(default=None, max_length=80)


class EmployeeBatchPayload(ApiModel):
    period_id: str | None = None
    confirmed_warning_token: str | None = None
    items: list[EmployeeBatchItem] = Field(default_factory=list)
    delete_ids: list[str] = Field(default_factory=list)


class ShiftRequestPayload(ApiModel):
    employee_id: str
    target_date: date
    request_type: RequestType
    shift_type_id: str | None = None
    note: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_shift(self) -> ShiftRequestPayload:
        if self.request_type == RequestType.SHIFT and not self.shift_type_id:
            raise ValueError("勤務希望にはshift_type_idが必要です")
        return self


class ExternalNightLeaderPayload(ApiModel):
    target_date: date
    name: str | None = Field(default=None, max_length=120)
    note: str | None = Field(default=None, max_length=500)


class PartTimePatternPayload(ApiModel):
    employee_id: str
    weekday: int = Field(ge=0, le=6)
    shift_type_id: str
    replacement_shift_type_id: str
    active: bool = True


class EditAssignmentPayload(ApiModel):
    employee_id: str
    target_date: date
    shift_type_id: str
    fixed: bool = True


class EditVersionPayload(ApiModel):
    reason: str = Field(default="手動編集", min_length=1, max_length=200)
    edits: list[EditAssignmentPayload]


class StaffingGroupRelaxationPayload(ApiModel):
    rule_id: str = Field(min_length=1)
    target_date: date
    min_count: int = Field(ge=0, le=99)


class GeneratePayload(ApiModel):
    staffing_group_relaxations: list[StaffingGroupRelaxationPayload] = Field(
        default_factory=list
    )


class AbsencePayload(ApiModel):
    employee_id: str
    target_date: date | None = None
    start_date: date | None = None
    end_date: date | None = None
    note: str | None = Field(default=None, max_length=500)
    staffing_group_relaxations: list[StaffingGroupRelaxationPayload] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def normalize_absence_dates(self) -> AbsencePayload:
        if self.start_date is None and self.end_date is None and self.target_date is not None:
            self.start_date = self.target_date
            self.end_date = self.target_date
        elif self.start_date is None or self.end_date is None:
            raise ValueError("欠勤開始日と欠勤終了日を入力してください")
        if self.target_date is None:
            self.target_date = self.start_date
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("欠勤終了日は欠勤開始日以降にしてください")
        return self


class LocalRegeneratePayload(ApiModel):
    start_date: date
    end_date: date
    employee_ids: list[str] = Field(default_factory=list)
    fixed_assignment_ids: list[str] = Field(default_factory=list)
