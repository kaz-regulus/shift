import { api, ApiRequestError } from "../core/api";
import { byId, escapeHtml, setInlineError, showMessage } from "../core/dom";
import { DraftStore, registerDraft, unregisterDraft } from "../core/draft";
import { shiftDisplay, shiftTitle } from "../core/shift-display";
import { persistUi } from "../core/state";
import { EmployeeReview } from "./employee-review";
import { linkedEmployeeChange } from "./employee-policy";
import type {
  Employee,
  EmployeeRestriction,
  EmployeeSettingSummary,
  PeriodDetail,
  PartNthWeekdayDefault,
  PartWeeklyDefault,
  PartWeeklyDefaultsResponse,
  ShiftType
} from "../core/types";

type EmployeeFeatureOptions = {
  employees: () => Employee[];
  shifts: () => ShiftType[];
  currentPeriod: () => PeriodDetail | null;
  settingSummaries: () => EmployeeSettingSummary[];
  onSettingSummariesInvalidated: () => Promise<void>;
  onEmployeesSaved: (employees: Employee[]) => void;
};

const floors = [
  ["3F", "3階"],
  ["4F", "4階"],
  ["COMMON", "共通"],
  ["NONE", "指定なし"]
];

const employmentTypes = [
  ["FULL_TIME", "正社員"],
  ["PART_TIME", "パート"]
];

const weekdays = ["月", "火", "水", "木", "金", "土", "日"];

const shiftCategories = [
  ["EARLY", "早出"],
  ["DAY", "日勤"],
  ["LATE", "遅出"],
  ["NIGHT", "夜勤"],
  ["POST_NIGHT", "明け"],
  ["REST", "休"],
  ["PAID_LEAVE", "有休"],
  ["TRAINING", "研修"],
  ["TRAVEL", "出張"],
  ["OTHER", "その他"]
];

function optionsHtml(items: string[][], value: string): string {
  return items
    .map(
      ([key, label]) =>
        `<option value="${escapeHtml(key)}" ${key === value ? "selected" : ""}>${escapeHtml(label)}</option>`
    )
    .join("");
}

function labelFor(items: string[][], value: string): string {
  return items.find(([key]) => key === value)?.[1] || value;
}

function yesNoBadge(value: boolean): string {
  const label = value ? "可" : "不可";
  const className = value ? "employee-flag-badge is-enabled" : "employee-flag-badge";
  return `<span class="${className}">${label}</span>`;
}

function targetBadge(value: boolean): string {
  const label = value ? "対象" : "対象外";
  const className = value ? "employee-flag-badge is-enabled" : "employee-flag-badge";
  return `<span class="${className}">${label}</span>`;
}

function todayIso(): string {
  return new Date().toISOString().slice(0, 10);
}

function isRetiredEmployee(employee: Employee, today = todayIso()): boolean {
  return Boolean(employee.retired_on && employee.retired_on < today);
}

function isIsoDate(value: string): boolean {
  return /^\d{4}-\d{2}-\d{2}$/.test(value);
}

function presenceBadge(value: boolean): string {
  const label = value ? "有" : "無";
  const className = value ? "employee-flag-badge is-enabled" : "employee-flag-badge";
  return `<span class="${className}">${label}</span>`;
}

function selectValueForDefault(item?: PartWeeklyDefault | PartNthWeekdayDefault): string {
  if (!item?.request_type) return "";
  if (item.request_type === "SHIFT") return `SHIFT:${item.shift_type_id || ""}`;
  return item.request_type;
}

function defaultFromSelectValue(
  value: string
): Pick<PartWeeklyDefault, "request_type" | "shift_type_id"> {
  if (!value) return { request_type: null, shift_type_id: null };
  if (value === "OFF" || value === "PAID_LEAVE") {
    return { request_type: value, shift_type_id: null };
  }
  return {
    request_type: "SHIFT",
    shift_type_id: value.replace(/^SHIFT:/, "")
  };
}

function normalizePartDefaultsResponse(
  response: PartWeeklyDefaultsResponse | PartWeeklyDefault[]
): PartWeeklyDefaultsResponse {
  return Array.isArray(response)
    ? { items: response, nth_items: [] }
    : { items: response.items || [], nth_items: response.nth_items || [] };
}

function emptyRestrictions(): EmployeeRestriction {
  return {
    shift_bans: [],
    category_bans: [],
    allowed_shift_types: [],
    sequence_bans: [],
    weekday_bans: []
  };
}

function normalizeRestrictions(restrictions: EmployeeRestriction): EmployeeRestriction {
  return {
    shift_bans: restrictions.shift_bans ?? [],
    category_bans: restrictions.category_bans ?? [],
    allowed_shift_types: restrictions.allowed_shift_types ?? [],
    sequence_bans: restrictions.sequence_bans ?? [],
    weekday_bans: restrictions.weekday_bans ?? []
  };
}

function cloneRestrictions(restrictions: EmployeeRestriction): EmployeeRestriction {
  return {
    shift_bans: [...restrictions.shift_bans],
    category_bans: [...restrictions.category_bans],
    allowed_shift_types: [...restrictions.allowed_shift_types],
    sequence_bans: restrictions.sequence_bans.map((item) => ({ ...item })),
    weekday_bans: restrictions.weekday_bans.map((item) => ({ ...item }))
  };
}

type RestrictionTarget = {
  shift_type_id?: string | null;
  category?: string | null;
};

type SequenceBan = EmployeeRestriction["sequence_bans"][number];

function parseRestrictionTarget(value: string): RestrictionTarget | null {
  if (value.startsWith("SHIFT:")) return { shift_type_id: value.replace(/^SHIFT:/, "") };
  if (value.startsWith("CATEGORY:")) return { category: value.replace(/^CATEGORY:/, "") };
  return null;
}

function sequenceTarget(item: SequenceBan, prefix: "preceding" | "following"): RestrictionTarget {
  if (prefix === "preceding") {
    return {
      shift_type_id: item.preceding_shift_type_id,
      category: item.preceding_category
    };
  }
  return {
    shift_type_id: item.following_shift_type_id,
    category: item.following_category
  };
}

function prefixedSequenceTarget(
  prefix: "preceding" | "following",
  target: RestrictionTarget
): Partial<SequenceBan> {
  if (prefix === "preceding") {
    return target.shift_type_id
      ? { preceding_shift_type_id: target.shift_type_id }
      : { preceding_category: target.category };
  }
  return target.shift_type_id
    ? { following_shift_type_id: target.shift_type_id }
    : { following_category: target.category };
}

type DropPosition = "before" | "after";

function employeeOrderCompare(a: Employee, b: Employee): number {
  return a.display_order - b.display_order || a.name.localeCompare(b.name);
}

function renumberEmployees(ordered: Employee[]): Employee[] {
  return ordered.map((employee, index) => ({
    ...employee,
    display_order: (index + 1) * 10
  }));
}

