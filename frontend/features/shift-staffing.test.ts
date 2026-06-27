import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import type { ShiftType } from "../core/types";
import { reorderShiftsForVisibleDrop } from "./shifts";

const root = process.cwd();
const shiftsTemplate = readFileSync(
  join(root, "shift_planner", "templates", "partials", "shifts.html"),
  "utf8"
);
const staffingTemplate = readFileSync(
  join(root, "shift_planner", "templates", "partials", "staffing.html"),
  "utf8"
);
const shiftsFeature = readFileSync(join(root, "frontend", "features", "shifts.ts"), "utf8");
const staffingFeature = readFileSync(
  join(root, "frontend", "features", "staffing.ts"),
  "utf8"
);

function shift(id: string, order: number): ShiftType {
  return {
    id,
    code: id.toUpperCase(),
    name: id,
    symbol: id,
    category: "DAY",
    floor: "COMMON",
    active: true,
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
    color_class: "shift-default"
  };
}

function idsByOrder(items: ShiftType[]): string[] {
  return [...items]
    .sort((left, right) => left.display_order - right.display_order)
    .map((item) => item.id);
}

describe("shift staffing rule integration", () => {
  it("removes exact staffing controls from the shift type detail panel", () => {
    expect(shiftsTemplate).not.toContain("�Ζ��ʐl��");
    for (const id of [
      "shift-staffing-rule-list",
      "shift-staffing-rule-add",
      "shift-staffing-rule-save",
      "shift-staffing-rule-reset",
      "shift-staffing-rule-duplicate-warning",
      "shift-staffing-rule-error"
    ]) {
      expect(shiftsTemplate).not.toContain(`id="${id}"`);
      expect(shiftsFeature).not.toContain(id);
    }
    expect(shiftsFeature).not.toContain("/api/staffing-rules/batch");
    expect(shiftsFeature).not.toContain("staffingSummary");
    expect(shiftsFeature).not.toContain("onStaffingRulesSaved");
  });

  it("leaves the staffing tab as a staffing group editor only", () => {
    expect(staffingTemplate).toContain("勤務グループ人数");
    expect(staffingTemplate).not.toContain("staffing-exact-title");
    expect(staffingTemplate).not.toContain("staffing-table-body");
    expect(staffingTemplate).not.toContain("staffing-bulk");
    expect(staffingFeature).not.toContain("staffing-table-body");
    expect(staffingFeature).not.toContain("staffing-bulk");
    expect(staffingFeature).not.toContain("/api/staffing-rules/batch");
    expect(staffingFeature).toContain("/api/staffing-group-rules/batch");
  });
});

describe("shift type detail editing and sorting", () => {
  it("keeps the shift type list display-only and moves basic editing to detail", () => {
    expect(shiftsTemplate).toContain("shift-sort-toggle");
    for (const id of [
      "shift-basic-code",
      "shift-basic-symbol",
      "shift-basic-name",
      "shift-basic-category",
      "shift-basic-floor",
      "shift-basic-active"
    ]) {
      expect(shiftsTemplate).toContain(`id="${id}"`);
      expect(shiftsFeature).toContain(id);
    }
    expect(shiftsTemplate).not.toContain("selection-cell");
    expect(shiftsFeature).not.toContain("selection-cell");
    expect(shiftsFeature).not.toContain('data-field="display_order"');
    expect(shiftsFeature).toContain("data-drag-handle");
    expect(shiftsFeature).toContain("reorderShiftsForVisibleDrop");
  });

  it("renumbers shift types when a visible row is dropped", () => {
    const result = reorderShiftsForVisibleDrop(
      [shift("A", 10), shift("B", 20), shift("C", 30)],
      ["A", "B", "C"],
      "C",
      "A",
      "before"
    );

    expect(idsByOrder(result)).toEqual(["C", "A", "B"]);
    expect(result.map((item) => item.display_order)).toEqual([10, 20, 30]);
  });

  it("keeps hidden shift types in relative order while sorting visible rows", () => {
    const result = reorderShiftsForVisibleDrop(
      [
        shift("A", 10),
        shift("hidden-1", 20),
        shift("B", 30),
        shift("hidden-2", 40),
        shift("C", 50)
      ],
      ["A", "B", "C"],
      "C",
      "A",
      "before"
    );

    expect(idsByOrder(result)).toEqual(["C", "A", "hidden-1", "B", "hidden-2"]);
    expect(idsByOrder(result).filter((id) => id.startsWith("hidden"))).toEqual([
      "hidden-1",
      "hidden-2"
    ]);
  });
});
