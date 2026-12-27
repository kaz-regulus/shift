// @vitest-environment jsdom
import { expect, it } from "vitest";
import { DraftStore } from "../core/draft";
import type { Employee, EmployeeRestriction, ShiftType } from "../core/types";
import { employeeIssues, linkedEmployeeChange } from "./employee-policy";

const employee: Employee = {
  id: "test", name: "テスト", code: "T", active: true, display_order: 1,
  employment_type: "FULL_TIME", primary_floor: "3F", hired_on: null, retired_on: null,
  can_work_night: true, night_min: 3, night_target: 4, night_max: 5,
  can_be_night_leader: true, can_after_night_work: true, can_extra_early: true,
  extra_early_max: 2, can_auto_half_day: true, can_cross_floor_support: true,
  excluded_from_staffing_count: false, max_consecutive_days: null,
  default_holiday_target_units: 1, default_paid_leave_target_units: 62
};
const restrictions: EmployeeRestriction = {
  shift_bans: [], category_bans: [], allowed_shift_types: ["s"], sequence_bans: [], weekday_bans: []
};
const shift = { id: "s", active: true, category: "DAY", floor: "3F", counts_as_work_day: true,
  symbol: "○", request_only: true } as ShiftType;

it("連動を一括Undoでき、保存形式から個別復元する", () => {
  const store = new DraftStore(employee);
  const off = linkedEmployeeChange(employee, {
    can_work_night: false, can_extra_early: false, primary_floor: "COMMON"
  });
  store.mutate(e => Object.assign(e, off.patch));
  expect(store.value).toMatchObject({ night_max: 0, can_be_night_leader: false,
    can_after_night_work: true, extra_early_max: 0, can_cross_floor_support: false });
  const saved: Employee = JSON.parse(JSON.stringify(store.value));
  store.undo();
  expect(store.value).toEqual(employee);
  const night = linkedEmployeeChange(saved, { can_work_night: true });
  expect(night.notification).toContain("夜勤最低目安3回、夜勤目標4回、夜勤最大5回、夜勤リーダー可");
  const rest = linkedEmployeeChange({ ...saved, ...night.patch }, { can_extra_early: true, primary_floor: "4F" });
  expect(rest.notification).toContain("バイト早出最大2回、他階応援可");
  expect({ ...saved, ...night.patch, ...rest.patch }).toMatchObject({ ...employee, primary_floor: "4F" });
});

it("入力中の不正値をOFFで隠しても保存前に修正先を示す", () => {
  const { patch } = linkedEmployeeChange({ ...employee, night_min: 6 }, { can_work_night: false });
  expect(employeeIssues({ ...employee, ...patch }, [])).toMatchObject([
    { field: "employee-can-night", code: "remembered_night", severity: "error" }
  ]);
});

it("数値の境界・順序・半日未満を検出する", () => {
  expect(employeeIssues(employee, [])).toEqual([]);
  const issues = employeeIssues({ ...employee, night_max: 0, night_target: 2,
    max_consecutive_days: 15, extra_early_max: 32, default_holiday_target_units: 0.5 }, []);
  expect(issues.map(i => i.field).sort()).toEqual([
    "employee-default-holiday", "employee-extra-early-max", "employee-max-consecutive",
    "employee-night-max", "employee-night-min"
  ]);
});

it("○の許可は常勤限定で生成対象外には候補不足を出さない", () => {
  const data = { ...employee, restrictions };
  expect(employeeIssues(data, [shift])).toEqual([]);
  expect(employeeIssues({ ...data, employment_type: "PART_TIME" }, [shift]))
    .toMatchObject([{ code: "no_candidate", severity: "warning" }]);
  expect(employeeIssues({ ...data, active: false, employment_type: "PART_TIME" }, [shift])).toEqual([]);
});

it("曜日既定の希望専用勤務と自動半日を区別する", () => {
  const s = { ...shift, symbol: "日" };
  const data = { ...employee, restrictions };
  const defaults = { items: [{ weekday: 1, request_type: "SHIFT" as const, shift_type_id: "s" }], nth_items: [] };
  expect(employeeIssues({ ...data, defaults }, [s])).toEqual([]);
  const half = { ...s, request_only: false, code: "SHIFT_EARLY_REST", holiday_units: 1, paid_leave_units: 0 };
  expect(employeeIssues(data, [half])).toEqual([]);
  expect(employeeIssues({ ...data, can_auto_half_day: false }, [half])).toMatchObject([{ code: "no_candidate" }]);
});

it("禁止参照と曜日重複のエラーは候補警告と区別する", () => {
  const day = { weekday: 0, request_type: null, shift_type_id: null };
  const issues = employeeIssues({ ...employee, defaults: { items: [day, day], nth_items: [] },
    restrictions: { ...restrictions, shift_bans: ["missing"], category_bans: ["ABSENCE"] } }, [shift]);
  expect(issues.map(i => i.code)).toEqual(["unknown_shift", "absence_ban", "default_day"]);
});