export function reorderEmployeesForVisibleDrop(
  employees: Employee[],
  visibleEmployeeIds: string[],
  draggingEmployeeId: string,
  targetEmployeeId: string,
  dropPosition: DropPosition
): Employee[] {
  if (draggingEmployeeId === targetEmployeeId) return employees;
  const visibleIds = new Set(visibleEmployeeIds);
  if (!visibleIds.has(draggingEmployeeId) || !visibleIds.has(targetEmployeeId)) {
    return employees;
  }

  const ordered = [...employees].sort(employeeOrderCompare);
  const draggingIndex = ordered.findIndex((employee) => employee.id === draggingEmployeeId);
  if (draggingIndex < 0) return employees;
  const [draggingEmployee] = ordered.splice(draggingIndex, 1);
  const targetIndex = ordered.findIndex((employee) => employee.id === targetEmployeeId);
  if (targetIndex < 0) return employees;
  ordered.splice(dropPosition === "before" ? targetIndex : targetIndex + 1, 0, draggingEmployee);
  return renumberEmployees(ordered);
}

type Settings = { restrictions: EmployeeRestriction; defaults: PartWeeklyDefaultsResponse };
type EmployeeDraft = Employee & Partial<Settings>;

export class EmployeeFeature {
  private review = new EmployeeReview(
    () => this.options.currentPeriod(),
    () => this.renderChecks(),
    (id, field) => this.openCheck(id, field)
  );

  refreshChecks(): void {
    void this.review.refresh();
  }

  private renderChecks(): void {
    if (!this.store || !document.getElementById("employee-check-summary")) return;
    const rows = this.store.value.map(row => ({ ...this.loaded.get(row.id), ...row }));
    this.review.render(rows, this.options.shifts(), this.currentId, this.store.dirty);
  }

  private openCheck(id: string, field?: string): void {
    const rows = this.store?.value || [];
    if (!rows.some(row => row.id === id)) return;
    this.currentId = id;
    this.render(rows);
    const control = field ? document.getElementById(field) : null;
    const pane = control?.closest<HTMLElement>("[data-employee-pane]");
    if (pane) this.selectTab(pane.dataset.employeePane!);
    const target = control || byId("employee-check-personal");
    if (!target.matches("input,button,select")) target.tabIndex = -1;
    target.focus({ preventScroll: true });
    target.scrollIntoView?.({ block: "nearest" });
  }
  private loaded = new Map<string, Settings>();
  private saving = false;
  private options: EmployeeFeatureOptions;
  private store: DraftStore<EmployeeDraft[]> | null = null;
  private unsubscribe: (() => void) | null = null;
  private currentId: string | null = null;
  private sorting = false;
  private draggingEmployeeId: string | null = null;
  private dragOverEmployeeId: string | null = null;
  private dropPosition: DropPosition = "before";
  private detailEmployeeId: string | null = null;
  private restrictions: EmployeeRestriction | null = null;
  private partDefaults: PartWeeklyDefault[] | null = null;
  private partNthDefaults: PartNthWeekdayDefault[] | null = null;
  private detailSettingsError = "";

  constructor(options: EmployeeFeatureOptions) {
    this.options = options;
  }

  initialize(): void {
    this.review.bind();
    this.bindFilters();
    this.bindActions();
    this.resetStore(this.options.employees());
  }

  refresh(employees: Employee[]): void {
    if (this.currentId && !employees.some((employee) => employee.id === this.currentId)) {
      this.currentId = null;
    }
    this.resetStore(employees);
  }

  refreshSettingSummaries(): void {
    this.render(this.store?.value || this.options.employees());
  }

  private resetStore(employees: Employee[]): void {
    this.detailEmployeeId = null;
    this.loaded.clear();
    this.unsubscribe?.();
    unregisterDraft("employee-master");
    this.store = registerDraft("employee-master", new DraftStore<EmployeeDraft[]>(employees), "職員");
    this.unsubscribe = this.store.subscribe((items) => {
      this.render(items);
    });
  }

  private filters(): Record<string, string> {
    return {
      employeeSearch: byId<HTMLInputElement>("employee-search").value,
      employeeFloor: byId<HTMLSelectElement>("employee-floor-filter").value,
      employeeEmployment: byId<HTMLSelectElement>("employee-employment-filter").value,
      employeeActive: byId<HTMLSelectElement>("employee-active-filter").value,
      employeeTenure: byId<HTMLSelectElement>("employee-tenure-filter").value,
      employeeNight: byId<HTMLSelectElement>("employee-night-filter").value,
      employeeLeader: byId<HTMLSelectElement>("employee-leader-filter").value,
      employeeAfterNight: byId<HTMLSelectElement>("employee-after-night-filter").value,
      employeeSupport: byId<HTMLSelectElement>("employee-support-filter").value,
      employeeExtraEarly: byId<HTMLSelectElement>("employee-extra-early-filter").value,
      employeeRestriction: byId<HTMLSelectElement>("employee-restriction-filter").value,
      employeeDefault: byId<HTMLSelectElement>("employee-default-filter").value
    };
  }

  private summaries(items: EmployeeDraft[]) {
    const summaries = new Map(
      this.options
        .settingSummaries()
        .map((item) => [item.employee_id, item])
    );
    for (const item of items) {
      if (!item.restrictions && !item.defaults) continue;
      const base = this.loaded.get(item.id);
      const { allowed_shift_types, ...bans } = item.restrictions ?? base?.restrictions ?? emptyRestrictions();
      const defaults = item.defaults ?? base?.defaults;
      summaries.set(item.id, {
        employee_id: item.id,
        has_restrictions: Object.values(bans).some(list => list.length > 0),
        has_weekday_defaults: Boolean(allowed_shift_types.length ||
          defaults && [...defaults.items, ...defaults.nth_items].some(d => d.request_type || d.shift_type_id))
      });
    }
    return summaries;
  }

  private filtered(items: Employee[]): Employee[] {
    const filters = this.filters();
    const search = filters.employeeSearch.toLowerCase();
    const visibility = byId<HTMLSelectElement>("employee-visibility-filter").value;
    const summaries = this.summaries(items);
    return items
      .filter((item) => {
        const summary = summaries.get(item.id);
        const retired = isRetiredEmployee(item);
        const supportMatches =
          !filters.employeeSupport ||
          (item.primary_floor !== "COMMON" &&
            String(item.can_cross_floor_support) === filters.employeeSupport);
        const visibilityMatches = visibility === "all" ||
          Boolean(item.hidden_from_list) === (visibility === "hidden");
        const tenureMatches =
          visibility === "hidden" ||
          !filters.employeeTenure ||
          (filters.employeeTenure === "current" && !retired) ||
          (filters.employeeTenure === "retired" && retired);
        return (
          (!search || item.name.toLowerCase().includes(search)) &&
          (!filters.employeeFloor || item.primary_floor === filters.employeeFloor) &&
          (!filters.employeeEmployment ||
            item.employment_type === filters.employeeEmployment) &&
          (!filters.employeeActive || String(item.active) === filters.employeeActive) &&
          visibilityMatches && tenureMatches &&
          (!filters.employeeNight ||
            String(item.can_work_night) === filters.employeeNight) &&
          (!filters.employeeLeader ||
            String(item.can_be_night_leader) === filters.employeeLeader) &&
          (!filters.employeeAfterNight ||
            String(item.can_after_night_work) === filters.employeeAfterNight) &&
          supportMatches &&
          (!filters.employeeExtraEarly ||
            String(item.can_extra_early) === filters.employeeExtraEarly) &&
          (!filters.employeeRestriction ||
            String(Boolean(summary?.has_restrictions)) === filters.employeeRestriction) &&
          (!filters.employeeDefault ||
            String(Boolean(summary?.has_weekday_defaults)) === filters.employeeDefault)
        );
      })
      .sort(employeeOrderCompare);
  }

