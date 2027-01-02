import { readFileSync } from "node:fs";

import { describe, expect, it, vi } from "vitest";

import type { Assignment, Employee, ShiftType } from "../core/types";
import {
  buildDailyShiftCounts,
  renderDailyShiftValue,
  ScheduleFeature,
  buildExternalNightLeaderTopRow,
  buildShiftSummary,
  employeeAvailableOnDate,
  employeeOverlapsPeriod,
  employeesForSavedVersion,
  isRequestValueHighlighted,
  requestMatchesShift,
  requestCellFromValue,
  savedVersionEmployeeLabel
} from "./schedule";

function employee(id: string, active: boolean, order: number): Employee {
  return {
    id,
    code: id,
    name: `職員${id}`,
    employment_type: "FULL_TIME",
    primary_floor: "3F",
    active,
    display_order: order,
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
}

function assignment(employeeId: string): Assignment {
  return {
    id: `assignment-${employeeId}`,
    employee_id: employeeId,
    target_date: "2026-07-16",
    shift_type_id: "shift",
    symbol: "早",
    source: "GENERATED",
    is_manual_fixed: false,
    is_extra_early: false
  };
}

function summaryAssignment(
  employeeId: string,
  shiftTypeId: string,
  targetDate: string,
  symbol: string
): Assignment {
  return {
    id: `assignment-${employeeId}-${shiftTypeId}-${targetDate}`,
    employee_id: employeeId,
    target_date: targetDate,
    shift_type_id: shiftTypeId,
    symbol,
    source: "GENERATED",
    is_manual_fixed: false,
    is_extra_early: false
  };
}

function shift(id: string, symbol: string, order: number, active = true): ShiftType {
  return {
    id,
    code: id.toUpperCase(),
    name: `${symbol} shift`,
    symbol,
    category: "EARLY",
    floor: "COMMON",
    active,
    display_order: order,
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
    color_class: ""
  };
}

describe("saved schedule employees", () => {
  it("shows inactive employees without target-out labels", () => {
    const active = employee("E01", true, 20);
    const inactive = employee("E02", false, 10);
    const unrelated = employee("E03", true, 30);

    const result = employeesForSavedVersion(
      [active, inactive, unrelated],
      [assignment(active.id), assignment(inactive.id)]
    );

    expect(result.map((item) => item.id)).toEqual(["E02", "E01", "E03"]);
    expect(savedVersionEmployeeLabel(inactive)).toBe("職員E02");
    expect(savedVersionEmployeeLabel(active)).toBe("職員E01");
  });

  it("hides employees outside the period unless the saved version has assignments", () => {
    const current = employee("E01", true, 10);
    const retiredBefore = {
      ...employee("E02", true, 20),
      retired_on: "2026-07-15"
    };
    const hiredAfter = {
      ...employee("E03", true, 30),
      hired_on: "2026-08-01"
    };

    const period = { start_date: "2026-07-16", end_date: "2026-07-31" };

    expect(
      employeesForSavedVersion([current, retiredBefore, hiredAfter], [], period).map(
        (item) => item.id
      )
    ).toEqual(["E01"]);
    expect(
      employeesForSavedVersion(
        [current, retiredBefore, hiredAfter],
        [assignment(retiredBefore.id)],
        period
      ).map((item) => item.id)
    ).toEqual(["E01", "E02"]);
  });

  it("detects period overlap and date-level employment availability", () => {
    const midRetiree = {
      ...employee("E01", true, 10),
      hired_on: "2026-07-10",
      retired_on: "2026-07-20"
    };

    expect(
      employeeOverlapsPeriod(midRetiree, {
        start_date: "2026-07-16",
        end_date: "2026-07-31"
      })
    ).toBe(true);
    expect(employeeAvailableOnDate(midRetiree, "2026-07-09")).toBe(false);
    expect(employeeAvailableOnDate(midRetiree, "2026-07-10")).toBe(true);
    expect(employeeAvailableOnDate(midRetiree, "2026-07-20")).toBe(true);
    expect(employeeAvailableOnDate(midRetiree, "2026-07-21")).toBe(false);
  });
});

describe("shift summary", () => {
  it("uses fixed broad categories and keeps saved employee order", () => {
    const first = employee("E01", true, 20);
    const second = employee("E02", true, 10);
    const unusedEmployee = employee("E03", true, 30);
    const early = shift("early", "早", 20);
    const day = { ...shift("day", "△", 30), category: "DAY" };
    const late = { ...shift("late", "遅", 10), category: "LATE" };
    const night = { ...shift("night", "夜", 40), category: "NIGHT" };
    const postNight = { ...shift("post-night", "明", 50), category: "POST_NIGHT" };
    const rest = { ...shift("rest", "休", 60), category: "REST" };
    const paidLeave = { ...shift("paid-leave", "有休", 70), category: "PAID_LEAVE" };
    const training = { ...shift("training", "研修", 80), category: "TRAINING" };
    const unusedShift = shift("unused", "U", 5);

    const summary = buildShiftSummary(
      [first, second, unusedEmployee],
      [unusedShift, early, day, late, night, postNight, rest, paidLeave, training],
      [
        summaryAssignment(first.id, early.id, "2026-07-16", early.symbol),
        summaryAssignment(first.id, day.id, "2026-07-17", day.symbol),
        summaryAssignment(first.id, late.id, "2026-07-18", late.symbol),
        summaryAssignment(first.id, night.id, "2026-07-19", night.symbol),
        summaryAssignment(first.id, postNight.id, "2026-07-20", postNight.symbol),
        summaryAssignment(first.id, rest.id, "2026-07-21", rest.symbol),
        summaryAssignment(first.id, paidLeave.id, "2026-07-22", paidLeave.symbol),
        summaryAssignment(first.id, training.id, "2026-07-23", training.symbol),
        summaryAssignment(second.id, late.id, "2026-07-16", late.symbol)
      ]
    );

    expect(summary.columns.map((column) => column.id)).toEqual([
      "early",
      "triangle",
      "late",
      "night",
      "postNight",
      "rest",
      "paidLeave",
      "other"
    ]);
    expect(summary.rows.map((row) => row.employee.id)).toEqual(["E02", "E01", "E03"]);
    expect(summary.rows[0].counts).toMatchObject({ early: 0, late: 1, other: 0 });
    expect(summary.rows[1].counts).toMatchObject({
      early: 1,
      triangle: 1,
      late: 1,
      night: 1,
      postNight: 1,
      rest: 1,
      paidLeave: 1,
      other: 1
    });
    expect(summary.rows[2].counts).toEqual({
      early: 0,
      triangle: 0,
      late: 0,
      night: 0,
      postNight: 0,
      rest: 0,
      paidLeave: 0,
      other: 0
    });
    expect("total" in summary.rows[1]).toBe(false);
  });

  it("puts part-only day shifts and historical assignments into other", () => {
    const target = employee("E01", true, 1);
    const part3 = { ...shift("part3", "③", 1), category: "DAY" };
    const part4 = { ...shift("part4", "④", 2), category: "DAY" };

    const summary = buildShiftSummary(
      [target],
      [part3, part4],
      [
        summaryAssignment(target.id, part3.id, "2026-07-16", part3.symbol),
        summaryAssignment(target.id, part4.id, "2026-07-17", part4.symbol),
        summaryAssignment(target.id, "archived", "2026-07-18", "OLD")
      ]
    );

    expect(summary.rows[0].counts.triangle).toBe(0);
    expect(summary.rows[0].counts.other).toBe(3);
  });

  it("splits early half-day leave shifts into broad categories", () => {
    const target = employee("E01", true, 1);
    const earlyRest = { ...shift("early-rest", "早/休", 1), holiday_units: 1 };
    const restEarly = { ...shift("rest-early", "休/早", 2), holiday_units: 1 };
    const earlyPaid = { ...shift("early-paid", "早/有", 3), paid_leave_units: 1 };

    const summary = buildShiftSummary(
      [target],
      [earlyRest, restEarly, earlyPaid],
      [
        summaryAssignment(target.id, earlyRest.id, "2026-07-16", earlyRest.symbol),
        summaryAssignment(target.id, restEarly.id, "2026-07-17", restEarly.symbol),
        summaryAssignment(target.id, earlyPaid.id, "2026-07-18", earlyPaid.symbol)
      ]
    );

    expect(summary.rows[0].counts.early).toBe(3);
    expect(summary.rows[0].counts.rest).toBe(1);
    expect(summary.rows[0].counts.paidLeave).toBe(0.5);
  });
});

describe("daily shift counts", () => {
  it("shows names alone for work, counts alone for leave and blanks for empty days", () => {
    const row = {
      symbol: "△", title: "日勤", counts: { day: 2, empty: 0 },
      names: { day: ["職員A", "職員<B>"] }
    };
    const cell = document.createElement("td");
    cell.innerHTML = renderDailyShiftValue(row, "day");
    expect(cell.textContent).toBe("職員A職員<B>");
    expect(cell.children).toHaveLength(2);
    expect(renderDailyShiftValue(row, "empty")).toBe("");
    for (const symbol of ["休", "有休"]) {
      cell.innerHTML = renderDailyShiftValue({ ...row, symbol, names: {} }, "day");
      expect(cell.textContent).toBe("2");
    }
  });

  it("lists everyone assigned, including hidden employees, except on full days off", () => {
    const date = "2026-07-16";
    const shifts = [
      shift("day", "△", 1),
      { ...shift("rest", "休", 2), category: "REST" },
      { ...shift("paid", "年休", 3), category: "PAID_LEAVE" },
      { ...shift("half", "早/有", 4), category: "EARLY", paid_leave_units: 1 }
    ];
    const symbols = ["△", "△", "休", "年休", "早/有", "旧", "有休"];
    const { rows } = buildDailyShiftCounts(date, date, shifts,
      symbols.map((symbol, i) => summaryAssignment(
        String(i), shifts.find((item) => item.symbol === symbol)?.id || symbol, date, symbol
      )),
      [{ target_date: date, name: " 外部A ", note: null }],
      symbols.map((_, i) => ({
        ...employee(String(i), true, i), name: "職員" + i, hidden_from_list: i === 1
      }))
    );
    const names = (symbol: string) => rows.find((row) => row.symbol === symbol)?.names[date];
    expect(names("△")).toEqual(["職員0", "職員1"]);
    expect(names("早/有")).toEqual(["職員4"]);
    expect(names("旧")).toEqual(["職員5"]);
    expect(names("ヤ")).toEqual(["外部A"]);
    for (const symbol of ["休", "年休", "有休"]) {
      expect(rows.find((row) => row.symbol === symbol)?.counts[date]).toBe(1);
      expect(names(symbol)).toBeUndefined();
    }
  });

  it("counts saved assignments by shift symbol and date", () => {
    const fourDay = { ...shift("four-day", "4△", 20), category: "DAY" };
    const eighteen = { ...shift("eighteen", "⑱", 5), category: "LATE" };
    const fourLate = { ...shift("four-late", "4遅", 30), category: "LATE" };
    const leader = {
      ...shift("leader", "ヤ", 40),
      category: "NIGHT",
      is_night_leader: true
    };
    const postNight = { ...shift("post-night", "明", 50), category: "POST_NIGHT" };
    const leaderPostNight = { ...shift("leader-post-night", "ア", 60), category: "POST_NIGHT" };
    const unused = shift("unused", "未使用", 1);

    const summary = buildDailyShiftCounts(
      "2026-07-16",
      "2026-07-18",
      [unused, eighteen, fourDay, fourLate, leader, postNight, leaderPostNight],
      [
        summaryAssignment("E01", fourDay.id, "2026-07-16", fourDay.symbol),
        summaryAssignment("E02", eighteen.id, "2026-07-16", eighteen.symbol),
        summaryAssignment("E03", fourLate.id, "2026-07-16", fourLate.symbol),
        summaryAssignment("E04", leader.id, "2026-07-17", leader.symbol),
        summaryAssignment("E05", postNight.id, "2026-07-17", postNight.symbol),
        summaryAssignment("E06", leaderPostNight.id, "2026-07-17", leaderPostNight.symbol),
        summaryAssignment("E01", "archived", "2026-07-18", "旧")
      ],
      [
        { target_date: "2026-07-17", name: "外部A", note: null },
        { target_date: "2026-07-18", name: "", note: null }
      ]
    );

    expect(summary.columns.map((column) => column.target_date)).toEqual([
      "2026-07-16",
      "2026-07-17",
      "2026-07-18"
    ]);
    expect(summary.rows.map((row) => row.symbol)).toEqual(["4△", "⑱", "4遅", "ヤ", "旧"]);
    expect(summary.rows.map((row) => row.symbol)).not.toContain("未使用");
    expect(summary.rows.map((row) => row.symbol)).not.toContain("明");
    expect(summary.rows.map((row) => row.symbol)).not.toContain("ア");
    expect(summary.rows[0].counts).toMatchObject({ "2026-07-16": 1 });
    expect(summary.rows[1].counts).toMatchObject({ "2026-07-16": 1 });
    expect(summary.rows[2].counts).toMatchObject({ "2026-07-16": 1 });
    expect(summary.rows[3].counts).toMatchObject({ "2026-07-17": 2 });
    expect(summary.rows[4].counts).toMatchObject({ "2026-07-18": 1 });
  });

  it("counts extra early assignments as バ早 separately from 早", () => {
    const early = { ...shift("early", "早", 10), code: "FREE_EARLY" };
    const extraEarly = {
      ...shift("extra-early", "バ早", 11),
      code: "SHIFT_EXTRA_EARLY",
      holiday_units: 2,
      staffing_credit_shift_id: early.id
    };

    const summary = buildDailyShiftCounts(
      "2026-07-16",
      "2026-07-16",
      [early, extraEarly],
      [
        summaryAssignment("E01", early.id, "2026-07-16", early.symbol),
        {
          ...summaryAssignment("E02", early.id, "2026-07-16", early.symbol),
          is_extra_early: true
        },
        summaryAssignment("E03", extraEarly.id, "2026-07-16", extraEarly.symbol)
      ]
    );

    expect(summary.rows.map((row) => row.symbol)).toEqual(["早", "バ早"]);
    expect(summary.rows[0].counts).toMatchObject({ "2026-07-16": 1 });
    expect(summary.rows[1].counts).toMatchObject({ "2026-07-16": 2 });
  });

  it("renders the daily count container below the generated schedule grid", () => {
    const html = readFileSync("shift_planner/templates/partials/schedule.html", "utf8");
    const source = readFileSync("frontend/features/schedule.ts", "utf8");
    const css = readFileSync("frontend/app.css", "utf8");

    expect(html).toContain('id="schedule-daily-count"');
    expect(html.indexOf('id="schedule-status"')).toBeLessThan(
      html.indexOf('id="schedule-daily-count"')
    );
    expect(source).toContain("renderDailyShiftCounts");
    expect(source).toContain("buildDailyShiftCounts");
    expect(css).toContain(".schedule-daily-count-table");
  });

  it("renders generation progress status and uses generation job polling", () => {
    const html = readFileSync("shift_planner/templates/partials/schedule.html", "utf8");
    const source = readFileSync("frontend/features/schedule.ts", "utf8");

    expect(html).toContain('id="generate-status"');
    expect(html).toContain('id="generation-relaxation-panel"');
    expect(html).toContain('id="generation-relaxation-submit"');
    expect(source).toContain("/generate-jobs");
    expect(source).toContain("/api/generation-jobs/");
    expect(source).toContain("progress_percent");
    expect(source).toContain("generationPerformanceText");
    expect(html).toContain('id="adopt-improvement"');
    expect(source).toContain("this.generationJobId !== jobId");
    expect(source).toContain("if (status.dirty) this.invalidateSearches()");
    expect(source).toContain("version_id: this.initialVersionId");
    expect(source).toContain("worker_count");
    expect(source).toContain("selectedGenerationRelaxations");
    expect(source).toContain("staffing_group_relaxations: staffingGroupRelaxations");
  });

  it("always renders verified diagnostic repair options with evidence", () => {
    const source = readFileSync("frontend/features/schedule.ts", "utf8");

    expect(source).toContain("result.repair_options?.length");
    expect(source).toContain("/diagnostic-jobs");
    expect(source).toContain("if (epoch !== this.diagnosticEpoch) return");
    expect(source).toContain("追加案を探索中");
    expect(source).toContain("result.repair_options.filter((option) => option.verified)");
    expect(source).toContain("対処: ${escapeHtml(issue.suggestion)}");
    expect(source).toContain("result.diagnostic_stats.combination_probes");
    expect(source).toContain("検証済み修正案");
    expect(source).toContain("根拠:");
    expect(source).toContain("影響:");
    expect(source).not.toContain(
      "!diagnosticHtml && !recommendationHtml && (result.suggestions || []).length"
    );
  });
});

describe("external night leader row", () => {
  const period = {
    start_date: "2026-07-16",
    end_date: "2026-07-18",
    external_night_leaders: [
      { target_date: "2026-07-17", name: "外部A", note: null }
    ]
  };

  it("renders editable inputs for the request grid", () => {
    const html = buildExternalNightLeaderTopRow(period, true);

    expect(html).toContain("external-night-leader-input");
    expect(html).toContain('data-external-leader-date="2026-07-17"');
    expect(html).toContain('value="外部A"');
  });

  it("renders read-only values for the generated schedule grid", () => {
    const html = buildExternalNightLeaderTopRow(period, false);

    expect(html).toContain("external-night-leader-value");
    expect(html).toContain("外部A");
    expect(html).not.toContain("external-night-leader-input");
    expect(html).not.toContain("data-external-leader-date");
  });

  it("keeps unsaved leader names in a draft across request-grid redraws", () => {
    const source = readFileSync("frontend/features/schedule.ts", "utf8");

    expect(source).toContain("externalNightLeaderDraft");
    expect(source).toContain(
      "topRowsHtml: () => this.externalNightLeaderTopRow(this.period!)"
    );
    expect(source).toContain("Array.from(this.externalNightLeaderDraft)");
    expect(source).toContain('registerDirtyProvider(');
  });

  it("saves requests and external night leaders atomically", () => {
    const source = readFileSync("frontend/features/schedule.ts", "utf8");

    expect(source).toContain("external_night_leaders: externalLeaders");
    expect(source).not.toContain(
      "`/api/periods/${this.period.id}/external-night-leaders`"
    );
  });
});

describe("absence dialog", () => {
  it("does not render a memo field and has running-state controls", () => {
    const html = readFileSync("shift_planner/templates/partials/dialogs.html", "utf8");

    expect(html).toContain('id="absence-status"');
    expect(html).toContain('id="absence-submit"');
    expect(html).toContain('id="absence-start"');
    expect(html).toContain('id="absence-end"');
    expect(html).toContain('id="absence-relaxation-panel"');
    expect(html).toContain('id="absence-relaxation-submit"');
    expect(html).not.toContain("absence-date");
    expect(html).not.toContain("absence-note");
  });

  it("defaults absence end date to the period end date", () => {
    const source = readFileSync("frontend/features/schedule.ts", "utf8");

    expect(source).toContain(
      'byId<HTMLInputElement>("absence-end").value = this.period?.end_date || selected.targetDate;'
    );
    expect(source).toContain('setInlineError("absence-error", "欠勤終了日は欠勤開始日以降にしてください。")');
    expect(source).toContain("staffing_group_relaxations");
    expect(source).toContain("selectedAbsenceRelaxations");
  });

  it("renders absence errors as scrollable structured text", () => {
    const html = readFileSync("shift_planner/templates/partials/dialogs.html", "utf8");
    const source = readFileSync("frontend/features/schedule.ts", "utf8");

    expect(html).toContain("max-h-72 overflow-y-auto whitespace-pre-line break-words");
    expect(source).toContain("\\u5e0c\\u671b\\u4f11\\u30fb\\u6709\\u4f11\\u306e\\u5019\\u88dc:");
    expect(source).toContain("\\u8a66\\u884c\\u7d50\\u679c:");
    expect(source).toContain("error.payload.holiday_issues");
    expect(source).toContain("item.holiday_issues");
    expect(source).toContain('item.employment_type === "PART_TIME"');
    expect(source).toContain("const lines: string[] = [");
    expect(source).not.toContain("const lines: string[] = [error.message]");
  });

  it("keeps absence-chain changed cells highlighted", () => {
    const source = readFileSync("frontend/features/schedule.ts", "utf8");

    expect(source).toContain(
      "item.is_changed_from_parent || item.is_changed_from_absence_base"
    );
    expect(source).toContain("is-changed-from-parent");
  });
});

describe("request highlights", () => {
  it("renders a weekday default as a visible request cell", () => {
    const day = shift("day", "○", 1);

    expect(requestCellFromValue("shift:day", [day])).toMatchObject({
      value: "shift:day",
      display: "○",
      className: "shift-EARLY"
    });
    expect(requestCellFromValue("request:OFF", [day])).toMatchObject({
      value: "request:OFF",
      display: "休"
    });
  });

  it("keeps the selected version for review after request save", () => {
    const source = readFileSync("frontend/features/schedule.ts", "utf8");

    expect(source).toContain(
      "`勤務希望を保存しました。${adjustmentMessage}反映するには再生成してください。`"
    );
    expect(source).toContain("holiday_adjustment_message?: string;");
    expect(source).toContain("paid_leave_adjustment_message?: string;");
    expect(source).toContain("await this.loadPeriod(this.period.id, false, this.version?.id ?? null);");
    expect(source).toContain("preferredId === null");
  });

  it("does not highlight part-time cells that match weekday defaults", () => {
    const target = employee("E01", true, 1);
    target.employment_type = "PART_TIME";
    const defaults = new Map([
      [
        "E01:0",
        {
          employee_id: "E01",
          weekday: 0,
          request_type: "SHIFT" as const,
          shift_type_id: "shift"
        }
      ]
    ]);

    expect(isRequestValueHighlighted(target, "2026-07-20", "shift:shift", defaults)).toBe(
      false
    );
    expect(isRequestValueHighlighted(target, "2026-07-20", "request:OFF", defaults)).toBe(
      true
    );
    expect(isRequestValueHighlighted(target, "2026-07-20", "", defaults)).toBe(true);
  });

  it("uses nth weekday defaults before regular weekday defaults", () => {
    const target = employee("E01", true, 1);
    const defaults = new Map([
      [
        "E01:0",
        {
          employee_id: "E01",
          weekday: 0,
          request_type: "SHIFT" as const,
          shift_type_id: "shift"
        }
      ]
    ]);
    const nthDefaults = new Map([
      [
        "E01:3:0",
        {
          employee_id: "E01",
          nth: 3,
          weekday: 0,
          request_type: "OFF" as const,
          shift_type_id: null
        }
      ],
      [
        "E01:4:0",
        {
          employee_id: "E01",
          nth: 4,
          weekday: 0,
          request_type: null,
          shift_type_id: null
        }
      ]
    ]);

    expect(
      isRequestValueHighlighted(target, "2026-07-20", "request:OFF", defaults, nthDefaults)
    ).toBe(false);
    expect(
      isRequestValueHighlighted(target, "2026-07-20", "shift:shift", defaults, nthDefaults)
    ).toBe(true);
    expect(isRequestValueHighlighted(target, "2026-07-27", "", defaults, nthDefaults)).toBe(
      false
    );
    expect(
      isRequestValueHighlighted(target, "2026-07-27", "shift:shift", defaults, nthDefaults)
    ).toBe(true);
  });

  it("highlights entered requests when no part-time default applies", () => {
    const target = employee("E01", true, 1);

    expect(isRequestValueHighlighted(target, "2026-07-20", "", new Map())).toBe(false);
    expect(isRequestValueHighlighted(target, "2026-07-20", "shift:shift", new Map())).toBe(
      true
    );
  });

  it("matches generated assignments to request types", () => {
    const early = shift("early", "早", 1);
    const rest = { ...shift("rest", "休", 2), category: "REST" };
    const paid = { ...shift("paid", "有", 3), category: "EARLY", paid_leave_units: 1 };
    const night = { ...shift("night", "夜", 4), category: "NIGHT" };

    expect(
      requestMatchesShift(
        {
          employee_id: "E01",
          target_date: "2026-07-20",
          request_type: "SHIFT",
          shift_type_id: early.id,
          note: null
        },
        early
      )
    ).toBe(true);
    expect(
      requestMatchesShift(
        {
          employee_id: "E01",
          target_date: "2026-07-20",
          request_type: "OFF",
          shift_type_id: null,
          note: null
        },
        rest
      )
    ).toBe(true);
    expect(
      requestMatchesShift(
        {
          employee_id: "E01",
          target_date: "2026-07-20",
          request_type: "PAID_LEAVE",
          shift_type_id: null,
          note: null
        },
        paid
      )
    ).toBe(true);
    expect(
      requestMatchesShift(
        {
          employee_id: "E01",
          target_date: "2026-07-20",
          request_type: "GENERIC_NIGHT",
          shift_type_id: null,
          note: null
        },
        night
      )
    ).toBe(true);
  });
});

it("shows diagnostic findings while the job is still running", async () => {
  vi.useFakeTimers();
  const ids = ["schedule-results", "toggle-results", "warning-list", "diagnose-schedule",
    "diagnose-status", "diagnosis-stale", "generation-relaxation-panel",
    "generation-relaxation-list", "generation-relaxation-submit"];
  document.body.innerHTML = ids.map(id => `<div id="${id}"></div>`).join("");
  const first = { stage: "夜勤上限を試算中", warnings: [{ message: "明けの警告" }] };
  const next = { ...first, checked_constraints: [{ type: "NIGHT_LIMIT_CHECK", message: "試算結果" }] };
  const responses = [{ job_id: "job" }, first, next, { ...next, done: true }];
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => responses.shift() })));
  try {
    const feature = Object.assign(Object.create(ScheduleFeature.prototype), {
      period: { id: "period" }, diagnosticEpoch: 0, diagnosticId: ""
    });
    const pending = feature.diagnoseStructured();
    const list = document.getElementById("warning-list")!;
    const status = document.getElementById("diagnose-status")!;
    await vi.advanceTimersByTimeAsync(0);
    expect(list.textContent).toContain("明けの警告");
    expect(list.textContent).not.toContain("試算結果");
    expect(status.textContent).toContain("夜勤上限を試算中");
    await vi.advanceTimersByTimeAsync(500);
    expect(status.textContent).not.toContain("診断完了");
    expect(list.textContent).toContain("明けの警告");
    expect(list.textContent).toContain("試算結果");
    await vi.advanceTimersByTimeAsync(500);
    await pending;
    expect(status.textContent).toContain("診断完了");
    expect(list.textContent).toContain("試算結果");
  } finally {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    document.body.replaceChildren();
  }
});
