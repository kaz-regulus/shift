import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it, vi } from "vitest";
import { dirtyDraftLabels, unregisterDraft } from "../core/draft";
import { EmployeeFeature, reorderEmployeesForVisibleDrop } from "./employees";
import type { Employee } from "../core/types";

const root = process.cwd();
const employeesTemplate = readFileSync(
  join(root, "shift_planner", "templates", "partials", "employees.html"),
  "utf8"
);
const dialogsTemplate = readFileSync(
  join(root, "shift_planner", "templates", "partials", "dialogs.html"),
  "utf8"
);
const employeesFeature = readFileSync(join(root, "frontend", "features", "employees.ts"), "utf8");
const appSource = readFileSync(join(root, "frontend", "app.ts"), "utf8");
const appCss = readFileSync(join(root, "frontend", "app.css"), "utf8").replace(/\r\n/g, "\n");

it("職員詳細の操作不可項目とラベルを無効状態に連動して区別する", () => {
  expect(appCss).toContain("#employee-detail label:has(:disabled)");
  expect(appCss).toContain("#employee-detail .checkbox-row:has(input:disabled)");
  expect(appCss).toMatch(/#employee-detail :is\(input, select, button\):disabled \{\s+@apply [^;]*bg-gray-200/);
});

function employee(id: string, order: number, name = id): Employee {
  return {
    id,
    code: id,
    name,
    employment_type: "FULL_TIME",
    primary_floor: "3F",
    active: true,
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

function idsByOrder(items: Employee[]): string[] {
  return [...items]
    .sort((left, right) => left.display_order - right.display_order)
    .map((item) => item.id);
}

describe("employees tab copy", () => {
  it("does not contain common mojibake markers", () => {
    const source = `${employeesTemplate}\n${employeesFeature}`;
    expect(source).not.toMatch(/\?\?\?|闕ｳ|隴斈陞毫郢掟邵ｺ|遶掛髢ｨ|陷鋼闖ｫ|騾怖陝・髮旨驕ｨ|闔ｨ|隴芸髫ｨ|隴翻霓｣|雎芸鬩･|陜ｨ|陷掃騾弓鬪ｭ/);
  });

  it("shows the permission columns as display-only labels", () => {
    const listHeader = employeesTemplate.slice(
      employeesTemplate.indexOf('<table class="data-table editable-table">'),
      employeesTemplate.indexOf('<tbody id="employee-table-body"')
    );
    const expectedColumns = [
      "氏名",
      "所属",
      "雇用",
      "生成",
      "夜勤",
      "ヤ",
      "明早",
      "半日",
      "有休",
      "バイト",
      "夜勤回数",
      "禁止",
      "既定"
    ];
    let previousIndex = -1;
    for (const label of expectedColumns) {
      expect(employeesTemplate).toContain(`<th>${label}</th>`);
      const index = listHeader.indexOf(`<th>${label}</th>`);
      expect(index).toBeGreaterThan(previousIndex);
      previousIndex = index;
    }
    expect(employeesFeature).toContain("employee-flag-badge");
    expect(employeesFeature).toContain("can_extra_early");
    expect(employeesFeature).toContain("can_auto_half_day");
    expect(employeesFeature).toContain("ignore_holiday_target");
    expect(employeesFeature).toContain("default_paid_leave_target_units > 0");
    expect(employeesFeature).toContain("has_restrictions");
    expect(employeesFeature).toContain("has_weekday_defaults");
  });

  it("keeps cross-floor support in filters and detail settings", () => {
    expect(employeesTemplate).toContain('id="employee-support-filter"');
    expect(employeesTemplate).toContain('id="employee-cross-floor"');
    expect(employeesFeature).toContain('item.primary_floor !== "COMMON"');
    expect(employeesFeature).toContain("crossFloorForCommon");
    expect(employeesFeature).toContain("input.disabled = crossFloorForCommon");
    expect(employeesFeature).toContain("can_cross_floor_support: false");
  });

  it("uses short labels only in the employee list header", () => {
    const listHeader = employeesTemplate.slice(
      employeesTemplate.indexOf('<table class="data-table editable-table">'),
      employeesTemplate.indexOf('<tbody id="employee-table-body"')
    );
    for (const oldLabel of [
      "生成対象",
      "夜勤可",
      "夜勤リーダー可",
      "明け出勤",
      "応援",
      "応援可",
      "バイト可"
    ]) {
      expect(listHeader).not.toContain(`<th>${oldLabel}</th>`);
    }
    expect(employeesTemplate).toContain("employee-basic-active");
    expect(employeesTemplate).toContain("employee-can-lead-night");
  });

  it("adds employee list filters and removes the local dirty counter", () => {
    for (const id of [
      "employee-night-filter",
      "employee-leader-filter",
      "employee-after-night-filter",
      "employee-support-filter",
      "employee-extra-early-filter",
      "employee-restriction-filter",
      "employee-default-filter",
      "employee-tenure-filter"
    ]) {
      expect(employeesTemplate).toContain(`id="${id}"`);
      expect(employeesFeature).toContain(id);
      expect(appSource).toContain(id);
    }
    expect(employeesTemplate).not.toContain("employee-dirty");
    expect(employeesFeature).not.toContain("employee-dirty");
    expect(employeesFeature).toContain('item.primary_floor !== "COMMON"');
    expect(employeesFeature).toContain("has_restrictions");
    expect(employeesFeature).toContain("has_weekday_defaults");
    expect(employeesTemplate).toContain("在籍中");
    expect(employeesTemplate).toContain("退職済み");
  });

  it("removes bulk selection, holiday, support, and operation columns from the employee list", () => {
    const listHeader = employeesTemplate.slice(
      employeesTemplate.indexOf('<table class="data-table editable-table">'),
      employeesTemplate.indexOf('<tbody id="employee-table-body"')
    );
    expect(listHeader).not.toContain("<th>公休</th>");
    expect(listHeader).not.toContain("<th>応援</th>");
    expect(listHeader).not.toContain("<th>操作</th>");
    expect(employeesTemplate).not.toContain("employee-bulk-enable");
    expect(employeesTemplate).not.toContain("employee-bulk-disable");
    expect(employeesFeature).not.toContain("data-select-employee");
    expect(employeesFeature).not.toContain("setSelectedActive");
    expect(employeesFeature).not.toContain("data-remove-new");
  });

  it("removes the monthly holiday and paid leave settings UI from the employee tab", () => {
    for (const id of [
      "employee-period-select",
      "monthly-default-holiday",
      "save-monthly-default",
      "save-employee-period-settings",
      "employee-period-settings-body",
      "employee-period-error"
    ]) {
      expect(employeesTemplate).not.toContain(id);
      expect(employeesFeature).not.toContain(id);
    }
    for (const method of [
      "renderPeriodOptions",
      "loadEmployeePeriod",
      "renderEmployeePeriodSettings",
      "saveMonthlyDefault",
      "saveEmployeePeriodSettings"
    ]) {
      expect(employeesFeature).not.toContain(method);
    }
  });

  it("keeps basic employee columns display-only and moves editing to detail", () => {
    for (const field of ["name", "primary_floor", "employment_type", "active"]) {
      expect(employeesFeature).not.toContain(`data-field="${field}"`);
    }
    for (const id of [
      "employee-basic-name",
      "employee-basic-floor",
      "employee-basic-employment",
      "employee-basic-active"
    ]) {
      expect(employeesTemplate).toContain(`id="${id}"`);
      expect(employeesFeature).toContain(id);
    }
    expect(employeesTemplate).not.toContain("employee-hired-on");
    expect(employeesTemplate).not.toContain("employee-retired-on");
    expect(employeesTemplate).toContain('<div class="mt-2 grid grid-cols-3 gap-2">');
    expect(employeesTemplate).toContain(
      '<label class="col-span-3">氏名<input id="employee-basic-name"'
    );
  });

  it("uses drag handles for sorting instead of up/down move buttons", () => {
    expect(employeesFeature).toContain("data-drag-handle");
    expect(employeesFeature).toContain("employee-drag-handle");
    expect(employeesFeature).not.toContain("data-move");
  });

  it("defaults new employees to one extra early slot", () => {
    expect(employeesFeature).toContain("extra_early_max: 1");
    expect(employeesTemplate).toContain('id="employee-extra-early-max" type="number" min="1"');
  });

  it("adds staffing count exclusion as an employee detail draft field", () => {
    expect(employeesTemplate).toContain("employee-excluded-from-staffing-count");
    expect(employeesTemplate).toContain("必須人数にカウントしない");
    expect(employeesFeature).toContain(
      '["employee-excluded-from-staffing-count", "excluded_from_staffing_count"]'
    );
    expect(employeesFeature).toContain(
      '["employee-ignore-holiday-target", "ignore_holiday_target"]'
    );
    expect(employeesFeature).toContain(
      '["employee-can-auto-half-day", "can_auto_half_day"]'
    );
    expect(employeesFeature).toContain("excluded_from_staffing_count: false");
    expect(employeesFeature).toContain("can_auto_half_day: true");
  });

  it("does not render a separate detail selection button in the employee list", () => {
    expect(employeesFeature).not.toContain("data-detail");
  });

  it("uses add/remove controls for shift bans instead of a multi-select", () => {
    expect(employeesTemplate).not.toContain("employee-shift-ban-select");
    expect(employeesTemplate).not.toContain("multiple></select>");
    for (const id of [
      "employee-shift-ban-add-select",
      "employee-add-shift-ban",
      "employee-shift-ban-list"
    ]) {
      expect(employeesTemplate).toContain(`id="${id}"`);
      expect(employeesFeature).toContain(id);
    }
    expect(employeesFeature).toContain("data-remove-shift-ban");
    expect(employeesFeature).not.toContain("selectedOptions");
  });

  it("integrates category targets into existing restriction controls", () => {
    expect(employeesTemplate).not.toContain("employee-category-ban-add-select");
    expect(employeesTemplate).not.toContain("employee-add-category-ban");
    expect(employeesTemplate).not.toContain("employee-category-ban-list");
    expect(employeesFeature).toContain('placeholder = "選択"');
    expect(employeesFeature).toContain('restrictionTargetOptions("", "選択", banned)');
    expect(employeesFeature).toContain("CATEGORY:");
    expect(employeesFeature).toContain("data-remove-category-ban");
    expect(employeesFeature).toContain("category_bans");
    expect(employeesFeature).toContain("preceding_category");
    expect(employeesFeature).toContain("following_category");
  });

  it("adds a shift default control for shifts the employee can exclusively work", () => {
    for (const id of [
      "employee-allowed-shift-add-select",
      "employee-add-allowed-shift",
      "employee-allowed-shift-list"
    ]) {
      expect(employeesTemplate).toContain(`id="${id}"`);
      expect(employeesFeature).toContain(id);
    }
    expect(employeesTemplate).not.toContain("この勤務のみ出勤可");
    expect(employeesTemplate).toContain("勤務種既定");
    expect(employeesFeature).toContain("allowed_shift_types");
    expect(employeesFeature).toContain("data-remove-allowed-shift");
    expect(employeesFeature).toContain("counts_as_work_day");
  });

  it("renders retirement controls at the bottom of employee detail", () => {
    expect(employeesTemplate).toContain("退職管理");
    expect(employeesTemplate).toContain("employee-retirement-management");
    expect(dialogsTemplate).toContain("employee-retirement-dialog");
    expect(dialogsTemplate).toContain('id="employee-retirement-date" type="date"');
    expect(employeesFeature).toContain("renderRetirementManagement");
    expect(employeesFeature).toContain("openRetirementDialog");
    expect(employeesFeature).toContain("showModal");
    expect(employeesFeature).not.toContain("window.prompt");
    expect(employeesFeature).toContain("retired_on: value");
    expect(employeesFeature).toContain("retired_on: null");
  });

  it("shows shift bans by symbol only to avoid duplicated labels", () => {
    expect(employeesFeature).toContain("shiftDisplay(shift)");
    expect(employeesFeature).not.toContain("${shiftDisplay(shift)} / ${shift.name}");
    expect(employeesFeature).toContain("shiftTitle(shift)");
  });
  it("keeps employee detail panel height aligned with the employee table", () => {
    expect(employeesTemplate).toContain("master-layout employee-master-layout");
    expect(appCss).toContain(".employee-master-layout {\n    @apply grid-cols-[minmax(0,1fr)_24rem]");
    expect(appCss).toContain(".employee-master-layout .detail-panel");
    expect(appCss).toContain("max-h-[calc(100vh-15rem)] overflow-y-auto");
    expect(appCss).toContain("max-h-none overflow-visible");
  });

  it("centers the employee list table cells", () => {
    expect(appCss).toContain(".employee-master-layout .editable-table th");
    expect(appCss).toContain(".employee-master-layout .editable-table td");
    expect(appCss).toContain("@apply text-center");
    expect(appCss).toContain(".employee-master-layout .employee-sort-cell");
    expect(appCss).toContain("@apply justify-center");
  });

  it("places cross-floor support below after-night work and keeps weekly defaults", () => {
    const afterNightIndex = employeesTemplate.indexOf("employee-can-after-night");
    const crossFloorIndex = employeesTemplate.indexOf("employee-cross-floor");
    const extraEarlyIndex = employeesTemplate.indexOf("employee-can-extra-early");
    expect(afterNightIndex).toBeGreaterThanOrEqual(0);
    expect(crossFloorIndex).toBeGreaterThan(afterNightIndex);
    expect(extraEarlyIndex).toBeGreaterThan(crossFloorIndex);
    expect(employeesTemplate).toContain("employee-part-weekly-defaults");
    expect(employeesTemplate).toContain("employee-part-nth-default-list");
  });
  it("uses one-row controls for weekday bans and exposes nth weekday defaults", () => {
    expect(employeesTemplate).toContain('id="employee-weekday-ban-nth"');
    expect(employeesTemplate).toContain('id="employee-weekday-ban-weekday"');
    expect(employeesTemplate).toContain('id="employee-weekday-ban-shift" class="field-input"');
    expect(employeesTemplate).toContain('id="employee-part-nth-default-nth"');
    expect(employeesTemplate).toContain('id="employee-part-nth-default-weekday"');
    expect(employeesTemplate).toContain('id="employee-part-nth-default-value" class="field-input"');
    expect(employeesTemplate).not.toContain('id="employee-weekday-ban-shift" class="field-input col-span-2"');
    expect(employeesTemplate).not.toContain('id="employee-part-nth-default-value" class="field-input col-span-2"');
    for (const id of [
      "employee-part-nth-default-list",
      "employee-part-nth-default-nth",
      "employee-part-nth-default-weekday",
      "employee-part-nth-default-value",
      "employee-add-part-nth-default"
    ]) {
      expect(employeesTemplate).toContain(`id="${id}"`);
      expect(employeesFeature).toContain(id);
    }
    expect(employeesFeature).toContain("data-remove-part-nth-default");
    expect(employeesFeature).toContain("nth_items");
  });

  it("keeps new employee details in history and retries the whole draft", async () => {
    document.body.innerHTML = '<div id="global-message"></div>' + employeesTemplate + dialogsTemplate;
    const feature = new EmployeeFeature({
      employees: () => [], shifts: () => [], currentPeriod: () => null,
      settingSummaries: () => [], onEmployeesSaved: vi.fn(),
      onSettingSummariesInvalidated: async () => {}
    });
    const click = (selector: string) => document.querySelector<HTMLElement>(selector)!.click();
    const weekly = () => document.querySelector<HTMLSelectElement>("[data-part-default]")!;
    const request = vi.fn();
    vi.stubGlobal("fetch", request);
    try {
      feature.initialize();
      click("#employee-add");
      const dialog = document.querySelector<HTMLDialogElement>("#employee-retirement-dialog")!;
      dialog.showModal = () => { dialog.open = true; };
      dialog.close = () => { dialog.open = false; };
      click("#employee-set-retired-on");
      expect(document.activeElement?.id).toBe("employee-retirement-cancel");
      click("#employee-retirement-cancel");
      click('[data-employee-tab="2"]');
      document.querySelector<HTMLSelectElement>("#employee-shift-ban-add-select")!.value = "CATEGORY:NIGHT";
      click("#employee-add-shift-ban");
      click('[data-employee-tab="3"]');
      weekly().value = "OFF";
      weekly().dispatchEvent(new Event("change"));
      click("#employee-undo");
      expect(weekly().value).not.toBe("OFF");
      click("#employee-redo");
      expect(weekly().value).toBe("OFF");
      click("#employee-add");
      expect(document.querySelector('[data-employee-pane="3"]')?.hasAttribute("hidden")).toBe(false);
      expect(weekly().value).not.toBe("OFF");
      click("[data-employee-id]");
      expect(weekly().value).toBe("OFF");
      const search = document.querySelector<HTMLInputElement>("#employee-search")!;
      search.value = "該当なし";
      search.dispatchEvent(new Event("input"));
      expect(document.querySelectorAll("[data-employee-id]")).toHaveLength(0);
      expect(request).not.toHaveBeenCalled();
      request.mockResolvedValueOnce(Response.json({details: [{row: 1, field: "defaults", message: "不正"}]}, {status: 400}));
      expect(await feature.savePending()).toBe(false);
      expect(dirtyDraftLabels()).toContain("職員");
      expect(weekly().value).toBe("OFF");
      const body = JSON.parse(request.mock.calls[0][1].body);
      expect(body.items[0].defaults.items[0].request_type).toBe("OFF");
      expect(body.items[0].restrictions.category_bans).toEqual(["NIGHT"]);
      expect(body.items[1].defaults).toBeUndefined();
      search.value = "";
      request.mockResolvedValueOnce(Response.json({items: [employee("a", 10), employee("b", 20)], created: []}));
      expect(await feature.savePending()).toBe(true);
      expect(request.mock.calls[1][1].body).toBe(request.mock.calls[0][1].body);
      expect(dirtyDraftLabels()).not.toContain("職員");
      click("#employee-add");
      click("#employee-reset");
      expect(document.querySelectorAll("[data-employee-id]")).toHaveLength(2);
    } finally {
      vi.unstubAllGlobals();
      unregisterDraft("employee-master");
      document.body.innerHTML = "";
    }
  });

  it("uses only the master save button", () => {
    expect(employeesTemplate).not.toContain("employee-detail-settings-save");
    expect(employeesTemplate).toContain("employee-detail-settings-error");
    expect(employeesFeature).not.toContain("saveDetailSettings");
    expect(employeesFeature).toContain("saveRestrictions");
    expect(employeesFeature).toContain("savePartDefaults");
  });
});

describe("employee drag sorting", () => {
  it("renumbers all employees when a visible row is dropped", () => {
    const result = reorderEmployeesForVisibleDrop(
      [employee("A", 10), employee("B", 20), employee("C", 30)],
      ["A", "B", "C"],
      "C",
      "A",
      "before"
    );

    expect(idsByOrder(result)).toEqual(["C", "A", "B"]);
    expect(result.map((item) => item.display_order)).toEqual([10, 20, 30]);
  });

  it("keeps hidden employees in their relative order while sorting visible rows", () => {
    const result = reorderEmployeesForVisibleDrop(
      [
        employee("A", 10),
        employee("hidden-1", 20),
        employee("B", 30),
        employee("hidden-2", 40),
        employee("C", 50)
      ],
      ["A", "B", "C"],
      "C",
      "A",
      "before"
    );

    expect(idsByOrder(result)).toEqual(["C", "A", "hidden-1", "B", "hidden-2"]);
    expect(
      idsByOrder(result).filter((id) => id.startsWith("hidden"))
    ).toEqual(["hidden-1", "hidden-2"]);
  });

  it("moves visible rows to the end of the current order", () => {
    const result = reorderEmployeesForVisibleDrop(
      [employee("A", 10), employee("B", 20), employee("C", 30)],
      ["A", "B", "C"],
      "A",
      "C",
      "after"
    );

    expect(idsByOrder(result)).toEqual(["B", "C", "A"]);
  });

  it("does nothing for one-row, same-row, or missing targets", () => {
    const employees = [employee("A", 10), employee("B", 20)];

    expect(
      reorderEmployeesForVisibleDrop(employees, ["A"], "A", "A", "before")
    ).toBe(employees);
    expect(
      reorderEmployeesForVisibleDrop(employees, ["A", "B"], "A", "A", "after")
    ).toBe(employees);
    expect(
      reorderEmployeesForVisibleDrop(employees, ["A", "B"], "A", "missing", "after")
    ).toBe(employees);
  });
});



it("生成対象外の職員を個別に非表示にして退職後も復元できる", async () => {
  document.body.innerHTML = '<div id="global-message"></div>' + employeesTemplate + dialogsTemplate;
  const rows = ["A", "B", "C"].map((id, i) => ({...employee(id, i + 1), active: false}));
  const feature = new EmployeeFeature({
    employees: () => rows, shifts: () => [], currentPeriod: () => null,
    settingSummaries: () => [], onEmployeesSaved: vi.fn(),
    onSettingSummariesInvalidated: async () => {}
  });
  const click = (sel: string) => document.querySelector<HTMLElement>(sel)!.click();
  const visible = () => Array.from(document.querySelectorAll<HTMLElement>("#employee-table-body tr"),
    row => row.dataset.employeeId);
  const saved: Employee[][] = [];
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    if (url.endsWith("/batch")) {
      const {items} = JSON.parse(String(init.body));
      saved.push(items);
      return Response.json({items, created: []});
    }
    return Response.json(url.endsWith("defaults") ? [] : {});
  });
  try {
    feature.initialize();
    click('[data-employee-id="A"]');
    click("#employee-hidden-from-list");
    expect(visible()).toEqual(["B", "C"]);
    click("#employee-undo");
    expect(visible()).toEqual(["A", "B", "C"]);
    click("#employee-redo");
    expect(await feature.savePending()).toBe(true);
    expect(saved[0][0]).toMatchObject({active: false, hidden_from_list: true, retired_on: null});
    feature.refresh([{...rows[0], hidden_from_list: true, retired_on: "2020-01-01"}, ...rows.slice(1)]);
    const filter = document.querySelector<HTMLSelectElement>("#employee-visibility-filter")!;
    filter.value = "hidden";
    filter.dispatchEvent(new Event("input"));
    expect(visible()).toEqual(["A"]);
    click('[data-employee-id="A"]');
    click("#employee-hidden-from-list");
    expect(await feature.savePending()).toBe(true);
    expect(saved[1][0]).toMatchObject({active: false, hidden_from_list: false, retired_on: "2020-01-01"});
    filter.value = "visible";
    filter.dispatchEvent(new Event("input"));
    expect(visible()).toEqual(["B", "C"]);
    const tenure = document.querySelector<HTMLSelectElement>("#employee-tenure-filter")!;
    tenure.value = "";
    tenure.dispatchEvent(new Event("input"));
    expect(visible()).toEqual(["A", "B", "C"]);
  } finally {
    vi.unstubAllGlobals();
    unregisterDraft("employee-master");
    document.body.replaceChildren();
  }
});