  private render(items: Employee[]): void {
    const visible = this.filtered(items);
    const summaries = this.summaries(items);
    const tbody = byId<HTMLTableSectionElement>("employee-table-body");
    tbody.innerHTML = visible
      .map((employee) => {
        const summary = summaries.get(employee.id);
        const nightSummary = employee.can_work_night
          ? `${employee.night_min}-${employee.night_target}-${employee.night_max}`
          : "不可";
        const sortHandle = this.sorting
          ? `<button type="button" class="employee-drag-handle" draggable="true" data-drag-handle aria-label="${escapeHtml(
              `${employee.name}をドラッグして並べ替え`
            )}" title="ドラッグして並べ替え">↕</button>`
          : "";
        const rowClass = [
          employee.id === this.currentId ? "is-current" : "",
          this.sorting ? "is-sortable" : "",
          employee.id === this.draggingEmployeeId ? "is-dragging" : "",
          employee.id === this.dragOverEmployeeId && this.dropPosition === "before"
            ? "is-drop-before"
            : "",
          employee.id === this.dragOverEmployeeId && this.dropPosition === "after"
            ? "is-drop-after"
            : ""
        ].filter(Boolean).join(" ");
        return `<tr data-employee-id="${escapeHtml(employee.id)}" class="${rowClass}">
          <td><div class="employee-sort-cell">${sortHandle}</div></td>
          <td class="font-medium text-slate-950">${escapeHtml(employee.name)}${employee.hidden_from_list
            ? ' <span class="text-xs text-slate-500">非表示</span>' : ""}</td>
          <td>${escapeHtml(labelFor(floors, employee.primary_floor))}</td>
          <td>${escapeHtml(labelFor(employmentTypes, employee.employment_type))}</td>
          <td>${targetBadge(employee.active)}</td>
          <td>${yesNoBadge(employee.can_work_night)}</td>
          <td>${yesNoBadge(employee.can_be_night_leader)}</td>
          <td>${yesNoBadge(employee.can_after_night_work)}</td>
          <td>${yesNoBadge(employee.can_auto_half_day)}</td>
          <td>${yesNoBadge(employee.default_paid_leave_target_units > 0)}</td>
          <td>${yesNoBadge(employee.can_extra_early)}</td>
          <td>${escapeHtml(nightSummary)}</td>
          <td>${presenceBadge(Boolean(summary?.has_restrictions))}</td>
          <td>${presenceBadge(Boolean(summary?.has_weekday_defaults))}</td>
        </tr>`;
      })
      .join("");
    this.bindRows();
    this.renderDetail();
    this.renderChecks();
  }

  private bindRows(): void {
    const tbody = byId<HTMLTableSectionElement>("employee-table-body");
    tbody.querySelectorAll<HTMLTableRowElement>("[data-employee-id]").forEach((row) => {
      const id = row.dataset.employeeId || "";
      row.addEventListener("click", (event) => {
        const target = event.target as HTMLElement;
        if (target.closest("button,input,select,a")) return;
        this.currentId = id;
        this.render(this.store?.value || []);
      });
      if (this.sorting) this.bindDragRow(row, id);
    });
  }

  private update(id: string, patch: Partial<EmployeeDraft>, render = true): void {
    this.store?.mutate((items) => {
      const employee = items.find((item) => item.id === id);
      if (employee) Object.assign(employee, patch);
    }, render);
    if (!render) this.renderChecks();
  }

  private bindDragRow(row: HTMLTableRowElement, id: string): void {
    const handle = row.querySelector<HTMLButtonElement>("[data-drag-handle]");
    handle?.addEventListener("click", (event) => {
      event.stopPropagation();
      this.currentId = id;
      this.render(this.store?.value || []);
    });
    handle?.addEventListener("dragstart", (event) => {
      this.currentId = id;
      this.draggingEmployeeId = id;
      event.dataTransfer?.setData("text/plain", id);
      if (event.dataTransfer) event.dataTransfer.effectAllowed = "move";
      this.paintDragState();
    });
    handle?.addEventListener("dragend", () => this.clearDragState());
    row.addEventListener("dragover", (event) => {
      if (!this.draggingEmployeeId || this.draggingEmployeeId === id) return;
      event.preventDefault();
      if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
      const rect = row.getBoundingClientRect();
      this.dragOverEmployeeId = id;
      this.dropPosition =
        event.clientY < rect.top + rect.height / 2 ? "before" : "after";
      this.paintDragState();
    });
    row.addEventListener("drop", (event) => {
      event.preventDefault();
      const draggingEmployeeId = this.draggingEmployeeId;
      const targetEmployeeId = this.dragOverEmployeeId;
      const dropPosition = this.dropPosition;
      this.clearDragState(false);
      if (draggingEmployeeId && targetEmployeeId) {
        this.applyEmployeeReorder(draggingEmployeeId, targetEmployeeId, dropPosition);
      }
      this.paintDragState();
    });
  }

  private visibleEmployeeIds(items = this.store?.value || []): string[] {
    return this.filtered(items).map((employee) => employee.id);
  }

  private applyEmployeeReorder(
    draggingEmployeeId: string,
    targetEmployeeId: string,
    dropPosition: DropPosition
  ): void {
    if (!this.store) return;
    const current = this.store.value;
    const reordered = reorderEmployeesForVisibleDrop(
      current,
      this.visibleEmployeeIds(current),
      draggingEmployeeId,
      targetEmployeeId,
      dropPosition
    );
    if (reordered === current) return;
    this.store.replace(reordered);
  }

  private moveVisible(id: string, delta: -1 | 1): void {
    const visibleIds = this.visibleEmployeeIds();
    const index = visibleIds.indexOf(id);
    const targetId = visibleIds[index + delta];
    if (!targetId) return;
    this.applyEmployeeReorder(id, targetId, delta < 0 ? "before" : "after");
  }

  private paintDragState(): void {
    const tbody = byId<HTMLTableSectionElement>("employee-table-body");
    tbody.querySelectorAll<HTMLTableRowElement>("[data-employee-id]").forEach((row) => {
      const id = row.dataset.employeeId || "";
      row.classList.toggle("is-dragging", id === this.draggingEmployeeId);
      row.classList.toggle(
        "is-drop-before",
        id === this.dragOverEmployeeId && this.dropPosition === "before"
      );
      row.classList.toggle(
        "is-drop-after",
        id === this.dragOverEmployeeId && this.dropPosition === "after"
      );
    });
  }

