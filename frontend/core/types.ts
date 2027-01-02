export type Employee = {
  hidden_from_list?: boolean;
  remembered_settings?: Partial<Pick<Employee,
    "night_min" | "night_target" | "night_max" | "can_be_night_leader" |
    "extra_early_max" | "can_cross_floor_support"
  >>;
  id: string;
  code: string;
  name: string;
  employment_type: "FULL_TIME" | "PART_TIME";
  primary_floor: "3F" | "4F" | "COMMON" | "NONE";
  active: boolean;
  display_order: number;
  hired_on: string | null;
  retired_on: string | null;
  max_consecutive_days: number | null;
  night_min: number;
  night_target: number;
  night_max: number;
  can_work_night: boolean;
  can_be_night_leader: boolean;
  can_after_night_work: boolean;
  can_extra_early: boolean;
  extra_early_max: number;
  can_auto_half_day: boolean;
  can_cross_floor_support: boolean;
  excluded_from_staffing_count: boolean;
  ignore_holiday_target?: boolean;
  default_holiday_target_units: number;
  default_paid_leave_target_units: number;
  client_id?: string;
};

export type ShiftType = {
  id: string;
  code: string;
  name: string;
  symbol: string;
  category: string;
  floor: string;
  active: boolean;
  display_order: number;
  staffing_credit_shift_id: string | null;
  holiday_units: number;
  paid_leave_units: number;
  counts_as_work_day: boolean;
  counts_toward_staffing: boolean;
  requires_one_staffing: boolean;
  allow_without_staffing_rule: boolean;
  request_only: boolean;
  part_time_only: boolean;
  is_night_leader: boolean;
  successor_day1_id: string | null;
  successor_day2_id: string | null;
  color_class: string;
  client_id?: string;
};

export type Period = {
  id: string;
  start_date: string;
  end_date: string;
  status: string;
  default_max_consecutive_days: number;
  default_holiday_target_units: number;
};

export type EmployeeRestriction = {
  shift_bans: string[];
  category_bans: string[];
  allowed_shift_types: string[];
  sequence_bans: Array<{
    preceding_shift_type_id?: string | null;
    preceding_category?: string | null;
    following_shift_type_id?: string | null;
    following_category?: string | null;
  }>;
  weekday_bans: Array<{
    nth: number;
    weekday: number;
    shift_type_id?: string | null;
    category?: string | null;
  }>;
};

export type EmployeeSettingSummary = {
  employee_id: string;
  has_restrictions: boolean;
  has_weekday_defaults: boolean;
};

export type PartWeeklyDefault = {
  weekday: number;
  request_type: "SHIFT" | "OFF" | "PAID_LEAVE" | null;
  shift_type_id: string | null;
};

export type PartNthWeekdayDefault = {
  nth: number;
  weekday: number;
  request_type: "SHIFT" | "OFF" | "PAID_LEAVE" | null;
  shift_type_id: string | null;
};

export type PartWeeklyDefaultsResponse = {
  items: PartWeeklyDefault[];
  nth_items: PartNthWeekdayDefault[];
};

export type StaffingRule = {
  id: string;
  name: string;
  shift_type_id: string;
  scope: "STANDARD" | "WEEKDAY" | "DATE";
  weekday: number | null;
  target_date: string | null;
  required_count: number;
  active: boolean;
  client_id?: string;
};

export type StaffingGroupRule = {
  id: string;
  name: string;
  member_shift_type_ids: string[];
  allowed_floors?: Record<string, string[]>;
  scope: "STANDARD" | "WEEKDAY" | "DATE";
  weekday: number | null;
  target_date: string | null;
  min_count: number;
  active: boolean;
  deleted?: boolean;
  client_id?: string;
};

export type Assignment = {
  id: string;
  employee_id: string;
  target_date: string;
  shift_type_id: string;
  symbol: string;
  source: string;
  is_manual_fixed: boolean;
  is_extra_early: boolean;
  is_changed_from_parent?: boolean;
  is_changed_from_absence_base?: boolean;
};

type StaffingWarning = { code: string; message: string };

export type Version = {
  condition_changes?: Array<{label: string; before: string; after: string}> | null;
  id: string;
  version_number: number;
  status: string;
  solver_status: string;
  assignments?: Assignment[];
  warnings?: Array<{ severity: string; message: string; code?: string }>;
  staffing_warnings?: StaffingWarning[];
  current_rule_errors?: string[];
};

export type GenerationJob = {
  staffing_warnings?: StaffingWarning[];
  job_id: string;
  period_id: string;
  status: "queued" | "running" | "succeeded" | "failed";
  progress_percent: number;
  current_phase: number | null;
  message: string;
  elapsed_seconds: number;
  max_seconds: number;
  version?: Version;
  errors?: string[];
  warnings?: Array<{ severity: string; message: string }>;
  precheck_issues?: Array<{ message?: string }>;
  constraint_issues?: Array<{
    code?: string;
    severity?: string;
    employee_name?: string;
    target_date?: string;
    shift_symbol?: string;
    restriction_type?: string;
    reason?: string;
    message?: string;
    suggestion?: string;
  }>;
  ban_overrides?: Array<{ message?: string }>;
  staffing_group_relaxations?: Array<{
    rule_id: string;
    group_name: string;
    target_date: string;
    original_min_count: number;
    min_count: number;
    member_shifts?: string[];
  }>;
  existing?: boolean;
  performance?: {
    model_build_seconds?: number;
    solver_seconds?: number;
    save_validate_seconds?: number;
    variable_count?: number;
    worker_count?: number;
    phase?: number;
  };
};

export type PeriodDetail = Period & {
  employee_settings: Array<{
    employee_id: string;
    holiday_target_units: number;
    paid_leave_target_units: number;
    max_consecutive_days_override: number | null;
    holiday_overridden: boolean;
  }>;
  requests: Array<{
    employee_id: string;
    target_date: string;
    request_type: string;
    shift_type_id: string | null;
    source?: string;
    note: string | null;
  }>;
  part_weekly_defaults: Array<{
    employee_id: string;
    weekday: number;
    request_type: "SHIFT" | "OFF" | "PAID_LEAVE" | null;
    shift_type_id: string | null;
  }>;
  part_nth_weekday_defaults: Array<{
    employee_id: string;
    nth: number;
    weekday: number;
    request_type: "SHIFT" | "OFF" | "PAID_LEAVE" | null;
    shift_type_id: string | null;
  }>;
  versions: Version[];
  staffing_rules: StaffingRule[];
  staffing_group_rules?: StaffingGroupRule[];
  external_night_leaders?: Array<{
    target_date: string;
    name: string | null;
    note: string | null;
  }>;
};

export type BatchErrorDetail = {
  row?: number;
  target_id?: string | null;
  field?: string;
  cell?: string;
  message?: string;
};
