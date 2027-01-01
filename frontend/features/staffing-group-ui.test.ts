import { readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as requests from "../core/api";
import { dirtyDraftLabels, unregisterDirtyProvider, unregisterDraft } from "../core/draft";
import type { ShiftType, StaffingGroupRule } from "../core/types";
import {
  buildStaffingGroupDraftsFromForm,
  buildStaffingGroupDraftsFromRules,
  expandStaffingGroupDraftState,
  StaffingFeature
} from "./staffing";

const root = process.cwd();
it("勤務グループ詳細は固定幅で、狭い画面では一覧の下に表示する", () => {
  const template = document.createElement("template");
  template.innerHTML = staffingTemplate;
  const layout = template.content.querySelector(".staffing-master-layout")!;
  expect(layout.classList.contains("flex")).toBe(false);
  const styles = readFileSync(join(root, "frontend", "master-ui.css"), "utf8");
  expect(styles).toContain("grid-template-columns: minmax(0, 1fr) 320px;");
  expect(styles).toMatch(/@media \(max-width: 64rem\)\s*\{\s*\.staffing-master-layout\s*\{\s*grid-template-columns: minmax\(0, 1fr\);/);
});
const staffingTemplate = readFileSync(
  join(root, "shift_planner", "templates", "partials", "staffing.html"),
  "utf8"
);
const staffingFeature = readFileSync(
  join(root, "frontend", "features", "staffing.ts"),
  "utf8"
);

afterEach(() => {
  unregisterDraft("staffing-groups");
  unregisterDirtyProvider("staffing-group-add-form");
  document.body.innerHTML = "";
});

describe("staffing group add-style UI", () => {
  it("uses add controls and removes priority controls from group rules", () => {
    expect(staffingTemplate).toContain('id="staffing-group-add-shift-select"');
    expect(staffingTemplate).toContain('id="staffing-group-add-weekday-select"');
    expect(staffingTemplate).toContain('id="staffing-group-add-shift-list"');
    expect(staffingTemplate).toContain('id="staffing-group-add-weekday-list"');
    expect(staffingTemplate).toContain("勤務グループを追加");
    expect(staffingTemplate.indexOf('id="staffing-group-add-name"')).toBeGreaterThan(
      staffingTemplate.indexOf('id="staffing-group-table-body"')
    );
    expect(staffingTemplate).not.toContain("lg:grid-cols-5");
    expect(staffingTemplate).not.toContain("lg:grid-cols-2");
    expect(staffingTemplate).not.toContain("mt-3 space-y-3");
    expect(staffingTemplate.indexOf('id="staffing-group-add-name"')).toBeLessThan(
      staffingTemplate.indexOf('id="staffing-group-add-shift-select"')
    );
    expect(staffingTemplate.indexOf('id="staffing-group-add-shift-select"')).toBeLessThan(
      staffingTemplate.indexOf('id="staffing-group-add-weekday-select"')
    );
    expect(staffingTemplate.indexOf('id="staffing-group-add-weekday-select"')).toBeLessThan(
      staffingTemplate.indexOf('id="staffing-group-add-min-count"')
    );
    expect(staffingTemplate.indexOf('id="staffing-group-add-min-count"')).toBeLessThan(
      staffingTemplate.indexOf('id="staffing-group-add-active"')
    );
    expect(staffingTemplate.indexOf('id="staffing-group-add-active"')).toBeLessThan(
      staffingTemplate.indexOf('id="staffing-group-add"')
    );
    expect(staffingTemplate).not.toContain("staffing-scope-filter");
    expect(staffingTemplate).not.toContain("staffing-group-add-scope");
    expect(staffingTemplate).not.toContain("<th>優先度</th>");
    expect(staffingFeature).not.toContain('data-group-field="member_shift_type_ids"');
    expect(staffingFeature).not.toContain('data-group-field="scope"');
    expect(staffingFeature).not.toContain('multiple class="min-h-24"');
    expect(staffingFeature).toContain("data-remove-group-shift");
    expect(staffingFeature).toContain("data-remove-new-weekday");
    expect(staffingFeature).toContain("対象勤務を1件以上追加してください。");
    expect(staffingFeature).toContain("曜日を1件以上追加してください。");
  });

  it("adds weekday filtering for staffing groups", () => {
    expect(staffingTemplate).toContain('id="staffing-weekday-filter"');
    expect(staffingTemplate).toContain('<option value="0">月</option>');
    expect(staffingTemplate).toContain('<option value="6">日</option>');
    expect(staffingFeature).toContain("staffingWeekday");
    expect(staffingFeature).toContain("item.weekdays.includes(Number(filters.staffingWeekday))");
  });

  it("keeps one weekday group form as one draft with multiple weekdays", () => {
    let index = 0;
    const groups = buildStaffingGroupDraftsFromForm(
      {
        name: "早出グループ",
        memberShiftTypeIds: ["early", "late"],
        weekdays: [3, 0],
        minCount: 4,
        active: true
      },
      () => `new:${++index}`
    );

    expect(groups).toHaveLength(1);
    expect(groups[0].weekdays).toEqual([0, 3]);
    expect(groups[0].name).toBe("早出グループ");
    expect(groups[0].member_shift_type_ids).toEqual(["early", "late"]);
  });

  it("merges existing weekday rules for display and expands them for saving", () => {
    const rules: StaffingGroupRule[] = [
      {
        id: "mon",
        name: "早出グループ 月曜 4名以上",
        member_shift_type_ids: ["early", "late"],
        scope: "WEEKDAY",
        weekday: 0,
        target_date: null,
        min_count: 4,
        active: true
      },
      {
        id: "thu",
        name: "早出グループ 木曜 4名以上",
        member_shift_type_ids: ["late", "early"],
        scope: "WEEKDAY",
        weekday: 3,
        target_date: null,
        min_count: 4,
        active: true
      }
    ];

    const state = buildStaffingGroupDraftsFromRules(rules);
    expect(state.weekdayGroups).toHaveLength(1);
    expect(state.weekdayGroups[0].name).toBe("早出グループ 4名以上");
    expect(state.weekdayGroups[0].weekdays).toEqual([0, 3]);

    const expanded = expandStaffingGroupDraftState(state).filter((item) => !item.deleted);
    expect(expanded).toHaveLength(2);
    expect(expanded.map((item) => item.id).sort()).toEqual(["mon", "thu"]);
    expect(expanded.map((item) => item.weekday).sort()).toEqual([0, 3]);
  });

  it("勤務グループの二重保存を防ぎ、失敗後と成功後に操作を再開する", async () => {
    document.body.innerHTML = staffingTemplate + '<div id="global-message"></div>';
    const feature = new StaffingFeature({
      groupRules: () => [],
      shifts: () => [],
      onGroupRulesSaved: vi.fn()
    });
    const api = vi.spyOn(requests, "api");
    try {
      feature.initialize();
      const panel = document.querySelector<HTMLElement>('[data-panel="staffing"]')!;
      api.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce({ items: [] });
      const first = feature.savePending();
      expect(panel.inert).toBe(true);
      document.getElementById("staffing-group-save")!.click();
      expect(await feature.savePending()).toBe(false);
      expect(api).toHaveBeenCalledTimes(1);
      expect(await first).toBe(false);
      expect(panel.inert).toBe(false);
      expect(await feature.savePending()).toBe(true);
      expect(panel.inert).toBe(false);
      expect(api).toHaveBeenCalledTimes(2);
    } finally {
      api.mockRestore();
    }
  });

  it("edits an independent copy in detail and blocks duplicate weekdays", async () => {
    document.body.innerHTML = staffingTemplate;
    const feature = new StaffingFeature({
      groupRules: () => [{
        id: "mon", name: "日勤", member_shift_type_ids: ["day"], scope: "WEEKDAY",
        weekday: 0, target_date: null, min_count: 1, active: true
      }],
      shifts: () => [],
      onGroupRulesSaved: vi.fn()
    });
    feature.initialize();
    document.querySelector<HTMLButtonElement>('[data-action="duplicate-group"]')!.click();
    const count = document.querySelector<HTMLInputElement>('#staffing-group-detail [data-group-field="min_count"]')!;
    count.value = "3";
    count.dispatchEvent(new Event("input", { bubbles: true }));
    const counts = document.querySelectorAll<HTMLInputElement>('tbody [data-group-field="min_count"]');
    expect(Array.from(counts, (input) => input.value)).toEqual(["1", "3"]);
    expect(await feature.savePending()).toBe(false);
    expect(document.getElementById("staffing-group-error")?.textContent).toContain("同じ対象勤務");
  });

  it("keeps an edited group name containing a weekday across rerender", () => {
    document.body.innerHTML = staffingTemplate;
    const rules: StaffingGroupRule[] = [
      {
        id: "mon",
        name: "変更前グループ",
        member_shift_type_ids: [],
        scope: "WEEKDAY",
        weekday: 0,
        target_date: null,
        min_count: 1,
        active: true
      }
    ];
    const feature = new StaffingFeature({
      groupRules: () => rules,
      shifts: () => [],
      onGroupRulesSaved: vi.fn()
    });
    feature.initialize();

    expect(document.querySelector("aside #staffing-group-add")).not.toBeNull();
    expect(document.querySelector("tbody [data-group-field='name'], tbody [data-group-shift-select], tbody [data-group-weekday-select]")).toBeNull();
    expect(document.querySelector("tbody [data-group-field='active']")).not.toBeNull();
    const nameInput = document.querySelector<HTMLInputElement>("[data-group-field='name']");
    expect(nameInput).not.toBeNull();
    nameInput!.value = "火曜 特別グループ";
    nameInput!.dispatchEvent(new Event("input", { bubbles: true }));
    expect(document.querySelector("tbody [data-group-name]")?.textContent).toBe("火曜 特別グループ");

    const activeSelect = document.querySelector<HTMLSelectElement>("[data-group-field='active']");
    expect(activeSelect).not.toBeNull();
    activeSelect!.value = "false";
    activeSelect!.dispatchEvent(new Event("change", { bubbles: true }));

    expect(
      document.querySelector<HTMLInputElement>("[data-group-field='name']")?.value
    ).toBe("火曜 特別グループ");
  });

  it("新規作成と詳細を切り替え、入力の破棄を確認する", () => {
    document.body.innerHTML = staffingTemplate;
    document.querySelector<HTMLElement>("[data-panel]")!.hidden = false;
    const feature = new StaffingFeature({
      groupRules: () => [0, 1].map(weekday => ({
        id: String(weekday), name: ["月組", "火組"][weekday], member_shift_type_ids: ["day"],
        scope: "WEEKDAY", weekday, target_date: null, min_count: 1, active: true
      })),
      shifts: () => [], onGroupRulesSaved: vi.fn()
    });
    feature.initialize();
    const start = document.querySelector<HTMLButtonElement>(".grid-toolbar #staffing-group-new")!;
    const form = document.getElementById("staffing-group-form")!;
    const detail = document.getElementById("staffing-group-detail")!;
    const name = document.querySelector<HTMLInputElement>("#staffing-group-add-name")!;
    const selected = () => detail.querySelector<HTMLInputElement>("[data-group-field=name]")!.value;
    expect(form.hidden).toBe(true);
    start.click();
    expect(detail.hidden).toBe(true);
    expect(form.hidden).toBe(false);
    expect(document.activeElement).toBe(name);
    name.value = "下書き";
    name.dispatchEvent(new Event("input", { bubbles: true }));
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    try {
      const next = document.querySelectorAll<HTMLButtonElement>("[data-action=detail-group]")[1];
      next.focus();
      expect(confirm).not.toHaveBeenCalled();
      next.click();
      expect(name.value).toBe("下書き");
      expect(form.hidden).toBe(false);
      next.click();
      expect(confirm).toHaveBeenCalledTimes(2);
      expect(selected()).toBe("火組");
      start.click();
      expect(name.value).toBe("新規勤務グループ");
      document.getElementById("staffing-group-cancel")!.click();
      expect(selected()).toBe("火組");
      expect(detail.hidden).toBe(false);
      expect(document.activeElement).toBe(start);
    } finally {
      confirm.mockRestore();
    }
  });

  it("does not throw when staffing group DOM is absent", () => {
    document.body.innerHTML = "";
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      const feature = new StaffingFeature({
        groupRules: () => [],
        shifts: () => [],
        onGroupRulesSaved: vi.fn()
      });

      expect(() => feature.initialize()).not.toThrow();
      expect(() => feature.refresh([], [])).not.toThrow();
      expect(warn).toHaveBeenCalled();
    } finally {
      warn.mockRestore();
    }
  });

  it("treats pending add-form target shifts as unsaved staffing group changes", async () => {
    document.body.innerHTML = staffingTemplate;
    const shift: ShiftType = {
      id: "shift-1",
      code: "DAY",
      name: "日勤",
      symbol: "日",
      floor: "COMMON",
      category: "DAY",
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
      color_class: "shift-default"
    };
    const feature = new StaffingFeature({
      groupRules: () => [],
      shifts: () => [shift],
      onGroupRulesSaved: vi.fn()
    });

    feature.initialize();
    document.getElementById("staffing-group-new")!.click();
    const select = document.getElementById(
      "staffing-group-add-shift-select"
    ) as HTMLSelectElement;
    select.value = shift.id;
    document.getElementById("staffing-group-add-shift")?.click();

    expect(await feature.savePending()).toBe(false);
    expect(document.getElementById("staffing-group-error")?.textContent).toContain("勤務グループを追加");
    expect(dirtyDraftLabels()).toContain("勤務グループ人数");
    document.getElementById("staffing-group-add-weekday")!.click();
    document.getElementById("staffing-group-add")!.click();
    expect(document.getElementById("staffing-group-form")!.hidden).toBe(true);
    expect(document.getElementById("staffing-group-detail")!.hidden).toBe(false);
    expect(document.querySelector("#staffing-group-detail [data-floor-day]")).not.toBeNull();
    expect(document.querySelector("tbody .is-current [data-group-name]")?.textContent).toBe("新規勤務グループ");
    const api = vi.spyOn(requests, "api").mockResolvedValue({ items: [{
      id: "saved", name: "新規勤務グループ", member_shift_type_ids: [shift.id],
      scope: "WEEKDAY", weekday: 0, target_date: null, min_count: 1, active: true
    }] });
    try {
      document.body.insertAdjacentHTML("beforeend", '<div id="global-message"></div>');
      expect(await feature.savePending()).toBe(true);
      expect(feature.hasPending()).toBe(false);
      expect(document.querySelector("tbody [data-group-name]")?.textContent).toBe("新規勤務グループ");
    } finally {
      api.mockRestore();
    }
  });
});

it("水曜と土曜の対象勤務だけに所属制限を保存する", async () => {
  document.body.innerHTML = staffingTemplate + '<div id="global-message"></div>';
  const rules: StaffingGroupRule[] = [1, 2, 5].map(weekday => ({
    id: String(weekday), weekday, name: "早出", member_shift_type_ids: ["early", "18"],
    scope: "WEEKDAY", active: true, min_count: 2, target_date: null
  }));
  const feature = new StaffingFeature({
    groupRules: () => rules, shifts: () => [], onGroupRulesSaved: vi.fn()
  });
  const api = vi.spyOn(requests, "api").mockResolvedValue({items: rules});
  try {
    feature.initialize();
    for (const day of [2, 5]) {
      const select = document.querySelector<HTMLSelectElement>(
        `[data-floor-day="${day}"][data-floor-shift="early"]`)!;
      select.value = "3F,COMMON";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    }
    expect(await feature.savePending()).toBe(true);
    const items = JSON.parse(String(api.mock.calls[0][1]?.body)).items;
    expect(items[0].allowed_floors).toBeUndefined();
    for (const item of items.slice(1)) {
      expect(item.allowed_floors).toEqual({early: ["3F", "COMMON"]});
    }
    expect(expandStaffingGroupDraftState(buildStaffingGroupDraftsFromRules(items))).toEqual(items);
  } finally {
    api.mockRestore();
  }
});

it("一覧の勤務と曜日を読み取り専用タグで表示し、詳細の削除を反映する", () => {
  document.body.innerHTML = staffingTemplate;
  const symbols = ["⑱", "早", "早/有", "早/休", "バ早"];
  const feature = new StaffingFeature({
    groupRules: () => [1, 2, 4, 5].map(weekday => ({
      id: String(weekday), weekday, name: "早出", member_shift_type_ids: symbols,
      scope: "WEEKDAY", active: true, min_count: 2, target_date: null
    })),
    shifts: () => symbols.map(symbol => ({ id: symbol, symbol, name: symbol, code: symbol } as ShiftType)),
    onGroupRulesSaved: vi.fn()
  });
  feature.initialize();
  const cell = (column: number) =>
    document.querySelector<HTMLElement>(`#staffing-group-table-body td:nth-child(${column})`)!;
  const labels = (column: number) =>
    Array.from(cell(column).querySelectorAll(".flex-wrap > span"), tag => tag.textContent);
  expect(labels(2)).toEqual(symbols);
  expect(labels(3)).toEqual(["火曜", "水曜", "金曜", "土曜"]);
  for (const column of [2, 3]) {
    expect(cell(column).querySelector("button")).toBeNull();
    expect(cell(column).textContent).not.toContain("、");
  }
  for (const attr of ["data-remove-group-shift", "data-remove-group-weekday"]) {
    const count = document.querySelectorAll(`#staffing-group-detail [${attr}]`).length;
    for (let i = 0; i < count; i++) {
      document.querySelector<HTMLButtonElement>(`#staffing-group-detail [${attr}]`)!.click();
    }
  }
  expect(cell(2).textContent).toBe("未選択");
  expect(cell(3).textContent).toBe("未選択");
});