  private clearDragState(repaint = true): void {
    this.draggingEmployeeId = null;
    this.dragOverEmployeeId = null;
    this.dropPosition = "before";
    if (repaint) this.paintDragState();
  }

  private renderDetail(): void {
    const employee = this.store?.value.find((item) => item.id === this.currentId);
    byId("employee-detail-title").textContent = employee ? `詳細設定：${employee.name}` : "詳細設定";
    byId("employee-detail-empty").hidden = Boolean(employee);
    byId("employee-detail-fields").hidden = !employee;
    if (!employee) {
      this.detailEmployeeId = null;
      return;
    }
    this.bindMasterDetailFields(employee);
    if (this.detailEmployeeId !== employee.id) {
      this.detailEmployeeId = employee.id;
      this.detailSettingsError = "";
      if (employee.id.startsWith("new:")) {
        this.loaded.set(employee.id, {
          restrictions: emptyRestrictions(), defaults: { items: [], nth_items: [] }
        });
      } else if (!this.loaded.has(employee.id)) {
        void this.loadDetailSettings(employee.id);
      }
    }
    const base = this.loaded.get(employee.id);
    const defaults = employee.defaults ?? base?.defaults;
    this.restrictions = employee.restrictions ?? base?.restrictions ?? null;
    this.partDefaults = defaults?.items ?? null;
    this.partNthDefaults = defaults?.nth_items ?? null;
    this.renderDetailSettings(employee);
  }

  private bindMasterDetailFields(employee: Employee): void {
    const linked = (change: Partial<Employee>) => {
      const current = this.store?.value.find(item => item.id === employee.id);
      if (!current) return;
      const { patch, notification } = linkedEmployeeChange(current, change);
      this.update(employee.id, patch);
      if (notification) showMessage(notification);
    };
    const nameInput = byId<HTMLInputElement>("employee-basic-name");
    nameInput.value = employee.name;
    nameInput.oninput = () => this.update(employee.id, { name: nameInput.value }, false);
    nameInput.onchange = () => this.render(this.store?.value || []);

    const floorSelect = byId<HTMLSelectElement>("employee-basic-floor");
    floorSelect.innerHTML = optionsHtml(floors, employee.primary_floor);
    floorSelect.onchange = () => {
      const primaryFloor = floorSelect.value as Employee["primary_floor"];
      linked({ primary_floor: primaryFloor });
    };

    const employmentSelect = byId<HTMLSelectElement>("employee-basic-employment");
    employmentSelect.innerHTML = optionsHtml(employmentTypes, employee.employment_type);
    employmentSelect.onchange = () =>
      this.update(employee.id, {
        employment_type: employmentSelect.value as Employee["employment_type"]
      });

    const activeSelect = byId<HTMLSelectElement>("employee-basic-active");
    activeSelect.value = String(employee.active);
    activeSelect.onchange = () =>
      this.update(employee.id, { active: activeSelect.value === "true" });

    const hidden = byId<HTMLInputElement>("employee-hidden-from-list");
    hidden.checked = Boolean(employee.hidden_from_list);
    hidden.onchange = () => this.update(employee.id, { hidden_from_list: hidden.checked });

    this.renderRetirementManagement(employee);

    const integerValues: Array<[string, keyof Employee]> = [
      ["employee-night-min", "night_min"],
      ["employee-night-target", "night_target"],
      ["employee-night-max", "night_max"],
      ["employee-extra-early-max", "extra_early_max"],
      ["employee-max-consecutive", "max_consecutive_days"]
    ];
    integerValues.forEach(([id, field]) => {
      const input = byId<HTMLInputElement>(id);
      input.disabled = field === "extra_early_max" ? !employee.can_extra_early
        : field !== "max_consecutive_days" && !employee.can_work_night;
      input.max = field === "max_consecutive_days" ? "14" : "31";
      if (field === "night_max") input.min = employee.can_work_night ? "1" : "0";
      this.bindNumber(employee, input, field, 1);
    });

    const halfDayValues: Array<[string, keyof Employee]> = [
      ["employee-default-holiday", "default_holiday_target_units"],
      ["employee-default-paid", "default_paid_leave_target_units"]
    ];
    halfDayValues.forEach(([id, field]) => {
      const input = byId<HTMLInputElement>(id);
      this.bindNumber(employee, input, field, 2);
    });

    const checks: Array<[string, keyof Employee]> = [
      ["employee-can-night", "can_work_night"],
      ["employee-can-lead-night", "can_be_night_leader"],
      ["employee-can-after-night", "can_after_night_work"],
      ["employee-can-extra-early", "can_extra_early"],
      ["employee-can-auto-half-day", "can_auto_half_day"],
      ["employee-cross-floor", "can_cross_floor_support"],
      ["employee-excluded-from-staffing-count", "excluded_from_staffing_count"],
      ["employee-ignore-holiday-target", "ignore_holiday_target"]
    ];
    checks.forEach(([id, field]) => {
      const input = byId<HTMLInputElement>(id);
      const crossFloorForCommon =
        field === "can_cross_floor_support" && employee.primary_floor === "COMMON";
      input.disabled = crossFloorForCommon ||
        (field === "can_be_night_leader" && !employee.can_work_night);
      input.checked = !input.disabled && Boolean(employee[field]);
      input.title = crossFloorForCommon
        ? "共通職員は応援可の設定に関係なく全所属へ配置可能です。"
        : "";
      input.onchange = () => linked({ [field]: input.checked });
    });
  }

  private bindNumber(employee: Employee, input: HTMLInputElement, field: keyof Employee, scale: number): void {
    const value = employee[field] as number | null;
    const display = value == null ? "" : String(value / scale);
    if (input.value !== display && (input.value === "" || input.valueAsNumber * scale !== value))
      input.value = display;
    let previous = value;
    const sync = () => {
      const next = input.value === "" && !input.validity.badInput ? null : input.valueAsNumber * scale;
      if (Object.is(previous, next)) return;
      previous = next;
      this.update(employee.id, { [field]: next }, false);
    };
    input.oninput = sync;
    input.onchange = () => {
      sync();
      this.render(this.store?.value || []);
    };
  }

  private renderRetirementManagement(employee: Employee): void {
    const container = byId("employee-retirement-management");
    const retiredOn = employee.retired_on;
    container.innerHTML = retiredOn
      ? `<p class="text-sm text-slate-700">退職日: ${escapeHtml(retiredOn)}</p>
        <div class="flex flex-wrap gap-2">
          <button id="employee-set-retired-on" type="button" class="button-secondary">退職日を変更</button>
          <button id="employee-clear-retired-on" type="button" class="button-secondary">退職を取り消す</button>
        </div>`
      : `<button id="employee-set-retired-on" type="button" class="button-secondary">退職日を設定</button>`;

    byId<HTMLButtonElement>("employee-set-retired-on").onclick = () => {
      this.openRetirementDialog(employee);
    };
    const clearButton = document.getElementById("employee-clear-retired-on") as
      | HTMLButtonElement
      | null;
    if (clearButton) {
      clearButton.onclick = () => {
        this.update(employee.id, { retired_on: null });
      };
    }
  }

