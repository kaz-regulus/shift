import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const root = process.cwd();
const shiftsTemplate = readFileSync(
  join(root, "shift_planner", "templates", "partials", "shifts.html"),
  "utf8"
);
const scheduleTemplate = readFileSync(
  join(root, "shift_planner", "templates", "partials", "schedule.html"),
  "utf8"
);
const shiftsFeature = readFileSync(join(root, "frontend", "features", "shifts.ts"), "utf8");
const appTs = readFileSync(join(root, "frontend", "app.ts"), "utf8");
const appCss = readFileSync(join(root, "frontend", "app.css"), "utf8");

describe("shift type list compact columns", () => {
  it("keeps the shift type table compact and detail-driven", () => {
    for (const header of [
      "記号",
      "分類",
      "所属",
      "勤務日",
      "必要人数",
      "1名必須",
      "自動配置",
      "希望のみ",
      "パートのみ",
      "使用状態"
    ]) {
      expect(shiftsTemplate).toContain(header);
    }

    expect(shiftsTemplate).not.toContain("<th>名称</th>");
    expect(shiftsTemplate).toContain('id="shift-basic-name"');
  });

  it("uses the updated staffing label and boolean display fields", () => {
    expect(shiftsTemplate).toContain("配置時に必要人数として数える");
    expect(shiftsTemplate).not.toContain("配置時に人数として数える");

    for (const field of [
      "counts_as_work_day",
      "counts_toward_staffing",
      "requires_one_staffing",
      "allow_without_staffing_rule",
      "request_only",
      "part_time_only"
    ]) {
      expect(shiftsFeature).toContain(field);
    }

    expect(shiftsFeature).toContain("flag-badge is-enabled");
    expect(shiftsFeature).toContain("activeLabel");
  });

  it("centers the shift type list and uses generic badges", () => {
    expect(shiftsTemplate).toContain("shift-master-layout");
    expect(appCss).toContain(".shift-master-layout .editable-table th");
    expect(appCss).toContain(".shift-master-layout .editable-table td");
    expect(appCss).toContain(".shift-master-layout .employee-sort-cell");
    expect(appCss).toContain(".flag-badge");
    expect(appCss).toContain(".flag-badge.is-enabled");
    expect(appCss).toContain(".flag-badge.is-active");
  });

  it("uses explicit filters for every visible shift setting column", () => {
    for (const id of [
      "shift-search",
      "shift-category-filter",
      "shift-floor-filter",
      "shift-work-day-filter",
      "shift-staffing-filter",
      "shift-required-one-filter",
      "shift-auto-filter",
      "shift-request-only-filter",
      "shift-part-time-only-filter",
      "shift-active-filter"
    ]) {
      expect(shiftsTemplate).toContain(`id="${id}"`);
    }

    expect(shiftsTemplate).toContain('placeholder="記号"');
    expect(shiftsFeature).not.toContain("shiftSearchHaystack");
    expect(shiftsFeature).toContain("item.symbol.toLowerCase().includes(search)");
    expect(shiftsFeature).toContain("matchesBooleanFilter(item.counts_as_work_day, filters.shiftWorkDay)");
    expect(shiftsFeature).toContain("matchesBooleanFilter(item.counts_toward_staffing, filters.shiftStaffing)");
    expect(shiftsFeature).toContain("matchesBooleanFilter(item.requires_one_staffing, filters.shiftRequiredOne)");
    expect(shiftsFeature).toContain("matchesBooleanFilter(item.allow_without_staffing_rule, filters.shiftAuto)");
    expect(shiftsFeature).toContain("matchesBooleanFilter(item.request_only, filters.shiftRequestOnly)");
    expect(shiftsFeature).toContain("matchesBooleanFilter(item.part_time_only, filters.shiftPartTimeOnly)");

    for (const persistedKey of [
      "shiftWorkDay",
      "shiftStaffing",
      "shiftRequiredOne",
      "shiftAuto",
      "shiftRequestOnly",
      "shiftPartTimeOnly"
    ]) {
      expect(appTs).toContain(persistedKey);
    }
  });

  it("keeps the schedule period form in the default toolbar layout", () => {
    expect(scheduleTemplate).not.toContain("schedule-period-form");
    expect(scheduleTemplate).not.toContain("period-field-label");
    expect(appCss).not.toContain(".schedule-period-form");
    expect(appCss).not.toContain(".period-field-label");
    expect(appCss).not.toContain("text-align-last: right");
  });
});
