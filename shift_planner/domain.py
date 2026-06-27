from __future__ import annotations

from enum import StrEnum


class EmploymentType(StrEnum):
    FULL_TIME = "FULL_TIME"
    PART_TIME = "PART_TIME"


class Floor(StrEnum):
    FLOOR_3 = "3F"
    FLOOR_4 = "4F"
    COMMON = "COMMON"
    NONE = "NONE"


class ShiftCategory(StrEnum):
    EARLY = "EARLY"
    DAY = "DAY"
    LATE = "LATE"
    NIGHT = "NIGHT"
    POST_NIGHT = "POST_NIGHT"
    REST = "REST"
    PAID_LEAVE = "PAID_LEAVE"
    ABSENCE = "ABSENCE"
    TRAINING = "TRAINING"
    TRAVEL = "TRAVEL"
    OTHER = "OTHER"


class RuleScope(StrEnum):
    STANDARD = "STANDARD"
    WEEKDAY = "WEEKDAY"
    DATE = "DATE"


class RequestType(StrEnum):
    OFF = "OFF"
    PAID_LEAVE = "PAID_LEAVE"
    SHIFT = "SHIFT"
    GENERIC_NIGHT = "GENERIC_NIGHT"


class PeriodStatus(StrEnum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    CLOSED = "CLOSED"


class VersionStatus(StrEnum):
    DRAFT = "DRAFT"
    FINAL = "FINAL"
    ARCHIVED = "ARCHIVED"


class SolverStatus(StrEnum):
    SUCCESS = "SUCCESS"
    SUCCESS_WITH_WARNINGS = "SUCCESS_WITH_WARNINGS"
    FEASIBLE_TIMEOUT = "FEASIBLE_TIMEOUT"
    INFEASIBLE = "INFEASIBLE"
    UNKNOWN_TIMEOUT = "UNKNOWN_TIMEOUT"
    ERROR = "ERROR"


class AssignmentSource(StrEnum):
    GENERATED = "GENERATED"
    REQUEST = "REQUEST"
    MANUAL = "MANUAL"
    FIXED = "FIXED"
    ABSENCE = "ABSENCE"
    RELAXATION = "RELAXATION"