  private openRetirementDialog(employee: Employee): void {
    const dialog = byId<HTMLDialogElement>("employee-retirement-dialog");
    const form = byId<HTMLFormElement>("employee-retirement-form");
    const input = byId<HTMLInputElement>("employee-retirement-date");
    byId("employee-retirement-employee").textContent = employee.name;
    input.value = employee.retired_on || this.options.currentPeriod()?.end_date || todayIso();
    setInlineError("employee-retirement-error", "");
    form.onsubmit = (event) => {
      event.preventDefault();
      const value = input.value.trim();
      if (!isIsoDate(value)) {
        setInlineError("employee-retirement-error", "退職日を選択してください。");
        return;
      }
      setInlineError("employee-retirement-error", "");
      this.update(employee.id, { retired_on: value });
      dialog.close();
    };
    byId<HTMLButtonElement>("employee-retirement-cancel").onclick = () => {
      dialog.close();
    };
    dialog.showModal();
    byId("employee-retirement-cancel").focus();
  }

  private async loadDetailSettings(employeeId: string): Promise<void> {
    const store = this.store;
    const stale = () => this.store !== store || this.currentId !== employeeId || this.loaded.has(employeeId);
    try {
      const [restrictions, partDefaults] = await Promise.all([
        api<EmployeeRestriction>(`/api/employees/${employeeId}/restrictions`),
        api<PartWeeklyDefaultsResponse | PartWeeklyDefault[]>(
          `/api/employees/${employeeId}/part-weekly-defaults`
        )
      ]);
      if (stale()) return;
      this.loaded.set(employeeId, {
        restrictions: normalizeRestrictions(restrictions),
        defaults: normalizePartDefaultsResponse(partDefaults)
      });
      this.renderDetail();
      this.renderChecks();
    } catch (error) {
      if (stale()) return;
      this.detailSettingsError =
        error instanceof Error ? error.message : "詳細設定を読み込めませんでした。";
      setInlineError(
        "employee-detail-settings-error",
        this.detailSettingsError
      );
    }
  }

  private restrictionTargetOptions(
    value = "",
    placeholder = "選択",
    excluded = new Set<string>()
  ): string {
    const shiftOptions = this.options
      .shifts()
      .filter((shift) => shift.active || value === `SHIFT:${shift.id}`)
      .filter((shift) => !excluded.has(`SHIFT:${shift.id}`))
      .sort((a, b) => a.display_order - b.display_order || a.code.localeCompare(b.code))
      .map((shift) => {
        const optionValue = `SHIFT:${shift.id}`;
        return `<option value="${escapeHtml(optionValue)}" ${
          optionValue === value ? "selected" : ""
        } title="${escapeHtml(shiftTitle(shift))}">勤務: ${escapeHtml(
          shiftDisplay(shift)
        )}</option>`;
      })
      .join("");
    const categoryOptions = shiftCategories
      .filter(([category]) => !excluded.has(`CATEGORY:${category}`))
      .map(([category, label]) => {
        const optionValue = `CATEGORY:${category}`;
        return `<option value="${escapeHtml(optionValue)}" ${
          optionValue === value ? "selected" : ""
        }>分類: ${escapeHtml(label)}</option>`;
      })
      .join("");
    return `<option value="">${escapeHtml(placeholder)}</option>
      <optgroup label="勤務区分">${shiftOptions}</optgroup>
      <optgroup label="勤務分類">${categoryOptions}</optgroup>`;
  }

  private restrictionTargetLabel(target: RestrictionTarget): string {
    if (target.shift_type_id) {
      const shift = this.options.shifts().find((item) => item.id === target.shift_type_id);
      return shift ? `勤務: ${shiftDisplay(shift)}` : `勤務: 不明な勤務種 / ${target.shift_type_id}`;
    }
    if (target.category) {
      return `分類: ${labelFor(shiftCategories, target.category)}`;
    }
    return "未設定";
  }

  private defaultOptions(value: string): string {
    const shiftOptions = this.options
      .shifts()
      .filter((shift) => shift.active)
      .sort((a, b) => a.display_order - b.display_order || a.code.localeCompare(b.code))
      .map((shift) => {
        const optionValue = `SHIFT:${shift.id}`;
        return `<option value="${escapeHtml(optionValue)}" ${
          optionValue === value ? "selected" : ""
        } title="${escapeHtml(shiftTitle(shift))}">${escapeHtml(
          shiftDisplay(shift)
        )}</option>`;
      })
      .join("");
    return `<option value="" ${value === "" ? "selected" : ""}>空欄</option>
      <option value="OFF" ${value === "OFF" ? "selected" : ""}>休</option>
      <option value="PAID_LEAVE" ${value === "PAID_LEAVE" ? "selected" : ""}>有休</option>
      ${shiftOptions}`;
  }

  private defaultLabel(item: PartWeeklyDefault | PartNthWeekdayDefault): string {
    if (!item.request_type) return "空欄";
    if (item.request_type === "OFF") return "休";
    if (item.request_type === "PAID_LEAVE") return "有休";
    const shift = this.options.shifts().find((candidate) => candidate.id === item.shift_type_id);
    return shift ? shiftDisplay(shift) : "不明な勤務種";
  }

  private shiftBanAddOptions(restrictions: EmployeeRestriction): string {
    const banned = new Set([
      ...restrictions.shift_bans.map((shiftId) => `SHIFT:${shiftId}`),
      ...restrictions.category_bans.map((category) => `CATEGORY:${category}`)
    ]);
    return this.restrictionTargetOptions("", "選択", banned);
  }

  private renderShiftBanList(
    restrictions: EmployeeRestriction,
    disabled = false
  ): string {
    if (!restrictions.shift_bans.length && !restrictions.category_bans.length) {
      return '<p class="text-sm text-slate-500">登録なし</p>';
    }
    const shiftRows = restrictions.shift_bans
      .map((shiftId) => {
        const label = this.restrictionTargetLabel({ shift_type_id: shiftId });
        return `<div class="flex items-center justify-between gap-2 rounded bg-slate-50 px-2 py-1 text-sm">
          <span>${escapeHtml(label)}</span>
          <button type="button" class="button-secondary min-h-8 px-2" data-remove-shift-ban="${escapeHtml(
            shiftId
          )}" ${disabled ? "disabled" : ""}>削除</button>
        </div>`;
      });
    const categoryRows = restrictions.category_bans.map((category) => {
      const label = this.restrictionTargetLabel({ category });
        return `<div class="flex items-center justify-between gap-2 rounded bg-slate-50 px-2 py-1 text-sm">
          <span>${escapeHtml(label)}</span>
        <button type="button" class="button-secondary min-h-8 px-2" data-remove-category-ban="${escapeHtml(
            category
          )}" ${disabled ? "disabled" : ""}>削除</button>
        </div>`;
    });
    return [...shiftRows, ...categoryRows].join("");
  }

