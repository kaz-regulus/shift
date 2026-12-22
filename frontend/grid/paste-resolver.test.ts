import { beforeEach, describe, expect, it } from "vitest";

import type { Employee, ShiftType } from "../core/types";
import { resolveShiftPaste } from "./paste-resolver";

const employee: Employee = {
  id: "employee-1",
  code: "E0001",
  name: "職員A",
  employment_type: "FULL_TIME",
  primary_floor: "3F",
  active: true,
  display_order: 10,
  hired_on: null,
  retired_on: null,
  max_consecutive_days: null,
  night_min: 0,
  night_target: 0,
  night_max: 0,
  can_work_night: false,
  can_be_night_leader: false,
  can_after_night_work: false,
  can_extra_early: false,
  extra_early_max: 0,
  can_auto_half_day: true,
  can_cross_floor_support: false,
  excluded_from_staffing_count: false,
  default_holiday_target_units: 0,
  default_paid_leave_target_units: 0
};

const day: ShiftType = {
  id: "day-1",
  code: "3_DAY",
  name: "3階日勤",
  symbol: "△",
  category: "DAY",
  floor: "3F",
  active: true,
  display_order: 10,
  staffing_credit_shift_id: null,
  holiday_units: 0,
  paid_leave_units: 0,
  counts_as_work_day: true,
  counts_toward_staffing: true,
  requires_one_staffing: false,
  allow_without_staffing_rule: false,
  request_only: false,
  part_time_only: false,
  is_night_leader: false,
  successor_day1_id: null,
  successor_day2_id: null,
  color_class: "shift-DAY"
};

const partOnly: ShiftType = {
  ...day,
  id: "part-3",
  code: "SHIFT_PART_3",
  name: "3階パート",
  symbol: "③",
  counts_toward_staffing: false,
  request_only: true,
  part_time_only: true
};

const fullTimeRequestDay: ShiftType = {
  ...day,
  id: "full-time-request-day",
  code: "FULL_TIME_REQUEST_DAY",
  name: "正社員希望日勤",
  symbol: "○",
  counts_toward_staffing: false,
  request_only: true,
  part_time_only: false
};

beforeEach(() => {
  document.body.innerHTML = `
    <dialog id="paste-resolution-dialog"></dialog>
    <form id="paste-resolution-form"></form>
    <div id="paste-resolution-list"></div>
    <button id="paste-resolution-cancel"></button>
    <p id="paste-resolution-error"></p>
  `;
});

describe("resolveShiftPaste", () => {
  it("resolves codes, aliases and unique symbols into display cells", async () => {
    const result = await resolveShiftPaste("3_DAY\t休\n△\t有", 0, 0, {
      mode: "request",
      employees: [employee, employee],
      shifts: [day]
    });

    expect(result.errors).toEqual([]);
    expect(result.values.map((row) => row.map((cell) => cell.display))).toEqual([
      ["△", "休"],
      ["△", "有休"]
    ]);
    expect(result.values[0][0].value).toBe(`shift:${day.id}`);
  });

  it("resolves Japanese request aliases with normalized display labels", async () => {
    const result = await resolveShiftPaste("休み\t有\n休\t有休", 0, 0, {
      mode: "request",
      employees: [employee, employee],
      shifts: [day]
    });

    expect(result.errors).toEqual([]);
    expect(result.values.map((row) => row.map((cell) => cell.display))).toEqual([
      ["休", "有休"],
      ["休", "有休"]
    ]);
    expect(result.values[0][0].value).toBe("request:OFF");
    expect(result.values[0][1].value).toBe("request:PAID_LEAVE");
  });

  it("returns errors without resolving an unknown token", async () => {
    const result = await resolveShiftPaste("不明", 0, 0, {
      mode: "request",
      employees: [employee],
      shifts: [day]
    });

    expect(result.errors).toEqual(["職員A 1列目: 「不明」は登録されていない勤務です。"]);
    expect(result.values[0][0].value).toBe("");
  });

  it("rejects part-time only shift codes for full-time employees", async () => {
    const result = await resolveShiftPaste("SHIFT_PART_3", 0, 0, {
      mode: "request",
      employees: [employee],
      shifts: [partOnly]
    });

    expect(result.errors).toEqual([
      `${employee.name} 1列目: 「SHIFT_PART_3」はこの職員には入力できません。`
    ]);
    expect(result.values[0][0].value).toBe("");
  });

  it("rejects full-time request day shifts for part-time employees", async () => {
    const partTimeEmployee: Employee = {
      ...employee,
      employment_type: "PART_TIME"
    };
    const result = await resolveShiftPaste("○", 0, 0, {
      mode: "request",
      employees: [partTimeEmployee],
      shifts: [fullTimeRequestDay]
    });

    expect(result.errors).toEqual([
      `${employee.name} 1列目: 「○」はこの職員には入力できません。`
    ]);
    expect(result.values[0][0].value).toBe("");
  });

  it("allows an outside-floor shift only in request input mode", async () => {
    const otherFloor: ShiftType = {
      ...day,
      id: "day-4f",
      code: "4_DAY",
      name: "4階日勤",
      symbol: "4△",
      floor: "4F"
    };

    const requestResult = await resolveShiftPaste("4△", 0, 0, {
      mode: "request",
      employees: [employee],
      shifts: [otherFloor]
    });
    const scheduleResult = await resolveShiftPaste("4△", 0, 0, {
      mode: "schedule",
      employees: [employee],
      shifts: [otherFloor]
    });

    expect(requestResult.errors).toEqual([]);
    expect(requestResult.values[0][0].value).toBe(`shift:${otherFloor.id}`);
    expect(scheduleResult.errors).toEqual([
      `${employee.name} 1列目: 「4△」はこの職員には入力できません。`
    ]);
    expect(scheduleResult.values[0][0].value).toBe("");
  });
});