  private allowedShiftOptions(restrictions: EmployeeRestriction): string {
    const allowed = new Set(restrictions.allowed_shift_types);
    const options = this.options
      .shifts()
      .filter((shift) => shift.active && shift.counts_as_work_day && !allowed.has(shift.id))
      .map(
        (shift) =>
          `<option value="${escapeHtml(shift.id)}" title="${escapeHtml(
            shiftTitle(shift)
          )}">${escapeHtml(shiftDisplay(shift))}</option>`
      );
    return [`<option value="">選択</option>`, ...options].join("");
  }

  private renderAllowedShiftList(
    restrictions: EmployeeRestriction,
    disabled = false
  ): string {
    if (!restrictions.allowed_shift_types.length) {
      return '<p class="text-sm text-slate-500">制限なし</p>';
    }
    return restrictions.allowed_shift_types
      .map((shiftId) => {
        const shift = this.options.shifts().find((item) => item.id === shiftId);
        const label = shift ? shiftDisplay(shift) : `不明な勤務種 / ${shiftId}`;
        const title = shift ? shiftTitle(shift) : shiftId;
        return `<div class="flex items-center justify-between gap-2 rounded bg-slate-50 px-2 py-1 text-sm">
          <span title="${escapeHtml(title)}">${escapeHtml(label)}</span>
          <button type="button" class="button-secondary min-h-8 px-2" data-remove-allowed-shift="${escapeHtml(
            shiftId
          )}" ${disabled ? "disabled" : ""}>削除</button>
        </div>`;
      })
      .join("");
  }

  private renderDetailSettings(employee: Employee): void {
    const restrictionsDisabled = !this.restrictions;
    const partDefaultsDisabled = !this.partDefaults || !this.partNthDefaults;
    setInlineError("employee-detail-settings-error", this.detailSettingsError ||
      (restrictionsDisabled ? "詳細設定を読み込み中です。" : ""));

    const restrictions = this.restrictions || emptyRestrictions();
    const shiftBanSelect = byId<HTMLSelectElement>("employee-shift-ban-add-select");
    shiftBanSelect.innerHTML = this.shiftBanAddOptions(restrictions);
    shiftBanSelect.disabled = restrictionsDisabled;
    byId<HTMLButtonElement>("employee-add-shift-ban").disabled = restrictionsDisabled;
    byId("employee-shift-ban-list").innerHTML = this.renderShiftBanList(
      restrictions,
      restrictionsDisabled
    );
    const allowedShiftSelect = byId<HTMLSelectElement>("employee-allowed-shift-add-select");
    allowedShiftSelect.innerHTML = this.allowedShiftOptions(restrictions);
    allowedShiftSelect.disabled = restrictionsDisabled;
    byId<HTMLButtonElement>("employee-add-allowed-shift").disabled = restrictionsDisabled;
    byId("employee-allowed-shift-list").innerHTML = this.renderAllowedShiftList(
      restrictions,
      restrictionsDisabled
    );

    byId<HTMLSelectElement>("employee-sequence-before").innerHTML =
      this.restrictionTargetOptions();
    byId<HTMLSelectElement>("employee-sequence-after").innerHTML =
      this.restrictionTargetOptions();
    byId<HTMLSelectElement>("employee-weekday-ban-shift").innerHTML =
      this.restrictionTargetOptions();
    byId<HTMLSelectElement>("employee-sequence-before").disabled = restrictionsDisabled;
    byId<HTMLSelectElement>("employee-sequence-after").disabled = restrictionsDisabled;
    byId<HTMLSelectElement>("employee-weekday-ban-nth").disabled = restrictionsDisabled;
    byId<HTMLSelectElement>("employee-weekday-ban-weekday").disabled = restrictionsDisabled;
    byId<HTMLSelectElement>("employee-weekday-ban-shift").disabled = restrictionsDisabled;
    byId<HTMLButtonElement>("employee-add-sequence-ban").disabled = restrictionsDisabled;
    byId<HTMLButtonElement>("employee-add-weekday-ban").disabled = restrictionsDisabled;

    byId("employee-sequence-ban-list").innerHTML = restrictions.sequence_bans.length
      ? restrictions.sequence_bans
          .map((item, index) => {
            return `<div class="flex items-center justify-between gap-2 rounded bg-slate-50 px-2 py-1 text-sm">
              <span>${escapeHtml(this.restrictionTargetLabel(sequenceTarget(item, "preceding")))} → ${escapeHtml(
                this.restrictionTargetLabel(sequenceTarget(item, "following"))
              )}</span>
              <button type="button" class="button-secondary min-h-8 px-2" data-remove-sequence="${index}" ${restrictionsDisabled ? "disabled" : ""}>削除</button>
            </div>`;
          })
          .join("")
      : '<p class="text-sm text-slate-500">登録なし</p>';

    byId("employee-weekday-ban-list").innerHTML = restrictions.weekday_bans.length
      ? restrictions.weekday_bans
          .map((item, index) => {
            const nth = item.nth === 0 ? "すべて" : `第${item.nth}`;
            return `<div class="flex items-center justify-between gap-2 rounded bg-slate-50 px-2 py-1 text-sm">
              <span>${escapeHtml(nth)} ${weekdays[item.weekday]}曜日: ${escapeHtml(
                this.restrictionTargetLabel({
                  shift_type_id: item.shift_type_id,
                  category: item.category
                })
              )}</span>
              <button type="button" class="button-secondary min-h-8 px-2" data-remove-weekday="${index}" ${restrictionsDisabled ? "disabled" : ""}>削除</button>
            </div>`;
          })
          .join("")
      : '<p class="text-sm text-slate-500">登録なし</p>';

    const partDefaults = new Map(
      (this.partDefaults || []).map((item) => [item.weekday, item])
    );
    byId("employee-part-weekly-defaults").innerHTML = weekdays
      .map((label, weekday) => {
        const value = selectValueForDefault(partDefaults.get(weekday));
        return `<label>${label}<select class="field-input" data-part-default="${weekday}" ${partDefaultsDisabled ? "disabled" : ""}>
          ${this.defaultOptions(value)}
        </select></label>`;
      })
      .join("");
    byId<HTMLSelectElement>("employee-part-nth-default-value").innerHTML =
      this.defaultOptions("");
    byId<HTMLSelectElement>("employee-part-nth-default-nth").disabled = partDefaultsDisabled;
    byId<HTMLSelectElement>("employee-part-nth-default-weekday").disabled =
      partDefaultsDisabled;
    byId<HTMLSelectElement>("employee-part-nth-default-value").disabled = partDefaultsDisabled;
    byId<HTMLButtonElement>("employee-add-part-nth-default").disabled = partDefaultsDisabled;
    const nthDefaults = [...(this.partNthDefaults || [])].sort(
      (left, right) => left.nth - right.nth || left.weekday - right.weekday
    );
    byId("employee-part-nth-default-list").innerHTML = nthDefaults.length
      ? nthDefaults
          .map((item) => {
            return `<div class="flex items-center justify-between gap-2 rounded bg-slate-50 px-2 py-1 text-sm">
              <span>第${item.nth} ${weekdays[item.weekday]}曜日: ${escapeHtml(
                this.defaultLabel(item)
              )}</span>
              <button type="button" class="button-secondary min-h-8 px-2" data-remove-part-nth-default="${item.nth}:${item.weekday}" ${partDefaultsDisabled ? "disabled" : ""}>削除</button>
            </div>`;
          })
          .join("")
      : '<p class="text-sm text-slate-500">登録なし</p>';
    this.bindDetailSettings(employee);
  }

  private bindDetailSettings(employee: Employee): void {
    const restrictions = this.restrictions || emptyRestrictions();
    byId("employee-add-shift-ban").onclick = () => {
      const select = byId<HTMLSelectElement>("employee-shift-ban-add-select");
      const target = parseRestrictionTarget(select.value);
      if (!target) return;
      const nextRestrictions = cloneRestrictions(restrictions);
      if (target.shift_type_id) {
        if (nextRestrictions.shift_bans.includes(target.shift_type_id)) return;
        nextRestrictions.shift_bans.push(target.shift_type_id);
      } else if (target.category) {
        if (nextRestrictions.category_bans.includes(target.category)) return;
        nextRestrictions.category_bans.push(target.category);
      }
      void this.saveRestrictions(employee, nextRestrictions);
    };
    byId("employee-shift-ban-list")
      .querySelectorAll<HTMLButtonElement>("[data-remove-shift-ban]")
      .forEach((button) => {
        button.onclick = () => {
          const shiftId = button.dataset.removeShiftBan || "";
          const nextRestrictions = cloneRestrictions(restrictions);
          nextRestrictions.shift_bans = nextRestrictions.shift_bans.filter(
            (id) => id !== shiftId
          );
          void this.saveRestrictions(employee, nextRestrictions);
        };
      });
    byId("employee-shift-ban-list")
      .querySelectorAll<HTMLButtonElement>("[data-remove-category-ban]")
      .forEach((button) => {
        button.onclick = () => {
          const category = button.dataset.removeCategoryBan || "";
          const nextRestrictions = cloneRestrictions(restrictions);
          nextRestrictions.category_bans = nextRestrictions.category_bans.filter(
            (item) => item !== category
          );
          void this.saveRestrictions(employee, nextRestrictions);
        };
      });
    byId("employee-add-allowed-shift").onclick = () => {
      const shiftId = byId<HTMLSelectElement>("employee-allowed-shift-add-select").value;
      if (!shiftId) return;
      const nextRestrictions = cloneRestrictions(restrictions);
      if (nextRestrictions.allowed_shift_types.includes(shiftId)) return;
      nextRestrictions.allowed_shift_types.push(shiftId);
      void this.saveRestrictions(employee, nextRestrictions);
    };
    byId("employee-allowed-shift-list")
      .querySelectorAll<HTMLButtonElement>("[data-remove-allowed-shift]")
      .forEach((button) => {
        button.onclick = () => {
          const shiftId = button.dataset.removeAllowedShift || "";
          const nextRestrictions = cloneRestrictions(restrictions);
          nextRestrictions.allowed_shift_types = nextRestrictions.allowed_shift_types.filter(
            (id) => id !== shiftId
          );
          void this.saveRestrictions(employee, nextRestrictions);
        };
      });
    byId("employee-add-sequence-ban").onclick = () => {
      const before = byId<HTMLSelectElement>("employee-sequence-before").value;
      const after = byId<HTMLSelectElement>("employee-sequence-after").value;
      const beforeTarget = parseRestrictionTarget(before);
      const afterTarget = parseRestrictionTarget(after);
      if (!beforeTarget || !afterTarget) return;
      const nextRestrictions = cloneRestrictions(restrictions);
      nextRestrictions.sequence_bans.push({
        ...prefixedSequenceTarget("preceding", beforeTarget),
        ...prefixedSequenceTarget("following", afterTarget)
      });
      void this.saveRestrictions(employee, nextRestrictions);
    };
    byId("employee-add-weekday-ban").onclick = () => {
      const target = parseRestrictionTarget(
        byId<HTMLSelectElement>("employee-weekday-ban-shift").value
      );
      if (!target) return;
      const nextRestrictions = cloneRestrictions(restrictions);
      nextRestrictions.weekday_bans.push({
        nth: Number(byId<HTMLSelectElement>("employee-weekday-ban-nth").value),
        weekday: Number(byId<HTMLSelectElement>("employee-weekday-ban-weekday").value),
        ...target
      });
      void this.saveRestrictions(employee, nextRestrictions);
    };
    byId("employee-sequence-ban-list")
      .querySelectorAll<HTMLButtonElement>("[data-remove-sequence]")
      .forEach((button) => {
        button.onclick = () => {
          const nextRestrictions = cloneRestrictions(restrictions);
          nextRestrictions.sequence_bans.splice(Number(button.dataset.removeSequence), 1);
          void this.saveRestrictions(employee, nextRestrictions);
        };
      });
    byId("employee-weekday-ban-list")
      .querySelectorAll<HTMLButtonElement>("[data-remove-weekday]")
      .forEach((button) => {
        button.onclick = () => {
          const nextRestrictions = cloneRestrictions(restrictions);
          nextRestrictions.weekday_bans.splice(Number(button.dataset.removeWeekday), 1);
          void this.saveRestrictions(employee, nextRestrictions);
        };
      });
    byId("employee-add-part-nth-default").onclick = () => {
      const nth = Number(byId<HTMLSelectElement>("employee-part-nth-default-nth").value);
      const weekday = Number(
        byId<HTMLSelectElement>("employee-part-nth-default-weekday").value
      );
      const value = byId<HTMLSelectElement>("employee-part-nth-default-value").value;
      const next: PartNthWeekdayDefault = {
        nth,
        weekday,
        ...defaultFromSelectValue(value)
      };
      const items = [...(this.partNthDefaults || [])].filter(
        (item) => item.nth !== nth || item.weekday !== weekday
      );
      items.push(next);
      items.sort((left, right) => left.nth - right.nth || left.weekday - right.weekday);
      void this.savePartDefaults(employee, this.collectPartDefaults(), items);
    };
    byId("employee-part-nth-default-list")
      .querySelectorAll<HTMLButtonElement>("[data-remove-part-nth-default]")
      .forEach((button) => {
        button.onclick = () => {
          const [nthText, weekdayText] = (button.dataset.removePartNthDefault || "").split(":");
          const nth = Number(nthText);
          const weekday = Number(weekdayText);
          const items = [...(this.partNthDefaults || [])].filter(
            (item) => item.nth !== nth || item.weekday !== weekday
          );
          void this.savePartDefaults(employee, this.collectPartDefaults(), items);
        };
      });
    byId("employee-part-weekly-defaults")
      .querySelectorAll<HTMLSelectElement>("[data-part-default]")
      .forEach((select) => {
        select.onchange = () =>
          void this.savePartDefaults(
            employee,
            this.collectPartDefaults(),
            this.partNthDefaults || []
          );
      });
  }

  private collectPartDefaults(): PartWeeklyDefault[] {
    return [
      ...byId("employee-part-weekly-defaults").querySelectorAll<HTMLSelectElement>(
        "[data-part-default]"
      )
    ].map((select) => {
      const weekday = Number(select.dataset.partDefault);
      return { weekday, ...defaultFromSelectValue(select.value) };
    });
  }

  private saveRestrictions(employee: Employee, restrictions: EmployeeRestriction): void {
    this.update(employee.id, { restrictions });
  }

  private savePartDefaults(
    employee: Employee,
    items: PartWeeklyDefault[],
    nthItems: PartNthWeekdayDefault[]
  ): void {
    this.update(employee.id, { defaults: { items, nth_items: nthItems } });
  }

  private bindFilters(): void {
    // The recovery view is temporary. Always start with the normal list.
    const visibility = byId<HTMLSelectElement>("employee-visibility-filter");
    visibility.addEventListener("input", () => {
      byId<HTMLSelectElement>("employee-tenure-filter").disabled = visibility.value === "hidden";
      this.currentId = null;
      this.render(this.store?.value || []);
    });
    [
      "employee-search",
      "employee-floor-filter",
      "employee-employment-filter",
      "employee-active-filter",
      "employee-tenure-filter",
      "employee-night-filter",
      "employee-leader-filter",
      "employee-after-night-filter",
      "employee-support-filter",
      "employee-extra-early-filter",
      "employee-restriction-filter",
      "employee-default-filter"
    ].forEach((id) => {
      byId<HTMLInputElement | HTMLSelectElement>(id).addEventListener("input", () => {
        persistUi({ filters: { ...this.filters() } });
        this.render(this.store?.value || []);
      });
    });
  }

  private selectTab(tab: string): void {
    document.querySelectorAll<HTMLElement>("[data-employee-pane]").forEach(panel => {
      panel.hidden = panel.dataset.employeePane !== tab;
    });
    document.querySelectorAll<HTMLElement>("[data-employee-tab]").forEach(button => {
      const selected = button.dataset.employeeTab === tab;
      button.setAttribute("aria-pressed", String(selected));
      button.className = selected ? "button-primary" : "button-secondary";
    });
  }

  private bindActions(): void {
    document.querySelectorAll<HTMLElement>("[data-employee-tab]").forEach(button => {
      button.onclick = () => this.selectTab(button.dataset.employeeTab!);
    });
    byId("employee-undo").onclick = () => this.store?.undo();
    byId("employee-redo").onclick = () => this.store?.redo();
    byId("employee-add").addEventListener("click", () => {
      const visibility = byId<HTMLSelectElement>("employee-visibility-filter");
      if (visibility.value === "hidden") {
        visibility.value = "visible";
        byId<HTMLSelectElement>("employee-tenure-filter").disabled = false;
      }
      const id = `new:${crypto.randomUUID()}`;
      const maxOrder = Math.max(0, ...(this.store?.value.map((item) => item.display_order) || []));
      this.currentId = id;
      this.store?.mutate((items) => {
        items.push({
          id,
          code: "",
          name: "新規職員",
          employment_type: "FULL_TIME",
          primary_floor: "3F",
          active: true,
          display_order: maxOrder + 10,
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
          extra_early_max: 1,
          can_auto_half_day: true,
          can_cross_floor_support: false,
          excluded_from_staffing_count: false,
          ignore_holiday_target: false,
          default_holiday_target_units: 0,
          default_paid_leave_target_units: 0
        });
      });
    });
    byId("employee-sort-toggle").addEventListener("click", (event) => {
      this.sorting = !this.sorting;
      this.clearDragState(false);
      const button = event.currentTarget as HTMLButtonElement;
      button.setAttribute("aria-pressed", String(this.sorting));
      button.textContent = this.sorting ? "並べ替え中" : "並べ替え";
      this.render(this.store?.value || []);
    });
    byId("employee-reset").addEventListener("click", () => {
      this.store?.reset();
      setInlineError("employee-error", "");
    });
    byId("employee-save").addEventListener("click", () => void this.savePending());
    document.addEventListener("keydown", (event) => {
      if (byId<HTMLElement>("employee-table-body").closest("[data-panel]")?.hasAttribute("hidden")) {
        return;
      }
      const target = event.target as HTMLElement | null;
      if (
        this.sorting &&
        event.altKey &&
        !event.ctrlKey &&
        !event.metaKey &&
        (event.key === "ArrowUp" || event.key === "ArrowDown") &&
        !target?.closest("input,select,textarea")
      ) {
        if (!this.currentId) return;
        event.preventDefault();
        this.moveVisible(this.currentId, event.key === "ArrowUp" ? -1 : 1);
        return;
      }
      if (this.saving || !(event.ctrlKey || event.metaKey)) return;
      if (event.key.toLowerCase() === "z") {
        event.preventDefault();
        event.shiftKey ? this.store?.redo() : this.store?.undo();
      } else if (event.key.toLowerCase() === "y") {
        event.preventDefault();
        this.store?.redo();
      }
    });
  }

  public async savePending(): Promise<boolean> {
    if (!this.store || this.saving) return false;
    if (!this.store.dirty) return true;
    this.renderChecks();
    if (this.review.focusError()) {
      setInlineError("employee-error", "設定エラーを修正してください。変更はまだ保存されていません。");
      return false;
    }
    this.saving = true;
    const panel = byId("employee-save").closest<HTMLElement>("[data-panel]")!;
    panel.inert = true;
    setInlineError("employee-error", "");
    const payload = this.store.value.map((item) => {
      const { code: _internalCode, ...editable } = item;
      return {
        ...editable,
        id: item.id.startsWith("new:") ? null : item.id,
        client_id: item.id.startsWith("new:") ? item.id : undefined
      };
    });
    try {
      const result = await this.review.save(payload);
      if (!result) return false;
      this.currentId = result.created?.find(c => c.client_id === this.currentId)?.id ?? this.currentId;
      if (!this.filtered(result.items).some(item => item.id === this.currentId)) this.currentId = null;
      this.resetStore(result.items);
      this.options.onEmployeesSaved(result.items);
      showMessage("職員設定を保存しました。");
      return true;
    } catch (error) {
      let message = error instanceof ApiRequestError ? error.message : "職員設定を保存できませんでした。";
      const detail = error instanceof ApiRequestError && error.details[0];
      if (detail && detail.row) {
        const item = this.store.value[detail.row - 1];
        if (item) {
          const field = detail.field || "";
          const defaults = field.startsWith("defaults") || field.includes("allowed_shift_types") ||
            detail.message?.includes("勤務種既定");
          const basic = /^(name|employment_type|primary_floor|active|retired_on|hired_on|id)$/.test(field)
            || detail.message?.includes("退職日");
          const tab = defaults ? 3 : field.startsWith("restrictions") ? 2 : basic ? 0 : 1;
          this.currentId = item.id;
          this.selectTab(String(tab));
          this.render(this.store.value);
          const label = ["基本", "勤務条件", "禁止", "既定"][tab];
          message = `${item.name || detail.row + "行目"}（${label}）：${detail.message || message}`;
        }
      }
      setInlineError("employee-error", message);
      return false;
    } finally {
      panel.inert = false;
      this.saving = false;
    }
  }
}
